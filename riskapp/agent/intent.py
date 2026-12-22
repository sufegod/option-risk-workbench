"""根据本次问题和本地证据生成可复核的专业解读，不让模型改写数值。"""
from riskapp.reports.formatting import FEATURE_NAMES, POSITION_STATUS


def specialist_keys(specs):
    return [k for k in specs["comprehensive"].includes if specs[k].keywords or specs[k].indicators]


def intent_choices(specs):
    choices = {k: specs[k].description for k in specialist_keys(specs)}
    return {**choices, "comprehensive": "常规综合评估、生成报告或无特定专业方向"}


def requested_skills(specs, goal, choice=None):
    keys = specialist_keys(specs)
    if choice is not None:
        selected = choice if isinstance(choice, list) else [choice]
        if choice == "both":  # 兼容旧版双方向识别结果
            selected = ["surface", "portfolio"]
        return [k for k in keys if k in selected]
    return [k for k in keys if any(word.casefold() in goal.casefold() for word in specs[k].keywords)]


def _show(value, factor=1, suffix=""):
    if not isinstance(value, (int, float)):
        return "缺失"
    return f"{value * factor:.5f}".rstrip("0").rstrip(".") + suffix


def _iv(value):
    return _show(value, 100, " 个 IV 百分点")


def _pct(value):
    return _show(value, 100, "%")


def _surface(features):
    iv = features.get("iv_deviation") or {}
    loc = iv.get("location") or {}
    side = {"call25": "25Δ 认购", "put25": "25Δ 认沽", "atm": "平值"}
    rr = features.get("rr25_change") or {}
    term = features.get("term_spread") or {}
    curve = features.get("curvature") or {}
    where = curve.get("location") or {}
    lines = []
    if iv.get("value") is not None:
        lines.append(f"IV 最大绝对偏离位于 {loc.get('tenor_days','未知')} 天"
                     f"{side.get(loc.get('node'),'节点')}，有符号稳健 Z 为 {_show(iv['value'])}。")
        if iv.get("excluded_nodes"):
            lines.append(f"IV 历史偏离仅覆盖 {iv['valid_grid_nodes']}/6 个标准节点，不推断未覆盖区域。")
    if rr.get("value") is not None:
        direction = "认购翼相对走强" if rr["value"] > 0 else "认沽翼相对走强" if rr["value"] < 0 else "两翼相对不变"
        lines.append(f"30 天 RR25 日变化为 {_iv(rr['value'])}，{direction}。")
    if term.get("value") is not None:
        basis = {"change": "利差日变化", "spread": "利差水平"}.get(term.get("ranking_basis"))
        shape = "近端倒挂" if term["value"] > 0 else "远期升水" if term["value"] < 0 else "期限平坦"
        lines.append(f"30 天减 60 天平值利差为 {_iv(term['value'])}（{shape}），日变化为 {_iv(term.get('change'))}。"
                     + (f"按{basis}定级，历史分位 {_pct(term.get('percentile'))}。" if basis else "暂无有效定级依据。"))
    if curve.get("value") is not None:
        direction = {"bump": "凸起", "dip": "下凹"}.get(curve.get("direction"), "偏离")
        lines.append(f"局部{direction}位于 {where.get('expiry','未知到期日')}、行权价 {_show(where.get('strike'))}，"
                     f"偏离幅度为 {_iv(curve['value'])}。")
    missing = [FEATURE_NAMES[k] for k, f in (("iv_deviation",iv),("rr25_change",rr),
                                             ("term_spread",term),("curvature",curve)) if f.get("level") is None]
    if missing:
        lines.append("、".join(missing) + "未参与综合评级。")
    return lines


