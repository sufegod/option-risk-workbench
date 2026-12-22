"""主动浏览只读真实事件库。自动案例仍由 Case 服务按已核验的正式预警检索。"""
from collections import deque
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from threading import Lock

from riskapp.market.coverage import FIRST, LAST, study_dir
from riskapp.market.live_data import live_refs
from riskapp.market.snapshots import load_snapshot, list_snapshots
from riskapp.analysis.market_risk.assessment import IV_WINDOW, RULE_VERSION, WINDOW, _day, _score, empty_day, study_calendar
from riskapp.reports.storage import data_root, canonical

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
    return {row["as_of"]: row["data_id"] for row in list_snapshots(source="real") if row["as_of"] <= LAST}


def _study_refs():
    root = data_root()
    path = root / "market" / "index"
    return _refs(root, path.stat().st_mtime_ns if path.is_dir() else 0)


def real_refs():
    # 增量行情发布不会改动研究索引目录，故不共用该目录的修改时间缓存。
    return _study_refs() | live_refs()


def index_key(calendar, refs):
    return hashlib.sha256(canonical([INDEX_VERSION, RULE_VERSION,
                                      [(d, refs.get(d)) for d in calendar if d <= LAST]])).hexdigest()


def build(calendar, refs):
    """逐日滚动到研究期末，每个并列的正式触发项保留一条可定位的记录。"""
    return _events((day for day in calendar if day <= LAST), refs, FIRST)


def _events(calendar, refs, first):
    days = deque(maxlen=WINDOW)
    events = deque(maxlen=WINDOW)
    rows = []
    for date in calendar:
        current = _day(load_snapshot(refs[date])) if date in refs else empty_day(date)
        event = _score(current, list(days), list(events))
        days.append(current)
        events.append(event)
        if date < first or not event["alert_level"]:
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
    return build(study_calendar(), _study_refs())


@lru_cache(maxsize=2)
def _live_events(root: Path, key: str, published: tuple[tuple[str, str], ...]):
    """单独缓存新增事件。首个新增日须沿用 500 日历史及最早基线的 60 日预热。"""
    warmup = study_calendar()[-(WINDOW + IV_WINDOW):]
    dates = tuple(day for day, _ in published)
    return _events(warmup + dates, _study_refs() | dict(published), dates[0])


def browse(*, start, end, indicator, level, direction, offset, limit):
    with _index_lock:
        key = index_key(study_calendar(), _study_refs())
        events = _read_events(study_dir(), key)
        if end > LAST:
            published = tuple((day, ref) for day, ref in live_refs().items() if day <= end)
            if published:
                events = _live_events(data_root(), key, published) + events
    rows = [r for r in events if start <= r["as_of"] <= end
            and (not indicator or r["indicator"] == indicator)
            and (not level or r["level"] == level)
            and (not direction or r["direction"] == direction)]
    return {"rule_version": RULE_VERSION, "source": "real", "total": len(rows),
            "items": rows[offset:offset + limit], "directions": sorted({r["direction"] for r in events}),
            "direction_names": DIRECTIONS, "offset": offset, "limit": limit}
