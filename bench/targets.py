"""計測の接続先。ローカルのDockerと、AgentCore Runtime を同じ形で扱う。"""

import os
import platform
import subprocess
import sys
import time
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import boto3
import httpx2
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
REGION = "ap-northeast-1"
SERVER_DIR = Path(__file__).parent.parent / "server"


class SessionLimitError(RuntimeError):
    """作ってよいセッション数を超えた。"""


class Target(Protocol):
    name: str
    url: str
    auth: httpx2.Auth | None

    def prepare(self) -> None:
        """計測の前に1回だけ行う準備。"""

    def new_session(self) -> dict[str, str]:
        """立ち上げ直後の状態の接続先を用意し、そこへ届けるためのHTTPヘッダーを返す。"""

    def end_session(self, headers: dict[str, str]) -> None:
        """セッションを終了する。"""

    def describe(self) -> dict[str, Any]:
        """結果と一緒に残す環境の情報。ARN やアカウントIDは含めない。"""


def run(*command: str) -> str:
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"{' '.join(command[:3])} が失敗しました:\n{done.stderr.strip()}")
    return done.stdout.strip()


class LocalTarget:
    """AgentCore と同じイメージを、2 CPU・8GB に制限したDockerで動かす。

    新しいセッションのたびにコンテナを作り直し、OSのファイルキャッシュも消す。
    """

    name = "local"
    auth = None

    def __init__(self, image: str = "mcp-parallel-benchmark", port: int = 18000, build: bool = True) -> None:
        self.image = image
        self.container = image
        self.port = port
        self.build = build
        self.url = f"http://localhost:{port}/mcp"

    def prepare(self) -> None:
        if self.build:
            print("イメージをビルドしています（初回は数分かかります）", flush=True)
            subprocess.run(["docker", "build", "-t", self.image, str(SERVER_DIR)], check=True)

    def new_session(self) -> dict[str, str]:
        self._remove()
        run(
            "docker", "run", "--detach", "--name", self.container, "--cpus", "2", "--memory", "8g",
            "--publish", f"127.0.0.1:{self.port}:8000", self.image,
        )  # fmt: skip
        self._wait_until_healthy()
        # ファイルキャッシュはコンテナごとに分かれていないので、特権コンテナから消す
        run(
            "docker", "run", "--rm", "--privileged", "--user", "0", "--entrypoint", "sh", self.image,
            "-c", "sync && echo 3 > /proc/sys/vm/drop_caches",
        )  # fmt: skip
        return {}

    def end_session(self, headers: dict[str, str]) -> None:
        self._remove()

    def describe(self) -> dict[str, Any]:
        cpu = platform.processor()
        if sys.platform == "darwin":
            cpu = run("sysctl", "-n", "machdep.cpu.brand_string")
        elif Path("/proc/cpuinfo").exists():
            models = [x for x in Path("/proc/cpuinfo").read_text().splitlines() if x.startswith("model name")]
            cpu = models[0].split(": ", 1)[1] if models else cpu
        return {
            "cpu": cpu,
            "cpu_cores": os.cpu_count(),
            "os": platform.platform(),
            "docker": run("docker", "version", "--format", "{{.Server.Version}} {{.Server.Arch}}"),
            "container_limit": "2 CPU / 8GB",
        }

    def _remove(self) -> None:
        subprocess.run(["docker", "rm", "--force", self.container], capture_output=True)

    def _wait_until_healthy(self) -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if httpx2.get(f"http://localhost:{self.port}/ping", timeout=2).status_code == 200:
                    return
            except httpx2.HTTPError:
                pass
            time.sleep(0.1)
        logs = subprocess.run(["docker", "logs", self.container], capture_output=True, text=True)
        raise RuntimeError(f"コンテナが起動しませんでした:\n{logs.stdout}{logs.stderr}")


class SigV4(httpx2.Auth):
    """リクエストにIAMの署名（SigV4）を付ける。"""

    requires_request_body = True

    def __init__(self, session: boto3.Session) -> None:
        credentials = session.get_credentials()
        if credentials is None:
            raise RuntimeError("AWSの認証情報が見つかりません。AWS_PROFILE などを設定してください")
        self.credentials = credentials

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        # 途中で書き換わることがあるヘッダーは署名に含めない
        skip = {"connection", "content-length", "accept-encoding", "user-agent"}
        headers = {k: v for k, v in request.headers.items() if k.lower() not in skip}
        signed = AWSRequest(
            method=request.method, url=str(request.url), data=request.content, headers=headers
        )
        SigV4Auth(self.credentials.get_frozen_credentials(), "bedrock-agentcore", REGION).add_auth(signed)
        request.headers.update(dict(signed.headers.items()))
        yield request


class AgentCoreTarget:
    """東京リージョンの AgentCore Runtime。セッションIDごとに別のmicroVMになる。"""

    name = "agentcore"

    def __init__(self, runtime_arn: str, max_sessions: int = 100, endpoint: str | None = None) -> None:
        if runtime_arn.split(":")[3:4] != [REGION]:
            raise ValueError(f"RUNTIME_ARN には {REGION} の Runtime を指定してください")
        self.arn = runtime_arn
        self.max_sessions = max_sessions
        self.sessions = 0
        endpoint = endpoint or f"https://bedrock-agentcore.{REGION}.amazonaws.com"
        self.url = f"{endpoint}/runtimes/{quote(runtime_arn, safe='')}/invocations?qualifier=DEFAULT"
        session = boto3.Session(region_name=REGION)
        self.auth = SigV4(session)
        self.aws = session.client("bedrock-agentcore", endpoint_url=endpoint)

    def prepare(self) -> None:
        pass

    def new_session(self) -> dict[str, str]:
        if self.sessions >= self.max_sessions:
            raise SessionLimitError(f"セッション数が上限の{self.max_sessions}個に達したので止めました")
        self.sessions += 1
        return {SESSION_HEADER: f"mcp-parallel-benchmark-{uuid.uuid4()}"}

    def end_session(self, headers: dict[str, str]) -> None:
        try:
            self.aws.stop_runtime_session(
                agentRuntimeArn=self.arn, runtimeSessionId=headers[SESSION_HEADER], qualifier="DEFAULT"
            )
        except Exception as error:
            # 止められなくても、アイドル時間の上限（infra/main.tf）で終了する
            print(f"  セッションを止められませんでした: {type(error).__name__}", flush=True)

    def describe(self) -> dict[str, Any]:
        return {"region": REGION, "platform_version": "V2", "sessions": self.sessions}
