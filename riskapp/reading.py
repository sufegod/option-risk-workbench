"""风险报告的单一事实来源。数值与结论来自本次 Risk 和 Case，模型只组织核验过的证据。"""

import json
import re
from math import isclose

from riskapp.portfolio_impact import hits, opposing_terms, share_text
from riskapp.risk_archive import FEATURE_NAMES
from riskapp.sim_positions import limit_display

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


def _rank(key, f):
    q = f.get("percentile")
    if q is None:
        return ""
    stat = {
        "rr25_change": "日变化幅度",
        "iv_deviation": "偏离幅度",
        "curvature": "局部偏离幅度",
        "term_spread": "利差日变化幅度" if f.get("ranking_basis") == "change" else "倒挂程度",
        "concentration": "截面集中度（Gamma 和 Vega 峰值中的较高者）",
    }[key]
    if key == "term_spread" and f.get("ranking_basis") == "spread" and f["value"] <= 0:
        return "当日没有倒挂，水平分位按规则记为零。"
    return f"{stat}的历史分位为 {percent(q)}。"


def _driver(key, f):
    """短结论给首页，展开时补足比较基准。所有差值在原始精度下计算。"""
    v, loc = f.get("value"), f.get("location") or {}
    if v is None:
        return FEATURE_NAMES[key] + "缺少有效观测。", ""
    if key == "rr25_change" and "previous_rr25" in loc:
        c, p = (loc[k + "_iv"] - loc["previous_" + k + "_iv"] for k in ("call", "put"))
        dominant = (
            "两侧变动幅度相近"
            if isclose(abs(c), abs(p), abs_tol=0.00005)
            else "主要来自"
            + ("认购端" if abs(c) > abs(p) else "认沽端")
            + ("上升" if (c if abs(c) > abs(p) else p) > 0 else "回落")
        )
        prev, now = loc["previous_rr25"], loc["current_rr25"]
        brief = f"30 天期 25Δ 认购与认沽的隐含波动率之差（RR25）{delta(v)}，{dominant}。"
        detail = (
            f"与 {loc['previous_day']} 相比，30 天期 25Δ 认购隐含波动率{delta(c)}，"
            f"认沽端{delta(p)}。两者之差从 {prev * 100:+.2f} 变为 {now * 100:+.2f} 个百分点。"
        )
        if now * v < 0 and abs(prev) > abs(now):
            detail += "两侧差距缩小，" + ("认购端仍低于认沽端。" if now < 0 else "认沽端仍低于认购端。")
        return brief, detail
    if key == "term_spread":
        basis = "利差日变化幅度" if f.get("ranking_basis") == "change" else "倒挂水平"
        shape = "高于" if v > 0 else "低于" if v < 0 else "等于"
        gap = f" {abs(v) * 100:.2f} 个百分点" if v else ""
        if 0 < abs(v) < 0.00005:
            gap = "不足 0.01 个百分点"
        change = f"较前一交易日{delta(f['change'])}" if f.get("change") is not None else "缺少相邻日变化"
        return (
            f"30 天平值隐含波动率{shape} 60 天水平{gap}。本次按{basis}定级。",
            f"以近端减远端计算，利差{change}。",
        )
    if key == "iv_deviation" and "median" in loc:
        node = {"atm": "平值", "call25": "25Δ 认购", "put25": "25Δ 认沽"}[loc["node"]]
        return (
            (f"{loc['tenor_days']} 天期 {node}节点的隐含波动率为 {iv(loc['iv'])}，"
            f"{'高于' if v >= 0 else '低于'}此前 60 个交易日的中位数 {iv(loc['median'])}。"),
            f"该节点在所有可比节点中偏离最大，与自身历史中位数相差 {abs(v):.2f} 个稳健标准差。",
        )
    if key == "curvature" and "strikes" in loc:
        side = "认沽" if loc["side"] == "P" else "认购"
        lower, k, upper = loc["strikes"]
        word = "高于" if f["direction"] == "bump" else "低于"
        return (
            f"{loc['expiry']} 到期、行权价 {k:g} 元的{side}合约出现局部{'凸起' if word == '高于' else '凹陷'}。",
            f"该点隐含波动率{word}相邻行权价（{lower:g} 元和 {upper:g} 元）的线性插值 {v * 100:.2f} 个百分点。",
        )
    if key == "concentration" and loc.get("peaks"):
        peaks = sorted(loc["peaks"].items(), key=lambda x: -x[1]["share"])
        texts = [
            f"{region(a['region'])}的合约占标准合约绝对 {g.title()} 总量的 {percent(a['share'])}。"
            for g, a in peaks
        ]
        return texts[0], "".join(texts[1:])
    return FEATURE_NAMES[key] + f"为 {grade(f['level'])}。", ""


