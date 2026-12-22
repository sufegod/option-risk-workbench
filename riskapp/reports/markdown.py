"""从同一报告对象生成阅读版及审计附录，不触发模型或重新定级。"""

from riskapp.reports.details import place
from riskapp.analysis.portfolio_risk.impact import share_text
from riskapp.reports.interpretation import TITLES, grade, label, issue_names, ordered, percent, region
from riskapp.reports.formatting import CASE_NAMES, FEATURE_NAMES, V1_TITLES, display, model_identity, skill_records


def _metric(k, f):
    v = f["value"]
    if v is None:
        return "缺失"
    if k == "concentration":
        return f"{v:.2%}"
    if k == "iv_deviation":
        return f"{v:+.2f} 个稳健标准差"
    if k == "curvature":
        return f"偏离幅度 {abs(v) * 100:.2f} 个百分点"
    if k == "term_spread":
        v = f["change"] if f.get("ranking_basis") == "change" else v
        return ("日变化" if f.get("ranking_basis") == "change" else "利差水平") + f" {v * 100:+.2f} 个百分点"
    return f"{v * 100:+.2f} 个百分点"


def _num(v):
    return "—" if v is None else f"{v:,.2f}"


def _impact_tables(portfolio):
    impact = portfolio["impact"]
    rows = []
    if impact["by_feature"]:
        rows += ["", "#### 异常关联敞口", "",
                 "张数按绝对值合计。占比为相关持仓的绝对敞口之和除以组合对应绝对敞口之和。"
                 "同一合约可关联多个指标，合计只计一次。占比不表示损失比例。",
                 "", "| 指标与依据 | 范围 | 合约数 | 张数 | 净 Vega | 绝对 Vega 占比 | 净 Gamma | 绝对 Gamma 占比 |",
                 "|---|---|---:|---:|---:|---:|---:|---:|"]
        for f in [*impact["by_feature"], impact["overall"]]:
            if "key" in f:
                name = f"{f['name']} {f['level']} 级 · {f['basis']}"
                kind = "区域关联" if f["kind"] == "regional" else "直接关联"
            else:
                name, kind = "合计（去重）", "已核实关联"
            if not f["count"]:
                status = "未发现关联" if impact["complete"] else "证据不足"
                rows.append(f"| {name} | {status} | — | — | — | — | — | — |")
                continue
            rows.append(f"| {name} | {kind} | {f['count']} | {f['quantity']} | {_num(f['vega'])} | "
                        f"{share_text(f['vega_share'])} | {_num(f['gamma'])} | {share_text(f['gamma_share'])} |")
    if impact["show_terms"]:
        rows += ["", "#### 全仓分期限敞口", "", "| 实际到期日 | 剩余天数 | 合约数 | 净 Vega | 净 Gamma |",
                 "|---|---:|---:|---:|---:|"]
        for t in impact["terms"]:
            rows.append(f"| {t['expiry']} | {t['days']} | {t['count']} | {_num(t['vega'])} | {_num(t['gamma'])} |")
    return rows


def _leg_evidence(leg, impact):
    if not leg["quantity"]:
        return "已移除 | — | — | —"
    matches = "、".join(link["name"] + " · " + link["basis"] for link in leg["links"])
    if not matches:
        matches = ("证据不足" if not leg.get("contract_id") or impact["status"] == "unknown"
                   else "无预警" if impact["status"] == "no_alert" else "未发现关联")
    change = leg["iv_change"]
    iv_text = "—" if change is None else f"{change * 100:+.4f}"
    return f"{matches} | {iv_text} | {share_text(leg['vega_share'])} | {share_text(leg['gamma_share'])}"


