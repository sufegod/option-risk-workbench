"""用单向滚动历史评估 50ETF 期权截面。IV 和 Greeks 均直接取自快照。"""
import json
import math
from bisect import bisect_left
from collections import defaultdict
from copy import deepcopy
from datetime import date, timedelta
from functools import lru_cache
from statistics import median


RULE_VERSION = "50etf-daily-v5"
TENORS = (30, 60)
IV_WINDOW = 60
IV_MIN_OBS = 40
WINDOW = 500
MIN_OBS = 250
EVENT_DAYS = 90
# 最早的候选案例也需要完整的历史分位及 IV 节点预热。日变化的前一日已包含在预热段内。
HISTORY_DAYS = EVENT_DAYS + WINDOW + IV_WINDOW
LEVEL_CUTS = (0.90, 0.95, 0.99)
FEATURES = ("iv_deviation", "rr25_change", "term_spread", "curvature", "concentration")
UNIT = {"iv_deviation": "稳健标准差", "rr25_change": "IV 小数",
        "term_spread": "IV 小数", "curvature": "IV 小数", "concentration": "比例"}


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _positive(value):
    return _number(value) and value > 0


def _interpolate(points, target, max_span, *, failure=None):
    """points 为 (位置, IV, 合约编号序列)。只在有限跨度的有效双侧观测之间插值。"""
    by_x = defaultdict(list)
    for x, value, ids in points:
        if _number(x) and _positive(value):
            by_x[x].append((value, ids))
    xs = sorted(by_x)
    i = bisect_left(xs, target)
    if i < len(xs) and math.isclose(xs[i], target, abs_tol=1e-10):
        x_left = x_right = xs[i]
    elif i == 0 or i == len(xs) or xs[i] - xs[i-1] > max_span:
        if failure is not None:
            if 0 < i < len(xs):
                failure.update(code="span", left=xs[i-1], right=xs[i],
                               span=round(xs[i]-xs[i-1], 12), limit=max_span)
            else:
                failure.update(code="outside" if xs else "empty", need_lower=i == 0,
                               need_upper=i == len(xs))
        return None
    else:
        x_left, x_right = xs[i-1], xs[i]

    def at(x):
        return median(v for v, _ in by_x[x])

    weight = (target - x_left) / (x_right - x_left) if x_left != x_right else 0.0
    value = at(x_left) * (1 - weight) + at(x_right) * weight
    ids = sorted({cid for x in {x_left, x_right} for _, group in by_x[x] for cid in group})
    return value, ids


def _at_expiry(sides, spot):
    # 固定 Delta 两翼；同期限 ATM 使用同一行权价位置的认购/认沽均值。
    nodes = {"gaps": {}}
    atms = []
    for side, node, delta in (("P", "put25", -0.25), ("C", "call25", 0.25)):
        rows = sides.get(side, [])
        delta_points = [(r["delta"], r.get("iv"), [r["contract_id"]]) for r in rows
                        if _number(r.get("delta")) and 0 < r["delta"] / (1 if side == "C" else -1) <= 1]
        issue = {}
        nodes[node] = _interpolate(delta_points, delta, 0.35, failure=issue)
        if issue:
            nodes["gaps"][node] = issue
        if _positive(spot):
            strike_points = [(r["strike"] / spot, r.get("iv"), [r["contract_id"]]) for r in rows]
            issue = {}
            atm = _interpolate(strike_points, 1.0, 0.25, failure=issue)
            if atm:
                atms.append(atm)
            else:
                nodes["gaps"].setdefault("atm", {**issue, "side": side})
        else:
            nodes["gaps"]["atm"] = {"code": "invalid_spot"}
    if len(atms) == 2:
        nodes["atm"] = (sum(a[0] for a in atms) / 2, sorted(set(atms[0][1] + atms[1][1])))
    return nodes


