"""从同一份风险快照提取展示依据，统一数值、报告题头、核查事项和数据质量说明。"""
import re
from math import isclose

from riskapp.analysis.portfolio_risk.impact import hits, opposing_terms, share_text
from riskapp.analysis.portfolio_risk.interpretation import sign as _sign

from .formatting import FEATURE_NAMES


TITLES = {"market": "市场风险分析", "portfolio": "持仓风险分析", "watch": "重点核查事项"}
LEVELS = ("0 级（无预警）", "1 级（关注）", "2 级（警告）", "3 级（危险）")
_MARKET_CHECKS = {
    "iv_deviation": "复核偏离节点及相邻期限报价",
    "rr25_change": "核对30天认购与认沽IV变化",
    "term_spread": "核对30天与60天平值IV",
    "curvature": "对比异常行权价及两侧报价",
    "concentration": "核查峰值区域的合约分布",
}


def _market_check(key, feature):
    loc = feature.get("location") or {}
    if key == "iv_deviation":
        side = {"put25": "25Δ认沽", "call25": "25Δ认购", "atm": "平值"}.get(loc.get("node"))
        if side and loc.get("tenor_days") in (30, 60):
            return f"复核{loc['tenor_days']}天{side}IV报价"
    if key == "rr25_change" and all(
        loc.get(k) is not None for k in ("call_iv", "previous_call_iv", "put_iv", "previous_put_iv")
    ):
        call, put = (abs(loc[s] - loc["previous_" + s]) for s in ("call_iv", "put_iv"))
        if not isclose(call, put, abs_tol=0.00005):
            return "核对30天25Δ" + ("认购" if call > put else "认沽") + "IV变化"
    if key == "term_spread" and feature.get("ranking_basis") == "change":
        return "核对近远期平值IV利差日变化"
    if key == "concentration" and loc.get("greek") in ("gamma", "vega"):
        return f"核查{loc['greek'].title()}峰值区域的合约分布"
    return _MARKET_CHECKS[key]


def _book_check(risk):
    p = risk.get("portfolio") or {}
    if not any(l.get("quantity") for l in p.get("positions", [])):
        return None
    impact = _impact(risk)
    if p.get("degraded") or (impact and not impact["complete"]):
        return "核对合约匹配及缺失的持仓数据"
    if risk.get("simulation"):
        if p.get("status") in ("notice", "breach"):
            return "核对主要损失来源及限额占用率"
        if risk["simulation"]["scenario"] == "S06":
            return "核查持仓的Gamma和Vega变化"
        if p.get("scenario_pnl"):
            return "核查情景损益贡献最大的合约"
    if not impact:
        return None
    if pair := opposing_terms(impact["terms"]):
        a, b = sorted(t["expiry"] for t in pair)
        if all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in (a, b)) and a[:7] != b[:7]:
            year = "次年" if int(b[:4]) == int(a[:4]) + 1 else ""
            if year or a[:4] == b[:4]:
                return f"核查{int(a[5:7])}月与{year}{int(b[5:7])}月IV利差"
        return "核查净Vega方向相反的期限"
    if impact["status"] == "linked":
        if not impact["direct"]["count"]:
            return "核对峰值区域内的持仓敞口"
        return "复核关联合约自身IV变化"
    return None


def watch_items(risk):
    """从当次证据构造短动作。无须核查时整栏省略，绝不截断长句。"""
    checks = []
    if risk["alert_level"] is None:
        checks.append("补齐缺失的报价及历史观测")
    if item := _book_check(risk):
        checks.append(item)
    if risk["alert_level"]:
        for k in ordered(risk):
            f = risk["features"][k]
            if f.get("level"):
                checks.append(_market_check(k, f))
    if risk.get("missing_indicators") and risk["alert_level"] is not None:
        checks.append("复核未参评指标的报价和历史数据")
    return list(dict.fromkeys(checks))[:2]


def grade(n):
    return "不可评级" if n is None else LEVELS[n]


