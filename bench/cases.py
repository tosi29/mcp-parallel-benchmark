"""5つの測定ケース。ケースは1つずつ順番に実行し、ケースの中だけで同時に呼ぶ。"""

import asyncio
import itertools
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from bench.agents import FRAMEWORKS
from bench.client import Call, Client, redact
from bench.targets import Target

PARALLEL = 10
ROWS = (30_000, 300_000, 3_000_000)
LIMITS = (1, 3, 5, 10)
PROBE_TARGETS = ("file", "startup_memory", "new_memory")
# 温まったとみなすまでに流す回数の上限
MAX_WARMUPS = 10
# ケース3で、1組を送り始めてから次の組を送り始めるまでの最小の秒数
MIN_INTERVAL = 1.0


@dataclass
class Plan:
    """繰り返しの回数。"""

    repeats: int = 10
    cold_repeats: int = 5
    probe_repeats: int = 3
    rows: tuple[int, ...] = ROWS

    def new_sessions(self, cases: list[int]) -> int:
        """指定したケースで立ち上げるセッションの数。"""
        count = {
            1: 1,
            2: 1,
            3: len(self.rows),
            4: len(self.rows) * 2 * self.cold_repeats + len(PROBE_TARGETS) * self.probe_repeats,
            5: len(FRAMEWORKS),
        }
        return sum(count[case] for case in cases)


@dataclass
class Recorder:
    """呼び出し1本を1行として書き出す。"""

    write: Callable[[dict[str, Any]], None]
    batches: itertools.count = field(default_factory=lambda: itertools.count(1))
    session: int = 0

    def add(
        self, calls: list[Call], *, case: int, variant: str, phase: str, repeat: int, **extra: Any
    ) -> float:
        """同時に呼んだ1組を記録し、最初の送信から最後の受信までの秒数を返す。"""
        batch = next(self.batches)
        for index, call in enumerate(calls):
            r = call.result
            row = {
                "case": case,
                "variant": variant,
                "phase": phase,
                "repeat": repeat,
                "batch": batch,
                "index": index,
                "session": self.session,
                "tool": call.tool,
                "status": call.status,
                "error": call.error,
                "attempts": call.attempts,
                "sent_at": call.sent_at,
                "done_at": call.done_at,
                "total_s": call.done_at - call.sent_at,
                **extra,
            }
            if r:
                row |= {
                    "queue_s": r["started_at"] - r["received_at"],
                    "work_s": r["finished_at"] - r["started_at"],
                    "network_s": (call.done_at - call.sent_at) - (r["finished_at"] - r["received_at"]),
                    "active": r["active"],
                    "instance_id": r["instance_id"],
                    "read_mb": r.get("read_mb"),
                    "disk_read_mb": r.get("disk_read_mb"),
                    "mb_per_second": r.get("mb_per_second"),
                }
            self.write(row)
        seconds = max(c.done_at for c in calls) - min(c.sent_at for c in calls)
        failed = sum(not c.ok for c in calls)
        print(
            f"  {variant} {phase} {repeat}: {seconds:.2f}秒"
            + (f"（失敗 {failed}/{len(calls)}）" if failed else ""),
            flush=True,
        )
        return seconds