def _node_gap(term, node, observations, failure):
    """记录实际阻断插值的条件，避免将缺期限、缺报价和超跨度一概解释为数据缺失。"""
    info = {"tenor_days": term, "node": node}
    label = {"call25": "25Δ 认购", "put25": "25Δ 认沽", "atm": "平值"}[node]
    if failure["code"] == "span":
        return {**info, **failure, "code": "tenor_span",
                "reason": f"估算 {term} 天期 {label} IV 所需的两个到期日相隔超过 {failure['limit']} 天。"}
    # 两侧都无有效点时，优先解释近端的缺口。
    lower = failure["need_lower"]
    candidates = [d for d in observations if (d <= term if lower else d >= term)]
    if not candidates:
        side = "不超过" if lower else "不少于"
        return {**info, "code": "tenor_coverage",
                "reason": f"缺少剩余期限{side} {term} 天的未到期合约。"}
    dte = min(candidates, key=lambda d: abs(term - d))
    detail = observations[dte]["gaps"][node]
    if node == "atm":
        label += {"C": "认购", "P": "认沽"}.get(detail.get("side"), "")
    prefix = f"剩余期限为 {dte} 天的 {label}期权"
    axis = "行权价与标的价格比值" if node == "atm" else "Delta"
    code = detail["code"]
    if code == "span":
        reason = f"估算{prefix} IV 所需的 {axis} 跨度为 {detail['span']:g}，超过上限 {detail['limit']:g}。"
    elif code == "outside":
        reason = f"{prefix}的有效报价未覆盖目标 {axis}，不能外推。"
    elif code == "empty":
        reason = f"{prefix}缺少同时具有有效 IV 和 {axis} 的合约。"
    else:
        reason = "缺少有效标的价格，无法构建平值节点。"
    return {**info, **detail, "expiry_days": dte,
            "code": ("strike_" if node == "atm" else "delta_") + code, "reason": reason}


def _feature(value=None, direction=None, location=None):
    return {"value": value, "direction": direction, "location": location,
            "percentile": None, "level": None, "baseline_count": 0}


def _curvature(surfaces):
    strongest = _feature()
    for dte, sides in sorted(surfaces.items()):
        for side, rows in sorted(sides.items()):
            # 同一行权价重合时优先标准合约；不跨过原始相邻位置上的无效点。
            by_strike = {}
            for row in sorted(rows, key=lambda r: (r.get("version") != "M", str(r["contract_id"]))):
                by_strike.setdefault(row["strike"], row)
            strikes = sorted(by_strike)
            for left, mid, right in zip(strikes, strikes[1:], strikes[2:]):
                trio = [by_strike[k] for k in (left, mid, right)]
                iv = [r.get("iv") for r in trio]
                if not all(_positive(x) for x in iv):
                    continue
                predicted = iv[0] + (iv[2] - iv[0]) * (mid - left) / (right - left)
                diff = iv[1] - predicted
                if strongest["value"] is None or abs(diff) > strongest["value"]:
                    strongest = _feature(abs(diff), "bump" if diff >= 0 else "dip", {
                        "side": side, "dte": dte, "expiry": trio[1]["expiry"], "strike": mid,
                        "strikes": [left, mid, right], "contracts": [r["contract_id"] for r in trio],
                        "ivs": iv, "right_weight": (mid - left) / (right - left),
                        "signed_residual": diff, "neighbor_estimate": predicted,
                    })
    return strongest


def _region(days, strike, spot):
    maturity = "≤45D" if days <= 45 else ("46–90D" if days <= 90 else ">90D")
    ratio = strike / spot
    bucket = "K/S<0.97" if ratio < .97 else ("0.97≤K/S≤1.03" if ratio <= 1.03 else "K/S>1.03")
    return maturity + " / " + bucket


