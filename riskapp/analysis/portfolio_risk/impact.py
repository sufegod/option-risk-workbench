"""把当日异常位置与非零模拟持仓对照。只描述敞口，不影响市场定级。"""
from collections import defaultdict

from riskapp.analysis.market_risk.grading import FEATURES
from riskapp.analysis.market_risk.indicators import _number
from riskapp.reports.formatting import FEATURE_NAMES
from riskapp.simulation.positions import _complete_sum


def share_text(value):
    if value is None:
        return "—"
    if 0 < value < .00001:
        return "<0.001%"
    return f"{value:.3%}" if 0 < value < .01 else f"{value:.2%}"


def _peaks(feature):
    loc = feature.get("location") or {}
    return [(key, peak["region"]) for key, peak in loc.get("peaks", {}).items()
            if peak.get("region") and peak.get("share") == feature.get("value")]


def _bucket(leg):
    return leg.get("bucket") or leg.get("region")


def _ids(feature, key):
    loc = feature.get("location") or {}
    if key == "rr25_change":
        # 只使用当日两翼。上一交易日的合约只参与计算日变化。
        return loc.get("call_contracts", []) + loc.get("put_contracts", [])
    ids = loc.get("contracts", [])
    return ids[1:2] if key == "curvature" else ids


def hits(leg, feat, key):
    if key == "concentration":
        return any(_bucket(leg) == region for _, region in _peaks(feat))
    return leg.get("contract_id") in _ids(feat, key)


def _basis(key, feature, leg=None):
    loc = feature.get("location") or {}
    if key == "iv_deviation":
        node = {"put25": "25Δ 认沽", "call25": "25Δ 认购", "atm": "平值"}.get(loc.get("node"), "")
        return f"{loc.get('tenor_days', '—')} 天{' ' if node.startswith('25') else ''}{node}节点"
    if key == "rr25_change":
        wing = "认购与认沽" if leg is None else "认购" if leg["side"] == "C" else "认沽"
        return f"30 天 25Δ {wing}翼"
    if key == "curvature":
        side = "认沽" if loc.get("side") == "P" else "认购"
        return f"{loc.get('expiry', '—')} {side}曲率中心 K={loc.get('strike', '—')}"
    if key == "term_spread":
        nodes = ["30", "60"] if leg is None else [
            str(days) for days, field in ((30, "short_contracts"), (60, "long_contracts"))
            if leg["contract_id"] in loc.get(field, [])
        ]
        return ("、".join(nodes) or "30 或 60") + " 天平值节点"
    return "、".join(f"{g.title()} {r}" for g, r in _peaks(feature)
                    if leg is None or _bucket(leg) == r)


def _aggregate(legs, totals):
    """按合约汇总。前置映射保证非零持仓一份合约只有一条记录。"""
    result = {"count": len(legs), "quantity": sum(abs(l["quantity"]) for l in legs),
              "contracts": [l["contract_id"] for l in legs if l.get("contract_id")]}
    for g, denominator in totals.items():
        gross = _complete_sum(legs, g, absolute=True)
        result[g] = _complete_sum(legs, g)
        result["gross_" + g] = gross
        result[g + "_share"] = gross / denominator if denominator and gross is not None else None
        result["top_" + g] = max(legs, key=lambda l: abs(l[g]))["contract_id"] if gross else None
    return result


def _opposite(values):
    signs = {v > 0 for v in values if v}
    return len(signs) == 2


def _source(leg, greek, real, group, active):
    side = "认沽" if leg["side"] == "P" else "认购"
    action = "卖出" if leg["quantity"] < 0 else "买入"
    title = f"{action}的 {abs(leg['quantity'])} 张{side}合约 {leg['contract_id']}"
    tied = [l["contract_id"] for l in active if l["contract_id"] in group["contracts"]
            and abs(l[greek]) == abs(leg[greek]) and l is not leg]
    if group["count"] == 1:
        text = f"关联持仓为{title}。"
    elif tied:
        text = (f"合约 {leg['contract_id']} 与 {'、'.join(tied)} 的绝对 {greek.title()} 贡献并列最大。"
                f"其中，{title} 的贡献为 {leg[greek]:+,.2f}。")
    else:
        text = f"绝对 {greek.title()} 贡献最大的是{title}，贡献为 {leg[greek]:+,.2f}。"
    if real:
        if leg["iv_change"] is not None:
            text += f"该合约自身 IV 从上一交易日的 {leg['previous_iv']:.2%} 变为 {leg['base_iv']:.2%}。"
        else:
            text += "该合约缺少可比报价，无法计算自身 IV 日变化。"
    return text


def opposing_terms(terms):
    """仅比较能核实净额的期限，取负、正 Vega 绝对值最大的两组。"""
    if not _opposite(t["vega"] for t in terms):
        return None
    short = min(terms, key=lambda t: t["vega"] if t["vega"] is not None else 0)
    long = max(terms, key=lambda t: t["vega"] if t["vega"] is not None else 0)
    return short, long


