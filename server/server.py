"""ベンチマーク対象のMCPサーバー（Streamable HTTP、ステートレス）。

ツールはどれも、処理したインスタンスのIDと、受信・開始・終了の時刻を返す。
順番待ちの時間は「開始 - 受信」、処理の時間は「終了 - 開始」で分かる。

AgentCore Runtime V2 は、起動直後の状態を保存し、各セッションをそこから復元する。
起動時に作った値は全セッションで同じになるので、instance_id は最初のツール呼び出しで作る。
"""

import asyncio
import mmap
import os
import platform
import threading
import time
import uuid
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal

import duckdb
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

SEARCH_NO_KEY = "com.example/search-no"
DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data"))
DUCKDB_THREADS = int(os.environ.get("DUCKDB_THREADS", "2"))
SLEEP_SECONDS = 0.5
TEXT_COLUMNS = ("text0", "text1", "text2", "text3")
MB = 1024 * 1024

# read_probe の "startup" が読むメモリ。V2 ではスナップショットに入る。
STARTUP_MEMORY = os.urandom((DATA_DIR / "probe.bin").stat().st_size)

DB = duckdb.connect()
DB.execute(f"SET threads = {DUCKDB_THREADS}")

# asyncio.to_thread の既定のスレッド数は「CPU数 + 4」で、2 vCPU では6本になる。
# limit=10 が6本で頭打ちにならないよう、専用のスレッドプールを使う。
POOL = ThreadPoolExecutor(max_workers=64)
SEMAPHORES: dict[int, asyncio.Semaphore] = {}

_lock = threading.Lock()
_instance_id: str | None = None
_active = 0


def instance_id() -> str:
    global _instance_id
    with _lock:
        if _instance_id is None:
            _instance_id = str(uuid.UUID(bytes=os.urandom(16), version=4))
        return _instance_id


class Work:
    """処理1回分の時刻と、同時に動いていた処理の数を記録する。"""

    def __enter__(self) -> "Work":
        global _active
        with _lock:
            _active += 1
            self.active = _active
        self.started_at = time.time()
        return self

    def __exit__(self, *_: object) -> None:
        global _active
        self.finished_at = time.time()
        with _lock:
            _active -= 1


def result(ctx: Context, work: Work, **extra: Any) -> dict[str, Any]:
    request = ctx.request_context.request
    return {
        "instance_id": instance_id(),
        "received_at": request.scope["received_at"],
        "started_at": work.started_at,
        "finished_at": work.finished_at,
        "active": work.active,
        "search_no": (ctx.request_context.meta or {}).get(SEARCH_NO_KEY),
        **extra,
    }


def process_io() -> dict[str, int] | None:
    """このプロセスが起動してから読んだ量。Linux 以外では None。"""
    try:
        lines = Path("/proc/self/io").read_text().splitlines()
    except OSError:
        return None
    return {key: int(value) for key, value in (line.split(": ") for line in lines)}


def measured(func: Callable[[], dict[str, Any]]) -> tuple[Work, dict[str, Any]]:
    """func を実行し、その間にプロセスが読んだ量も返す（同時に動いた処理の分も含む）。

    read_mb は読み込みの合計、disk_read_mb はそのうちOSのキャッシュになくディスクから読んだ分。
    """
    with Work() as work:
        before = process_io()
        out = func()
        after = process_io()
    if before and after:
        out["read_mb"] = round((after["rchar"] - before["rchar"]) / MB, 2)
        out["disk_read_mb"] = round((after["read_bytes"] - before["read_bytes"]) / MB, 2)
    return work, out


def search(rows: int, term: str) -> dict[str, Any]:
    where = " OR ".join(f"contains({column}, $term)" for column in TEXT_COLUMNS)
    path = DATA_DIR / f"rows_{rows}.parquet"
    with DB.cursor() as cursor:
        count = cursor.execute(
            f"SELECT count(*) FROM read_parquet('{path}') WHERE {where}", {"term": term}
        ).fetchone()[0]
    return {"term": term, "count": count}


def probe(target: str) -> dict[str, Any]:
    size = len(STARTUP_MEMORY)
    begin = time.perf_counter()
    if target == "file":
        buffer = bytearray(MB)
        with (DATA_DIR / "probe.bin").open("rb", buffering=0) as f:
            while f.readinto(buffer):
                pass
    elif target == "startup_memory":
        zlib.crc32(STARTUP_MEMORY)
    else:
        block = b"\x01" * MB
        with mmap.mmap(-1, size) as memory:
            for _ in range(size // MB):
                memory.write(block)
    seconds = time.perf_counter() - begin
    return {"probe_target": target, "probe_mb": size / MB, "mb_per_second": round(size / MB / seconds, 1)}


mcp = MCPServer("parallel-benchmark")


@mcp.tool()
async def env_info(ctx: Context) -> dict[str, Any]:
    """CPU数、メモリ、ライブラリの版を返す。"""
    with Work() as work:
        info = {
            "cpu_count": os.cpu_count(),
            "cpu_affinity": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
            "memory_mb": os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // MB,
            "machine": platform.machine(),
            "kernel": platform.release(),
            "python": platform.python_version(),
            "mcp": version("mcp"),
            "duckdb": duckdb.__version__,
            "duckdb_threads": DUCKDB_THREADS,
            "protocol_version": ctx.protocol_version,
        }
    return result(ctx, work, **info)


@mcp.tool()
async def sleep_async(ctx: Context) -> dict[str, Any]:
    """0.5秒待つ（async def）。"""
    with Work() as work:
        await asyncio.sleep(SLEEP_SECONDS)
    return result(ctx, work)


@mcp.tool()
def sleep_sync(ctx: Context) -> dict[str, Any]:
    """0.5秒待つ（def）。"""
    with Work() as work:
        time.sleep(SLEEP_SECONDS)
    return result(ctx, work)


@mcp.tool()
async def query(
    ctx: Context, rows: Literal[30000, 300000, 3000000], term: str, limit: int = 3
) -> dict[str, Any]:
    """自由記述の4列を部分一致で検索し、件数を返す。limit は同時に実行する検索の上限。"""
    semaphore = SEMAPHORES.setdefault(limit, asyncio.Semaphore(limit))
    async with semaphore:
        work, out = await asyncio.get_running_loop().run_in_executor(
            POOL, measured, lambda: search(rows, term)
        )
    return result(ctx, work, **out)


@mcp.tool()
async def read_probe(ctx: Context, target: Literal["file", "startup_memory", "new_memory"]) -> dict[str, Any]:
    """DuckDBを使わずに50MBを読み書きし、速さ（MB/秒）を返す。

    file はファイルの読み込み、startup_memory は起動時に確保したメモリの読み込み、
    new_memory は新しく確保したメモリへの書き込み。
    """
    work, out = await asyncio.get_running_loop().run_in_executor(POOL, measured, lambda: probe(target))
    return result(ctx, work, **out)


@mcp.custom_route("/ping", methods=["GET"])
async def ping(_: Request) -> JSONResponse:
    return JSONResponse({"status": "Healthy"})


class ReceivedAt:
    """リクエストがサーバーに届いた時刻を記録する。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope["received_at"] = time.time()
        await self.app(scope, receive, send)


app = ReceivedAt(
    mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), log_level="warning")
