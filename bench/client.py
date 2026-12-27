"""MCPサーバーの tools/call をHTTPで直接呼び、1本ごとの時刻と結果を記録する。"""

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx2

from bench.targets import Target

PROTOCOL_VERSION = "2026-07-28"
# セッションの立ち上げ中に届いた、と AgentCore が返すときのコード
CONFLICT_CODE = -32005


def redact(text: str) -> str:
    """公開リポジトリに残すので、ARN とアカウントIDを消す。"""
    text = re.sub(r"arn(:|%3A)aws[^\s\"',}]*", "<arn>", text, flags=re.IGNORECASE)
    return re.sub(r"(?<!\d)\d{12}(?!\d)", "<account-id>", text)


@dataclass
class Call:
    """1本の呼び出し。時刻はどちらも計測スクリプト側の時計で、サーバー側の時刻は result に入る。"""

    tool: str
    arguments: dict[str, Any]
    sent_at: float = 0
    done_at: float = 0
    status: int | None = None
    error: str = ""
    attempts: int = 1
    result: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.error


def parse_response(response: httpx2.Response) -> dict[str, Any]:
    if "text/event-stream" not in response.headers.get("content-type", ""):
        return response.json()
    messages = [
        json.loads(x[5:]) for x in response.text.splitlines() if x.startswith("data:") and x[5:].strip()
    ]
    return next(m for m in reversed(messages) if "result" in m or "error" in m)


class Client:
    def __init__(self, target: Target, headers: dict[str, str]) -> None:
        self.url = target.url
        self.headers = headers
        self.http = httpx2.AsyncClient(
            auth=target.auth,
            timeout=httpx2.Timeout(600, connect=30),
            limits=httpx2.Limits(max_connections=50, max_keepalive_connections=50),
        )

    async def close(self) -> None:
        await self.http.aclose()

    async def call(self, tool: str, arguments: dict[str, Any] | None = None, retries: int = 0) -> Call:
        """1本呼ぶ。立ち上げ中を表す409は retries 回まで待って再試行し、時間は最後の1回だけを測る。"""
        call = Call(tool, arguments or {})
        while True:
            await self._send(call)
            if call.status != 409 or call.attempts > retries:
                return call
            await asyncio.sleep(0.5 * call.attempts)
            call.attempts += 1

    async def batch(self, calls: list[tuple[str, dict[str, Any]]]) -> list[Call]:
        """全部を同時に呼ぶ。"""
        return list(await asyncio.gather(*(self.call(tool, arguments) for tool, arguments in calls)))

    async def _send(self, call: Call) -> None:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": call.tool,
                "arguments": call.arguments,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                    "io.modelcontextprotocol/clientInfo": {
                        "name": "mcp-parallel-benchmark",
                        "version": "0.1.0",
                    },
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        }
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            "Mcp-Method": "tools/call",
            "Mcp-Name": call.tool,
            **self.headers,
        }
        call.status, call.error = None, ""
        call.sent_at = time.time()
        try:
            response = await self.http.post(self.url, json=body, headers=headers)
            call.done_at = time.time()
            call.status = response.status_code
            message = parse_response(response)
        except httpx2.HTTPError as error:
            call.done_at = time.time()
            call.error = redact(f"{type(error).__name__}: {error}")[:300]
            return
        except (ValueError, StopIteration):
            call.error = redact(f"HTTP {call.status}: {response.text}")[:300]
            return
        if "result" not in message:
            error = message.get("error", message)
            call.error = redact(json.dumps(error, ensure_ascii=False))[:300]
            if isinstance(error, dict) and error.get("code") == CONFLICT_CODE:
                call.status = 409
        elif message["result"].get("isError"):
            call.error = redact(json.dumps(message["result"].get("content"), ensure_ascii=False))[:300]
        else:
            call.result = message["result"]["structuredContent"]
