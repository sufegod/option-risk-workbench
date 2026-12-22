"""把模拟持仓映射到当日标准合约，核算逐腿及分区敞口、异常重合和局部冲击方向。"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from riskapp.analysis.market_risk.indicators import _expiry_days, _number, _positive, _region
from riskapp.simulation.positions import _complete_sum

from .impact import hits as matches_feature


# 保留 M08 的腿顺序、张数及相对价位。实际期限按挂牌月排序，不能将两个月都就近指向同一个月。
TERMS = (14, 30, 60, 90)
TEMPLATE_SPOT = 3.0


FEATURE_NAMES = {"iv_deviation": "IV 偏离", "rr25_change": "RR25 变化", "term_spread": "期限结构",
                 "curvature": "局部曲率", "concentration": "截面集中度"}


def _months(snapshot):
    today = date.fromisoformat(snapshot["as_of"])
    result = defaultdict(list)
    for row in snapshot["rows"]:
        days = _expiry_days(row.get("expiry"), today)
        if (row.get("version") == "M" and days and days > 0 and _positive(row.get("strike"))
                and row.get("side") in ("P", "C")):
            result[days].append(row)
    return dict(sorted(result.items()))


def _allocate(targets, quotes, spot):
    """同月同类合约按行权价顺序分配。优先保留最多腿，再最小化相对价差，平局取低档。"""
    if not targets or not _positive(spot):
        return {}
    # 目标有序，已分配的目标与备选行权价均不得回退或复用。
    options = {0: (0., ())}
    for strike in sorted(quotes):
        for mask, (cost, pairs) in list(options.items()):
            for i, target in enumerate(targets):
                if mask >> i:
                    continue
                candidate = cost + abs(strike / spot - target), pairs + ((target, strike),)
                key = mask | (1 << i)
                if key not in options or candidate < options[key]:
                    options[key] = candidate
    _, (_, pairs) = min(options.items(), key=lambda x: (-x[0].bit_count(), x[1]))
    return {target: quotes[strike] for target, strike in pairs}


def _map_rows(legs, months, spot):
    mapped = {}
    for target, days in zip(TERMS, months):
        rows = months[days]
        sides = {s: {} for s in ("C", "P")}
        for row in rows:
            strikes = sides[row["side"]]
            strike = row["strike"]
            if strike in strikes:
                raise ValueError("同一标准期限、方向和行权价存在重复合约")
            strikes[strike] = row
        if not _positive(spot):
            continue
        atms = {side for term, side, k, _ in legs if term == target and k == TEMPLATE_SPOT}
        if atms:
            common = set.intersection(*(set(sides[s]) for s in atms))
            valid = [k for k in common if .97 <= k / spot <= 1.03]
            if valid:
                strike = min(valid, key=lambda k: (abs(k - spot), k))
                for s in atms:
                    mapped[target, s, TEMPLATE_SPOT] = days, sides[s][strike]
        for side in ("C", "P"):
            strikes = sorted(k for term, s, k, _ in legs if term == target and s == side and k != TEMPLATE_SPOT)
            candidates = {k: v for k, v in sides[side].items()
                          if (k < spot if side == "P" else k > spot)}
            selected = _allocate([k / TEMPLATE_SPOT for k in strikes], candidates, spot)
            for strike in strikes:
                if row := selected.get(strike / TEMPLATE_SPOT):
                    mapped[target, side, strike] = days, row
    return mapped


def _line(term, side, strike, qty, link, spot, scenario):
    ratio = strike / TEMPLATE_SPOT
    dte, row = link or (None, {})
    cid = row.get("contract_id")
    multiplier = row.get("multiplier")
    count = multiplier * qty if _positive(multiplier) else None
    missing = []
    if not row:
        missing.append("目标到期月或行权价没有可用标准合约")
    elif count is None:
        missing.append("缺有效乘数")
    region = _region(dte, row["strike"], spot) if row else "未匹配"
    shock = None
    base_iv = row.get("iv") if _positive(row.get("iv")) else None
    factor = 1
    if scenario and row:
        factor = scenario["greek_factors"].get(cid, 1)
        if base_iv is not None:
            shock = scenario["shocks"].get(cid, 0.)
        if cid in scenario["skipped_contracts"] and scenario["id"] != "S06":
            missing.append("缺 IV，无法施加冲击")
    leg = {"contract_id": cid, "target_days": term, "target_ratio": ratio,
           "target_strike": ratio * spot if _positive(spot) else None, "days": dte,
           "expiry": row.get("expiry"), "side": side, "strike": row.get("strike"),
           "quantity": qty, "multiplier": multiplier, "region": region, "bucket": region,
           "base_iv": base_iv, "iv": base_iv + shock if shock is not None else base_iv,
           "iv_shock": shock, "greek_factor": factor, "matched": bool(row), "scenario_pnl": None,
           "vega_raw": row.get("vega")}
    for greek in ("delta", "gamma", "vega"):
        if row and not _number(row.get(greek)):
            missing.append("缺 " + greek.capitalize())
        leg[greek] = row[greek] * count if count is not None and _number(row.get(greek)) else None
        if greek != "delta":
            leg["scenario_" + greek] = (leg[greek] * factor if scenario and leg[greek] is not None else None)
    leg["note"] = "、".join(missing) or f"目标 {term} 天 → {dte} 天，实际 K/S {row['strike']/spot:.3f}"
    leg["degraded"] = bool(missing) and qty != 0
    return leg


def _exposure(active):
    grouped = defaultdict(list)
    for leg in active:
        grouped[leg["region"]].append(leg)
    totals = {k: _complete_sum(active, k) for k in ("gamma", "vega", "delta", "scenario_gamma", "scenario_vega")}
    gross = {k: _complete_sum(active, k, absolute=True) for k in ("gamma", "vega")}
    buckets = []
    for bucket, legs in sorted(grouped.items()):
        item = {"bucket": bucket, "count": len(legs), "scenario_pnl": None}
        item.update({key: _complete_sum(legs, key) for key in totals})
        for field, denominator in gross.items():
            item[field + "_share"] = _complete_sum(legs, field, absolute=True) / denominator if denominator else None
        buckets.append(item)
    return {**totals, "gross_gamma": gross["gamma"], "gross_vega": gross["vega"], "buckets": buckets}


def _overlaps(market, active, label, impact=None):
    """仅认定参与异常特征的当前合约。RR25 两翼相对变化不等于具体合约 IV 上行。"""
    messages = []
    for key, feature in market["features"].items():
        if not feature.get("level"):
            continue
        ids = (next(f["contracts"] for f in impact["by_feature"] if f["key"] == key) if impact else
               [leg["contract_id"] for leg in active if leg["quantity"] and matches_feature(leg, feature, key)])
        if ids:
            names = "、".join(ids)
            message = f"{label}{FEATURE_NAMES[key]} {feature['level']} 级涉及 {names}。"
            if key == "rr25_change":
                message += "两翼相对变化不代表上述合约的 IV 同向变化。"
            messages.append(message)
    return messages


def _direction(active, scenario):
    """同到期、同类、同区域且同冲击的腿先抵销。只判断方向，不把原值解释为人民币。"""
    if scenario is None:
        return None, [], []
    if not scenario["affected_count"] or any(not x["matched"] for x in active):
        return "方向待核实", ["冲击范围或持仓合约不完整。"], []
    if scenario["id"] == "S06":
        count = sum(x["greek_factor"] != 1 for x in active)
        return "仅敏感度压力", [f"{count} 腿的 Gamma 与 Vega 受影响。未设置 IV 冲击。"], []
    groups = defaultdict(list)
    incomplete = False
    for leg in active:
        if leg["contract_id"] in scenario["skipped_contracts"]:
            incomplete = True
        elif leg["iv_shock"]:
            key = leg["expiry"], leg["side"], leg["region"], leg["iv_shock"]
            groups[key].append(leg)
    details, changes, scores = [], [], []
    for (expiry, side, region, shock), legs in sorted(groups.items()):
        # 逐腿用原始十进制值抵销，防止 0.12 + 0.16 - 0.28 的浮点残差误报。
        net = (sum(Decimal(str(x["vega_raw"])) * Decimal(str(x["multiplier"])) * x["quantity"] for x in legs)
               if all(x["vega"] is not None for x in legs) else None)
        effect = None if net is None else net * Decimal(str(shock))
        if effect is None:
            incomplete = True
        else:
            scores.append(effect)
        state = "待核实" if effect is None else "不利" if effect < 0 else "有利" if effect > 0 else "抵销"
        side_label = "认沽" if side == "P" else "认购"
        changes.append(f"{expiry} {side_label} {region}，IV {shock*100:+g} 个百分点，{len(legs)} 腿合计{state}。")
        details.append({"expiry": expiry, "side": side, "bucket": region, "iv_shock": shock,
                        "net_vega": float(net) if net is not None else None,
                        "direction": state, "contracts": [x["contract_id"] for x in legs]})
    if incomplete:
        return "方向待核实", ["受冲击持仓缺少 IV、乘数或 Vega，不能判定整个组合方向。", *changes], details
    if not groups:
        return "未直接受冲击", ["持仓未命中本次有效 IV 冲击，仍需单独查看原有敞口。"], []
    total = sum(scores)
    state = "净方向不利" if total < 0 else "净方向有利" if total > 0 else "净影响抵销"
    return state, changes, details


def _peak_reason(active, exposure, greek):
    """按绝对贡献定位。另列同区净额与多空抵销，不能从总净额反推区域集中度。"""
    share_key = greek + "_share"
    if not exposure["gross_" + greek]:
        return None
    peak = max(exposure["buckets"], key=lambda b: b[share_key])
    legs = [leg for leg in active if leg["region"] == peak["bucket"]]
    major = max(legs, key=lambda leg: abs(leg[greek]))
    net = peak[greek]
    side = "认沽" if major["side"] == "P" else "认购"
    offset = ("区域内正负敞口抵销仅适用于可比冲击，不能据此认定完全对冲。"
              if any(p[greek] > 0 for p in legs) and any(p[greek] < 0 for p in legs)
              else "区域内无反向抵销，")
    return (f"{greek.capitalize()} 绝对贡献最高区域 {peak['bucket']}，占全组合 {peak[share_key]:.1%}。"
            f"主要腿 {major['contract_id']}（{side} {major['quantity']:+d} 张）贡献 {major[greek]:+,.2f}，"
            f"{offset}该区净额 {net:+,.2f}。")
