"""风险报告的单一事实来源。数值与结论来自本次 Risk 和 Case，模型只组织核验过的证据。"""

import json
import re
from math import isclose

from riskapp.risk_archive import FEATURE_NAMES, POSITION_STATUS

TITLES = {"market": "市场风险分析", "portfolio": "持仓风险分析", "cases": "历史案例对照", "watch": "重点核查事项"}
LEVELS = ("0 级（无预警）", "1 级（关注）", "2 级（警告）", "3 级（危险）")
WATCH = {
    "rr25_change": "对照相邻交易日的认购与认沽报价，核查变动较大一侧的插值合约和相邻行权价。",
    "iv_deviation": "复核偏离最大的节点与相邻期限报价，判断异常是否集中在单一节点。",
    "term_spread": "分别核查近端与远端平值报价，区分当日利差水平与利差变化。",
    "curvature": "对照同一到期日左右相邻行权价的报价，确认局部偏离是否来自孤立观测。",
    "concentration": "检查峰值区域的标准合约覆盖和临近到期合约，区分截面集中与组合净敞口。",
}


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


def label(risk):
    sim = risk.get("simulation")
    p = risk.get("portfolio") or {}
    text = "【模拟市场】" if risk["source"] == "simulated" else "【真实市场】"
    if p.get("positions"):
        text += "【模拟持仓】"
    if (
        risk.get("quality_flags")
        or risk["alert_level"] is None
        or p.get("degraded")
        or (sim and sim.get("degraded"))
    ):
        text += "【降级数据】"
    return text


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


def ordered(risk):
    return sorted(
        risk["features"],
        key=lambda k: (
            -(risk["features"][k].get("level") or 0),
            -(risk["features"][k].get("percentile") or 0),
            list(FEATURE_NAMES).index(k),
        ),
    )


def _rank(key, f):
    n, q = f.get("baseline_count"), f.get("percentile")
    if not n or q is None:
        return ""
    below = round(n * q)
    stat = {
        "rr25_change": "日变化幅度",
        "iv_deviation": "偏离幅度",
        "curvature": "局部偏离幅度",
        "term_spread": "利差日变化幅度" if f.get("ranking_basis") == "change" else "倒挂程度",
        "concentration": "截面集中度（Gamma 和 Vega 峰值中的较高者）",
    }[key]
    if key == "term_spread" and f.get("ranking_basis") == "spread" and f["value"] <= 0:
        return "当日没有倒挂，水平分位按规则记为零。"
    return f"在此前 500 个交易日的 {n} 个有效观测中，有 {below} 个的{stat}低于本次水平（历史分位 {percent(q)}）。"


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
        brief = f"30 天期认购与认沽隐含波动率之差（RR25）较前一交易日{delta(v)}，{dominant}。"
        detail = (
            f"与 {loc['previous_day']} 相比，30 天期 25Δ 认购隐含波动率{delta(c)}，"
            f"认沽端{delta(p)}。两者之差从 {prev * 100:+.2f} 变为 {now * 100:+.2f} 个百分点。"
        )
        if now * v < 0 and abs(prev) > abs(now):
            detail += "两侧差距虽在缩小，" + ("认购端仍低于认沽端。" if now < 0 else "认沽端仍低于认购端。")
        return brief, detail
    if key == "term_spread":
        basis = "利差日变化幅度" if f.get("ranking_basis") == "change" else "倒挂水平"
        shape = "高于" if v > 0 else "低于" if v < 0 else "等于"
        gap = f" {abs(v) * 100:.2f} 个百分点" if v else ""
        if 0 < abs(v) < 0.00005:
            gap = "不足 0.01 个百分点"
        change = f"较前一交易日{delta(f['change'])}" if f.get("change") is not None else "缺少相邻日变化"
        return (
            f"30 天平值隐含波动率{shape} 60 天水平{gap}。",
            f"以近端减远端计算，利差{change}。本次按{basis}定级。",
        )
    if key == "iv_deviation" and "median" in loc:
        node = {"atm": "平值", "call25": "25Δ 认购", "put25": "25Δ 认沽"}[loc["node"]]
        return (
            f"偏离最大的节点为 {loc['tenor_days']} 天期{node}，隐含波动率为 {iv(loc['iv'])}。",
            f"该节点此前 60 个交易日的有效样本中位数为 {iv(loc['median'])}，"
            f"当日{'高于' if v >= 0 else '低于'}中位数 {abs(v):.2f} 个稳健标准差。",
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
        return texts[0], "".join(texts[1:]) + "这里统计标准合约的敏感度分布，无法据此推断市场实际头寸。"
    return FEATURE_NAMES[key] + f"为 {grade(f['level'])}。", ""


def _market(risk):
    level, feats = risk["alert_level"], risk["features"]
    active = [k for k in ordered(risk) if feats[k].get("level")]

    def names(keys):
        return "、".join(FEATURE_NAMES[k] for k in keys)

    if level is None:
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
            f"综合预警为 {grade(level)}，"
            + ("并列主因是 " if len(risk["triggers"]) > 1 else "主因是 ")
            + names(risk["triggers"])
            + "。"
        )
        others = [f"{FEATURE_NAMES[k]}为 {feats[k]['level']} 级" for k in active if k not in risk["triggers"]]
        if others:
            lead += "另外，" + "，".join(others) + "。"
    else:
        lead = "综合评级为 0 级（无预警），五项指标均未达到关注线。"
    blocks = []
    for idx, key in enumerate(active or (ordered(risk)[:1] if level == 0 else [])):
        f = feats[key]
        short, detail = _driver(key, f)
        if not active:
            lead += f"最接近关注线的是{FEATURE_NAMES[key]}，历史分位为 {percent(f['percentile'])}。"
            blocks.append(short + detail)
        elif idx == 0:
            lead += short
            if f.get("percentile") is not None:
                lead += f"{FEATURE_NAMES[key]}的历史分位为 {percent(f['percentile'])}，达到 {f['level']} 级阈值（{(0.9, 0.95, 0.99)[f['level'] - 1]:.0%}）。"
            blocks.append(detail + _rank(key, f))
        else:
            blocks.append(short + detail + _rank(key, f))
    return lead, blocks, active