def _market(risk):
    level, feats = risk["alert_level"], risk["features"]
    active = [k for k in ordered(risk) if feats[k].get("level")]

    def names(keys):
        return "、".join(FEATURE_NAMES[k] for k in keys)

    if level is None:
        if risk.get("missing_indicators"):
            lead = "五项指标均无有效等级，综合等级暂不可评估。"
        else:  # 兼容旧版缺项时综合等级为空、其余单项仍可评级的证据。
            cause = "，".join(issue_names(risk)) or "关键证据不全"
            lead = f"综合等级暂不可评估。{cause}。"
        if active:
            lead += (
                "仍需关注已确认的单项异常，"
                + "，".join(f"{FEATURE_NAMES[k]}为 {grade(feats[k]['level'])}" for k in active)
                + "。"
            )
    elif level:
        lead = (
            f"50ETF 期权市场综合预警为 {grade(level)}，"
            + ("并列主因是 " if len(risk["triggers"]) > 1 else "主因是 ")
            + names(risk["triggers"])
            + "。"
        )
    else:
        scope = "有效指标" if any(f.get("level") is None for f in feats.values()) else "五项指标"
        lead = f"综合评级为 0 级（无预警），{scope}均未达到关注线。"
    if level is not None and risk.get("missing_indicators"):
        lead += f"本次有 {risk['valid_indicator_count']} 项指标参与评级。"
    blocks = []
    for idx, key in enumerate(active):
        f = feats[key]
        short, detail = _driver(key, f)
        if idx == 0 and level:
            lead += short + _rank(key, f)
            if detail:
                blocks.append(detail)
        else:
            blocks.append(f"{FEATURE_NAMES[key]}为 {grade(f['level'])}。" + short + detail + _rank(key, f))
    if level == 0:
        valid = [k for k in ordered(risk) if feats[k].get("level") is not None]
        if len(valid) == 1:
            lead += f"唯一参评项为 {FEATURE_NAMES[valid[0]]}。"
        if valid:
            key = valid[0]
            prefix = "参评指标中，" if len(valid) > 1 else ""
            rank = "最高，为" if len(valid) > 1 else "为"
            blocks.append(f"{prefix}{FEATURE_NAMES[key]}的历史分位{rank} {percent(feats[key]['percentile'])}，"
                          "低于 90% 的关注线。")
    if level and len(active) == 1 and all(f.get("level") is not None for f in feats.values()):
        lead += "其余四项指标均未触发预警。"
    return lead, blocks, active


def _leg_name(leg):
    return (
        f"{leg['expiry']} 到期、行权价 {leg['strike']:g} 元的"
        + ("认沽" if leg["side"] == "P" else "认购")
        + "期权"
    )


def _impact(risk):
    p = risk.get("portfolio") or {}
    return p.get("impact") if p.get("market_source") == risk["source"] else None


def _sign(value):
    return "未知" if value is None else "正" if value > 0 else "负" if value < 0 else "零"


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


def _real_book(impact, p, legs, active):
    """用已核对的关联和按到期日汇总的敞口说明影响范围。"""
    group, greek = impact["overall"], impact["primary"]
    total = p.get(greek)
    net = group[greek]
    linked = [row for row in impact["by_feature"] if row["count"]]
    head = impact["summary"]
    details = list(impact["details"])
    if impact["status"] == "unlinked" and active == ["rr25_change"]:
        head = f"组合中的 {len(legs)} 份合约均未参与当日 RR25 的计算。"
    if impact["status"] in ("no_alert", "unlinked") and not p.get("degraded"):
        pair = opposing_terms(impact["terms"])
        if impact["status"] == "no_alert":
            head = ""
        if pair:
            short, long = pair
            head += (f"{short['expiry']} 到期的持仓净 Vega 为负，{long['expiry']} 到期的持仓净 Vega 为正。"
                     "若前者的隐含波动率上升、后者下降，两组持仓可能同时承压。")
            # 摘要说条件，明细给出可核对的期限贡献。
            details = [d for d in details if "两组持仓可能同时承压" not in d]
            details.append(
                f"{short['expiry']} 和 {long['expiry']} 到期的持仓净 Vega 分别为 "
                f"{short['vega']:+,.2f} 和 {long['vega']:+,.2f}。"
            )
            if all(t["vega_share"] is not None for t in (short, long)):
                details.append(f"按合约 Vega 绝对值汇总，两个期限分别占全仓的 "
                               f"{share_text(short['vega_share'])} 和 {share_text(long['vega_share'])}。")
        elif p.get("vega"):
            direction = "上升" if p["vega"] < 0 else "下降"
            head += (f"组合净 Vega 为{_sign(p['vega'])}。其他条件不变时，"
                     f"若各合约隐含波动率同幅{direction}，组合估值将承压。")
            details.append(f"全仓净 Vega 为 {p['vega']:+,.2f}。")
        if not head:
            head = "本次没有触发市场预警的指标可供关联。"
    if group["count"] and impact["complete"]:
        one = group["count"] == 1 and len(linked) == 1
        if one and linked[0]["key"] in ("iv_deviation", "rr25_change", "term_spread"):
            leg = next(l for l in legs if l["contract_id"] in group["contracts"])
            action = "卖出" if leg["quantity"] < 0 else "买入"
            head = (f"{_leg_name(leg)}参与了 {linked[0]['basis']}的计算。"
                    f"组合{action}该合约 {abs(leg['quantity'])} 张")
            if group["vega_share"] is not None:
                head += f"，占组合绝对 Vega 的 {share_text(group['vega_share'])}"
            head += "。"
            if net:
                head += (f"若该合约自身的隐含波动率{'上升' if net < 0 else '下降'}，"
                         f"这笔{'空头' if leg['quantity'] < 0 else '多头'}可能承压。")
            details = [d for d in details if not d.startswith(("有 1 份持仓合约参与", "其他条件不变时，若关联合约"))]
            if linked[0]["key"] == "iv_deviation" and leg.get("iv_change") is not None:
                change = "升至" if leg["iv_change"] > 0 else "降至" if leg["iv_change"] < 0 else "持平于"
                details = [d for d in details if not d.startswith(("关联持仓为", "各合约的正负 Vega"))]
                details.insert(0, f"合约 {leg['contract_id']} 自身 IV 从上一交易日的 {iv(leg['previous_iv'])} "
                                  f"{change} {iv(leg['base_iv'])}。本次预警衡量的是标准节点相对过去 60 个交易日的偏离。")
        if net and total and net * total < 0:
            head += f"全仓净 {greek.title()} 为 {total:+,.2f}，与关联持仓方向相反。"
            details = [d for d in details if not d.startswith(f"全仓净 {greek.title()} 为 ")]
        if len(linked) > 1:
            shares = [
                f"{row['name']}关联 {row['count']} 份合约，占组合绝对 {greek.title()} 的 "
                + share_text(row[greek + "_share"]) + "。"
                for row in linked if row[greek + "_share"] is not None
            ]
            overlap = sum(row["count"] for row in linked) > group["count"]
            if shares and overlap:
                shares.append("同一合约可涉及多项预警，组合汇总时只计一次。")
            details[:0] = shares
    return impact.get("judgment", "") + head, "".join(details)


