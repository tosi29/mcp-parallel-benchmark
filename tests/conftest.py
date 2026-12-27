import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "tests")]


@pytest.fixture(scope="session")
def data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """本番と同じファイル名で、中身を小さくしたデータ。"""
    from gen_data import ROWS, generate

    out = tmp_path_factory.mktemp("data")
    generate(out, (100, 200, 300), probe_mb=2)
    for small, rows in zip((100, 200, 300), ROWS, strict=True):
        (out / f"rows_{small}.parquet").rename(out / f"rows_{rows}.parquet")
    return out
