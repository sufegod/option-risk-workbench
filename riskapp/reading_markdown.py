"""从同一报告对象生成阅读版及审计附录，不触发模型或重新定级。"""

from riskapp.desk_report import place
from riskapp.reading import TITLES, grade, label, issue_names, ordered, percent, region
from riskapp.risk_archive import FEATURE_NAMES, CASE_NAMES, display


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


def markdown(doc):
    reading = doc["reading"]
    result = ["# " + label(doc) + "50ETF 期权风险监测报告", "", "## 一、核心风险研判", "", reading["summary"], ""]
    for n, section in zip("二三四五", reading["sections"], strict=True):
        result += [f"## {n}、{section['title']}", "", section["text"].replace("\n", "\n\n"), ""]
    result += [
        "## 六、指标明细与数据质量",
        "",
        "| 风险指标 | 观测值 | 位置与方向 | 历史分位 | 有效观测 | 等级 |",
        "| --- | --- | --- | ---: | ---: | --- |",
    ]
    for k in ordered(doc):
        f = doc["features"][k]
        result.append(
            f"| {FEATURE_NAMES[k]} | {_metric(k, f)} | {place(k, f)} | {percent(f['percentile'])} | "
            f"{f['baseline_count']} | {grade(f['level'])} |"
        )
    base = doc["baseline"]
    result += [
        "",
        "质量说明　" + ("，".join(issue_names(doc)) or "五项市场指标均可定级。"),
        f"\n分位窗口为 {base.get('start') or '缺失'} 至 {base.get('end') or '缺失'}，共 {base['count']} 个交易日。"
        "IV 节点以此前 60 日的中位数和 MAD 为基准，至少 40 个有效观测且 MAD 非零。"
        "各指标使用此前完整 500 个交易日，每序列至少 250 个有效值。历史分位按严格小于计算。"
        "达到 90%、95%、99% 分别为关注、警告、危险。五项齐备才取最高等级，保留并列触发项。"
        "分位不代表未来发生概率。表内数值经过修约，分级与差值均使用未修约数据。",
    ]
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
        result.extend(
            ["", f"【模拟市场】{sim['description']}。采用独立教学日历与模拟历史，情景基准日为 {doc['as_of']}。"]
        )
    if p.get("positions"):
        edited = (sim or doc.get("workbench") or {}).get("quantities") is not None
        result += [
            "",
            "### 【模拟持仓】逐腿核对",
            "",
            (p.get("id") or "") + " " + (p.get("name") or "") + ("（自调张数）" if edited else "（预设张数）"),
            p.get("assumption", ""),
            "",
            f"组合净 Delta {_num(p.get('delta'))}，净 Gamma {_num(p.get('gamma'))}，净 Vega {_num(p.get('vega'))}。",
        ]
        for note in p.get("mapping_notes", []):
            result.append("- " + note)
        result += [
            "",
            "| 合约 | 到期日 | 类型 | 行权价 | 张数 | 乘数 | Delta | Gamma | Vega | "
            + ("模拟损益（元）" if sim else "当日 IV")
            + " |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for a in p["positions"]:
            side = "认购" if a["side"] == "C" else "认沽"
            end = _num(a.get("scenario_pnl")) if sim else (f"{a['base_iv']:.2%}" if a.get("base_iv") else "—")
            result.append(
                f"| {a.get('contract_id') or '未匹配'} | {a.get('expiry') or '—'} | {side} | {display(a.get('strike'))} | "
                f"{a['quantity']} | {display(a.get('multiplier'))} | {_num(a.get('delta'))} | "
                f"{_num(a.get('gamma'))} | {_num(a.get('vega'))} | {end} |"
            )
    a = doc["analysis"]
    result += [
        "",
        "## 七、数据来源与分析记录",
        "",
        f"目标　{a['intent']}",
        "",
        "案例检索　" + CASE_NAMES.get(doc["case"]["status"], "未检索"),
        "",
        f"行情来源　{doc['provider']}",
        "",
        f"规则版本　{doc['rule_version']}",
        "",
        "解读生成　"
        + {"local": "本地核验版", "mixed": "模型解读与本地补充", "model": "模型解读与本地核验"}[
            reading["generation"]
        ],
    ]
    if reading.get("fallback_reason"):
        result += ["", "【解读降级】" + reading["fallback_reason"] + "。"]
        titles = {"summary": "核心风险研判", **TITLES}
        for k in reading["fallback_sections"]:
            why = reading.get("fallback_details", {}).get(k, "未取得可靠解读")
            result.append(f"- {titles[k]}使用本地解读，原因是{why}。")
    result += [
        "",
        f"厂商 {a['provider']}，请求模型 {a['requested_model']}，档位 {a.get('reasoning_effort') or '未记录'}。"
        f"共 {display(a['tokens'])} tokens，模型调用耗时 {display(a['latency_ms'])} ms。",
        "",
    ]
    for call in a["model_calls"]:
        result.append(
            f"- {call['stage']}，接口返回 {call.get('actual_model') or '未提供'}，"
            f"{display(call['total_tokens'])} tokens，{display(call['latency_ms'])} ms。"
        )
    result += [""] + [f"- {k} · {a['skill_reasons'][k]}" for k in a["skills"]]
    result += ["", f"任务编号　{doc['trace_id']}", "", f"任务快照　{doc['data_id']}"]
    if doc.get("workbench"):
        result += ["", f"原始行情　{doc['workbench']['base_data_id']}"]
    result += ["", f"计算证据　{doc['evidence_ref']}", ""]
    return "\n".join(result)