class Benchmark:
    def __init__(self, target: Target, plan: Plan, recorder: Recorder) -> None:
        self.target = target
        self.plan = plan
        self.recorder = recorder
        self.env: dict[str, Any] = {}
        self._terms = itertools.count(1)
        self._next_batch_at = 0.0

    async def run(self, cases: list[int]) -> None:
        steps = {
            1: self.case_environment,
            2: self.case_sleep,
            3: self.case_warm_search,
            4: self.case_cold,
            5: self.case_numbers,
        }
        for case in cases:
            print(f"ケース{case}: {steps[case].__doc__}", flush=True)
            await steps[case]()

    def searches(self, count: int, rows: int, limit: int) -> list[tuple[str, dict[str, Any]]]:
        """検索語が1本ごとに違う検索。同じ語だとキャッシュで速く見えるため。"""
        return [
            ("query", {"rows": rows, "limit": limit, "term": f"語{next(self._terms)}の"})
            for _ in range(count)
        ]

    def session(self, case: int, variant: str) -> "Session":
        return Session(self, case, variant)

    async def case_environment(self) -> None:
        """環境"""
        async with self.session(1, "env_info"):
            pass

    async def case_sleep(self) -> None:
        """待つだけのツール"""
        async with self.session(2, "起動") as client:
            if client is None:
                return
            for variant, phase, repeats in (
                ("sleep_async", "main", 1),
                ("sleep_sync", "warmup", 1),
                ("sleep_sync", "main", self.plan.repeats),
            ):
                for repeat in range(1, repeats + 1):
                    calls = await client.batch([(variant, {})] * PARALLEL)
                    self.recorder.add(calls, case=2, variant=variant, phase=phase, repeat=repeat)

    async def case_warm_search(self) -> None:
        """温まった台での検索"""
        for rows in self.plan.rows:
            async with self.session(3, "起動") as client:
                if client is None or not await self.warm_up(client, rows):
                    continue
                for repeat in range(1, self.plan.repeats + 1):
                    # 時間帯の影響が1つの条件に偏らないよう、順番を毎回ずらす
                    shift = (repeat - 1) % len(LIMITS)
                    for limit in LIMITS[shift:] + LIMITS[:shift]:
                        calls = await self.paced_batch(client, self.searches(PARALLEL, rows, limit))
                        self.recorder.add(
                            calls,
                            case=3,
                            variant=f"limit={limit}",
                            phase="main",
                            repeat=repeat,
                            rows=rows,
                            limit=limit,
                        )

    async def paced_batch(self, client: Client, calls: list[tuple[str, dict[str, Any]]]) -> list[Call]:
        """直前の組を送ってから MIN_INTERVAL 秒以上あけて、1組を同時に呼ぶ。

        3万行は1組が0.3秒ほどで終わる。休まず流すと毎秒約30本になり、AgentCore が424を返した。
        """
        await asyncio.sleep(max(0.0, self._next_batch_at - time.monotonic()))
        self._next_batch_at = time.monotonic() + MIN_INTERVAL
        return await client.batch(calls)

    async def warm_up(self, client: Client, rows: int) -> bool:
        """同じ検索を、時間が安定する（直前との差が10%以内になる）まで流す。

        10本同時に動かすのは、同時実行で使う作業用のメモリも一度触っておくため。
        """
        previous = None
        for repeat in range(1, MAX_WARMUPS + 1):
            calls = await self.paced_batch(client, self.searches(PARALLEL, rows, PARALLEL))
            seconds = self.recorder.add(
                calls, case=3, variant="limit=10", phase="warmup", repeat=repeat, rows=rows, limit=PARALLEL
            )
            if not all(c.ok for c in calls):
                return False
            if previous and abs(seconds - previous) <= max(0.1 * previous, 0.05):
                return True
            previous = seconds
        print("  時間が安定しませんでした。このまま測ります", flush=True)
        return True

    async def case_cold(self) -> None:
        """冷えた台での検索"""
        for repeat in range(1, self.plan.cold_repeats + 1):
            for rows in self.plan.rows:
                for count in (1, PARALLEL):
                    async with self.session(4, "起動") as client:
                        await self.first_and_second(
                            client,
                            lambda rows=rows, count=count: self.searches(count, rows, PARALLEL),
                            variant=f"{count}本",
                            repeat=repeat,
                            rows=rows,
                            limit=PARALLEL,
                        )
        for repeat in range(1, self.plan.probe_repeats + 1):
            for probe in PROBE_TARGETS:
                async with self.session(4, "起動") as client:
                    await self.first_and_second(
                        client,
                        lambda probe=probe: [("read_probe", {"target": probe})],
                        variant=probe,
                        repeat=repeat,
                    )

    async def first_and_second(self, client: Client | None, make_calls: Callable, **labels: Any) -> None:
        if client is None:
            return
        for phase in ("first", "second"):
            calls = await client.batch(make_calls())
            self.recorder.add(calls, case=4, phase=phase, **labels)
            if not all(c.ok for c in calls):
                # 前回の実測では、一度落ちたセッションは以降の呼び出しもすべて失敗した
                return

    async def case_numbers(self) -> None:
        """通し番号"""
        for framework, run in FRAMEWORKS.items():
            async with self.session(5, "起動") as client:
                if client is None:
                    continue
                rounds = [[a for _, a in self.searches(PARALLEL, ROWS[0], PARALLEL)] for _ in range(3)]
                started = time.time()
                try:
                    numbered = await run(self.target, client.headers, rounds)
                except Exception as error:
                    message = redact(f"{type(error).__name__}: {error}")[:300]
                    self.recorder.write(
                        {"case": 5, "variant": framework, "phase": "main", "tool": "query", "error": message}
                    )
                    print(f"  {framework}: 失敗 {message}", flush=True)
                    continue
                for index, item in enumerate(numbered):
                    self.recorder.write(
                        {
                            "case": 5,
                            "variant": framework,
                            "phase": "main",
                            "repeat": item.round,
                            "index": index,
                            "session": self.recorder.session,
                            "tool": "query",
                            "error": redact(item.error)[:300],
                            "rows": ROWS[0],
                            "limit": PARALLEL,
                            "instance_id": item.result.get("instance_id"),
                            "search_no_sent": item.sent,
                            "search_no_received": item.received,
                        }
                    )
                arrived = sum(i.sent is not None and i.sent == i.received for i in numbered)
                print(
                    f"  {framework}: {arrived}/{len(numbered)}本で番号が一致（{time.time() - started:.1f}秒）"
                )


class Session:
    """新しいセッションを立ち上げ、env_info が返るまで待ってから Client を渡す。

    立ち上がらなかったときは None を渡す。
    """

    def __init__(self, benchmark: Benchmark, case: int, variant: str) -> None:
        self.benchmark = benchmark
        self.case = case
        self.variant = variant

    async def __aenter__(self) -> Client | None:
        bench = self.benchmark
        self.headers = bench.target.new_session()
        self.client = Client(bench.target, self.headers)
        bench.recorder.session += 1
        call = await self.client.call("env_info", retries=10)
        bench.recorder.add([call], case=self.case, variant=self.variant, phase="start", repeat=1)
        if not call.ok:
            print(f"  立ち上がりませんでした: {call.error}", flush=True)
            return None
        if not bench.env:
            timing = {"instance_id", "received_at", "started_at", "finished_at", "active", "search_no"}
            bench.env = {k: v for k, v in call.result.items() if k not in timing}
        return self.client

    async def __aexit__(self, *_: object) -> None:
        await self.client.close()
        self.benchmark.target.end_session(self.headers)
