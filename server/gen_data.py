"""検索用の架空データ（Parquet）と、読み込み速度を測るためのファイルを作る。

コンテナのビルド中に実行する。乱数は固定なので、何度作っても同じ内容になる。

    python gen_data.py <出力先> [--rows 30000,300000,3000000]
"""

import argparse
import random
from pathlib import Path

import duckdb

ROWS = (30_000, 300_000, 3_000_000)
PROBE_MB = 50

# 区分のような列: (列番号, ハッシュの係数, 値の種類数)
CATEGORY_COLUMNS = [(0, 3, 20), (1, 5, 50), (2, 7, 300), (3, 11, 1000), (4, 13, 5000), (5, 17, 20000)]
# 自由記述の列: (列番号, ハッシュの係数, 語の数)
TEXT_COLUMNS = [(0, 19, 2), (1, 23, 3), (2, 29, 6), (3, 31, 6)]
VOCABULARY = 20_000


def select_sql(rows: int) -> str:
    columns = ["i AS id"]
    for n, salt, kinds in CATEGORY_COLUMNS:
        columns.append(f"'区分' || (hash(i * {salt}) % {kinds})::VARCHAR AS category{n}")
    for n, salt, words in TEXT_COLUMNS:
        text = " || ' ' || ".join(
            f"'語' || (hash(i * {salt} + {w}) % {VOCABULARY})::VARCHAR || 'の件について'"
            for w in range(words)
        )
        columns.append(f"{text} AS text{n}")
    return f"SELECT {', '.join(columns)} FROM range({rows}) r(i)"


def generate(out: Path, rows_list: tuple[int, ...] = ROWS, probe_mb: int = PROBE_MB) -> None:
    out.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    for rows in rows_list:
        path = out / f"rows_{rows}.parquet"
        con.execute(f"COPY ({select_sql(rows)}) TO '{path}' (FORMAT parquet, COMPRESSION zstd)")
        print(f"{path.name}: {path.stat().st_size / 1e6:.1f}MB")
    # 圧縮やゼロ埋めの影響を受けないよう、中身は乱数にする
    rng = random.Random(0)
    with (out / "probe.bin").open("wb") as f:
        for _ in range(probe_mb):
            f.write(rng.randbytes(1024 * 1024))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("--rows", default=",".join(map(str, ROWS)))
    args = parser.parse_args()
    generate(args.out, tuple(int(r) for r in args.rows.split(",")))
