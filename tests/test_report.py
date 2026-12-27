import json
from pathlib import Path

import pytest

from bench.cli import COLUMNS
from bench.client import redact
from bench.report import best_limit, build_report


def test_best_limit_takes_the_smallest_within_10_percent() -> None:
    assert best_limit({1: 5.0, 3: 2.1, 5: 2.0, 10: 2.0}) == 3
    assert best_limit({1: 5.0, 3: 2.3, 5: 2.0, 10: 2.0}) == 5


@pytest.mark.parametrize(
    "text",
    [
        "arn:aws:bedrock-agentcore:ap-northeast-1:123456789012:runtime/x",
        "https://example.com/runtimes/arn%3Aaws%3Abedrock-agentcore%3Aap-northeast-1%3A123456789012%3Aruntime%2Fx/invocations",
        "account 123456789012 is not authorized",
    ],
)
def test_redact(text: str) -> None:
    assert "123456789012" not in redact(text)


def write_result(path: Path, target: str, probe_speed: float, sync_seconds: float) -> Path:
    path.mkdir()
    environment = {
        "local": {"cpu": "test", "cpu_cores": 8, "container_limit": "2 CPU / 8GB"},
        "agentcore": {"region": "ap-northeast-1", "platform_version": "V2"},
    }
    meta = {
        "target": target, "started_at": "2026-12-28T10:00:00+09:00", "minutes": 1, "stopped": None,
        "cases": [2, 4], "quick": False, "commit": "abc", "client_location": "Mac",
        "environment": environment[target], "server": {},
    }  # fmt: skip
    (path / "meta.json").write_text(json.dumps(meta))

    def line(**values: object) -> str:
        return ",".join(str(values.get(c, "")) for c in COLUMNS)

    lines = [
        ",".join(COLUMNS),
        line(case=2, variant="sleep_sync", phase="main", batch=1, sent_at=0, done_at=sync_seconds),
        line(case=4, variant="file", phase="first", batch=2, sent_at=0, done_at=1, mb_per_second=probe_speed),
        line(case=4, variant="1本", phase="first", batch=3, rows=3000000, sent_at=0, done_at=40, read_mb=180),
        line(case=4, variant="1本", phase="second", batch=4, rows=3000000, sent_at=0, done_at=2, read_mb=180),
        line(
            case=4,
            variant="10本",
            phase="first",
            batch=5,
            rows=3000000,
            status=424,
            error="failed",
            sent_at=0,
            done_at=1,
        ),
    ]
    (path / "calls.csv").write_text("\n".join(lines) + "\n")
    return path


def test_report_compares_two_targets(tmp_path: Path) -> None:
    text = build_report(
        [
            write_result(tmp_path / "a", "agentcore", probe_speed=5.0, sync_seconds=5.1),
            write_result(tmp_path / "l", "local", probe_speed=2000.0, sync_seconds=0.5),
        ]
    )
    assert "AgentCore：`def` のツールは順番待ちになる" in text
    assert "ローカル：`def` のツールは並列に動く" in text
    assert "ファイルを読む：遅さは AgentCore 側にある" in text
    assert "1回目が38.0秒遅い" in text
    assert "- 失敗1/1" in text, "失敗した組は時間の計算から除く"


def test_report_replaces_only_the_remeasured_rows(tmp_path: Path) -> None:
    first = write_result(tmp_path / "a", "agentcore", probe_speed=5.0, sync_seconds=0.5)
    redo = write_result(tmp_path / "b", "agentcore", probe_speed=9.0, sync_seconds=9.0)
    lines = (redo / "calls.csv").read_text().replace(",424,failed,", ",200,,").splitlines()
    (redo / "calls.csv").write_text("\n".join(lines) + "\n")

    text = build_report([first, redo])

    assert "ケース4の300万行は、`b` で測り直した値を使う（元の計測では3本中1本が失敗）" in text
    assert "失敗の内容" not in text
    assert "| ファイルを読む | 5.0（5.0）" in text, "行数のない結果は元の計測のまま"
    assert "`def` のツールは並列に動く" in text
