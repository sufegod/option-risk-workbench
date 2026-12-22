"""工作台归档的中文对照说明。直接投影已校验的量化结果，不二次分级。"""


def label(risk):
    desk = risk["workbench"]
    parts = []
    if desk["portfolio"]:
        parts.append("【模拟持仓】")
    if desk["scenario"]:
        parts.append("【模拟叠加】")
    if (risk.get("quality_flags") or risk.get("alert_level") is None
            or risk["portfolio"].get("degraded") or (risk.get("scenario") or {}).get("degraded")):
        parts.append("【降级数据】")
    return "".join(parts)


def number(n, digits=3):
    if n is None:
        return "缺失"
    return f"{n:,.{digits}f}".rstrip("0").rstrip(".") if digits else f"{n:,.0f}"


def place(key, ft):
    from riskapp.analysis.cases.index import DIRECTIONS
    loc = ft.get("location") or {}
    feature = DIRECTIONS.get(ft.get("direction"), "")
    if not loc:
        return "位置不可用"
    if key == "curvature":
        where = f'{loc["expiry"]} 到期，{"认沽" if loc["side"] == "P" else "认购"}行权价 {loc["strike"]} 元'
    elif key == "iv_deviation":
        node = {"atm": "平值", "put25": "25Δ 认沽", "call25": "25Δ 认购"}.get(loc["node"], loc["node"])
        where = f'{loc["tenor_days"]} 天 {node}'
    elif key == "rr25_change":
        where = f'{loc["tenor_days"]} 天认购与认沽翼'
    elif key == "term_spread":
        where = f'{loc["short_days"]} 天与 {loc["long_days"]} 天'
    else:
        where = f'{loc.get("greek", "").title()} · {loc.get("region", "")}'
    return "，".join(s for s in (where, feature) if s)


def _grade(value):
    return "不可评级" if value is None else f"{value} 级"


def _mark(feature):
    rank = feature["percentile"]
    rank_text = f"（{rank:.2%}）" if rank is not None else ""
    return _grade(feature["level"]) + rank_text


def _bullet(lines, texts):
    if isinstance(texts, str):
        texts = [texts]
    lines.extend("- " + t for t in texts or [] if t)


def desk_detail(doc, names, strength_names):
    p, choice, scenario = doc["portfolio"], doc["workbench"], doc["scenario"]
    lines = ["## 工作台输入", "", f'真实行情引用 `{choice["base_data_id"]}`。'
             f' 输入规则 `{choice["version"]}`。市场正式等级只由真实行情决定。', ""]
    if scenario:
        lines.extend(["## 【模拟叠加】市场风险对照", "",
                      f'{scenario["id"]} {scenario["name"]} · {strength_names[choice["strength"]]}。'
                      f' 真实市场 {_grade(doc["alert_level"])}，情景推演 {_grade(scenario["alert_level"])}。',
                      scenario["description"], scenario["assumption"],
                      f'受冲击合约 {scenario["affected_count"]} 个。情景引用 `{scenario["branch_id"]}`。',
                      "情景主触发项为 " + ("、".join(names[k] for k in scenario["triggers"]) or
                                         ("不可评级" if scenario["alert_level"] is None else "无")) + "。",
                      "", "| 指标 | 真实等级及分位 | 情景等级及分位 | 情景位置与方向 |",
                      "| --- | --- | --- | --- |"])
        for key, title in names.items():
            actual, whatif = doc["features"][key], scenario["features"][key]
            lines.append(f'| {title} | {_mark(actual)} | {_mark(whatif)} | {place(key, whatif)} |')
        lines.append("")
        _bullet(lines, scenario["changes"])
        if scenario.get("quality_flags"):
            lines.append("【降级数据】情景证据缺口 " + "、".join(scenario["quality_flags"]) + "。")
        lines += ["", "情景只作用于所选交易日的副本，沿用截至此前交易日的基线。自动检索仅依据真实市场预警。", ""]
    else:
        lines.extend(["当日未叠加模拟冲击。", ""])
    if not choice["portfolio"]:
        lines += ["## 持仓风险", "", "未导入模拟持仓，未评估组合风险。"]
        return lines
    edited = "自定义张数" if choice["quantities"] is not None else "预设张数"
    lines += ["## 【模拟持仓】按日匹配与风险", "",
              f'{p["id"]} {p["name"]} · {edited}。已匹配 {p["mapped_count"]} / {p["active_count"]} 笔有效持仓。',
              p["assumption"], f'**{p["status"]}**',
              f'组合净 Delta {number(p["delta"])}，Gamma {number(p["gamma"])}，Vega {number(p["vega"])}（接口原始口径）。']
    _bullet(lines, p["reasons"])
    _bullet(lines, p.get("overlaps"))
    _bullet(lines, p.get("mapping_notes"))
    if p.get("scenario_direction"):
        lines.append("情景影响 · " + p["scenario_direction"])
    if p.get("limitation"):
        lines.append(p["limitation"])
    lines += ["", "Vega 沿用行情原始单位，冲击步长尚未核准，不折算人民币损益。", "",
              "### 逐合约持仓明细", "",
              "| 模板天数 / K÷S | 合约及类型 | 期限 / 行权价 | 张数 | 乘数 | Delta | Gamma | Vega | IV 冲击（百分点） |",
              "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for r in p["positions"]:
        title = (r.get("contract_id") or ("未匹配" if r["quantity"] else "已移除"))
        side = "认沽" if r["side"] == "P" else "认购"
        shock = r.get("iv_shock")
        change = number(shock * 100, 5) if scenario and shock is not None else "—"
        lines.append(f'| {r["target_days"]} 天 / {number(r["target_ratio"])} | {title} {side} | '
                     f'{r.get("days") or "—"} 天 / {number(r.get("strike"))} | {r["quantity"]} | '
                     f'{number(r.get("multiplier"))} | {number(r.get("delta"))} | '
                     f'{number(r.get("gamma"))} | {number(r.get("vega"))} | {change} |')
    if p["buckets"]:
        lines += ["", "### 模拟持仓分区贡献", "",
                  "| 区域 | 净 Delta | 净 Gamma | 绝对 Gamma 占比 | 净 Vega | 绝对 Vega 占比 |",
                  "| --- | ---: | ---: | ---: | ---: | ---: |"]
        for b in p["buckets"]:
            shares = [f"{b[k]:.2%}" if b.get(k) is not None else "缺失" for k in ("gamma_share", "vega_share")]
            lines.append(f'| {b["bucket"]} | {number(b["delta"])} | {number(b["gamma"])} | {shares[0]} | '
                         f'{number(b["vega"])} | {shares[1]} |')
    return lines