def _book(risk, active):
    p = risk.get("portfolio") or {}
    legs = [l for l in p.get("positions", []) if l.get("quantity")]
    if not legs:
        return "未导入模拟持仓。", [], {}
    head = "组合"
    evidence = {"组合状态": p.get("status"), "匹配完整": not p.get("degraded")}
    for key in ("delta", "gamma", "vega"):
        evidence["净" + key.title()] = _sign(p.get(key))
    impact = _impact(risk)
    detail = []
    if impact:
        evidence.update(_impact_evidence(impact, legs, bool(risk.get("simulation"))))
        evidence["匹配完整"] = impact["complete"] and not p.get("degraded")
        if not risk.get("simulation"):
            head, driver = _real_book(impact, p, legs, active)
            if "rr25_change" in active and (sample := _rr_leg(risk)):
                relation = _node_relation(sample, risk["features"]["rr25_change"])
                if relation:
                    evidence["偏斜关联代表合约"] = _leg_name(sample)
                    evidence["合约与同侧标准节点变动方向"] = relation
                if relation == "反向":
                    side = "认沽" if sample["side"] == "P" else "认购"
                    driver += f"{_leg_name(sample)}与 30 天期 25Δ {side}节点的隐含波动率变化方向相反。"
            if driver:
                detail.append(driver)
            return head, detail, evidence
        detail.append(impact["summary"])
    # 兼容直接按真实行情引用运行、未提供工作台参数的旧请求。旧式示例腿没有购沽和分区字段。
    if risk["source"] == "real" and any(
        leg.get("side") not in ("C", "P") or not leg.get("bucket") for leg in legs
    ) and not p.get("degraded"):
        evidence["匹配完整"] = False
        return (head + "的异常区域重合情况无法核实。",
                ["持仓记录缺少购沽方向或合约分区信息，无法逐腿核对市场异常。可用的净敞口见明细。"],
                evidence)
    if p.get("degraded") and not impact:
        missing = [str(i) for i, leg in enumerate(p["positions"], 1) if leg.get("degraded")]
        message = (
            f"第 {'、'.join(missing)} 项持仓缺少可用合约或有效观测。" if missing else "部分头寸缺少完整的风险依据。"
        )
        return head + "中有头寸缺少有效观测。", [message + "缺失数值没有按零计算。"], evidence
    if risk.get("simulation"):
        pnl = p.get("scenario_pnl")
        if pnl is None:
            if p.get("limitation"):
                detail.append("情景损益估算所需数据不完整。" + p["limitation"].rstrip("。") + "。")
            return head + "的情景损益无法评估。", detail, evidence
        if impact and any(l.get("iv_shock") and not l["links"] for l in legs):
            note = "模拟损益按全部持仓的场景冲击估算，未关联预警的合约也可能受到冲击。"
            detail[-1] += note
            evidence["损益范围"] = note
        display = limit_display(p.get("loss"), p.get("budget"), p.get("notice_at"))
        state = display["status"]
        head = {
            "已超过限额": "本次情景下组合损失压力较大，已超过模拟情景净损失限额。",
            "已达到限额": "本次情景下组合损失已达到模拟情景净损失限额。",
            "接近限额": "本次情景下组合损失已达到提示线，接近模拟情景净损失限额。",
            "未达提示线": ("本次情景下组合净损失未达提示线。" if pnl < 0
                         else "本次情景下组合未出现净损失。"),
            "无法评估": "本次情景缺少限额评估依据。",
        }[state]
        if risk["simulation"]["scenario"] == "S06" and not pnl:
            status = (impact or {}).get("status")
            head = {
                "linked": "持仓涉及敏感度集中区域，需关注标的价格变化对相关合约的影响。",
                "unlinked": "持仓未落在本次敏感度集中区域。",
            }.get(status, "本次情景改变了市场敏感度分布。")
        head += f"一阶模拟{'损失' if pnl < 0 else '收益' if pnl > 0 else '损益'}为 {abs(pnl):,.2f} 元。"
        if state != "无法评估":
            head += f"限额占用率为 {display['usage']}。"
        evidence["情景影响"] = "损失" if pnl < 0 else "收益" if pnl > 0 else "净影响为零"
        moved = sorted([l for l in legs if l.get("scenario_pnl")], key=lambda l: -abs(l["scenario_pnl"]))
        if moved:
            a = moved[0]
            side = "认购" if a["side"] == "C" else "认沽"
            effect = "损失" if a["scenario_pnl"] < 0 else "收益"
            head += (f"单项持仓{effect}最大的是行权价 {a['strike']:g} 元的{side}"
                     f"{'空头' if a['quantity'] < 0 else '多头'}。")
            detail.append(
                f"影响最大的是 {_leg_name(a)}，{'买入' if a['quantity'] > 0 else '卖出'} {abs(a['quantity'])} 张。"
                f"相对常态，该合约隐含波动率{delta(a['iv_shock'])}，一阶损益为 {a['scenario_pnl']:+,.2f} 元。"
            )
            pos = sum(max(0, l["scenario_pnl"]) for l in moved)
            neg = sum(min(0, l["scenario_pnl"]) for l in moved)
            if pos and neg:
                detail[-1] += f"有利头寸贡献 {pos:,.2f} 元，不利头寸合计损失 {abs(neg):,.2f} 元，两者部分抵销。"
                evidence["多空抵销"] = "有利头寸与不利头寸部分抵销"
            evidence["最大贡献合约冲击"] = delta(a["iv_shock"])
            evidence["首要贡献"] = ("认沽" if a["side"] == "P" else "认购") + (
                "空头" if a["quantity"] < 0 else "多头"
            )
        elif risk["simulation"]["scenario"] == "S06":
            detail.append(
                "本次情景只调整敏感度分布，隐含波动率不变，因此按 Vega 估算的损益为零。"
            )
        else:
            detail.append(
                "持仓合约的局部隐含波动率未发生有效变动。"
                if not any(l.get("iv_shock") for l in legs)
                else "各项持仓在本次波动率冲击下的一阶损益均为零。"
            )
        evidence["限额状态"] = state
        detail.append(
            f"模拟账户资金 {p['capital']:,.0f} 元，按资金的 {p['budget_rate']:.0%} 设定模拟情景净损失限额"
            f" {p['budget']:,.0f} 元，占用率达到 {p['notice_at']:.0%} 时提示。"
            "仅按局部波动率变化与 Vega 估算，不计标的价格、时间和高阶影响。"
        )
        return head, detail, evidence
    # 旧版真实市场证据尚无关联汇总。
    hit = [(k, l) for k in active for l in legs if hits(l, risk["features"][k], k)]
    evidence["异常位置重合"] = list(dict.fromkeys(FEATURE_NAMES[k] for k, _ in hit))
    if hit:
        key, a = hit[0]
        head += f"中有 {len({l['contract_id'] for _, l in hit})} 个合约涉及异常区域。"
        evidence["重合示例"] = _leg_name(a) + ("空头" if a["quantity"] < 0 else "多头")
        detail.append(
            f"{_leg_name(a)}涉及 {FEATURE_NAMES[key]}，组合{'卖出' if a['quantity'] < 0 else '买入'}了 {abs(a['quantity'])} 张。"
        )
        if a.get("previous_iv") is not None and a.get("base_iv") is not None:
            before, after = a["previous_iv"], a["base_iv"]
            text = f"这份合约的隐含波动率从上一交易日的 {iv(before)} 变为 {iv(after)}。"
            evidence["重合合约自身IV"] = delta(after - before)
            if key == "rr25_change":
                relation = _node_relation(a, risk["features"][key])
                evidence["合约与同侧标准节点变动方向"] = relation
                if relation == "反向":
                    side = "认沽" if a["side"] == "P" else "认购"
                    text += f"它与 30 天期 25Δ {side}节点的变化方向相反。"
                text += "标准化节点由多份合约插值得到，单份合约的变动按自身报价计算。"
            detail.append(text)
    elif not active:
        head += "本次无市场预警可供关联。"
    else:
        head += "中的持仓合约未与已识别的异常直接重合。"
    if p.get("vega"):
        detail.append(
            "组合净 Vega 为负，若各持仓合约的隐含波动率同幅上升，其他条件不变时组合价值会受到不利影响。"
            if p["vega"] < 0
            else "组合净 Vega 为正，若各持仓合约的隐含波动率同幅下降，其他条件不变时组合价值会受到不利影响。"
        )
    for g in ("vega", "gamma"):
        buckets = [b for b in p.get("buckets", []) if b.get(g + "_share")]
        if not buckets:
            continue
        peak = max(buckets, key=lambda b: b[g + "_share"])
        text = f"{region(peak['bucket'])}的合约贡献了组合绝对 {g.title()} 的 {peak[g + '_share']:.2%}。"
        detail.append(text)
        evidence[g + "贡献最高区域"] = region(peak["bucket"])
    return head, detail, evidence


