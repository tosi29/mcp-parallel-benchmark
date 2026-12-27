"""calls.csv から、ケースごとの表と、仕様で決めたしきい値による判定を作る。"""

import csv
import json
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

NAMES = {"local": "ローカル", "agentcore": "AgentCore"}
PROBE_NAMES = {
    "file": "ファイルを読む",
    "startup_memory": "起動時に確保したメモリを読む",
    "new_memory": "新しく確保したメモリに書く",
}

# 仕様で、測る前に決めたしきい値
SERIAL_SECONDS = 2.5  # 0.5秒待つ10本が、これより長ければ順番待ち（同時なら約0.5秒、順番なら約5秒）
LIMIT_TOLERANCE = 1.1  # 最短から10%以内なら同じ速さとみなす
SPLIT_SECONDS = 3.0  # 一番速い limit でもこれを超えたら、2〜3台に分けるケースを足す
COLD_GAP_SECONDS = 2.0  # 1回目がこれ以上遅ければ、温めるか読む量を減らす
SLOW_PROBE = 10.0  # MB/秒。AgentCore の1回目がこれ未満で、
FAST_PROBE = 100.0  # MB/秒。ローカルの1回目がこれ以上なら、遅さは AgentCore 側にある

Row = dict[str, str]


@dataclass
class Batch:
    """同時に呼んだ1組。"""

    rows: list[Row]

    @property
    def ok(self) -> bool:
        return not any(r["error"] for r in self.rows)

    @property
    def seconds(self) -> float:
        return max(float(r["done_at"]) for r in self.rows) - min(float(r["sent_at"]) for r in self.rows)


class Result:
    def __init__(self, path: Path) -> None:
        self.meta: dict[str, Any] = json.loads((path / "meta.json").read_text())
        with (path / "calls.csv").open(newline="") as f:
            self.rows = list(csv.DictReader(f))
        self.path = path
        self.name = NAMES[self.meta["target"]]
        self.notes: list[str] = []
        self.group()

    def group(self) -> None:
        grouped: dict[str, list[Row]] = defaultdict(list)
        for row in self.rows:
            if row["batch"]:
                grouped[row["batch"]].append(row)
        self.batches = [Batch(rows) for rows in grouped.values()]

    def replace_with(self, redo: "Result") -> None:
        """測り直した分（ケースと行数の組）だけを、redo のものに差し替える。"""

        def key(row: Row) -> tuple[str, str]:
            return row["case"], row["rows"]

        # 行数のない行は起動の確認なので、測り直しの対象として数えない
        redone = {key(r) for r in redo.rows if r["rows"]}
        old = [r for r in self.rows if key(r) in redone]
        failed = sum(bool(r["error"]) for r in old)
        parts = "、".join(f"ケース{case}の{rows_label(int(rows))}" for case, rows in sorted(redone))
        self.notes.append(
            f"{self.name}の{parts}は、`{redo.path.name}` で測り直した値を使う（元の計測では{len(old)}本中{failed}本が失敗）。"
        )
        # 元の計測と組の番号が重ならないようにする
        added = [r | {"batch": f"{redo.path.name}-{r['batch']}"} for r in redo.rows if key(r) in redone]
        self.rows = [r for r in self.rows if key(r) not in redone] + added
        self.group()

    def select(self, **conditions: Any) -> list[Batch]:
        return [
            b for b in self.batches if all(b.rows[0][key] == str(value) for key, value in conditions.items())
        ]

    def row_counts(self, case: int) -> list[int]:
        return sorted({int(r["rows"]) for r in self.rows if r["case"] == str(case) and r["rows"]})


def table(header: list[str], rows: Iterable[list[str]]) -> list[str]:
    lines = [header, [":---"] * len(header), *rows]
    return [*("| " + " | ".join(line) + " |" for line in lines), ""]


def timing(batches: list[Batch]) -> str:
    """全体の時間の「中央値（最大）」。失敗を含む組は除き、その数を書く。"""
    good = [b.seconds for b in batches if b.ok]
    failed = len(batches) - len(good)
    text = f"{median(good):.2f}秒（{max(good):.2f}）" if good else "-"
    return text + (f" 失敗{failed}/{len(batches)}" if failed else "")


def middle(batches: list[Batch], column: str) -> float | None:
    values = [float(r[column]) for b in batches if b.ok for r in b.rows if r[column]]
    return median(values) if values else None


def number(value: float | None, unit: str = "秒", digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}{unit}"


def rows_label(rows: int) -> str:
    return f"{rows // 10_000}万行"


