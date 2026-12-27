"""ベンチマークのコマンド。

bench run     計測して results/<日時>-<接続先>/ に残す
bench report  結果からまとめ（Markdown）を作る。2つ渡すと横に並べる
"""

import argparse
import asyncio
import csv
import json
import os
import subprocess
import time
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from zoneinfo import ZoneInfo

from bench.cases import ROWS, Benchmark, Plan, Recorder
from bench.report import build_report
from bench.targets import AgentCoreTarget, LocalTarget, SessionLimitError, Target

RESULTS_DIR = Path(__file__).parent.parent / "results"
COLUMNS = [
    "case", "variant", "phase", "repeat", "batch", "index", "session", "tool", "rows", "limit",
    "status", "error", "attempts", "sent_at", "done_at", "total_s", "queue_s", "work_s", "network_s",
    "active", "instance_id", "read_mb", "disk_read_mb", "mb_per_second", "search_no_sent", "search_no_received",
]  # fmt: skip


def git_commit() -> str | None:
    done = subprocess.run(
        ["git", "describe", "--always", "--dirty"], capture_output=True, text=True, cwd=RESULTS_DIR.parent
    )
    return done.stdout.strip() or None


def make_target(args: argparse.Namespace) -> Target:
    if args.target == "local":
        return LocalTarget(port=args.port, build=not args.no_build)
    arn = os.environ.get("RUNTIME_ARN")
    if not arn:
        raise SystemExit(
            "環境変数 RUNTIME_ARN に Runtime の ARN を入れてください（README の「AgentCoreで測る」）"
        )
    return AgentCoreTarget(arn, args.max_sessions, os.environ.get("BENCH_AGENTCORE_ENDPOINT"))


def run(args: argparse.Namespace) -> None:
    cases = sorted({int(c) for c in args.cases.split(",")})
    if not set(cases) <= {1, 2, 3, 4, 5}:
        raise SystemExit("--cases は 1〜5 をカンマ区切りで指定してください")
    rows = tuple(sorted({int(r) for r in args.rows.split(",")})) if args.rows else ROWS
    if not set(rows) <= set(ROWS):
        raise SystemExit(f"--rows は {', '.join(map(str, ROWS))} から選んでください")
    plan = Plan(repeats=2, cold_repeats=1, probe_repeats=1, rows=rows) if args.quick else Plan(rows=rows)
    needed = plan.new_sessions(cases)
    if needed > args.max_sessions:
        raise SystemExit(f"セッションが{needed}個必要ですが、上限は{args.max_sessions}個です")
    target = make_target(args)
    target.prepare()

    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    suffix = "-quick" if args.quick else ""
    out = args.out or RESULTS_DIR / f"{now:%Y%m%d-%H%M}-{target.name}{suffix}"
    out.mkdir(parents=True)
    print(f"結果: {out}（新しいセッション {needed}個）", flush=True)

    started = time.monotonic()
    stopped = None
    with (out / "calls.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, COLUMNS)
        writer.writeheader()

        def write(row: dict) -> None:
            writer.writerow({k: round(v, 4) if isinstance(v, float) else v for k, v in row.items()})
            f.flush()

        benchmark = Benchmark(target, plan, Recorder(write))
        try:
            asyncio.run(benchmark.run(cases))
        except (KeyboardInterrupt, SessionLimitError) as error:
            stopped = str(error) or "途中で止めた"
            print(f"止めました: {stopped}", flush=True)
        finally:
            meta = {
                "target": target.name,
                "started_at": now.isoformat(timespec="seconds"),
                "minutes": round((time.monotonic() - started) / 60, 1),
                "stopped": stopped,
                "cases": cases,
                "quick": args.quick,
                "commit": git_commit(),
                "client_location": args.location,
                "environment": target.describe(),
                "server": benchmark.env,
                "client": {p: version(p) for p in ("mcp", "httpx2", "strands-agents", "google-adk")},
            }
            (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    (out / "summary.md").write_text(build_report([out]))
    print(f"まとめ: {out / 'summary.md'}（{meta['minutes']}分）")


def report(args: argparse.Namespace) -> None:
    text = build_report(args.results)
    args.out.write_text(text)
    print(f"まとめ: {args.out}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="bench", description="MCPの並列実行ベンチマーク")
    commands = parser.add_subparsers(required=True)

    p = commands.add_parser("run", help="計測する")
    p.add_argument("target", choices=["local", "agentcore"])
    p.add_argument("--cases", default="1,2,3,4,5", help="測るケース（例: 1,2）")
    p.add_argument("--rows", help="ケース3・4で測る行数（例: 30000）。省くと全部")
    p.add_argument("--quick", action="store_true", help="繰り返しを減らした動作確認。結果の判断には使わない")
    p.add_argument("--max-sessions", type=int, default=100, help="新しく作るセッションの上限")
    p.add_argument("--location", default="Mac", help="計測スクリプトを動かした場所（結果に残す）")
    p.add_argument("--port", type=int, default=18000, help="ローカルのコンテナを公開するポート")
    p.add_argument("--no-build", action="store_true", help="ローカルのイメージを作り直さない")
    p.add_argument("--out", type=Path, help="結果の置き場所")
    p.set_defaults(func=run)

    p = commands.add_parser("report", help="結果をまとめる")
    p.add_argument(
        "results",
        type=Path,
        nargs="+",
        help="results の下のディレクトリ。接続先が違えば横に並べ、同じなら後のもので差し替える",
    )
    p.add_argument("--out", type=Path, default=RESULTS_DIR / "REPORT.md")
    p.set_defaults(func=report)

    args = parser.parse_args()
    args.func(args)