def _concentration(rows, dtes, spot):
    """标准合约等权，分别计算 Gamma、Vega 绝对敏感度的区域占比。"""
    stats = {"total": len(rows), "standard": 0, "adjusted_excluded": 0, "expired_excluded": 0,
             "valid_standard": 0, "expiry_day_included": 0}
    reasons = defaultdict(int)
    if not _positive(spot):
        reasons["invalid_spot"] += 1
    buckets = {}
    ids = set()
    for row in rows:
        version = row.get("version")
        if version != "M":
            if isinstance(version, str) and len(version) == 1 and version.isalpha():
                stats["adjusted_excluded"] += 1
            else:
                reasons["unknown_version"] += 1
            continue
        stats["standard"] += 1
        days = dtes.get(row.get("expiry"))
        if days is None:
            reasons["invalid_expiry"] += 1
            continue
        if days < 0:
            stats["expired_excluded"] += 1
            continue
        cid = row.get("contract_id")
        if not cid or cid in ids:
            reasons["missing_or_duplicate_id"] += 1
            continue
        ids.add(cid)
        invalid = [k for k in ("gamma", "vega") if not _number(row.get(k))]
        if not _positive(row.get("strike")):
            invalid.append("strike")
        for k in invalid:
            reasons["invalid_" + k] += 1
        if invalid or not _positive(spot):
            continue
        region = _region(days, row["strike"], spot)
        bucket = buckets.setdefault(region, {"ids": [], "gamma": 0.0, "vega": 0.0})
        bucket["ids"].append(cid)
        for greek in ("gamma", "vega"):
            bucket[greek] += abs(row[greek])
        stats["valid_standard"] += 1
        stats["expiry_day_included"] += days == 0
    if not buckets:
        reasons["no_usable_standard"] += 1
    denominators = {g: sum(b[g] for b in buckets.values()) for g in ("gamma", "vega")}
    for g in denominators:
        if buckets and denominators[g] <= 0:
            reasons["zero_" + g + "_total"] += 1
    stats["issues"] = dict(reasons)
    if reasons:
        return {**_feature(), "coverage": stats}
    peaks = {}
    summary = {r: {"count": len(b["ids"]), "gamma_sum": b["gamma"], "vega_sum": b["vega"]}
               for r, b in buckets.items()}
    for greek, total in denominators.items():
        region = max(sorted(buckets), key=lambda r: buckets[r][greek])
        peaks[greek] = {"share": buckets[region][greek] / total, "region": region,
                        "count": len(buckets[region]["ids"]), "numerator": buckets[region][greek],
                        "denominator": total}
    kind = max(peaks, key=lambda k: peaks[k]["share"])
    peak = peaks[kind]
    feature = _feature(peak["share"], "high", {"greek": kind, "region": peak["region"], "peaks": peaks,
                       "buckets": summary, "contracts": sorted(buckets[peak["region"]]["ids"])})
    return {**feature, "coverage": stats}


def _expiry_days(expiry, today):
    try:
        return (date.fromisoformat(expiry) - today).days
    except (TypeError, ValueError):
        return None


def _day(snapshot):
    today = date.fromisoformat(snapshot["as_of"])
    spot = snapshot.get("spot")
    rows = snapshot["rows"]
    dtes = {}
    surfaces = defaultdict(lambda: defaultdict(list))
    for row in rows:
        expiry = row.get("expiry")
        if expiry and expiry not in dtes:
            dtes[expiry] = _expiry_days(expiry, today)
        dte = dtes.get(expiry)
        if dte is not None and dte > 0 and row.get("side") in {"C", "P"} and _positive(row.get("strike")):
            surfaces[dte][row["side"]].append(row)
    observations = {d: _at_expiry(s, spot) for d, s in surfaces.items()}
    grid, gaps = {}, {}
    for term in TENORS:
        for node in ("put25", "atm", "call25"):
            points = [(d, *values[node]) for d, values in observations.items() if values.get(node)]
            failure = {}
            fitted = _interpolate(points, term, 135, failure=failure)
            if fitted:
                grid[term, node] = fitted
            else:
                gaps[term, node] = _node_gap(term, node, observations, failure)
    def node(term, name):
        return grid.get((term, name), (None, []))[0]
    put, call = node(30, "put25"), node(30, "call25")
    near, far = node(30, "atm"), node(60, "atm")
    rr = call - put if call is not None and put is not None else None
    spread = near - far if near is not None and far is not None else None
    return {"as_of": snapshot["as_of"], "data_id": snapshot.get("data_id"),
            "source": snapshot["source"], "previous_trading_day": snapshot.get("previous_trading_day"),
            "grid": grid, "grid_gaps": gaps, "rr": rr, "spread": spread, "curvature": _curvature(surfaces),
            "concentration": _concentration(rows, dtes, spot)}


@lru_cache(maxsize=2)
def _exchange_days(path, mtime):
    with path.open(encoding="utf-8") as file:
        days = json.load(file)["days"]
    if not days or days != sorted(set(days)):
        raise ValueError("分级用交易日历存在空序列、乱序或重复日期")
    return tuple(days)


def available_calendar():
    from riskapp.coverage import study_dir
    calendar = study_dir() / "history_calendar.json"
    if calendar.exists():
        return _exchange_days(calendar, calendar.stat().st_mtime_ns)
    return ()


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


_CONCENTRATION_ISSUES = {
    "invalid_spot": "标的价格缺失或无效", "invalid_gamma": "标准合约 Gamma 缺失或无效",
    "invalid_vega": "标准合约 Vega 缺失或无效", "invalid_strike": "标准合约行权价缺失或无效",
    "invalid_expiry": "标准合约到期日缺失或无效", "unknown_version": "合约版本不明",
    "missing_or_duplicate_id": "合约编号缺失或重复", "no_usable_standard": "没有可用标准合约",
    "zero_gamma_total": "绝对 Gamma 总和为零", "zero_vega_total": "绝对 Vega 总和为零",
}