def prepare_reading(risk, case, intent, skills):
    """将对外的解释依据与留在本地的逐笔证据分开，用户自由文本不进入解读调用。"""
    lead, market, active = _market(risk)
    book, book_detail, exposure = _book(risk, active)
    sim = risk.get("simulation")
    summary = "市场风险上，" + lead
    if exposure:
        summary += "\n\n持仓风险上，" + book
    follow = watch_items(risk)
    if not market:
        market = ["当前缺少完整的分级证据。可计算的指标逐项列于明细。"]
    body = {
        "summary": summary,
        "market": "\n".join(market),
        "portfolio": "\n".join(book_detail or [book]),
        "watch": "\n".join(follow),
    }
    mask = ["summary", "market"]
    if exposure and exposure.get("匹配完整") and (_impact(risk) or {}).get("status") != "unknown":
        mask.append("portfolio")
    fields = {
        FEATURE_NAMES[k]: {
            "等级": grade(f["level"]),
            "历史分位": percent(f.get("percentile")),
            "有效日": f.get("baseline_count"),
        }
        for k, f in risk["features"].items()
    }
    evidence = {
        "格式": "reading-v1",
        "来源": "独立模拟市场" if sim else "真实市场",
        "综合评级": grade(risk["alert_level"]),
        "市场结论": lead,
        "市场依据": market,
        "五项核对": fields,
        "组合": exposure or "未导入",
        "正文组织": "市场结论与持仓判断分别成段。只提供可由所给事实核验的增量解释，无依据的推测直接省略。",
        "解读重点": intent,
        "专业口径": skills,
        "需要字段": mask,
    }
    if sim:
        evidence["情景设定"] = sim.get("description")
    if risk.get("missing_indicators"):
        evidence["不参与评级"] = [FEATURE_NAMES[item["name"]] for item in risk["missing_indicators"]]
        evidence["解释边界"] = (
            "仅解读已定级指标。无效项的具体原因由程序在文末单列，不在正文补写或推断。"
            "不得将有效项未触发概括为市场平稳、所有指标正常或风险已排除。"
        )
    # 各段用同一份数字短语，同段优先去重，禁止拆出数字换主语。
    evidence["可引用短语"] = {"[评级]": grade(risk["alert_level"])}
    if active:
        top = active[0]
        evidence["可引用短语"]["[首项分位]"] = (
            FEATURE_NAMES[top] + "的历史分位为 " + percent(risk["features"][top]["percentile"])
        )
    loc = risk["features"]["rr25_change"].get("location") or {}
    if "previous_rr25" in loc and ("rr25_change" in active):
        for side, k in (("认购", "call_iv"), ("认沽", "put_iv")):
            evidence["可引用短语"][f"[{side}变化]"] = f"30 天期 25Δ {side}隐含波动率" + delta(
                loc[k] - loc["previous_" + k]
            )
    if exposure:
        evidence["可引用短语"]["[持仓]"] = "组合中的"
    return body, evidence


