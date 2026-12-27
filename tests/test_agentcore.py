"""偽の AgentCore に対して、agentcore 向けの計測を最初から最後まで通す。"""

import asyncio
import csv
import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from fake_agentcore import ACCESS_KEY, SECRET_KEY, FakeAgentCore, free_port

from bench import cli
from bench.client import Client
from bench.targets import AgentCoreTarget, SessionLimitError

ARN = "arn:aws:bedrock-agentcore:ap-northeast-1:123456789012:runtime/mcp_parallel_benchmark-AbCdEfGhIj"


@contextmanager
def fake_agentcore(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, fail_tool: str | None = None
) -> Iterator[tuple[FakeAgentCore, str]]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", ACCESS_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SECRET_KEY)
    fake = FakeAgentCore(data_dir, fail_tool)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(fake.app, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    endpoint = f"http://localhost:{port}"
    monkeypatch.setenv("BENCH_AGENTCORE_ENDPOINT", endpoint)
    monkeypatch.setenv("RUNTIME_ARN", ARN)
    try:
        yield fake, endpoint
    finally:
        server.should_exit = True
        thread.join()
        fake.close()


def run_cli(monkeypatch: pytest.MonkeyPatch, out: Path, cases: str) -> list[dict[str, str]]:
    monkeypatch.setattr(
        "sys.argv", ["bench", "run", "agentcore", "--quick", "--cases", cases, "--out", str(out)]
    )
    cli.main()
    with (out / "calls.csv").open(newline="") as f:
        return list(csv.DictReader(f))


def test_all_cases(monkeypatch: pytest.MonkeyPatch, data_dir: Path, tmp_path: Path) -> None:
    out = tmp_path / "result"
    with fake_agentcore(monkeypatch, data_dir) as (fake, _):
        rows = run_cli(monkeypatch, out, "1,2,3,4,5")
        # ケース1〜5で 1+1+3+(6+3)+2 個。すべて止める
        assert len(fake.ports) == 16
        assert sorted(fake.stopped) == sorted(fake.ports)

    assert not [r["error"] for r in rows if r["error"]]
    instances = {}
    for r in rows:
        instances.setdefault(r["session"], set()).add(r["instance_id"])
    assert all(len(ids) == 1 for ids in instances.values()), "同じセッションは同じサーバーに届く"
    assert len(set.union(*instances.values())) == 16, "新しいセッションは別のサーバーに届く"

    for framework in ("strands", "adk"):
        numbered = [r for r in rows if r["variant"] == framework]
        assert [r["search_no_sent"] for r in numbered] == [r["search_no_received"] for r in numbered]
        assert sorted(int(r["search_no_received"]) for r in numbered) == list(range(1, 31))

    assert json.loads((out / "meta.json").read_text())["environment"]["sessions"] == 16
    for file in out.iterdir():
        assert "123456789012" not in file.read_text(), "公開するファイルにアカウントIDを残さない"
        assert ACCESS_KEY not in file.read_text()


def test_failed_session_is_recorded_and_stopped(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, tmp_path: Path
) -> None:
    out = tmp_path / "result"
    with fake_agentcore(monkeypatch, data_dir, fail_tool="query") as (fake, _):
        rows = run_cli(monkeypatch, out, "4")
        assert sorted(fake.stopped) == sorted(fake.ports)

    queries = [r for r in rows if r["tool"] == "query"]
    assert {r["status"] for r in queries} <= {"424", "500"}
    assert {r["phase"] for r in queries} == {"first"}, "落ちたセッションでは2回目を呼ばない"
    assert all("<arn>" in r["error"] for r in queries if r["status"] == "424")
    summary = (out / "summary.md").read_text()
    assert "失敗の内容" in summary
    assert "123456789012" not in summary


def test_conflict_while_starting_is_retried(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    async def scenario(target: AgentCoreTarget) -> None:
        client = Client(target, target.new_session())
        calls = await asyncio.gather(*(client.call("env_info", retries=10) for _ in range(5)))
        await client.close()
        assert all(c.ok for c in calls)
        assert sorted(c.attempts for c in calls)[0] == 1
        assert max(c.attempts for c in calls) > 1
        target.end_session(client.headers)

    with fake_agentcore(monkeypatch, data_dir) as (fake, endpoint):
        asyncio.run(scenario(AgentCoreTarget(ARN, endpoint=endpoint)))
        assert fake.conflicts >= 4


def test_wrong_credentials_are_rejected(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    """偽の AgentCore が署名を本当に検証していることの確認。"""

    async def scenario(target: AgentCoreTarget) -> int | None:
        client = Client(target, target.new_session())
        call = await client.call("env_info")
        await client.close()
        return call.status

    with fake_agentcore(monkeypatch, data_dir) as (_, endpoint):
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "wrong")
        assert asyncio.run(scenario(AgentCoreTarget(ARN, endpoint=endpoint))) == 403


def test_session_limit_and_region(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", ACCESS_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SECRET_KEY)
    target = AgentCoreTarget(ARN, max_sessions=1)
    target.new_session()
    with pytest.raises(SessionLimitError):
        target.new_session()
    with pytest.raises(ValueError, match="ap-northeast-1"):
        AgentCoreTarget(ARN.replace("ap-northeast-1", "us-east-1"))