def _leg_name(leg):
    return (
        f"{leg['expiry']} 到期、行权价 {leg['strike']:g} 元的"
        + ("认沽" if leg["side"] == "P" else "认购")
        + "期权"
    )


def _hits(leg, feat, key):
    loc = feat.get("location") or {}
    if key == "concentration":
        return any(
            leg["bucket"] == peak["region"] and peak["share"] == feat["value"]
            for peak in loc.get("peaks", {}).values()
        )
    contracts = (
        loc.get("put_contracts", []) + loc.get("call_contracts", [])
        if key == "rr25_change"
        else loc.get("contracts", [])[1:2]
        if key == "curvature"
        else loc.get("contracts", [])
    )
    return leg.get("contract_id") in contracts


def _node_relation(leg, feature):
    """同一份合约的前后报价，与同侧 30 天标准化节点独立比较。"""
    loc = feature.get("location") or {}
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


def _book(risk, active):
    p = risk.get("portfolio") or {}
    legs = [l for l in p.get("positions", []) if l.get("quantity")]
    if not legs:
        return "未导入模拟持仓，本次不判断组合风险。", [], {}
    head = f"【模拟持仓】{p.get('id', '')}「{p.get('name') or '示例组合'}」"
    evidence = {"组合状态": p.get("status"), "匹配完整": not p.get("degraded")}
    for key in ("delta", "gamma", "vega"):
        value = p.get(key)
        evidence["净" + key.title()] = (
            "未知" if value is None else "正" if value > 0 else "负" if value < 0 else "零"
        )
    if p.get("degraded"):
        missing = [str(i) for i, leg in enumerate(p["positions"], 1) if leg.get("degraded")]
        message = (
            f"第 {'、'.join(missing)} 腿缺少可用合约或有效观测。" if missing else "部分头寸缺少完整的风险依据。"
        )
        return head + "的证据不完整，不能据此判断整个组合的风险。", [message + "缺失数值没有按零计算。"], evidence
    detail = []
    if risk.get("simulation"):
        pnl = p.get("scenario_pnl")
        if pnl is None:
            return head + "的情景损益无法评估。", detail, evidence
        state = POSITION_STATUS[p["status"]]
        head += f"的一阶模拟{'损失' if pnl < 0 else '收益' if pnl > 0 else '损益'}为 {abs(pnl):,.2f} 元，教学预算状态为{state}。"
        evidence["情景影响"] = "损失" if pnl < 0 else "收益" if pnl > 0 else "净影响为零"
        moved = sorted([l for l in legs if l.get("scenario_pnl")], key=lambda l: -abs(l["scenario_pnl"]))
        if moved:
            a = moved[0]
            detail.append(
                f"影响最大的是{_leg_name(a)}，{'买入' if a['quantity'] > 0 else '卖出'} {abs(a['quantity'])} 张。"
                f"相对常态，该合约隐含波动率{delta(a['iv_shock'])}，一阶损益为 {a['scenario_pnl']:+,.2f} 元。"
            )
            pos = sum(max(0, l["scenario_pnl"]) for l in moved)
            neg = sum(min(0, l["scenario_pnl"]) for l in moved)
            if pos and neg:
                detail.append(f"有利头寸贡献 {pos:,.2f} 元，不利头寸合计损失 {abs(neg):,.2f} 元，两者部分抵销。")
                evidence["多空抵销"] = "有利头寸与不利头寸部分抵销"
            evidence["最大贡献合约冲击"] = delta(a["iv_shock"])
            evidence["首要贡献"] = ("认沽" if a["side"] == "P" else "认购") + (
                "空头" if a["quantity"] < 0 else "多头"
            )
        else:
            detail.append(
                "持仓合约的局部隐含波动率未发生有效变动。"
                if not any(l.get("iv_shock") for l in legs)
                else "各腿在本次波动率冲击下没有产生非零的一阶损益。"
            )
        if risk["simulation"]["scenario"] == "S06" and pnl == 0:
            detail.append(
                "这个场景只改变敏感度分布，隐含波动率不变，因此一阶波动率损益为零。仍需单独核查 Gamma 敞口。"
            )
        evidence["预算状态"] = state
        detail.append(
            f"模拟损失预算为 {p['budget']:,.2f} 元，使用率 {p['usage']:.2%}。达到 {p['notice_at']:.0%} 提示，达到 100% 超限。"
            "仅按局部波动率变化与 Vega 估算，不计标的价格、时间和高阶影响。"
        )
        return head, detail, evidence
    hit = [(k, l) for k in active for l in legs if _hits(l, risk["features"][k], k)]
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
                text += "标准化节点由多份合约插值得到，不能用偏斜变化直接估算这份合约的损益。"
            detail.append(text)
    elif not active:
        head += "没有可对照的已触发指标，仍需单独检查组合敞口。"
    else:
        head += "未与已识别的异常直接重合，仍需核对自身敞口。"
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
        group = [l for l in legs if l.get("bucket") == peak["bucket"]]
        gross = sum(abs(l[g]) for l in group)
        relief = (1 - abs(peak[g]) / gross) if gross else 0
        text = f"{region(peak['bucket'])}的合约贡献了组合绝对 {g.title()} 的 {peak[g + '_share']:.2%}。"
        if relief > 1e-8:
            text += f"同区多空头寸抵销了该区绝对 {g.title()} 总量的 {relief:.1%}。"
            evidence[g + "峰值区内部抵销"] = f"{relief:.1%}"
        detail.append(text)
        evidence[g + "贡献最高区域"] = region(peak["bucket"])
    detail.append("真实报价的 Vega 冲击单位尚未核准，本次不估算人民币损益或金额限额。")
    return head, detail, evidence