# 数字与对象作为整体留在本地。模型可复用下列专名及原样的证据短语，禁止把同一数字移到其他指标。
_TERMS = re.compile(
    r"RR25|50ETF|25Δ|25[ ]?Delta|一阶|二阶|第一步|第二步|一侧|一项|一端|两侧|两翼|两端|两者|两项|单一|进一步|一致|一起|同一|一并|一旦|另一|一个|一部分|一段|一笔|一腿|一次|一组|一份|一般",
    re.I,
)
_UNSUPPORTED = re.compile(
    r"必然|必将|将会|预计|明日|大概率|未来将|后市将|买入建议|建议(?:立即)?(?:买入|卖出|减仓|加仓|平仓|做多|做空)|"
    r"政策|央行|新闻|利空|利好|恐慌|投资者|资金流|避险需求|市场情绪|机构|庄家|交易意图|获利了结|"
    r"导致股价|价格将|风险为零|没有风险|绝对安全|已实现|实际亏损|已亏损|人民币|元钱|[￥¥$]|"
    r"提示词|作为模型|按要求|本地程序|我(?:们|将)|原始数据如下|证据摘要|[<>{}#\x00-\x08]|https?://|"
    r"综合等级|整体评级|综合预警|正式等级|综合评级|市场评级|[无未]预警|触发了?预警|历史新高|刷新纪录|百分之|千分之|"
    r"(?:关注|警告|危险|正常)级|[零〇三四五六七八九十百千万亿]级|风险解除|风险消失|安全无虞|"
    r"无(?:任何)?风险|没有(?:任何)?风险|不存在.{0,4}风险|风险全无|肯定|必定|操作建议|立即平仓|必须(?:减仓|加仓|平仓)|[\[\(]https?|[|*\x60\\]"
)
_DIRECTION = {
    "上升": "下降",
    "下降": "上升",
    "上行": "下降",
    "下行": "上升",
    "上涨": "下降",
    "下跌": "上升",
    "抬升": "下降",
    "回落": "上升",
    "走高": "下降",
    "走低": "上升",
    "升高": "下降",
    "降低": "上升",
}
_UNRATED_TERMS = {
    "iv_deviation": r"(?:IV|隐含波动率).{0,6}(?:历史偏离|偏离历史|稳健偏离)|稳健[ ]?Z",
    "rr25_change": r"RR25|偏斜|两翼差距|风险逆转",
    "term_spread": r"利差|期限结构|倒挂|远期升水",
    "curvature": r"曲率|局部(?:凸起|凹陷|下凹|隆起)",
    "concentration": r"截面集中|市场集中度|标准合约.{0,10}集中",
}


def unsupported_scope(text, risk):
    """新旧解读共用术语与参评边界校验，不改写已归档文本。"""
    if re.search(r"降级数据|数据降级|自调张数|解读降级|教学|预算", re.sub(r"\s+", "", text)):
        return True
    if not risk.get("missing_indicators"):
        return False
    if re.search(
        r"所有|各项|全部|全数|全体|全市场|全覆盖|五项|每项|每一项|均正常|均未触发|均未达|"
        r"(?:市场|整体|总体|风险|指标).{0,8}(?:平稳|正常|稳定|安全|可控|无虞|无异常|没有异常)|"
        r"无风险|没有风险|不存在.{0,4}风险|风险已排除|排除风险|未见异常|未发现异常|无需核查|无须核查|"
        r"数据完整|证据齐全|数据齐全|缺项|缺失|未参与评级|不参与评级|不可评|无法评|等级留空",
        text,
    ):
        return True
    return any(re.search(_UNRATED_TERMS[item["name"]], text, re.IGNORECASE) for item in risk["missing_indicators"])