def _case_table(doc):
    """案例与历史事件共用已核验的分位距离，不从显示过的百分数字符串反算。"""
    from riskapp.analysis.cases.index import DIRECTIONS

    case = doc["case"]
    if case["status"] != "matched":
        if doc.get("simulation") and case["status"] == "not_requested":
            return ["模拟市场不检索真实历史案例。"]
        return [CASE_NAMES.get(case["status"], "未检索")]
    rows = [
        "| 事件区间 | 代表日 | 预警指标 | 方向 | 代表日市场等级 | 代表日分位 | 本次分位 | 分位差（绝对值，百分点） |",
        "|---|---|---|---|---:|---:|---:|---:|",
    ]
    for item in case["matches"]:
        day, key = item["as_of"], item["indicator"]
        start, end = item.get("start") or day, item.get("end") or day
        interval = start if start == end else f"{start} 至 {end}"
        current = doc["features"][key].get("percentile")
        previous, distance = item.get("percentile"), item.get("distance")
        if distance is None and previous is not None and current is not None:
            distance = abs(previous - current)
        gap = "—" if distance is None else "不足 0.01" if 0 < distance < 0.00005 else f"{distance * 100:.2f}"
        rows.append(f"| {interval} | {day} | {FEATURE_NAMES[key]} | {DIRECTIONS.get(item.get('direction'), '—')} | "
                    f"{grade(item['level'])} | {percent(previous)} | {percent(current)} | {gap} |")
    return rows


def supplemental_lines(items):
    """采用归档时核对过的同源摘要和事实，回放不依赖当前目录。"""
    origins = {"user": "用户指定", "conditional": "条件触发", "model": "模型主动追加"}
    statuses = {"ok": "已完成", "unavailable": "依据不足", "failed": "未完成"}
    titles = {"regional_gamma_top2": "模拟持仓 Gamma 贡献排名", "curvature_daily_split": "局部曲率跨日拆解"}
    lines = []
    for item in items:
        key, state = item["id"], item["status"]
        lines += [f"### {titles[key]} · {origins[item['source']]} · {statuses[state]}", "", item["summary"], ""]
        if state != "ok":
            continue
        facts = item["result"]
        if key == "regional_gamma_top2":
            lines += ["| 模拟持仓合约 | 张数 | 绝对 Gamma |", "| --- | ---: | ---: |"]
            for row in facts["top"]:
                lines.append(f"| {row['contract_id']} | {row['quantity']} | {_num(row['abs_gamma'])} |")
            lines += ["", f"两笔合计 {_num(facts['top_abs_gamma'])}，区域合计 {_num(facts['regional_abs_gamma'])}，"
                      f"全仓合计 {_num(facts['portfolio_abs_gamma'])}。", ""]
        elif key == "curvature_daily_split":
            lines += [f"| 位置 | 合约 | 行权价 | {facts['previous_day']} IV | {facts['as_of']} IV |",
                      "| --- | --- | ---: | ---: | ---: |"]
            for i, label in enumerate(("左侧", "中心", "右侧")):
                lines.append(f"| {label} | {facts['contracts'][i]} | {facts['strikes'][i]:g} | "
                             f"{facts['previous_ivs'][i]:.2%} | {facts['ivs'][i]:.2%} |")
            lines += ["", f"两侧按行权价线性插值，右侧权重 {facts['right_weight']:.2%}。",
                      "", f"前日快照　{facts['previous_data_id']}", ""]
    return lines