def percent(n):
    if n is None:
        return "缺失"
    # 避免向上修约到尚未跨越的等级线。
    for cut in (0.90, 0.95, 0.99, 1):
        if n < cut <= round(n * 100, 2) / 100:
            return f"略低于 {cut:.0%}"
    return f"{n:.2%}"


def delta(n):
    if n == 0:
        return "持平"
    size = "不足 0.01" if abs(n) < 0.00005 else f"{abs(n) * 100:.2f}"
    return ("上升" if n > 0 else "下降") + f" {size} 个百分点"


def iv(n):
    return f"{n * 100:.2f}%"


def region(text):
    return (
        text.replace("≤45D", "剩余期限不超过 45 天")
        .replace("46–90D", "剩余期限 46 至 90 天")
        .replace(">90D", "剩余期限超过 90 天")
        .replace(" / ", "、")
        .replace("0.97≤K/S≤1.03", "行权价在现价上下 3% 以内")
        .replace("K/S<0.97", "行权价低于现价的 97%")
        .replace("K/S>1.03", "行权价高于现价的 103%")
    )


def _quality_label(risk):
    sim = risk.get("simulation")
    p = risk.get("portfolio") or {}
    if (
        risk.get("quality_flags")
        or risk["alert_level"] is None
        or p.get("degraded")
        or (sim and sim.get("degraded"))
    ):
        return "【降级数据】"
    return ""


def label(risk):
    text = "【模拟市场】" if risk["source"] == "simulated" else "【真实市场】"
    if (risk.get("portfolio") or {}).get("positions"):
        text += "【模拟持仓】"
    return text + _quality_label(risk)


def issue_names(risk):
    issues = []
    for code in risk.get("quality_flags", []):
        if code == "incomplete_500_day_window":
            issues.append("此前未满 500 个交易日")
        elif code.startswith("missing_"):
            issues.append(FEATURE_NAMES.get(code[8:], "指标") + "缺少有效观测")
        elif code.startswith("insufficient_baseline_"):
            issues.append(
                FEATURE_NAMES.get(code.removeprefix("insufficient_baseline_"), "指标") + "的历史样本不足"
            )
        else:
            issues.append("部分输入待核实")
    return list(dict.fromkeys(issues))


def limitations(risk):
    """直接引用本次量化证据，模型不能增删报告末尾的缺项说明。"""
    missing = risk.get("missing_indicators")
    if not missing:
        return None
    n = risk["valid_indicator_count"]
    total = len(FEATURE_NAMES)
    lines = [
        f"本次 {total} 项市场风险指标中，{n} 项可定级。综合评级取有效指标中的最高等级，缺项未按零计算。"
        if n else f"本次 {total} 项市场风险指标均无法定级，综合等级留空。"
    ]
    for item in missing:
        key = item["name"]
        lines.append(f"{FEATURE_NAMES[key]}未参与评级。{item['reason']}")
    return {"title": "数据完整性与分析局限", "text": "\n".join(lines)}


def ordered(risk):
    return sorted(
        risk["features"],
        key=lambda k: (
            "valid_indicator_count" in risk and risk["features"][k].get("level") is None,
            -(risk["features"][k].get("level") or 0),
            -(risk["features"][k].get("percentile") or 0),
            list(FEATURE_NAMES).index(k),
        ),
    )


def _leg_name(leg):
    return (
        f"{leg['expiry']} 到期、行权价 {leg['strike']:g} 元的"
        + ("认沽" if leg["side"] == "P" else "认购")
        + "期权"
    )


def _impact(risk):
    p = risk.get("portfolio") or {}
    return p.get("impact") if p.get("market_source") == risk["source"] else None


def _rr_leg(risk):
    """解读与校验均对照同一份认购或认沽合约，不用其他异常下的最大贡献替代。"""
    legs = risk["portfolio"]["positions"]
    impact = _impact(risk)
    if impact:
        row = next((v for v in impact["by_feature"] if v["key"] == "rr25_change"), None)
        cid = row and row["top_vega"]
        return next((l for l in legs if cid and l["contract_id"] == cid), None)
    rr = risk["features"]["rr25_change"]
    return next((l for l in legs if l.get("quantity") and hits(l, rr, "rr25_change")), None)


