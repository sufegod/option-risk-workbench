"""根据本次问题和本地证据生成可复核的专业解读，不让模型改写数值。"""
from riskapp.risk_archive import FEATURE_NAMES, POSITION_STATUS


def specialist_keys(specs):
    return [k for k in specs["comprehensive"].includes if specs[k].indicators]


def intent_choices(specs):
    choices = {k: specs[k].description for k in specialist_keys(specs)}
    return {**choices, "both": "明确要求曲面与持仓的联合分析",
            "comprehensive": "常规综合评估、生成报告或无特定专业方向"}


def requested_skills(specs, goal, choice=None):
    keys = specialist_keys(specs)
    if choice == "both":
        return keys
    if choice in keys:
        return [choice]
    if choice == "comprehensive":
        return []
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
        lines.append("缺少有效观测或历史依据，以下单项无法定级：" + "、".join(missing) + "。")
    return lines


def _portfolio(risk):
    ft = risk.get("features", {}).get("concentration") or {}
    peaks = (ft.get("location") or {}).get("peaks", {})
    port = risk.get("portfolio") or {}
    lines = ["以下区域按标准合约绝对敏感度统计，无法据此推断市场实际持仓。"]
    for greek, peak in peaks.items():
        lines.append(f"{greek.title()} 峰值占比 {_pct(peak['share'])}，位于 {peak['region']}。")
    if not peaks:
        lines.append("缺少有效峰值，无法判断集中区域。")
    lines.append(f"模拟组合 Gamma 为 {_show(port.get('gamma'))}，Vega 为 {_show(port.get('vega'))}。")
    if sim := risk.get("simulation"):
        lines.append(f'【模拟持仓】{sim["portfolio_name"]} · {POSITION_STATUS[port["status"]]}。'
                     + " ".join(port["reasons"]))
        drivers = {p["contract_id"]: p for p in port["positions"]}
        for cid in port["main_contributors"]:
            leg = drivers[cid]
            side = "认购" if leg["side"] == "C" else "认沽"
            lines.append(f'{leg["days"]} 天、行权价 {leg["strike"]} 元{side}（{leg["quantity"]} 张），'
                         f'局部 IV 变化 {leg["iv_shock"]*100:+.5f} 个百分点，模拟损益 {leg["scenario_pnl"]:+,.2f} 元。')
        if not port["main_contributors"] and port["scenario_pnl"] == 0:
            lines.append("持仓合约的局部波动率没有变化，本情景的一阶波动率损益为零。")
        if sim["degraded"]:
            lines.append("【降级数据】" + (port["limitation"] or "市场指标不完整，仅展示有依据的模拟持仓结果。"))
        return lines
    for item in port.get("positions", []):
        lines.append(f"{item['contract_id']} × {item['quantity']} 张，贡献 Gamma {_show(item.get('gamma'))}、"
                     f"Vega {_show(item.get('vega'))}。")
    lines.append(("按设定冲击估算的一阶情景损益为 " + _show(port["scenario_pnl"]) + " 元。")
                 if port.get("scenario_pnl") is not None else (port.get("limitation") or "情景损益缺少计算依据。"))
    return lines


def highlights(specs, skills, risk):
    result = []
    for key in skills:
        spec = specs[key]
        if key not in ("surface", "portfolio"):
            continue
        lines = _surface(risk.get("features", {})) if key == "surface" else _portfolio(risk)
        result.append({"skill": key, "title": spec.title, "text": "\n".join(lines)})
    return result