def _missing_indicator(name, item, day, past):
    """只有未定级的指标退出综合评级。保留缺失环节和依据，供报告末尾按需引用。"""
    def gap(code, reason, details=()):
        return {"name": name, "code": code, "reason": reason, "details": list(details)}

    if day["data_id"] is None and not day["grid"] and not day.get("grid_gaps"):
        return gap("missing_snapshot", "当日没有可用行情快照。")
    if item["value"] is not None:
        if len(past) < WINDOW:
            return gap("incomplete_window", f"历史窗口仅有 {len(past)} 个交易日，未满 {WINDOW} 日。")
        return gap("insufficient_baseline",
                   f"此前 {WINDOW} 个交易日仅有 {item['baseline_count']} 个有效观测，少于 {MIN_OBS} 个。")
    if name == "rr25_change":
        details, parts = [], []
        prev = past[-1] if past and _consecutive(past[-1], day) else None
        for label, obs in (("当日", day), ("上一交易日", prev)):
            if obs is not None and obs["rr"] is not None:
                continue
            issues = [] if obs is None else [v for (term, node), v in obs["grid_gaps"].items()
                                             if term == 30 and node in ("put25", "call25")]
            if not issues:
                issues = [{"code": "missing_snapshot", "reason": "缺少相邻交易日行情。"}]
            stamp = obs["as_of"] if obs else day.get("previous_trading_day")
            causes = "".join(dict.fromkeys(i["reason"] for i in issues))
            parts.append(label + (f"（{stamp}）" if stamp else "") + "，" + causes)
            details.extend({"as_of": stamp, **issue} for issue in issues)
        if (len(details) == 2 and len(parts) == 2 and all(i["code"] == "delta_span" for i in details)
                and details[0]["node"] == details[1]["node"]):
            current, prior = details
            side = "认购" if current["node"] == "call25" else "认沽"
            parts = [f"当日和上一交易日（{prior['as_of']}）估算 25Δ {side}期权 IV 所需的 Delta 跨度"
                     f"分别为 {current['span']:g} 和 {prior['span']:g}，均超过上限 {current['limit']:g}。"]
        suffix = ("当日 RR25 水平可计算，但无法计算日变化。" if day["rr"] is not None
                  else "无法计算 30 天 RR25 日变化。")
        return gap(details[0]["code"], "".join(parts) + suffix, details)
    if name == "term_spread":
        issues = [v for (_, node), v in day["grid_gaps"].items() if node == "atm"]
        return gap(issues[0]["code"], "".join(dict.fromkeys(i["reason"] for i in issues))
                   + "无法计算 30 天与 60 天平值 IV 利差。", issues)
    if name == "iv_deviation":
        issues = item["excluded_nodes"]
        causes = "".join(dict.fromkeys(i["reason"] for i in issues))
        return gap("no_valid_iv_nodes", f"无可用的标准化 IV 节点。{causes}", issues)
    if name == "concentration":
        issues = item["coverage"]["issues"]
        return gap("invalid_concentration", "，".join(_CONCENTRATION_ISSUES[k] for k in issues) + "。",
                   ({"code": k, "count": n} for k, n in issues.items()))
    return gap("missing_neighbors", "同一到期日和购沽方向下，缺少连续三个具有有效 IV 的相邻行权价。")