_GREEK_SIGN = re.compile(
    r"净\s*(delta|gamma|vega)\s*(?:敞口)?\s*(?:也|仍|则|却)?(?:为|呈|偏|是|处于)?\s*([正负零])"
    r"|([正负])\s*(?:的)?净?\s*(delta|gamma|vega)",
    re.I,
)


_SUBJECT = re.compile(
    r"(?:其中|但|而|同时|本次|当前)?\s*"
    r"(?P<scope>全仓|整个组合|全组合|整体组合|组合整体|组合|整体|直接关联|区域关联|关联|相关|重合|命中|"
    r"[近远][月端期]|(?P<days>[1-9][0-9]{0,3})\s*天)"
    r"\s*(?:的)?(?:持仓|合约|头寸|部分|敞口)?(?:的)?\s*"
)


def _direction_group(scope, days, portfolio, impact):
    if scope in ("全仓", "整个组合", "全组合", "整体组合", "组合整体", "组合", "整体"):
        return portfolio
    if not impact or not impact["complete"]:
        return None
    if days:
        rows = [t for t in impact["terms"] if t["days"] == int(days)]
        return rows[0] if len(rows) == 1 else None
    if scope.startswith(("近", "远")):
        terms = impact["terms"]
        if len(terms) < 2:
            return None
        return terms[0] if scope.startswith("近") else terms[-1]
    key = {"直接关联": "direct", "区域关联": "regional"}.get(scope, "overall")
    return impact[key] if impact[key]["count"] else None


def _check_directions(text, risk):
    """每个方向须有明确主语。仅从随后数值检查的副本去掉已绑定的实际天数。"""
    portfolio = risk.get("portfolio") or {}
    impact = _impact(risk)
    checked = []
    for part in re.split(r"([。！？；，、,;\n])", text):
        start = 0
        for match in _GREEK_SIGN.finditer(part):
            subject = part[start:match.start()]
            spec = _SUBJECT.fullmatch(subject.strip())
            if spec is None:
                return None
            group = _direction_group(spec["scope"], spec["days"], portfolio, impact)
            greek = (match[1] or match[4]).lower()
            if not group or _sign(group.get(greek)) != (match[2] or match[3]):
                return None
            checked.append("该期限" if spec["days"] else subject)
            checked.append(match[0])
            start = match.end()
        checked.append(part[start:])
    return "".join(checked)