def environment(results: list[Result]) -> list[str]:
    def field(getter: Callable[[Result], Any]) -> list[str]:
        return [str(value) if (value := getter(r)) not in (None, "") else "-" for r in results]

    def host(r: Result) -> str:
        env = r.meta["environment"]
        if "region" in env:
            return f"{env['region']}（{env['platform_version']}）"
        return f"{env['cpu']}、{env['cpu_cores']}コア、コンテナは{env['container_limit']}"

    items = {
        "測定日時": lambda r: r.meta["started_at"],
        "かかった時間": lambda r: f"{r.meta['minutes']}分",
        "計測スクリプトの場所": lambda r: r.meta["client_location"],
        "サーバーの場所": host,
        "Pythonに見えるCPU数": lambda r: r.meta["server"].get("cpu_count"),
        "メモリ": lambda r: f"{r.meta['server'].get('memory_mb')}MB",
        "CPUの種類": lambda r: r.meta["server"].get("machine"),
        "MCP SDK / DuckDB": lambda r: f"{r.meta['server'].get('mcp')} / {r.meta['server'].get('duckdb')}",
        "失敗した呼び出し": lambda r: f"{sum(bool(x['error']) for x in r.rows)} / {len(r.rows)}本",
        "コミット": lambda r: r.meta["commit"],
    }
    return table(["", *(r.name for r in results)], ([label, *field(get)] for label, get in items.items()))


def sleep_section(results: list[Result]) -> list[str]:
    lines = [
        "## 1. 待つだけのツール：並列で動くか",
        "",
        "0.5秒待つツールを10本同時に呼び、全部が返るまでの時間。中央値（最大）。",
        "",
    ]
    variants = {"sleep_async": "`async def`", "sleep_sync": "`def`"}
    lines += table(
        ["ツール", *(r.name for r in results)],
        (
            [label, *(timing(r.select(case=2, variant=variant, phase="main")) for r in results)]
            for variant, label in variants.items()
        ),
    )
    for r in results:
        good = [b.seconds for b in r.select(case=2, variant="sleep_sync", phase="main") if b.ok]
        if good:
            parallel = median(good) < SERIAL_SECONDS
            verdict = "並列に動く" if parallel else "順番待ちになる。`async def` で書く"
            lines.append(f"- {r.name}：`def` のツールは{verdict}")
    return [*lines, ""]


def best_limit(times: dict[int, float]) -> int:
    fastest = min(times.values())
    return min(limit for limit, seconds in times.items() if seconds <= fastest * LIMIT_TOLERANCE)


def warm_section(results: list[Result]) -> list[str]:
    lines = [
        "## 2. 温まった台での検索：同時に何本がよいか",
        "",
        "検索10本が全部返るまでの時間。中央値（最大）。`limit` は同時に実行する本数。",
        "",
    ]
    body, verdicts, details = [], [], []
    for r in results:
        for rows in r.row_counts(3):
            by_limit = {
                int(limit): r.select(case=3, phase="main", rows=rows, limit=limit)
                for limit in sorted({int(x["limit"]) for x in r.rows if x["case"] == "3" and x["limit"]})
            }
            body.append(
                [r.name, rows_label(rows), *(timing(by_limit.get(limit, [])) for limit in (1, 3, 5, 10))]
            )
            times = {
                k: median([b.seconds for b in v if b.ok]) for k, v in by_limit.items() if any(b.ok for b in v)
            }
            if not times:
                continue
            best = best_limit(times)
            slow = min(times.values()) > SPLIT_SECONDS
            verdicts.append(
                f"- {r.name}・{rows_label(rows)}：採用する `limit` は **{best}**"
                + ("。3秒を超えるので、2〜3台に分けるケースを足す" if slow else "")
            )
            for limit, batches in by_limit.items():
                details.append(
                    [r.name, rows_label(rows), str(limit)]
                    + [number(middle(batches, c), digits=3) for c in ("queue_s", "work_s", "network_s")]
                )
    lines += table(["", "行数", "limit=1", "limit=3", "limit=5", "limit=10"], body) + verdicts
    lines += ["", "1本ごとの内訳（中央値）。", ""]
    return lines + table(["", "行数", "limit", "順番待ち", "検索", "通信など"], details)