def _compare(risk, case):
    if risk.get("simulation"):
        return ["独立模拟场景不自动匹配真实案例。主动浏览的真实事件仅供参考。"]
    if case["status"] != "matched":
        return [
            {
                "no_alert": "当日无预警，未启动自动回溯。",
                "unevaluable": "缺少综合等级，未启动自动回溯。",
                "unavailable": "案例服务暂不可用，不能据此判断历史上没有类似事件。",
                "no_match": "此前 90 个交易日内未找到主因和方向均一致的预警事件。",
                "not_requested": "本次独立报告未请求自动回溯。",
            }.get(case["status"], "未取得可核验的案例。")
        ]
    from riskapp.analysis_focus import _event_location

    result = []
    for item in case.get("matches", []):
        k = item["indicator"]
        f = risk["features"][k]
        typ = "日变化幅度" if k == "rr25_change" else "强度"
        at = item["as_of"]
        if item.get("start") and item.get("end") and item["start"] != item["end"]:
            at = f"{item['start']} 至 {item['end']} 这一连续事件中，代表日 {at}"
        gap = f["percentile"] - item["percentile"]
        comp = "相同" if abs(gap) < 1e-10 else ("更高" if gap > 0 else "更低")
        extra = ""
        if k == "rr25_change":
            extra = f"当时 RR25 {delta(item['value'])}，本次{delta(f['value'])}。"
        then, now = (
            region(_event_location(k, item.get("location"))),
            region(_event_location(k, f.get("location"))),
        )
        if k == "curvature" and then and now:
            then, now = (_leg_name(x) for x in (item["location"], f["location"]))
        if then and now:
            extra += f"两次均对应{now}。" if then == now else f"当时对应{then}，本次对应{now}。"
        result.append(
            f"{at} 的 {FEATURE_NAMES[k]}异动与本次同向，当时市场为 {grade(item['level'])}。"
            + extra
            + f"该项{typ}的历史分位当时为 {percent(item['percentile'])}，本次为 {percent(f['percentile'])}，"
            + ("两次分位相同。" if comp == "相同" else f"本次{comp}。")
        )
    result.append("对照依据仅限于相同指标和方向，不能据此推断两次的市场成因或后续走势相同。")
    return result


