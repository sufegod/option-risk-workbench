"""维护历史观测窗口和交易日连续性，计算节点偏离、跨日变化与历史分位。"""
import json
from bisect import bisect_left
from datetime import date, timedelta
from functools import lru_cache
from statistics import median

from .indicators import _feature, _number, _positive


IV_WINDOW = 60
IV_MIN_OBS = 40
WINDOW = 500
MIN_OBS = 250
EVENT_DAYS = 90
# 最早的候选案例也需要完整的历史分位及 IV 节点预热。日变化的前一日已包含在预热段内。
HISTORY_DAYS = EVENT_DAYS + WINDOW + IV_WINDOW


@lru_cache(maxsize=2)
def _exchange_days(path, mtime):
    with path.open(encoding="utf-8") as file:
        days = json.load(file)["days"]
    if not days or days != sorted(set(days)):
        raise ValueError("分级用交易日历存在空序列、乱序或重复日期")
    return tuple(days)


def study_calendar():
    """固定研究区间及其预热日，不包含运行期更新。"""
    from riskapp.market.coverage import study_dir
    calendar = study_dir() / "history_calendar.json"
    if calendar.exists():
        return _exchange_days(calendar, calendar.stat().st_mtime_ns)
    return ()


def available_calendar():
    """工作台仅读取已原子发布的交易日，暂存快照不影响日历。"""
    from riskapp.market.live_data import live_dates
    return study_calendar() + live_dates()


def history_slots(snapshot, by_day):
    """按固定交易日历取槽。缺失日留空，不得删去后从窗外补一日。"""
    day = snapshot["as_of"]
    if not by_day:
        return []
    if snapshot["source"] == "real":
        calendar = available_calendar()
        pos = bisect_left(calendar, day)
        # 没有日期依据时只计算当日截面，不按稀疏行情行号推测交易日。
        if pos == len(calendar) or calendar[pos] != day:
            return []
        start = max(0, pos - HISTORY_DAYS, bisect_left(calendar, min(by_day)))
        return calendar[start:pos]
    # 教学样本的日历约定为周一至周五，与真实市场完全分离。
    cursor = date.fromisoformat(day)
    first = date.fromisoformat(min(by_day))
    days = []
    while cursor > first and len(days) < HISTORY_DAYS:
        cursor -= timedelta(days=1)
        if cursor.weekday() < 5:
            days.append(cursor.isoformat())
    return days[::-1]


def empty_day(day, source="real"):
    """空槽不产生 0 级或日变动，也不会跨过缺口计算相邻日变化。"""
    return dict(as_of=day, data_id=None, source=source, previous_trading_day=None, grid={},
                grid_gaps={}, rr=None, spread=None, curvature=_feature(), concentration=_feature())


def _consecutive(prior, current):
    explicit = current["previous_trading_day"]
    if explicit:
        return prior["as_of"] == explicit
    if current["source"] == "real":
        available = available_calendar()
        index = bisect_left(available, current["as_of"])
        return (0 < index < len(available) and available[index] == current["as_of"]
                and prior["as_of"] == available[index-1])
    # 未提供交易日历时只接受无工作日缺口的相邻观测。
    expected = date.fromisoformat(current["as_of"]) - timedelta(days=1)
    while expected.weekday() >= 5:
        expected -= timedelta(days=1)
    return prior["as_of"] == expected.isoformat()


def _iv_deviation(day, past):
    best = _feature()
    valid_nodes = 0
    excluded = [dict(issue) for issue in day.get("grid_gaps", {}).values()]
    past = past[-IV_WINDOW:]
    for key, (iv, contracts) in day["grid"].items():
        observed = [d["grid"][key][0] for d in past if key in d["grid"] and _positive(d["grid"][key][0])]
        if len(observed) < IV_MIN_OBS or not _positive(iv):
            excluded.append({"tenor_days": key[0], "node": key[1], "code": "iv_sample",
                             "observations": len(observed),
                             "reason": f"近 {IV_WINDOW} 个交易日仅有 {len(observed)} 个有效值，少于 {IV_MIN_OBS} 个。"})
            continue
        center = median(observed)
        mad = median(abs(x - center) for x in observed)
        if mad == 0:
            excluded.append({"tenor_days": key[0], "node": key[1], "code": "zero_mad",
                             "reason": "历史绝对中位差（MAD）为零，无法计算稳健偏离。"})
            continue
        z = (iv - center) / (1.4826 * mad)
        valid_nodes += 1
        if best["value"] is None or abs(z) > abs(best["value"]):
            best = _feature(z, "above" if z >= 0 else "below", {
                "tenor_days": key[0], "node": key[1], "iv": iv, "median": center, "mad": mad,
                "grid_observations": len(observed), "contracts": contracts})
    best["valid_grid_nodes"] = valid_nodes
    best["excluded_nodes"] = excluded
    return best


def _rank_details(value, observations, *, magnitude=False):
    observations = observations[-WINDOW:]
    valid = [abs(v) if magnitude else v for v in observations if _number(v)]
    if not _number(value) or len(observations) != WINDOW or len(valid) < MIN_OBS:
        return None, len(valid), None
    reference = abs(value) if magnitude else value
    # 严格低于当前强度的历史占比。并列值本身不会把平稳序列推成高等级。
    below = sum(v < reference for v in valid)
    return below / len(valid), len(valid), below


def _rank(value, observations, *, magnitude=False):
    return _rank_details(value, observations, magnitude=magnitude)[:2]


def _term_and_rr(day, prev):
    grid = day["grid"]
    rr25 = _feature()
    rr25.update(current_rr25=day["rr"], previous_rr25=None)
    spread = day["spread"]
    term = _feature(spread, None, None)
    if spread is not None:
        term["direction"] = "inverted" if spread > 0 else "upward_term"
        term["location"] = {"short_days": 30, "long_days": 60, "short_atm_iv": grid[30,"atm"][0],
                            "long_atm_iv": grid[60,"atm"][0],
                            "short_contracts": grid[30,"atm"][1], "long_contracts": grid[60,"atm"][1],
                            "contracts":
                            sorted(set(grid[30,"atm"][1] + grid[60,"atm"][1]))}
    term["shape"] = ("inverted" if spread > 0 else "upward_term" if spread < 0 else "flat") if spread is not None else None
    term["direction"] = term["shape"]
    term["change"] = None
    term["previous_spread"] = None
    term["previous_day"] = None
    if prev is None or not _consecutive(prev, day):
        return term, rr25
    rr25["previous_rr25"] = prev["rr"]
    if spread is not None and prev["spread"] is not None:
        term["previous_spread"] = prev["spread"]
        term["previous_day"] = prev["as_of"]
        term["change"] = spread - prev["spread"]
    if day["rr"] is not None and prev["rr"] is not None:
        change = day["rr"] - prev["rr"]
        rr25.update(_feature(change, "call_wing" if change >= 0 else "put_wing", {
            "tenor_days": 30, "current_rr25": day["rr"], "previous_rr25": prev["rr"],
            "previous_day": prev["as_of"], "call_iv": grid[30,"call25"][0],
            "put_iv": grid[30,"put25"][0], "call_contracts": grid[30,"call25"][1],
            "put_contracts": grid[30,"put25"][1], "previous_call_iv": prev["grid"][30,"call25"][0],
            "previous_put_iv": prev["grid"][30,"put25"][0], "previous_call_contracts": prev["grid"][30,"call25"][1],
            "previous_put_contracts": prev["grid"][30,"put25"][1]}))
    return term, rr25