def _score(day, past, earlier):
    past, earlier = past[-WINDOW:], earlier[-WINDOW:]
    if len(past) != len(earlier):
        raise ValueError("历史截面与指标时间轴长度不一致")
    term, rr = _term_and_rr(day, past[-1] if past else None)
    features = {"iv_deviation": _iv_deviation(day, past), "rr25_change": rr,
                "term_spread": term, "curvature": dict(day["curvature"]),
                "concentration": dict(day["concentration"])}
    flags = ["incomplete_500_day_window"] if len(earlier) < WINDOW else []
    for name, item in features.items():
        history_values = [e["features"][name]["value"] for e in earlier]
        rank, count, below = _rank_details(item["value"], history_values,
                                           magnitude=name in {"iv_deviation", "rr25_change"})
        if name == "term_spread" and item["value"] is not None:
            # 主值为短减长；倒挂看上尾，斜率突变看同一序列单日变化的双尾。
            rank = (rank if item["value"] > 0 else 0.0) if rank is not None else None
            if item["value"] <= 0:
                below = None  # 非倒挂按规则计零，不存在用于定级的严格低于日数。
            change_rank, change_count, change_below = _rank_details(
                term["change"], [e["features"][name]["change"] for e in earlier], magnitude=True)
            term["inversion_below_count"] = below
            term["change_below_count"] = change_below
            term["inversion_percentile"], term["change_percentile"] = rank, change_rank
            term["inversion_baseline_count"] = count
            term["change_baseline_count"] = change_count
            term["ranking_basis"] = "spread" if rank is not None else None
            if change_rank is not None and (rank is None or change_rank > rank):
                rank, count, below = change_rank, change_count, change_below
                term["ranking_basis"] = "change"
                term["direction"] = "slope_rise" if term["change"] > 0 else "slope_fall"
        item.update(unit=UNIT[name], percentile=rank, baseline_count=count, below_count=below)
        item["level"] = sum(rank >= cut for cut in LEVEL_CUTS) if rank is not None else None
        if item["value"] is None or rank is None:
            flags.append(("missing_" if item["value"] is None else "insufficient_baseline_") + name)
    valid = [item["level"] for item in features.values() if item["level"] is not None]
    level = max(valid, default=None)
    triggers = [k for k, v in features.items() if level and v["level"] == level]
    missing = [_missing_indicator(k, v, day, past) for k, v in features.items() if v["level"] is None]
    return {"as_of": day["as_of"], "data_id": day["data_id"], "source": day["source"],
            "alert_level": level, "features": features, "triggers": triggers, "quality_flags": flags,
            "valid_indicator_count": len(valid), "missing_indicators": missing,
            "baseline": {"start": past[0]["as_of"] if past else None,
                         "end": past[-1]["as_of"] if past else None, "count": len(past),
                         "iv_start": past[-IV_WINDOW:][0]["as_of"] if past else None,
                         "iv_count": min(len(past), IV_WINDOW)}}


def _default_positions(snapshot):
    spot = snapshot.get("spot")
    if not _positive(spot):
        return []
    today = date.fromisoformat(snapshot["as_of"])
    candidates = [r for r in snapshot["rows"] if (_expiry_days(r.get("expiry"), today) or 0) > 0
                  and _positive(r.get("strike")) and _positive(r.get("multiplier"))]
    def proximity(row):
        days = (date.fromisoformat(row["expiry"]) - today).days
        return abs(days - 30), abs(row["strike"] / spot - 1), str(row["contract_id"])
    result = []
    for side, quantity in (("C", 2), ("P", -1)):
        contracts = [r for r in candidates if r.get("side") == side]
        if contracts:
            result.append({"contract_id": min(contracts, key=proximity)["contract_id"], "quantity": quantity})
    return result


def _portfolio(snapshot):
    if snapshot.get("simulation"):
        from riskapp.sim_positions import evaluate_positions
        return evaluate_positions(snapshot)
    lookup = {r["contract_id"]: r for r in snapshot["rows"]}
    holdings = snapshot["positions"] if "positions" in snapshot else _default_positions(snapshot)
    step = snapshot.get("vega_iv_step")
    if step is None:
        step = {"per_iv_point": .01, "per_iv_decimal": 1.0}.get(snapshot.get("vega_unit"))
    if step is None and snapshot["source"] == "simulated":
        if "小数变动 1.0" in snapshot.get("units", {}).get("vega", ""):
            step = 1.0
    lines = []
    for holding in holdings:
        cid = holding.get("contract_id")
        qty = holding.get("quantity")
        shock = holding.get("iv_shock", .01)
        row = lookup.get(cid, {})
        count = qty * row["multiplier"] if _number(qty) and _positive(row.get("multiplier")) else None
        gamma = count * row["gamma"] if count is not None and _number(row.get("gamma")) else None
        vega = count * row["vega"] if count is not None and _number(row.get("vega")) else None
        pnl = vega * shock / step if vega is not None and _number(shock) and _positive(step) else None
        lines.append({"contract_id": cid, "quantity": qty, "multiplier": row.get("multiplier"),
                      "expiry": row.get("expiry"), "strike": row.get("strike"), "iv_shock": shock,
                      "gamma": gamma, "vega": vega, "scenario_pnl": pnl})
    def complete_sum(field):
        values = [p[field] for p in lines]
        return sum(values) if values and all(v is not None for v in values) else None
    return {"source": "simulated", "market_source": snapshot["source"],
            "positions": lines, "gamma": complete_sum("gamma"), "vega": complete_sum("vega"),
            "scenario_pnl": complete_sum("scenario_pnl"), "vega_iv_step": step,
            "assumption": "带符号模拟张数；默认局部 IV 冲击为 +0.01（一个波动率百分点）",
            "limitation": "缺少明确的 Vega 波动率单位，无法估算情景损益" if not _positive(step) else None}