def prepare_reading(risk, case, intent, skills):
    """将对外的解释依据与留在本地的逐笔证据分开，用户自由文本不进入解读调用。"""
    lead, market, active = _market(risk)
    book, book_detail, exposure = _book(risk, active)
    summary = label(risk)
    sim = risk.get("simulation")
    if sim:
        summary += f"{sim['scenario']} {sim['scenario_name']}（{sim['strength_label']}）。"
    else:
        summary += f"{risk['as_of']}，"
    summary += "50ETF 期权" + lead
    if exposure:
        summary += book.removeprefix("【模拟持仓】")
    matches = _compare(risk, case)
    keys = active or ordered(risk)[:1]
    follow = [WATCH[k] for k in keys[:2]]
    if risk["alert_level"] is None:
        follow.insert(0, "优先核对缺失指标的原始报价和历史覆盖，补齐后再评估综合等级。")
    if exposure.get("匹配完整") is False:
        follow.append("逐腿核对合约匹配和乘数，不能将不可计算的敞口视为零。")
    if sim and exposure:
        follow.append("对照常态与当前场景，检查受冲击合约的多空抵销和预算使用率。")
    if not market:
        market = ["当前缺少完整的分级证据。可计算的指标逐项列于明细。"]
    if exposure:
        adjusted = (sim or risk.get("workbench") or {}).get("quantities") is not None
        setting = "本次采用自调张数。" if adjusted else "本次采用预设张数。"
        if book_detail:
            book_detail[0] = setting + book_detail[0]
        else:
            book_detail = [setting + book]
    body = {
        "summary": summary,
        "market": "\n".join(market),
        "portfolio": "\n".join(book_detail or [book]),
        "cases": "\n".join(matches),
        "watch": "".join(follow),
    }
    mask = ["summary", "market", "watch"]
    if exposure and exposure.get("匹配完整"):
        mask.append("portfolio")
    if case["status"] == "matched":
        mask.append("cases")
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
        "案例": matches,
        "核查范围": follow,
        "解读重点": intent,
        "专业口径": skills,
        "需要字段": mask,
    }
    if sim:
        evidence["情景设定"] = sim.get("description")
    # 各段用同一份数字短语，同段优先去重，禁止拆出数字换主语。
    evidence["可引用短语"] = {"[评级]": grade(risk["alert_level"])}
    if active:
        top = active[0]
        evidence["可引用短语"]["[首项分位]"] = (
            FEATURE_NAMES[top] + "的历史分位为 " + percent(risk["features"][top]["percentile"])
        )
    loc = risk["features"]["rr25_change"].get("location") or {}
    if "previous_rr25" in loc and ("rr25_change" in keys):
        for side, k in (("认购", "call_iv"), ("认沽", "put_iv")):
            evidence["可引用短语"][f"[{side}变化]"] = f"30 天期 25Δ {side}隐含波动率" + delta(
                loc[k] - loc["previous_" + k]
            )
    if exposure:
        evidence["可引用短语"]["[持仓]"] = "【模拟持仓】"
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