def _node_relation(leg, feature):
    """同一份合约的前后报价，与同侧 30 天标准化节点独立比较。"""
    loc = feature.get("location") or {}
    if leg.get("side") not in ("C", "P"):
        return ""
    side = "put_iv" if leg["side"] == "P" else "call_iv"
    if (
        side not in loc
        or "previous_" + side not in loc
        or leg.get("previous_iv") is None
        or leg.get("base_iv") is None
    ):
        return ""
    node = loc[side] - loc["previous_" + side]
    own = leg["base_iv"] - leg["previous_iv"]
    if node * own:
        return "同向" if node * own > 0 else "反向"
    return "均持平" if node == own else "仅一方变化"


def _impact_evidence(impact, legs, simulated):
    """只给模型范围、方向和相对规模。合约编号、张数、原始敏感度及金额留在本地。"""
    def exposure(row):
        data = {"合约数": row["count"]}
        for g in ("vega", "gamma"):
            data["绝对" + g.title() + "占比"] = share_text(row[g + "_share"])
            data["净" + g.title()] = _sign(row[g]) if row["count"] else "不适用"
        return data

    result = {"异常关联": impact["label"]}
    if impact["overall"]["count"]:
        result["关联持仓去重"] = exposure(impact["overall"])
        g = impact["primary"]
        cid = impact["overall"]["top_" + g]
        leg = next((l for l in legs if cid and l["contract_id"] == cid), None)
        if leg and leg.get("strike") is not None:
            result["关联绝对" + g.title() + "主要贡献"] = (
                _leg_name(leg) + ("空头" if leg["quantity"] < 0 else "多头")
            )
            if leg.get("iv_change") is not None:
                result["合约IV模拟冲击" if simulated else "合约自身IV日变"] = delta(
                    leg["iv_change"]
                )
    if impact["by_feature"]:
        result["逐项覆盖不可累加"] = {
            row["name"]: {
                "匹配方式": "直接关联" if row["kind"] == "direct" else "区域关联",
                "位置": row["basis"],
                **exposure(row),
            }
            for row in impact["by_feature"]
        }
    if impact["show_terms"]:
        result["全仓按实际期限分组"] = [
            {"剩余天数": t["days"], "净Vega": _sign(t["vega"]), "净Gamma": _sign(t["gamma"]),
             "绝对Vega占比": share_text(t["vega_share"])}
            for t in impact["terms"]
        ]
    return result


def quality_tags(risk):
    tags = []
    features = risk["features"]
    count = sum((features.get(k) or {}).get("level") is not None for k in FEATURE_NAMES)
    if count < len(FEATURE_NAMES):
        tags.append(f"【{count}/{len(FEATURE_NAMES)} 项参评】")
    elif risk.get("quality_flags"):
        tags.append("【市场数据不完整】")
    if (risk.get("portfolio") or {}).get("degraded"):
        tags.append("【持仓数据不完整】")
    if not tags and (risk.get("simulation") or {}).get("degraded"):
        tags.append("【情景数据不完整】")
    return tags


def _heading(risk):
    """随报告一起保存，回放时只使用归档时的参数。"""
    sim, p = risk.get("simulation"), risk.get("portfolio") or {}
    if sim:
        source = f"【模拟市场】{sim['scenario']} {sim['scenario_name']}（{sim['strength_label']}）"
    elif risk["source"] == "simulated":
        source = "【模拟市场】" + risk["as_of"]
    else:
        source = "【真实市场】交易日 " + risk["as_of"]
    parts = [source]
    if p.get("positions"):
        edited = (sim or risk.get("workbench") or {}).get("quantities") is not None
        name = " ".join(filter(None, (p.get("id"), p.get("name")))) or "示例组合"
        parts.append(f"【模拟持仓】{name}（{'自定义' if edited else '预设'}张数）")
    parts.extend(quality_tags(risk))
    return " · ".join(parts)
