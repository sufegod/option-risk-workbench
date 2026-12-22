"""按运行数据目录定位归档，统一证据摘要、快照与报告的 JSON 编码。"""
import json
from pathlib import Path

from riskapp import paths


def data_root() -> Path:
    return paths.data_dir()


def canonical(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