def _greeks(risk):
    ft = risk.get("features", {}).get("concentration") or {}
    peaks = (ft.get("location") or {}).get("peaks", {})
    coverage = ft.get("coverage", {})
    lines = ["按标准合约绝对敏感度统计，无法据此推断市场实际持仓。"]
    if "valid_standard" in coverage:
        lines.append(f"有效标准合约 {coverage['valid_standard']} 个，排除调整合约 {coverage['adjusted_excluded']} 个。")
    for greek, peak in peaks.items():
        lines.append(f"{greek.title()} 峰值占比 {_pct(peak['share'])}，位于 {peak['region']}。")
    if not peaks:
        lines.append("缺少有效峰值，无法判断集中区域。")
    if ft.get("level") is not None and ft.get("percentile") is not None:
        lines.append(f"截面集中度历史分位 {_pct(ft['percentile'])}，单项为 {ft['level']} 级。")
    elif peaks:
        lines.append("缺少充分历史依据，截面集中度不可定级。")
    return lines


def _portfolio(risk):
    port = risk.get("portfolio") or {}
    impact = port.get("impact")
    facts = [impact["summary"], *impact["details"]] if impact else []
    if risk.get("simulation", {}).get("version") == "SIM-DESK-V2" and not port.get("positions"):
        return ["未导入模拟持仓。"]
    if risk.get("workbench"):
        if not port.get("id"):
            return ["未导入模拟持仓，本次无法判断组合风险。"]
        label = "【模拟持仓】" + ("【持仓数据不完整】" if port.get("degraded") else "")
        lines = [f"{label}{port['name']} · {port['status']}。"
                 f"已匹配 {port['mapped_count']}/{port['active_count']} 笔非零持仓。",
                 f"净 Delta {_show(port.get('delta'))}，净 Gamma {_show(port.get('gamma'))}，"
                 f"净 Vega {_show(port.get('vega'))}（接口原始单位）。"]
        if facts:
            lines.extend(facts)
        else:
            lines.extend(port.get("reasons", []))
            lines.extend(port.get("overlaps", []))
        if risk.get("scenario") and port.get("scenario_direction"):
            lines.append("【模拟叠加】" + port["scenario_direction"])
        if port.get("limitation"):
            lines.append(port["limitation"])
        return list(dict.fromkeys(lines))
    lines = [f"模拟组合 Gamma 为 {_show(port.get('gamma'))}，Vega 为 {_show(port.get('vega'))}。"]
    if sim := risk.get("simulation"):
        lines.extend(facts)
        if sim.get("version") == "SIM-DESK-V2" and (limit := port.get("limit_display")):
            lines.append(f'【模拟持仓】{sim["portfolio_name"]}，模拟情景净损失限额 {port["budget"]:,.2f} 元，'
                         f'限额占用率 {limit["usage"]}，{limit["status"]}。')
        else:
            lines.append(f'【模拟持仓】{sim["portfolio_name"]} · {POSITION_STATUS[port["status"]]}。'
                         + " ".join(port["reasons"]))
        drivers = {p["contract_id"]: p for p in port["positions"]}
        for cid in port["main_contributors"]:
            leg = drivers[cid]
            side = "认购" if leg["side"] == "C" else "认沽"
            lines.append(f'{leg["days"]} 天、行权价 {leg["strike"]} 元{side}（{leg["quantity"]} 张），'
                         f'局部 IV 变化 {leg["iv_shock"]*100:+.5f} 个百分点，情景损益估算 {leg["scenario_pnl"]:+,.2f} 元。')
        if not port["main_contributors"] and port["scenario_pnl"] == 0:
            lines.append("持仓合约的局部波动率没有变化，本情景的一阶波动率损益为零。")
        if sim["degraded"]:
            lines.append(port["limitation"] or "市场指标不完整，仅展示有依据的模拟持仓结果。")
        return lines
    for item in port.get("positions", []):
        lines.append(f"{item['contract_id']} × {item['quantity']} 张，贡献 Gamma {_show(item.get('gamma'))}、"
                     f"Vega {_show(item.get('vega'))}。")
    lines.append(("按设定冲击估算的一阶情景损益为 " + _show(port["scenario_pnl"]) + " 元。")
                 if port.get("scenario_pnl") is not None else (port.get("limitation") or "情景损益缺少计算依据。"))
    return lines


