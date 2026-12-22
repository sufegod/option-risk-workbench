"""组织市场和持仓的本地研判，筛选可交给模型解释的事实与允许引用的短语。"""
from math import isclose

from riskapp.analysis.portfolio_risk.impact import hits, opposing_terms, share_text
from riskapp.analysis.portfolio_risk.interpretation import references, sign as _sign
from riskapp.simulation.positions import limit_display

from .formatting import FEATURE_NAMES
from .evidence import (
    TITLES, _heading, _impact, _impact_evidence, _leg_name, _node_relation, _quality_label,
    _rr_leg, delta, grade, issue_names, iv, label, limitations, ordered, percent,
    quality_tags, region, watch_items,
)
from .generation import assemble
from .validation import unsupported_scope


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
                offset = "本次一阶损益相互抵销" if pnl == 0 else "两者部分抵销"
                detail[-1] += f"有利头寸贡献 {pos:,.2f} 元，不利头寸合计损失 {abs(neg):,.2f} 元，{offset}。"
                evidence["多空抵销"] = offset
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
    if "portfolio" in mask and (specs := references(risk)):
        evidence["持仓解读依据"] = specs
    return body, evidence