def _prepare_baseline(snapshot, history):
    """仅纳入当时可见且同源同标的的历史，缺日不删槽。"""
    history_by_date = {}
    for s in history:
        if (s["source"] == snapshot["source"] and s["underlying"] == snapshot["underlying"]
                and s["as_of"] < snapshot["as_of"]):
            history_by_date.setdefault(s["as_of"], s)
    dates = history_slots(snapshot, history_by_date)
    all_days = [_day(history_by_date[t]) if t in history_by_date else empty_day(t, snapshot["source"])
                for t in dates]
    events = []
    for i, current in enumerate(all_days):
        start = max(0, i - WINDOW)
        events.append(_score(current, all_days[start:i], events[start:i]))
    return all_days, events


def _assess_current(snapshot, days, events, mode, include_observations):
    report = _score(_day(snapshot), days[-WINDOW:], events[-WINDOW:])
    if include_observations:
        report["_baseline_events"] = events[-WINDOW:]
    portfolio = _portfolio(snapshot)
    if snapshot.get("simulation"):
        sim = snapshot["simulation"]
        # 汇总降级原因，持仓字段缺失不改变市场等级。
        degraded = (bool(sim.get("degraded")) or bool(report["quality_flags"]) or report["alert_level"] is None
                    or portfolio["degraded"] or portfolio["status"] == "unavailable")
        report["simulation"] = {**sim, "degraded": degraded}
        if sim.get("version") == "SIM-DESK-V2" and portfolio["positions"]:
            from riskapp.portfolio_impact import analyze
            portfolio["impact"] = analyze(report, portfolio["positions"])
    report.update(rule_version=RULE_VERSION, mode=mode, portfolio=portfolio,
                  calibration={"window": WINDOW, "min_observations": MIN_OBS, "percentiles": list(LEVEL_CUTS),
                               "iv_window": IV_WINDOW, "iv_min_observations": IV_MIN_OBS,
                               "full_window_required": True, "rank_comparison": "<",
                               "overall_rule": "取全部有效指标的最高等级，保留并列预警项。无有效指标时不评级。",
                               "tenors_days": list(TENORS), "mad_scale": 1.4826,
                               "concentration_bins": "≤45D / 46–90D / >90D，按 K/S 以 0.97、1.03 分桶",
                               "concentration_basis": "未过期的标准 M 合约（含到期日）每份等权；分别按 |Gamma|、|Vega| 求桶占比，取两者峰值。这是合约敏感度分布，不代表市场实际持仓敞口。"},
                  _history_events=events[-EVENT_DAYS:])
    return report


def assess(snapshot, history, *, mode="comprehensive", include_observations=False):
    """只使用同标的、同来源、分析日前的截面。历史事件与分析日均按各自可见数据分级。"""
    days, events = _prepare_baseline(snapshot, history)
    return _assess_current(snapshot, days, events, mode, include_observations)


def assess_batch(snapshots: list[dict], history: list[dict]) -> list[dict]:
    """批量模拟回归只复用相同历史的中间计算，逐样本复用单次评估逻辑。"""
    if not snapshots:
        return []
    first = snapshots[0]
    ids = [s.get("data_id") for s in history]
    if (not ids or any(not i for i in ids) or len(set(ids)) != len(ids)
            or len({s["as_of"] for s in history}) != len(history)
            or any(s["source"] != "simulated" or s["underlying"] != first["underlying"]
                   or s["as_of"] >= first["as_of"] for s in history)):
        raise ValueError("模拟历史必须来自同一标的、分析日之前，日期及引用不可重复")
    if any(s["source"] != "simulated" or s["as_of"] != first["as_of"]
           or s["underlying"] != first["underlying"] or s.get("history_ids") != ids for s in snapshots):
        raise ValueError("批量模拟要求相同的交易日、标的和模拟基线引用")
    days, events = _prepare_baseline(first, history)
    reports = [_assess_current(s, days, events, "comprehensive", False) for s in snapshots]
    # 回放层可添加逐行说明，避免某行改动串入另一行的历史案例。
    for report in reports:
        report["_history_events"] = deepcopy(report["_history_events"])
    return reports