def _event_location(key, loc):
    if not loc:
        return ""
    if key == "curvature":
        return f"{loc.get('expiry','未知期限')}、行权价 {_show(loc.get('strike'))} 元"
    if key == "concentration":
        return (loc.get("greek", "").title() + " " + loc.get("region", "")).strip()
    if key == "iv_deviation":
        node = {"call25": "25Δ 认购", "put25": "25Δ 认沽", "atm": "平值"}.get(loc.get("node"), "")
        return f"{loc.get('tenor_days','未知')} 天{node}"
    return ""


def _case_review(risk, case):
    statuses = {"no_match": "已检索同源历史，未发现同指标同方向的相似事件。",
                "unavailable": "历史案例服务不可用，保留正式市场判断，无法据此推断缺少相似事件。",
                "no_alert": "当日无正式预警，跳过自动回溯。",
                "unevaluable": "正式市场等级缺少依据，跳过自动回溯。",
                "not_requested": "本任务未请求案例检索。"}
    label = "【模拟数据】" if risk.get("source") == "simulated" else ""
    if case["status"] != "matched":
        return [label + statuses.get(case["status"], case.get("reason", "状态待核对。"))]
    lines = [label + "回溯仅采用分析日之前、同一来源且触发指标方向一致的正式事件。"]
    for event in case["matches"]:
        key = event.get("indicator")
        current = risk["features"].get(key) or {}
        old, new = event.get("percentile"), current.get("percentile")
        if old is None or new is None:  # 早期工具可能只返回代表日。
            lines.append(f"代表日 {event['as_of']}，缺少可核对的分位差。")
            continue
        gap = round(new - old, 12)
        label = FEATURE_NAMES.get(key, key)
        diff = ("两次分位一致" if not gap else "本次" + ("高出 " if gap > 0 else "低于历史事件 ") +
                _show(abs(gap), 100, " 个百分点"))
        interval = (f"{event['start']} 至 {event['end']}，" if event.get("start") and event.get("end")
                    and event["start"] != event["end"] else "")
        direction = {"call_wing":"偏向认购翼", "put_wing":"偏向认沽翼", "high":"区域集中",
                     "above":"高于历史中位数", "below":"低于历史中位数", "bump":"局部凸起",
                     "dip":"局部下凹", "inverted":"近端倒挂", "slope_rise":"利差上升",
                     "slope_fall":"利差下降"}.get(event.get("direction"), "同向")
        text = (f"{interval}代表日 {event['as_of']} 的{label}与本次同向（{direction}），代表日市场为 {event['level']} 级，"
                f"本次为 {risk['alert_level']} 级。该指标历史分位分别为 {_pct(old)} 和 {_pct(new)}，{diff}。")
        then, now = _event_location(key, event.get("location")), _event_location(key, current.get("location"))
        if then and now:
            text += f"两次位置均为 {now}。" if then == now else f"代表日位于 {then}，本次位于 {now}。"
        lines.append(text)
    return lines


def highlights(specs, skills, risk, case=None):
    result = []
    for key in skills:
        spec = specs[key]
        if key in ("surface", "greeks"):
            explain = (lambda r: _surface(r.get("features", {}))) if key == "surface" else _greeks
            lines = explain(risk)
            if sc := risk.get("scenario"):
                if key == "greeks" and sc["id"] != "S06":
                    lines.append("【模拟叠加】仅改变 IV，冻结 Greeks，沿用原始截面集中度。")
                elif key == "surface" and sc["id"] == "S06":
                    lines.append("【模拟叠加】仅调整敏感度分布，曲面指标保持不变。")
                else:
                    lines.append("【模拟叠加】" + sc["name"])
                    lines.extend(explain(sc))
        elif key == "portfolio":
            lines = _portfolio(risk)
        elif key == "case_review" and case:
            # 新报告的案例只保留经 Case 工具核实的结构化结果，避免在专业解读中重复生成段落。
            if (risk.get("simulation", {}).get("version") == "SIM-DESK-V2"
                    or (risk.get("rule_version") in ("50etf-daily-v4", "50etf-daily-v5")
                        and risk.get("source") == "real" and not risk.get("scenario"))):
                continue
            lines = _case_review(risk, case)
        else:
            continue
        result.append({"skill": key, "title": spec.title, "text": "\n".join(lines)})
    return result
