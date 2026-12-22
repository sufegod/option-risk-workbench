"""工作台新增行情以一份清单发布。原研究区间、索引和收盘价表保持只读。"""
import hashlib
import json
import math
import os
import tempfile
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path

from riskapp.market.coverage import FIRST, LAST
from riskapp.market.snapshots import REF, load_snapshot, save_snapshot
from riskapp.reports.storage import canonical, data_root


def manifest_path() -> Path:
    return data_root() / "market" / "live_dates.json"


def _validate(rows):
    previous = LAST
    for row in rows:
        day = row["as_of"]
        ref = REF.fullmatch(row["data_id"])
        if (not ref or ref[1] != "real" or ref[2] != day.replace("-", "")
                or day != date.fromisoformat(day).isoformat() or day <= previous
                or row["source"] != "real" or row["underlying"] != "510050"
                or not row["stored_at"] or row["row_count"] <= 0
                or not math.isfinite(row["spot"]) or row["spot"] <= 0):
            raise ValueError("增量清单日期、标的或快照引用异常")
        previous = day


@lru_cache(maxsize=4)
def _read(path, stamp):
    doc = json.loads(path.read_bytes())
    rows = doc["items"]
    if (doc["base_end"] != LAST or not isinstance(rows, list)
            or hashlib.sha256(canonical(rows)).hexdigest() != doc["digest"]):
        raise ValueError("增量行情清单校验失败")
    _validate(rows)
    if any(not (path.parent / (item["data_id"] + ".json")).is_file() for item in rows):
        raise ValueError("增量行情快照缺失")
    return tuple(rows)


def published(*, strict=False) -> tuple[dict, ...]:
    path = manifest_path()
    try:
        try:
            info = path.stat()
        except FileNotFoundError:
            return ()
        return _read(path, (info.st_mtime_ns, info.st_ino, info.st_size))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        if strict:
            raise
        # 清单损坏时仍可离线浏览原研究样本，不用坏清单覆盖或拼接历史。
        return ()


def live_dates() -> tuple[str, ...]:
    return tuple(r["as_of"] for r in published())


def live_end() -> str:
    items = published()
    return items[-1]["as_of"] if items else LAST


def live_refs() -> dict[str, str]:
    return {r["as_of"]: r["data_id"] for r in published()}


def is_public_day(day: str, ref: str) -> bool:
    return FIRST <= day <= LAST or (day > LAST and bool(ref) and live_refs().get(day) == ref)


def stage(day: str, price: float, document: dict) -> dict:
    """只写入不可变对象，发布前任何列表、日历和提交均看不到新日期。"""
    if (document["as_of"] != day or document["source"] != "real"
            or "workbench" in document or "simulation" in document or "history_ids" in document
            or not math.isfinite(price) or price <= 0 or document["spot"] != price):
        raise ValueError("增量行情与目标日期或收盘价不符")
    ref = save_snapshot(document, index=False)
    loaded = load_snapshot(ref)
    if loaded["as_of"] != day or loaded["spot"] != price:
        raise ValueError("写入后复核失败")
    return {"data_id": ref, "as_of": day, "source": "real", "underlying": "510050",
            "row_count": len(document["rows"]), "provider": document["provider"],
            "spot": price, "stored_at": datetime.now(UTC).isoformat()}


def commit(original: tuple[dict, ...], extra: list[dict]):
    """原子替换唯一的可见清单。失败时新对象未登记，下次可按内容地址复用。"""
    rows = [*original, *extra]
    _validate(rows)
    path = manifest_path()
    data = canonical({"base_end": LAST, "items": rows, "digest": hashlib.sha256(canonical(rows)).hexdigest()})
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".live-", delete=False) as out:
        temp = Path(out.name)
    try:
        with temp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if published(strict=True) != original:
            raise ValueError("行情清单已有更新")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
