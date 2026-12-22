"""从单日合约报价构造标准化节点、曲率和敏感度集中度，记录不可估计的原因。"""
import math
from bisect import bisect_left
from collections import defaultdict
from datetime import date
from statistics import median


TENORS = (30, 60)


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