def _rejection(name, value, risk, case):
    if not isinstance(value, str) or not re.search("[一-龥]", value) or _UNSUPPORTED.search(value):
        return "含无依据的结论、来源或不支持的表述"
    # 允许多句、有数字的专业名词和持仓解读。可核验的数值句统一由本地绑定到同一段。
    clean = _TERMS.sub("", value.replace("前一日", "前日"))
    if re.search(
        r"\d|[%％]|[零〇壹贰叁肆伍陆柒捌玖拾一二三四五六七八九十百千万亿两]+[点成倍级元张年月日]|[“”]?[A-Z_]{3,}_[A-Z_]",
        clean,
    ):
        return "存在未绑定到证据的数值"
    sim = bool(risk.get("simulation"))
    p = risk.get("portfolio") or {}
    if re.search(r"真实(?:行情|市场|交易日)|实盘|实证", value) and sim:
        return "混用市场来源"
    if not sim and re.search("模拟(?:市场|行情|情景|场景)|仿真|冲击后|假设市场|教学预算|超限", value):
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
    if name == "cases" and case["status"] != "matched":
        return "案例状态不符"
    if case["status"] != "matched" and re.search("上次|历史案例|此前事件|代表日|相似事件", value):
        return "缺少匹配案例"
    if case["status"] == "matched" and re.search(
        r"从未|首次出现|史无前例|没有先例|(?:无|没有|未找到|未命中|找不到).{0,6}(?:案例|匹配|相似|类似)", value
    ):
        return "与已匹配事件冲突"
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
            or p.get("status") != "breach"
            and re.search("超限|突破预算", value)
            or p.get("status") == "breach"
            and re.search("未超|未达预算|预算(?:正常|充足)|预算内|没有超", value)
        ):
            return "模拟损益或预算状态不符"
    for g in ("delta", "gamma", "vega"):
        both = re.findall(
            r"(?:净\s*" + g + r"\s*(?:敞口)?(?:为|呈|偏|是|处于)?\s*([正负])|([正负])\s*(?:的)?净?\s*" + g + r")",
            value,
            re.I,
        )
        for a, b in both:
            if p.get(g) is None or p[g] * (1 if (a or b) == "正" else -1) <= 0:
                return "净敏感度方向不符"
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
        sample = next(
            (leg for leg in p["positions"] if leg.get("quantity") and _hits(leg, rr, "rr25_change")), None
        )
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
    if re.search(r"缺乏(?:内部)?抵销|不存在抵销|完全抵销|充分对冲|全面对冲", value):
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
        text = value.strip()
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
        if key == "watch":
            paragraphs[key] = text
        else:
            paragraphs[key] += "\n" + text
    return {
        "version": "reading-v1",
        "generation": mode,
        "summary": paragraphs["summary"],
        "sections": [{"id": k, "title": title, "text": paragraphs[k]} for k, title in TITLES.items()],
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