def _rejection(name, value, risk, case):
    if not isinstance(value, str):
        return "解读必须为文本"
    if re.search(
        r"尚不足以|不足以判断|难以据此|仅凭.{0,16}(?:无法|不能)|不能据此|无法据此|不能排除|"
        r"可能性仍|仍需关注(?:组合)?自身|需持续关注风险|定价层面|单侧重定价|市场担忧|担忧|"
        r"情绪|风险偏好|风险厌恶|下行保护需求|建议谨慎|仅供参考|仅作参考|免责|不构成投资建议|"
        r"未受影响|不受影响|整体安全|毫无影响|市场风险上|持仓风险上|【|】", value
    ):
        return "重复题头、推测动机或未提供具体证据的泛化表述"
    if re.search(r"限额|预算|超限|提示线|教学|"
                 r"(?:风险|影响|压力)(?:程度|水平)?(?:很|相对|较|偏|可|非常)?(?:低|小|大|高|轻微|严重|控|有限)|"
                 r"对冲充分|没有风险|安全无虞", value):
        return "该段包含未经核实的判断或重复了程序已给出的结论"
    if name == "portfolio" and (impact := _impact(risk)):
        if impact["status"] in ("unlinked", "no_alert", "unknown") and re.search(
            r"(?:合约|头寸|持仓|组合)(?:均|直接|已|参与了?|明确|与.{1,10}){0,3}(?:命中|重合|关联|参与计算|受到直接影响)", value
        ):
            return "缺少已核实的持仓关联"
        if impact["status"] == "linked" and re.search(r"未发现关联|均未参与|没有关联|均无关联|未与.{0,10}重合", value):
            return "与已核实的持仓关联冲突"
    if name == "summary" and re.search(r"持仓|组合|头寸|净敞口|空头|多头|预算|损益|盈亏", value):
        return "持仓解读应放在持仓段"
    if not re.search("[一-龥]", value) or _UNSUPPORTED.search(value):
        return "含无依据的结论、来源或不支持的表述"
    if unsupported_scope(value, risk):
        return "超出本次有效指标的解释范围"
    # 允许多句、有数字的专业名词和持仓解读。可核验的数值句统一由本地绑定到同一段。
    checked = _check_directions(value, risk)
    if checked is None:
        return "净敏感度方向不符"
    clean = _TERMS.sub("", checked.replace("前一日", "前日"))
    if re.search(
        r"\d|[%％]|[零〇壹贰叁肆伍陆柒捌玖拾一二三四五六七八九十百千万亿两]+[点成倍级元张年月日]|[“”]?[A-Z_]{3,}_[A-Z_]",
        clean,
    ):
        return "存在未绑定到证据的数值"
    sim = bool(risk.get("simulation"))
    p = risk.get("portfolio") or {}
    if re.search(r"真实(?:行情|市场|交易日)|实盘|实证", value) and sim:
        return "混用市场来源"
    if not sim and re.search("模拟(?:市场|行情|情景|场景)|仿真|冲击后|假设市场", value):
        return "混用模拟与真实市场口径"
    if re.search(
        r"实盘(?:头寸|持仓|组合)|真实(?:头寸|组合|持仓)|实际持仓(?:集中|占比)|实际亏|净赚|赚取|建议.{0,3}(清仓|调仓|卖出|买入)",
        value,
    ):
        return "持仓性质或建议超出证据"
    if re.search("未导入|没有持仓|空仓", value) and p.get("positions"):
        return "持仓状态不符"
    if re.search(r"持仓|组合|头寸|盈亏|损益|净敞口|预算|空头|多头", value) and not p.get("positions"):
        return "缺少模拟持仓"
    if re.search(r"保护腿|对冲腿|保险腿|兜底", value):
        return "未核实独立保护头寸"
    if re.search(r"历史(?:事件|对照)|案例|此前事件|代表日|相似事件|上次预警|同向事件|核查事项", value):
        return "历史检索结果与核查事项由程序单列"
    if not sim and re.search(r"亏损|净损失|盈利|获利|已[经]?(?:受损|损失|产生损益)", value):
        return "真实市场缺少盈亏依据"
    for clause in re.split(r"[。！？；\n]", value):
        # 平值期限利差和同期限两翼偏斜是不同的序列，不允许串用归因。
        if re.search(
            r"(?:近远月|期限结构|利差).{0,18}(?:来自|源于|主因|由于|受|由).{0,12}(?:两翼|偏斜|认购|认沽|25Δ|RR25)",
            clause,
        ):
            return "期限利差与偏斜归因混用"
        if re.search(
            r"RR25.{0,4}(?:日变化|日变动|变化量).{0,5}(?:为|是|等于).{0,4}认购(?:端)?(?:IV|波动率|隐含波动率)?(?:减|[-－])",
            clause,
            re.I,
        ):
            return "混用偏斜水平与日变化"
        if re.search(r"两翼变动绝对值|两侧变动绝对值|偏斜变化.{0,4}等于.{0,4}认沽端变动", clause):
            return "偏斜公式口径不符"
        greeks = set(re.findall(r"delta|gamma|vega", clause.lower().replace("25delta", "")))
        if len(greeks) > 1 and re.search("抵销|抵消|相抵|冲抵|对冲掉", clause):
            return "跨敏感度抵销依据不足"
        if re.search(r"(?:抵销|抵消|冲抵|相抵).{0,5}(?:净\s*)?(?:Delta|Vega|Gamma)", clause, re.I):
            return "抵销口径未核实"
    if sim and p.get("scenario_pnl") is not None:
        pnl = p["scenario_pnl"]
        if (
            pnl <= 0
            and re.search("组合.{0,6}(?:盈利|收益为正|净收益|获利)|净盈利|净获利|净损益为正", value)
            or pnl >= 0
            and re.search("组合.{0,6}(?:亏损|损失|净亏)|净亏损|净损益为负", value)
        ):
            return "模拟损益方向不符"
    f = risk["features"]
    level = risk["alert_level"]
    if level != 0 and re.search(
        "各项.{0,8}正常|市场.{0,6}平稳|整体.{0,4}正常|无需核查|无须核查|均未达|全部正常", value
    ):
        return "风险状态不符"
    if level is None and re.search(r"均正常|无异常|全部正常|未见异常|无可核验|未发现异常|均未触发", value):
        return "综合证据不足"
    if level and re.search(r"均正常|未见异常|无异常|无风险|未发现异常|没有异常", value):
        return "与已有单项预警冲突"
    if level == 0 and re.search("已触发|达到预警|突破阈值|高危|危险|发出警告|发出预警|触发警报", value):
        return "当日未触发预警"
    rr = f["rr25_change"]
    loc = rr.get("location") or {}
    if p.get("positions") and not sim and rr.get("level"):
        sample = _rr_leg(risk)
        if sample:
            relation = _node_relation(sample, rr)
            for sentence in re.split(r"[。！？；\n]", value):
                if not re.search("合约|持仓|卖出|买入|重合|这笔|该腿|自身", sentence):
                    continue
                if relation == "反向" and re.search(
                    r"方向.{0,10}同侧|同向|方向一致|同步(?:走|抬|回|下|上)|走势一致", sentence
                ):
                    return "合约与同侧节点方向相反"
                if relation == "同向" and re.search(r"方向相反|合约.{0,15}反向", sentence):
                    return "合约与同侧节点方向一致"
    # “净额为零并不代表完全对冲”是风险提示，不能作为对冲达成的断言处理。
    claims = re.sub(
        r"(?:不代表|不意味着|不等于|不能证明|不能说明|不足以证明)(?:组合|风险|持仓)?(?:已经|已)?"
        r"(?:完全|全面|充分)(?:抵[销消]|对冲)", "", value,
    )
    if re.search(r"缺乏(?:内部)?抵销|不存在抵销|抵[销消]率|完全抵[销消]|(?:已|充分|全面|完全)对冲", claims):
        return "抵销程度无法核实"
    if not loc and re.search(r"(?:偏斜|RR25).{0,6}(上升|下行|走强|扩大|收窄|上涨|下降)", value):
        return "缺少偏斜变化依据"
    if "previous_rr25" in loc:
        prev, now = loc["previous_rr25"], loc["current_rr25"]
        if (
            not (prev >= 0 > now)
            and re.search(r"(?:偏斜|RR25).{0,6}(?:转负|由正转负)", value, re.I)
            or not (prev <= 0 < now)
            and re.search(r"(?:偏斜|RR25).{0,6}(?:转正|由负转正)", value, re.I)
        ):
            return "偏斜符号变化不符"
        if (
            abs(now) < abs(prev)
            and re.search(r"(偏斜|两翼差距|两侧差距|RR25).{0,4}(扩大|拉大|走阔)", value, re.I)
        ) or (
            abs(now) > abs(prev)
            and re.search(r"(偏斜|两翼差距|两侧差距|RR25).{0,4}(收窄|缩小|缩窄)", value, re.I)
        ):
            return "偏斜幅度变化不符"
        for word, key in (("认沽", "put_iv"), ("认购", "call_iv"), ("RR25", "rr25")):
            diff = loc[key if key != "rr25" else "current_rr25"] - loc["previous_" + key]
            denied = "抬升|上升|走高|上涨|上行" if diff > 0 else "回落|下降|下跌|下行|走低"
            if diff and re.search(
                r"(?:并非|不是|并未|没有)"
                + word
                + r"(?:端|翼|侧|的|绝对水平|隐含波动率|IV|\s)*(?:"
                + denied
                + r")",
                value,
                re.I,
            ):
                return "与两翼实测变化方向不符"
            for verb, opposite in _DIRECTION.items():
                if re.search(
                    word
                    + r"(?:期权|翼|一侧|侧|端|的|隐含波动率|波动率|IV|\s|明显|显著|大幅|小幅|快速|略有|有所){0,9}"
                    + verb,
                    value,
                    re.I,
                ):
                    if diff == 0 or (diff > 0) == (opposite == "上升"):
                        return "与两翼实测变化方向不符"
        wrong = "认购" if rr["value"] < 0 else "认沽"
        if re.search(
            wrong + r"(?:端|侧|翼)?(?:的)?(?:隐含波动率)?相对(?:认购|认沽)?(?:端|侧|翼)?(?:走强|抬升|上升)", value
        ):
            return "相对强弱方向不符"
    return None


