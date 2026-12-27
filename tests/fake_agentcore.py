"""手元で動かす、偽の AgentCore Runtime。

AWS を使わずに、計測スクリプトの agentcore 向けの動きを確かめるためのもの。

- SigV4 の署名を検証し、合わなければ403を返す
- セッションIDごとに別のサーバープロセスを立ち上げる（microVM の代わり）
- 立ち上げ中のセッションに届いた2本目以降には、409と -32005 を返す
- fail_tool を指定すると、そのツールは424で失敗し、同じセッションの以降の呼び出しは500になる
"""

import asyncio
import os
import socket
import subprocess
import sys
from pathlib import Path

import httpx2
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

ACCESS_KEY, SECRET_KEY = "test-access-key", "test-secret-key"
SESSION_HEADER = "x-amzn-bedrock-agentcore-runtime-session-id"
SERVER = Path(__file__).parent.parent / "server" / "server.py"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def signature_is_valid(request: Request, body: bytes) -> bool:
    fields = dict(
        part.strip().split("=", 1)
        for part in request.headers.get("authorization", "").removeprefix("AWS4-HMAC-SHA256 ").split(",")
        if "=" in part
    )
    if "Signature" not in fields:
        return False
    _, _, region, service, _ = fields["Credential"].split("/")
    names = fields["SignedHeaders"].split(";")
    path = request.scope["raw_path"].decode().split("?")[0]
    signed = AWSRequest(
        method=request.method,
        url=f"http://{request.headers['host']}{path}"
        + (f"?{request.url.query}" if request.url.query else ""),
        data=body,
        headers={name: request.headers[name] for name in names},
    )
    signed.context["timestamp"] = request.headers["x-amz-date"]
    auth = SigV4Auth(Credentials(ACCESS_KEY, SECRET_KEY), service, region)
    expected = auth.signature(auth.string_to_sign(signed, auth.canonical_request(signed)), signed)
    return expected == fields["Signature"]


class FakeAgentCore:
    def __init__(self, data_dir: Path, fail_tool: str | None = None) -> None:
        self.data_dir = data_dir
        self.fail_tool = fail_tool
        self.ports: dict[str, int | None] = {}
        self.processes: dict[str, subprocess.Popen] = {}
        self.broken: set[str] = set()
        self.stopped: list[str] = []
        self.conflicts = 0
        self.app = Starlette(routes=[Route("/{path:path}", self.handle, methods=["GET", "POST", "DELETE"])])
        self.http = httpx2.AsyncClient(timeout=60)

    def close(self) -> None:
        for process in self.processes.values():
            process.kill()
            process.wait()

    async def handle(self, request: Request) -> Response:
        body = await request.body()
        if not signature_is_valid(request, body):
            return JSONResponse({"message": "signature mismatch"}, 403)
        session = request.headers[SESSION_HEADER]
        if "invocations" not in request.url.path:
            self.processes.pop(session).kill()
            self.stopped.append(session)
            return JSONResponse({})
        if session not in self.ports:
            self.ports[session] = None
            self.ports[session] = await self.start(session)
        elif self.ports[session] is None:
            self.conflicts += 1
            return self.error(409, -32005, "Session operation in progress, please retry")
        if session in self.broken:
            return self.error(500, -32603, "Internal error")
        if self.fail_tool and request.headers.get("mcp-name") == self.fail_tool:
            self.broken.add(session)
            return self.error(
                424, -32010, "arn:aws:bedrock-agentcore:ap-northeast-1:123456789012:runtime/x failed"
            )
        drop = {"host", "authorization", "content-length", "connection"}
        response = await self.http.request(
            request.method,
            f"http://127.0.0.1:{self.ports[session]}/mcp",
            content=body,
            headers={k: v for k, v in request.headers.items() if k not in drop},
        )
        keep = {"content-type", "mcp-session-id"}
        return Response(
            response.content, response.status_code, {k: v for k, v in response.headers.items() if k in keep}
        )

    @staticmethod
    def error(status: int, code: int, message: str) -> JSONResponse:
        return JSONResponse({"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": message}}, status)

    async def start(self, session: str) -> int:
        port = free_port()
        env = {**os.environ, "PORT": str(port), "DATA_DIR": str(self.data_dir)}
        self.processes[session] = subprocess.Popen([sys.executable, str(SERVER)], env=env)
        for _ in range(300):
            try:
                if (await self.http.get(f"http://127.0.0.1:{port}/ping")).status_code == 200:
                    return port
            except httpx2.HTTPError:
                await asyncio.sleep(0.05)
        raise RuntimeError("サーバーが起動しなかった")