def _mismatch(terms, gross, net):
    if not (pair := opposing_terms(terms)):
        return None
    short, long = pair
    prefix = "全仓净 Vega 为零，" if gross and net == 0 else ""
    return (f"{prefix}{short['days']} 天持仓净 Vega 为 {short['vega']:+,.2f}，"
            f"{long['days']} 天持仓为 {long['vega']:+,.2f}。"
            "若前者 IV 上升、后者下降，两组持仓可能同时承压。")


def _describe(impact, active, totals, real):
    group, greek = impact["overall"], impact["primary"]
    ival = group[greek]
    title = greek.title()
    details = []
    if not group["count"]:
        summary = {
            "unknown": "缺少可核验的市场或持仓证据，无法判断异常关联。",
            "no_alert": "本次可评级的市场指标均未触发预警。",
            "unlinked": f"组合中的 {len(active)} 份合约均未与预警位置重合。",
        }[impact["status"]]
    else:
        by_key = {f["key"]: f for f in impact["by_feature"] if f["count"]}
        scope = "去重后" if sum(f["count"] for f in by_key.values()) > group["count"] else ""
        names = "、".join(f["name"] for f in by_key.values())
        space = " " if names[0].isascii() else ""
        if not impact["direct"]["count"]:
            relation = f"落在 {names}预警区域"
        elif impact["regional"]["count"]:
            relation = f"与{space}{names}预警直接或区域相关"
        else:
            relation = f"与{space}{names}预警直接关联"
        known = "已核实" if not impact["complete"] else "有"
        summary = f"{scope}{known} {group['count']} 份合约{relation}，按绝对张数合计 {group['quantity']:,} 张"
        if (share := group[greek + "_share"]) is not None:
            summary += f"，占组合绝对 {title} 的 {share_text(share)}"
        if ival is not None:
            signed = f" {ival:+,.2f}" if ival else "零"
            summary += f"，关联持仓净 {title} 为{signed}"
        summary += "。"
        if cid := group["top_" + greek]:
            leg = next(l for l in active if l.get("contract_id") == cid)
            details.append(_source(leg, greek, real, group, active))
        if "iv_deviation" in by_key:
            details.append(f"有 {by_key['iv_deviation']['count']} 份持仓合约参与了 {by_key['iv_deviation']['basis']}的计算。")
        if "rr25_change" in by_key:
            wings = []
            for side, name in (("C", "认购"), ("P", "认沽")):
                legs = [l for l in active if l.get("contract_id") in by_key["rr25_change"]["contracts"]
                        and l["side"] == side]
                value = _complete_sum(legs, "vega")
                if legs:
                    wings.append(name + "翼净 Vega " + (f"{value:+,.2f}" if value is not None else "证据不足"))
            details.append("，".join(wings) + "。RR25 反映两翼相对变化，需分别核对各翼 IV。")
        if "curvature" in by_key:
            details.append("曲率异常对应中心合约，其两侧相邻行权价用于估计中心 IV。")
        if "concentration" in by_key:
            details.append("截面集中度衡量标准合约的敏感度分布，此项关联按峰值区域匹配。")
        total = _complete_sum(active, greek)
        if _opposite((ival, total)):
            details.append(f"全仓净 {title} 为 {total:+,.2f}，与关联持仓方向相反。")
        if real and ival:
            if greek == "vega":
                change = "上升" if ival < 0 else "下降"
                details.append(f"其他条件不变时，若关联合约 IV 同幅{change}，这些持仓的一阶估值将承压。")
            else:
                effect = "不利" if ival < 0 else "有利"
                details.append(f"其他条件不变时，标的小幅变动对关联持仓的 Gamma 二阶影响为{effect}，还需结合 Delta。")
    limits = []
    mismatch = _mismatch(impact["terms"], totals["vega"], _complete_sum(active, "vega"))
    if mismatch:
        limits.append(mismatch)
    elif any(f["key"] == "term_spread" and f["count"] for f in impact["by_feature"]):
        details.append("30 天与 60 天平值 IV 的利差变化需分端核对，重点对比近端和远端各自的变动幅度。")
    elif _opposite(l["vega"] for l in active):
        details.append("各合约的正负 Vega 只有在 IV 同幅变动时才可直接相抵，仍需核对各行权价及购沽两翼。")
    if not impact["complete"]:
        limits.append("部分合约或预警位置缺失，以上只统计已核实的关联。")
    for g, value in totals.items():
        if not value:
            reason = "不完整" if value is None else "为零"
            limits.append(f"组合绝对 {g.title()} {reason}，不报告该项占比。")
    return summary, details + limits, limits