def assemble(risk, case, body, evidence, raw, failure=None):
    """解读只补充相应段落。单段失配时保留其本地核验内容，其他段各自独立。"""
    try:
        notes = json.loads(raw)
    except (TypeError, ValueError):
        notes = None
    if not isinstance(notes, dict):
        failure = failure or "解读格式不可用"
        notes = {}
    accepted = {}
    rejected = {}
    for name in evidence["需要字段"]:
        value = notes.get(name)
        if not isinstance(value, str):
            rejected[name] = "未取得文本" if failure else "字段缺失或非文本"
            continue
        text = "".join(line.strip() for line in value.splitlines())
        if not text or text in accepted.values() or text in body[name]:
            rejected[name] = "空白或重复"
            continue
        for token, phrase in evidence["可引用短语"].items():
            text = text.replace(phrase, token)
        rejected[name] = "引用或事实不符"
        if any(t not in evidence["可引用短语"] for t in re.findall(r"\[[^\]]+\]", text)):
            continue
        if re.search(r"(?:未达|低于|高于|超过|升至|降至|调至|不是|不属于|并非|没有|变为|改判).{0,6}\[", text):
            continue
        reason = _rejection(name, text, risk, case)
        if reason:
            rejected[name] = reason
        else:
            for token, phrase in evidence["可引用短语"].items():
                text = text.replace(token, phrase)
            accepted[name] = text
            rejected.pop(name)
    missing = [name for name in evidence["需要字段"] if name not in accepted]
    mode = "local" if not accepted else "mixed" if missing else "model"
    paragraphs = dict(body)
    for key, text in accepted.items():
        # 模型只能组织本段新增解读。固定事实、题头和跨段分隔始终由本地控制。
        base, sep, tail = paragraphs[key].partition("\n\n")
        seen = re.sub(r"\s+", "", body["summary"] + body[key])
        lines = [s for s in re.split(r"(?<=[。！？])", text) if s and re.sub(r"\s+", "", s) not in seen]
        extra = "".join(dict.fromkeys(lines))
        if extra:
            if key == "portfolio" and not extra.endswith(("。", "！", "？")):
                extra += "。"
            base = extra + base if key == "portfolio" else base + extra
        paragraphs[key] = base + sep + tail
    heading = _heading(risk)
    result = {
        "version": "reading-v2",
        "generation": mode,
        "heading": heading,
        "summary": paragraphs["summary"],
        "standalone_summary": heading + "\n\n" + paragraphs["summary"],
        "sections": [{"id": k, "title": title, "text": paragraphs[k]}
                     for k, title in TITLES.items() if paragraphs[k]],
        "model_sections": list(accepted),
        "fallback_sections": missing,
        "fallback_details": rejected,
        "fallback_reason": failure
        or (
            "模型解读均未通过校验，全部使用本地核验结果"
            if not accepted
            else "部分解读缺失或未通过事实校验"
            if missing
            else None
        ),
    }
    if note := limitations(risk):
        result["limitations"] = note
    return result