def cold_section(results: list[Result]) -> list[str]:
    lines = [
        "## 3. 冷えた台での検索：立ち上げ直後はどれだけ遅いか",
        "",
        "新しいセッションで、起動の確認のあとに続けて2回測った。中央値（最大）。",
        "",
    ]
    body, verdicts = [], []
    for r in results:
        for rows in r.row_counts(4):
            firsts = {}
            for variant in ("1本", "10本"):
                first = r.select(case=4, rows=rows, variant=variant, phase="first")
                second = r.select(case=4, rows=rows, variant=variant, phase="second")
                body.append(
                    [r.name, rows_label(rows), variant, timing(first), timing(second)]
                    + [number(middle(first, "read_mb"), "MB", 0)]
                )
                a = [b.seconds for b in first if b.ok]
                b = [b.seconds for b in second if b.ok]
                if a:
                    firsts[variant] = median(a)
                if a and b and median(a) - median(b) >= COLD_GAP_SECONDS:
                    verdicts.append(
                        f"- {r.name}・{rows_label(rows)}・{variant}：1回目が{median(a) - median(b):.1f}秒遅い。"
                        "会話の開始時に先に温めるか、読むデータを減らす"
                    )
            if len(firsts) == 2:
                verdicts.append(
                    f"- {r.name}・{rows_label(rows)}：10本同時の1回目は、1本だけのときの{firsts['10本'] / firsts['1本']:.1f}倍"
                )
    lines += table(["", "行数", "同時に呼ぶ数", "1回目", "2回目", "1回目に読んだ量"], body) + verdicts

    lines += [
        "",
        "### 読み書きだけの速さ",
        "",
        "DuckDBを使わずに50MBを読み書きした速さ（MB/秒）。中央値（最も遅かった回）。",
        "消せるのは仮想マシンの中のキャッシュだけなので、本当に初めて触るデータの速さは、最も遅かった回のほうに出やすい。",
        "",
    ]
    speeds: dict[tuple[str, str, str], float | None] = {}
    cells: dict[tuple[str, str, str], str] = {}
    for r in results:
        for probe in PROBE_NAMES:
            for phase in ("first", "second"):
                batches = r.select(case=4, variant=probe, phase=phase)
                key = (r.meta["target"], probe, phase)
                speeds[key] = middle(batches, "mb_per_second")
                values = [
                    float(row["mb_per_second"]) for b in batches for row in b.rows if row["mb_per_second"]
                ]
                cells[key] = (
                    f"{number(speeds[key], '', 1)}（{min(values):.1f}）" if values else number(None, "", 1)
                )
    lines += table(
        ["対象", *(f"{r.name} {label}" for r in results for label in ("1回目", "2回目"))],
        (
            [label]
            + [cells[r.meta["target"], probe, phase] for r in results for phase in ("first", "second")]
            for probe, label in PROBE_NAMES.items()
        ),
    )
    if {r.meta["target"] for r in results} == {"local", "agentcore"}:
        for probe, label in PROBE_NAMES.items():
            remote, local = speeds["agentcore", probe, "first"], speeds["local", probe, "first"]
            if remote is None or local is None:
                continue
            if remote < SLOW_PROBE and local >= FAST_PROBE:
                verdict = "遅さは AgentCore 側にある"
            elif remote >= SLOW_PROBE:
                verdict = f"AgentCore でも毎秒{SLOW_PROBE:.0f}MB以上出ていて、前回のような遅さは見られない"
            else:
                verdict = "ローカルも遅く、AgentCore だけの遅さとは言えない"
            lines.append(f"- {label}：{verdict}")
        lines.append("")
    return lines


def number_section(results: list[Result]) -> list[str]:
    lines = ["## 4. 通し番号：`_meta` で渡した番号が届くか", ""]
    body = []
    for r in results:
        for variant, label in (("strands", "Strands"), ("adk", "ADK")):
            rows = [
                x for x in r.rows if x["case"] == "5" and x["variant"] == variant and x["phase"] == "main"
            ]
            if not rows:
                continue
            received = [x["search_no_received"] for x in rows]
            matched = sum(
                bool(x["search_no_sent"]) and x["search_no_sent"] == x["search_no_received"] for x in rows
            )
            complete = sorted(int(x) for x in received if x) == list(range(1, 31))
            passed = matched == len(rows) == 30 and complete
            verdict = "届く" if passed else "届かない。ツールの引数で渡す"
            body.append([r.name, label, f"{matched} / 30本", "なし" if complete else "あり", verdict])
    return lines + table(["", "エージェント", "番号が一致", "欠け・重複", "判定"], body)


def error_section(results: list[Result]) -> list[str]:
    counts: dict[tuple[str, str, str, str], int] = defaultdict(int)
    for r in results:
        for row in r.rows:
            if row["error"]:
                counts[r.name, row["case"], row["status"] or "-", row["error"].replace("|", "\\|")[:150]] += 1
    if not counts:
        return []
    body = ([name, case, status, str(n), text] for (name, case, status, text), n in counts.items())
    return ["## 失敗の内容", "", *table(["", "ケース", "HTTP", "本数", "内容"], body)]


def build_report(paths: list[Path]) -> str:
    merged: dict[str, Result] = {}
    for result in map(Result, paths):
        target = result.meta["target"]
        if target in merged:
            merged[target].replace_with(result)
        else:
            merged[target] = result
    results = list(merged.values())
    lines = ["# 測定結果", "", *(f"- {r.name}：`{r.path.name}`" for r in results), ""]
    for r in results:
        for note in r.notes:
            lines += [f"> {note}", ""]
    for r in results:
        if r.meta["quick"]:
            lines += [
                f"> {r.name}は動作確認用の少ない回数（`--quick`）で測った。結果の判断には使わない。",
                "",
            ]
        if r.meta["stopped"]:
            lines += [f"> {r.name}は途中で止まった：{r.meta['stopped']}", ""]
    lines += ["## 環境", "", *environment(results)]
    for case, section in ((2, sleep_section), (3, warm_section), (4, cold_section), (5, number_section)):
        measured = [r for r in results if case in r.meta["cases"]]
        if measured:
            lines += section(measured)
    lines += error_section(results)
    return "\n".join(lines).rstrip() + "\n"
