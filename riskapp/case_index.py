"""主动浏览只读真实事件库。自动案例仍由 Case 服务按已核验的正式预警检索。"""
from collections import deque
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from threading import Lock

from riskapp.coverage import FIRST, LAST, study_dir
from riskapp.market import load_snapshot, list_snapshots
from riskapp.quant import RULE_VERSION, WINDOW, _day, _score, available_calendar, empty_day
from riskapp.risk_archive import data_root, canonical

DIRECTIONS = {
    "above": "高于历史中位数", "below": "低于历史中位数",
    "put_wing": "偏向认沽翼", "call_wing": "偏向认购翼",
    "inverted": "期限倒挂", "upward_term": "远期升水",
    "slope_rise": "利差上升", "slope_fall": "利差下降",
    "bump": "局部凸起", "dip": "局部凹陷", "high": "区域集中",
}
INDEX_VERSION = "real-cases-v2"
INDEX_FILENAME = "历史案例索引_v3.json"
_index_lock = Lock()


@lru_cache(maxsize=2)
def _refs(root: Path, mtime_ns: int):
    return {row["as_of"]: row["data_id"] for row in list_snapshots(source="real")}


def real_refs():
    root = data_root()
    path = root / "market" / "index"
    return _refs(root, path.stat().st_mtime_ns if path.is_dir() else 0)


def index_key(calendar, refs):
    return hashlib.sha256(canonical([INDEX_VERSION, RULE_VERSION,
                                      [(d, refs.get(d)) for d in calendar if d <= LAST]])).hexdigest()


def build(calendar, refs):
    """逐日滚动到研究期末，每个并列的正式触发项保留一条可定位的记录。"""
    days = deque(maxlen=WINDOW)
    events = deque(maxlen=WINDOW)
    rows = []
    for date in calendar:
        if date > LAST:
            break
        current = _day(load_snapshot(refs[date])) if date in refs else empty_day(date)
        event = _score(current, list(days), list(events))
        days.append(current)
        events.append(event)
        if date < FIRST or not event["alert_level"]:
            continue
        for name in event["triggers"]:
            feature = event["features"][name]
            rows.append({"as_of": date, "data_id": refs[date], "level": event["alert_level"],
                         "valid_indicator_count": event["valid_indicator_count"],
                         "missing_indicators": event["missing_indicators"],
                         "indicator": name, **{key: feature[key] for key in
                                                ("direction", "percentile", "value", "location")}})
    return sorted(rows, key=lambda r: r["as_of"], reverse=True)


@lru_cache(maxsize=1)
def _read_events(folder: Path, key: str):
    # 文件仅加速已有的冻结行情。来源或交易日历更新时，在内存重建，不改写旧文件。
    filename = folder / INDEX_FILENAME
    if filename.is_file():
        try:
            doc = json.loads(filename.read_bytes())
            if doc["key"] == key and doc["digest"] == hashlib.sha256(canonical(doc["items"])).hexdigest():
                return doc["items"]
        except (KeyError, ValueError, TypeError):
            pass
    return build(available_calendar(), real_refs())


def browse(*, start, end, indicator, level, direction, offset, limit):
    with _index_lock:
        key = index_key(available_calendar(), real_refs())
        events = _read_events(study_dir(), key)
    rows = [r for r in events if start <= r["as_of"] <= end
            and (not indicator or r["indicator"] == indicator)
            and (not level or r["level"] == level)
            and (not direction or r["direction"] == direction)]
    return {"rule_version": RULE_VERSION, "source": "real", "total": len(rows),
            "items": rows[offset:offset + limit], "directions": sorted({r["direction"] for r in events}),
            "direction_names": DIRECTIONS, "offset": offset, "limit": limit}