def _judgment(market, impact, active, totals):
    """限定在本次可核实的预警范围内，不另设组合等级。"""
    if market.get("alert_level") is None:
        return "市场指标均缺少定级依据，无法判断市场异常对持仓的影响。"
    if not impact["complete"] or any(leg.get("degraded") for leg in active) or None in totals.values():
        return "部分合约或敞口数据缺失，暂时无法判断全仓受影响程度。"
    partial = bool(market.get("missing_indicators"))
    cross = opposing_terms(impact["terms"])
    if impact["status"] == "no_alert":
        if cross:
            return "已评指标未触发预警，持仓风险主要来自不同到期月的波动率反向变化。"
        return "已评指标未触发预警，当前重点是组合自身的波动率敞口。"
    if impact["status"] == "unlinked":
        if partial:
            return "在可评指标范围内，未发现预警直接涉及持仓。"
        return ("本次预警对持仓的直接影响较小，主要风险在于跨期波动率变化。" if cross
                else "本次预警对持仓的直接影响较小。")
    scope = "在可评指标范围内，" if partial else ""
    if not impact["direct"]["count"]:
        return scope + "持仓与预警的关联限于同一区域，需关注该区域的敏感度集中风险。"
    greek = impact["primary"]
    share = impact["overall"][greek + "_share"]
    if share is None:
        return scope + "已确认持仓涉及预警，但缺少估算全仓关联占比的依据。"
    if share > .5:
        return scope + f"本次预警涉及组合过半的绝对 {greek.title()} 敞口。"
    if impact["overall"]["count"] == 1:
        if 0 < share < .01 and share_text(share) != "1.000%":
            return scope + f"本次预警仅涉及一份合约，其绝对 {greek.title()} 敞口占全仓不到 1%。"
        return scope + "本次预警涉及的持仓风险集中在一份合约上。"
    return scope + f"本次预警涉及的绝对 {greek.title()} 敞口占全仓的比例不超过一半。"


def analyze(market, positions):
    """分项保留重合，整体取并集。前日 IV 与当日敞口的可用性分别判定。"""
    real = market["source"] == "real"
    active = [leg for leg in positions if leg["quantity"]]
    available = [leg for leg in active if leg.get("contract_id")]
    complete = len(available) == len(active)
    totals = {g: _complete_sum(active, g, absolute=True) if complete else None for g in ("vega", "gamma")}
    for leg in positions:
        leg["links"] = []
        leg["iv_change"] = (leg.get("iv_shock") if not real else
                            leg["base_iv"] - leg["previous_iv"] if _number(leg.get("base_iv"))
                            and _number(leg.get("previous_iv")) else None)
        for g, denominator in totals.items():
            leg[g + "_share"] = (abs(leg[g]) / denominator if denominator and leg["quantity"]
                                  and leg[g] is not None else None)
    features = []
    for key in FEATURES:
        feature = market["features"].get(key, {})
        if not feature.get("level"):
            continue
        regional = key == "concentration"
        kind = "regional" if regional else "direct"
        if regional:
            complete &= bool(_peaks(feature)) and all(_bucket(l) not in (None, "区域不可用") for l in available)
        else:
            complete &= bool(_ids(feature, key))
        legs = [l for l in available if hits(l, feature, key)]
        greek = (feature.get("location") or {}).get("greek", "vega")
        name = FEATURE_NAMES[key]
        features.append(dict(key=key, name=name, level=feature["level"], kind=kind,
                             basis=_basis(key, feature), greek=greek, **_aggregate(legs, totals)))
        for leg in legs:
            leg["links"].append({"key": key, "name": name, "kind": kind, "basis": _basis(key, feature, leg)})

    linked = [l for l in available if l["links"]]
    def group(kind):
        return _aggregate([l for l in linked if any(link["kind"] == kind for link in l["links"])], totals)

    terms = defaultdict(list)
    for leg in available:
        if leg.get("days") is not None and leg.get("expiry"):
            terms[leg["days"], leg["expiry"]].append(leg)
    term_rows = [dict(days=days, expiry=expiry, **_aggregate(legs, totals))
                 for (days, expiry), legs in sorted(terms.items())]
    by_priority = sorted(features, key=lambda f: (not f["count"], -f["level"], f["kind"] == "regional"))
    primary = by_priority[0]["greek"] if by_priority else "vega"
    status = ("linked" if linked else "unknown" if not complete or market.get("alert_level") is None
              else "unlinked" if features else "no_alert")
    regional_only = linked and all(link["kind"] == "regional" for leg in linked for link in leg["links"])
    linked_label = "落在预警区域" if regional_only else "关联市场异常"
    label = {"linked": f"{len(linked)} 份合约{linked_label}", "unknown": "关联证据不足",
             "unlinked": "未发现关联", "no_alert": "市场未触发预警"}[status]
    show_terms = len(term_rows) > 1 and (any(f["key"] == "term_spread" for f in features)
                                        or _opposite(t["vega"] for t in term_rows))
    impact = {"status": status, "label": label, "primary": primary, "complete": complete,
              "overall": _aggregate(linked, totals), "direct": group("direct"), "regional": group("regional"),
              "by_feature": features, "terms": term_rows, "show_terms": show_terms}
    if not complete:
        # 允许展示已核实的合约及净额，不将不完整的关联集合写成全范围占比。
        for row in (impact["overall"], impact["direct"], impact["regional"]):
            row["vega_share"] = row["gamma_share"] = None
    impact["summary"], impact["details"], impact["limits"] = _describe(impact, active, totals, real)
    if real:
        impact["judgment"] = _judgment(market, impact, active, totals)
    return impact