def markdown(doc):
    reading = doc["reading"]
    current = reading["version"] == "reading-v2"
    tags = label(doc)
    if heading := reading.get("heading"):
        result = ["# 50ETF 期权风险监测报告", "", heading, ""]
    else:
        result = ["# " + tags + "50ETF 期权风险监测报告", ""]
        # 老报告的摘要自带交易日，重新渲染时仍按原格式展示。
        if doc["source"] == "real" and not reading["summary"].startswith(tags + doc["as_of"]):
            result += [f"交易日　{doc['as_of']}", ""]
    result += ["## 一、核心风险研判", "", reading["summary"], ""]
    numbers = iter("二三四五六七八九十")
    if items := doc.get("supplemental", {}).get("items"):
        result += [f"## {next(numbers)}、补充分析", "", *supplemental_lines(items)]
    for section in reading["sections"]:
        result += [f"## {next(numbers)}、{section['title']}", ""]
        if current and section["id"] == "watch":
            result.extend("- " + line for line in section["text"].splitlines())
        else:
            result.append(section["text"].replace("\n", "\n\n"))
        result.append("")
    if current:
        result += [f"## {next(numbers)}、历史案例检索", "", *_case_table(doc), ""]
    result += [
        f"## {next(numbers)}、指标明细与数据质量",
        "",
        "| 风险指标 | 观测值 | 位置与方向 | 历史分位 | 有效观测 | 等级 |",
        "| --- | --- | --- | ---: | ---: | --- |",
    ]
    for k in ordered(doc):
        f = doc["features"][k]
        if f["level"] is None and doc.get("missing_indicators"):
            result.append(f"| {FEATURE_NAMES[k]} | — | — | — | {f['baseline_count']} | — |")
            continue
        result.append(
            f"| {FEATURE_NAMES[k]} | {_metric(k, f)} | {place(k, f)} | {percent(f['percentile'])} | "
            f"{f['baseline_count']} | {grade(f['level'])} |"
        )
    base = doc["baseline"]
    if "valid_indicator_count" in doc:
        quality = f"本次有 {doc['valid_indicator_count']} 项市场指标参与评级。"
        if doc.get("missing_indicators"):
            quality += "未参评项详见文末说明。"
        rule = "取可定级指标中的最高等级，保留并列触发项。全部无效才留空。"
    else:
        quality = "，".join(issue_names(doc)) or "五项市场指标均可定级。"
        rule = "五项齐备才取最高等级，保留并列触发项。"
    result += [
        "",
        "质量说明　" + quality,
        f"\n分位窗口为 {base.get('start') or '缺失'} 至 {base.get('end') or '缺失'}，共 {base['count']} 个交易日。"
        "IV 节点以此前 60 日的中位数和 MAD 为基准，至少 40 个有效观测且 MAD 非零。"
        "各指标使用此前完整 500 个交易日，每序列至少 250 个有效值。历史分位按严格小于计算。"
        f"达到 90%、95%、99% 分别为关注、警告、危险。{rule}"
        "分位不代表未来发生概率。表内数值经过修约，分级与差值均使用未修约数据。",
    ]
    deviation = doc["features"]["iv_deviation"]
    if "valid_indicator_count" in doc and (count := deviation.get("valid_grid_nodes")) is not None:
        nodes = {"put25": "25Δ 认沽", "call25": "25Δ 认购", "atm": "平值"}
        excluded = "、".join(f"{x['tenor_days']} 天期 {nodes[x['node']]}" for x in deviation.get("excluded_nodes", []))
        result += ["", f"IV 历史偏离有 {count}/6 个可用节点。" + (f"未纳入 {excluded}。" if excluded else "")]
    f = doc["features"]["concentration"]
    if c := f.get("coverage"):
        result += [
            "",
            f"全截面共 {c['total']} 份合约，有效标准合约 {c['valid_standard']} 份，排除调整合约 {c['adjusted_excluded']} 份。",
        ]
        for name, peak in (f.get("location") or {}).get("peaks", {}).items():
            result.append(
                f"- 绝对 {name.title()} 峰值占比 {peak['share']:.2%}，位于{region(peak['region'])}的区域。"
            )
    p = doc.get("portfolio") or {}
    sim = doc.get("simulation")
    if sim:
        calendar = "独立模拟交易日历" if current else "独立教学日历"
        result.extend(
            ["", f"【模拟市场】{sim['description']}。采用{calendar}与模拟历史，情景基准日为 {doc['as_of']}。"]
        )
    if p.get("positions"):
        edited = (sim or doc.get("workbench") or {}).get("quantities") is not None
        result += [
            "",
            "### 【模拟持仓】逐合约持仓明细" if current else "### 【模拟持仓】逐腿核对",
            "",
            *([] if heading else [(p.get("id") or "") + " " + (p.get("name") or "")
                                   + ("（自调张数）" if edited else "（预设张数）")]),
            p.get("assumption", ""),
            "",
            f"组合净 Delta {_num(p.get('delta'))}，净 Gamma {_num(p.get('gamma'))}，净 Vega {_num(p.get('vega'))}。",
        ]
        if heading and doc["source"] == "real":
            result.append("Vega 沿用行情原始单位，冲击步长尚未核准。敞口按所选交易日重建，不折算人民币损益。")
        elif current and sim and (limit := p.get("limit_display")):
            result += [
                "",
                "| 模拟净损失（元） | 模拟情景净损失限额（元） | 限额占用率 | 限额状态 |",
                "|---:|---:|---:|---|",
                f"| {_num(p.get('loss'))} | {_num(p['budget'])} | {limit['usage']} | {limit['status']} |",
                "",
            ]
        for note in p.get("mapping_notes", []):
            result.append("- " + note)
        impact = p.get("impact")
        extra = ""
        if impact:
            result.extend(_impact_tables(p))
            change = "模拟 IV 冲击" if sim else "IV 日变化"
            extra = f" 关联依据 | {change}（百分点） | 绝对 Vega 占比 | 绝对 Gamma 占比 |"
        result += [
            "",
            "| 合约 | 到期日 | 类型 | 行权价 | 张数 | 乘数 | Delta | Gamma | Vega | "
            + (("情景损益估算（元）" if current else "模拟损益（元）") if sim else "当日 IV")
            + " |" + extra,
            "|---|---|---|---:|---:|---:|---:|---:|---:|---:|" + ("---|---:|---:|---:|" if impact else ""),
        ]
        for a in p["positions"]:
            side = {"C": "认购", "P": "认沽"}.get(a.get("side"), "—")
            end = _num(a.get("scenario_pnl")) if sim else (f"{a['base_iv']:.2%}" if a.get("base_iv") else "—")
            result.append(
                f"| {a.get('contract_id') or '未匹配'} | {a.get('expiry') or '—'} | {side} | {display(a.get('strike'))} | "
                f"{a['quantity']} | {display(a.get('multiplier'))} | {_num(a.get('delta'))} | "
                f"{_num(a.get('gamma'))} | {_num(a.get('vega'))} | {end} |"
                + (f" {_leg_evidence(a, impact)} |" if impact else "")
            )
    a = doc["analysis"]
    generation = ({"local": "本地解读", "mixed": "部分段落采用本地解读", "model": "模型解读与本地核验"}
                  if current else {"local": "本地核验版", "mixed": "模型解读与本地补充", "model": "模型解读与本地核验"})
    result += [
        "",
        f"## {next(numbers)}、数据来源与分析记录",
        "",
        f"目标　{a['intent']}",
        "",
        *([] if current else ["案例检索　" + CASE_NAMES.get(doc["case"]["status"], "未检索"), ""]),
        f"行情来源　{doc['provider']}",
        "",
        f"规则版本　{doc['rule_version']}",
        "",
        "解读生成　" + generation[reading["generation"]],
    ]
    if reading.get("fallback_reason"):
        reason = reading["fallback_reason"]
        result += ["", ("采用本地解读的原因　" + reason.rstrip("。") if current else "【解读降级】" + reason) + "。"]
        titles = {"summary": "核心风险研判", **(TITLES if current else V1_TITLES)}
        for k in reading["fallback_sections"]:
            why = reading.get("fallback_details", {}).get(k, "未取得可靠解读")
            result.append(f"- {titles[k]}使用本地解读，原因是{why}。")
        if "portfolio" in reading.get("model_sections", []):
            for row in reading.get("portfolio_checks", []):
                if row["status"] == "local":
                    result.append(f"- 持仓风险分析中的“{row['title']}”使用本地解读，原因是{row['reason']}。")
    result += [
        "",
        f"{model_identity(a)}，档位 {a.get('reasoning_effort') or '未记录'}。"
        f"共 {display(a['tokens'])} tokens，模型调用耗时 {display(a['latency_ms'])} ms。",
        "",
    ]
    for call in a["model_calls"]:
        result.append(
            f"- {call['stage']}，接口返回 {call.get('actual_model') or '未提供'}，"
            f"{display(call['total_tokens'])} tokens，{display(call['latency_ms'])} ms。"
        )
    if checks := doc.get("supplemental"):
        result += ["", f"补充分析选择　{checks['selection']}"]
        for item in checks["items"]:
            result.append(f"- 主责 Skill　{item['owner']} · {item['id']} · {item['goal']}")
    result += ["", *skill_records(a)]
    result += ["", f"任务编号　{doc['trace_id']}", "", f"任务快照　{doc['data_id']}"]
    if doc.get("workbench"):
        result += ["", f"原始行情　{doc['workbench']['base_data_id']}"]
    result += ["", f"计算证据　{doc['evidence_ref']}", ""]
    if note := reading.get("limitations"):
        result += [f"## {next(numbers)}、{note['title']}", "", note["text"].replace("\n", "\n\n"), ""]
    return "\n".join(result)
