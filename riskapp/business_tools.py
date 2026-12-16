"""可通过网关调用的本地业务工具。"""
import re

from riskapp.contracts import ToolRequest
from riskapp.desk_sim import VERSION as SIM_VERSION, check_history
from riskapp.gateway_types import GatewayError, GatewayResult
from riskapp.market import list_snapshots, load_snapshot
from riskapp.risk_archive import V1_TITLES, archive_report, assessment_for, similar_cases, store_assessment


def get_iv_surface(request: ToolRequest) -> GatewayResult:
    if request.arguments:
        raise GatewayError("Market 的日期和来源应由任务上下文提供")
    as_of = request.as_of.isoformat()
    data_id = request.data_id
    if data_id is None:
        available = list_snapshots(as_of=as_of, source=request.source)
        if len(available) != 1:
            raise GatewayError("请从指定日期及来源选择一份市场快照")
        data_id = available[0]["data_id"]
    snapshot = load_snapshot(data_id)
    if snapshot["as_of"] != as_of or snapshot["source"] != request.source:
        raise GatewayError("选定快照与本次任务的日期或来源不一致")
    count = len(snapshot["rows"])
    return GatewayResult(trace_id=request.trace_id, as_of=request.as_of, source=request.source,
                         tool=request.tool, data_id=data_id, summary=f"读取 50ETF 期权合约 {count} 条。",
                         payload={"underlying": snapshot["underlying"], "provider": snapshot["provider"],
                                  "spot": snapshot.get("spot"), "row_count": count, "quality": snapshot["quality"]})


def history_for(snapshot: dict):
    """优先使用模拟场景指定的基线；真实历史在本次评估时固定为输入引用。"""
    from riskapp.quant import history_slots
    if snapshot["source"] == "simulated" or "workbench" in snapshot:
        refs = snapshot.get("history_ids", [])
    else:
        by_day = {s["as_of"]: s["data_id"] for s in list_snapshots(source="real") if s["as_of"] < snapshot["as_of"]}
        refs = [by_day[day] for day in history_slots(snapshot, by_day) if day in by_day]
    result = [load_snapshot(ref) for ref in refs]
    if snapshot.get("simulation", {}).get("version") == SIM_VERSION:
        check_history(result)
    if any(s["source"] != snapshot["source"] or s["as_of"] >= snapshot["as_of"] for s in result):
        raise GatewayError("基线包含分析日之后、当日或来源不一致的数据")
    if len({s["as_of"] for s in result}) != len(result):
        raise GatewayError("单个基线含重复交易日")
    return result


def assess_market(request):
    from riskapp.quant import assess, history_slots

    if set(request.arguments) - {"mode"} or request.arguments.get("mode", "comprehensive") not in {
        "comprehensive","surface","portfolio","report"}:
        raise GatewayError("Risk 分析模式无效")
    if not request.data_id:
        raise GatewayError("Risk 缺少本次任务的快照引用")
    snap = load_snapshot(request.data_id)
    if snap["as_of"] != request.as_of.isoformat() or snap["source"] != request.source:
        raise GatewayError("Risk 快照与请求不一致")
    desk = "workbench" in snap or snap.get("simulation", {}).get("version") == SIM_VERSION
    if desk and request.arguments.get("mode", "comprehensive") != "comprehensive":
        raise GatewayError("工作台评估必须覆盖全部指标。")
    history = history_for(snap)
    if "workbench" in snap:
        from riskapp.desk import evaluate, verify_frozen
        risk = evaluate(verify_frozen(snap), snap["workbench"], history)
    else:
        risk = assess(snap, history, mode=request.arguments.get("mode","comprehensive"))
    events = risk.pop("_history_events", [])
    if "simulation" in risk and risk["simulation"].get("version") != SIM_VERSION:
        from riskapp.sim_regression import compare, reference
        sim = risk["simulation"]
        sim["degraded"] = sim["degraded"] or risk["portfolio"]["degraded"]
        sim["check"] = None if sim["custom"] else compare(snap, risk, reference())
    grade = risk["alert_level"]
    summary = f"市场预警等级为 {grade} 级。" if grade is not None else "关键指标或历史基线不足，正式等级留空。"
    if "simulation" in risk:
        summary = risk["simulation"]["label"] + " · " + summary
    if "workbench" in risk:
        summary = "真实" + summary
        if scene := risk.get("scenario"):
            label = "不可评级" if scene["alert_level"] is None else f'{scene["alert_level"]} 级'
            summary += f'【模拟叠加】{scene["name"]}情景为{label}。'
        if risk["workbench"]["portfolio"]:
            summary += f'【模拟持仓】{risk["portfolio"]["name"]}，{risk["portfolio"]["status"]}。'
    record = {**risk, "summary": summary, "trace_id": request.trace_id, "data_id": request.data_id,
              "as_of": snap["as_of"], "source": snap["source"], "provider": snap["provider"]}
    by_day = {s["as_of"]: s["data_id"] for s in history}
    days = history_slots(snap, by_day)
    ref = store_assessment({**record, "history_ids": [by_day.get(day) for day in days],
                            "history_days": days, "history_events": events})
    return GatewayResult(trace_id=request.trace_id, tool=request.tool, as_of=request.as_of,
                         source=request.source, data_id=request.data_id, summary=summary, alert_level=grade,
                         quality_flags=risk["quality_flags"], payload={**record, "evidence_ref":ref})


def search_cases(request):
    record = assessment_for(request, request.arguments["risk"])
    if record.get("simulation", {}).get("version") == SIM_VERSION:
        raise GatewayError("独立模拟市场不执行自动案例检索。")
    matches = similar_cases(record, record["history_events"], record["history_days"])
    return GatewayResult(trace_id=request.trace_id, tool=request.tool, as_of=request.as_of,
                         source=request.source, data_id=request.data_id, summary=f"匹配历史事件 {len(matches)} 个。",
                         payload={"matches": matches})


def _validate_reading(supplied, record):
    """真实和模拟报告共用分段约束，核查内容以本次归档引用的量化证据为准。"""
    from riskapp.reading import TITLES, watch_items

    analysis = supplied.get("analysis")
    required = {"intent", "provider", "requested_model", "tokens", "latency_ms", "skills",
                "skill_reasons", "model_calls", "reading"}
    if (not isinstance(analysis, dict) or not required <= analysis.keys()
            or not isinstance(analysis["skill_reasons"], dict) or not isinstance(analysis["skills"], list)
            or any(not isinstance(s, str) or s not in analysis["skill_reasons"] for s in analysis["skills"])
            or not isinstance(analysis["model_calls"], list)
            or any(not isinstance(c, dict) or not {"stage", "total_tokens", "latency_ms"} <= c.keys()
                   for c in analysis["model_calls"])):
        raise GatewayError("报告缺少分析过程或模型调用记录。")
    reading = analysis["reading"]
    if not isinstance(reading, dict) or reading.get("version") not in ("reading-v1", "reading-v2"):
        raise GatewayError("报告缺少支持的分段解读版本。")
    current = reading["version"] == "reading-v2"
    checks = watch_items(record) if current else []
    titles = ({k: title for k, title in TITLES.items() if k != "watch" or checks} if current else V1_TITLES)
    if (reading.get("generation") not in ("local", "mixed", "model")
            or not isinstance(reading.get("summary"), str) or not reading["summary"].strip()
            or reading["summary"] != supplied.get("narrative")
            or not isinstance(reading.get("sections"), list) or len(reading["sections"]) != len(titles)
            or any(not isinstance(block, dict) or block.get("id") != key or block.get("title") != title
                   or not isinstance(block.get("text"), str) or not block["text"].strip()
                   or (current and block.keys() != {"id", "title", "text"})
                   for block, (key, title) in zip(reading["sections"], titles.items()))):
        raise GatewayError("报告缺少完整分段解读，或摘要与正文不一致。")
    if not current:
        return
    if checks and reading["sections"][-1]["text"] != "\n".join(checks):
        raise GatewayError("报告的重点核查事项与本次量化证据不一致。")
    paragraphs = [reading["summary"], *(s["text"] for s in reading["sections"] if s["id"] != "watch")]
    if any(re.search(r"(?m)^\s*#|历史案例|案例对照|代表日|相似事件|重点核查事项", text)
           for text in paragraphs):
        raise GatewayError("市场和持仓正文不得插入额外标题、历史案例分析或核查段落。")
    allowed = {"version", "generation", "heading", "summary", "standalone_summary", "sections",
               "model_sections", "fallback_sections", "fallback_details", "fallback_reason", "limitations"}
    highlights = analysis.get("highlights", [])
    if (reading.keys() - allowed or supplied["case"].keys() - {"status", "matches", "reason", "preview"}
            or not isinstance(highlights, list)
            or any(not isinstance(h, dict) or h.get("skill") not in ("surface", "greeks", "portfolio")
                   for h in highlights)):
        raise GatewayError("报告包含额外解读，历史案例仅保留结构化结果。")
    model, local = reading.get("model_sections"), reading.get("fallback_sections")
    details = reading.get("fallback_details")
    if (not isinstance(model, list) or not isinstance(local, list)
            or any(k not in ("summary", "market", "portfolio") for k in model + local)
            or len(set(model + local)) != len(model + local)
            or not {"summary", "market"} <= set(model + local)
            or not isinstance(details, dict) or details.keys() != set(local)
            or any(not isinstance(why, str) or not why.strip() for why in details.values())
            or (reading.get("fallback_reason") is not None and not isinstance(reading["fallback_reason"], str))
            or reading["generation"] != ("local" if not model else "mixed" if local else "model")):
        raise GatewayError("报告的解读来源与分段记录不一致。")


def _validate_skill_versions(analysis):
    """兼容无版本的离线调用。声明版本时必须与实际选用的 Skill 一一对应。"""
    if not isinstance(analysis, dict) or "skill_versions" not in analysis:
        return
    from riskapp.skill_catalog import NAMES, SKILL_VERSION_PATTERN

    skills = analysis.get("skills")
    reasons = analysis.get("skill_reasons")
    versions = analysis["skill_versions"]
    if (not isinstance(skills, list) or not isinstance(versions, dict) or not isinstance(reasons, dict)
            or any(name not in NAMES for name in skills)
            or len(skills) != len(versions) or set(skills) != versions.keys() or reasons.keys() != versions.keys()
            or any(not isinstance(reasons.get(name), str) or not reasons[name].strip() for name in skills)
            or any(not isinstance(v, str) or not re.fullmatch(SKILL_VERSION_PATTERN, v) for v in versions.values())):
        raise GatewayError("报告中的 Skill 版本、调用名单与调用原因不一致。")


def save_report(request):
    supplied = request.arguments
    record = assessment_for(request, supplied["risk"])
    case = supplied.get("case")
    if not isinstance(case, dict):
        raise GatewayError("归档缺少案例检索状态")
    status = case.get("status")
    simulated_desk = record.get("simulation", {}).get("version") == SIM_VERSION
    if simulated_desk:
        if status != "not_requested" or case.get("matches", []) != []:
            raise GatewayError("独立模拟报告禁止引用自动匹配的历史案例。")
    if simulated_desk or (isinstance(supplied.get("analysis"), dict) and "reading" in supplied["analysis"]):
        _validate_reading(supplied, record)
    _validate_skill_versions(supplied.get("analysis"))
    matches = case.get("matches", [])
    grade = record["alert_level"]
    if status in ("matched", "no_match"):
        expected = similar_cases(record, record["history_events"], record["history_days"])
        if not grade or status != ("matched" if expected else "no_match") or case.get("matches") != expected:
            raise GatewayError("归档的案例与可核对的事件不一致")
    else:
        # 单独请求报告时跳过 Case。综合分析则根据量化等级跳过，或记录实际服务故障。
        skipped = "unevaluable" if grade is None else "no_alert" if grade == 0 else "unavailable"
        if status not in ("not_requested", skipped) or matches != []:
            raise GatewayError("归档的案例状态与正式预警等级或案例列表不一致")
    result = {k:v for k,v in record.items() if k not in {"history_days","history_events","history_ids"}}
    result.update(case=case, narrative=supplied["narrative"], model=supplied["model"],
                  evidence_ref=supplied["risk"]["evidence_ref"])
    if "analysis" in supplied:
        result["analysis"] = dict(supplied["analysis"])
        if "reading" in result["analysis"]:
            result["reading"] = result["analysis"].pop("reading")
    if "valid_indicator_count" in record or (result.get("reading") or {}).get("version") == "reading-v2":
        from riskapp.reading import limitations
        note = limitations(record)
        if "reading" in result:
            if not isinstance(result["reading"], dict) or result["reading"].get("limitations") != note:
                raise GatewayError("归档的数据完整性说明与量化证据不一致。")
        elif note:
            # 旧版离线回归和直接归档未提供分段解读，也须保留同源缺项说明。
            result["limitations"] = note
    reading = result.get("reading")
    if reading and (reading["version"] == "reading-v2" or "heading" in reading or "standalone_summary" in reading):
        from riskapp.reading import _heading
        heading = _heading(record)
        if reading["version"] == "reading-v1":
            # 旧版使用单一质量标签及“自调张数”，不把新标签写回旧归档。
            from riskapp.reading import _quality_label, quality_tags

            if tags := quality_tags(record):
                heading = heading.removesuffix(" · " + " · ".join(tags))
            heading = heading.replace("（自定义张数）", "（自调张数）")
            if tag := _quality_label(record):
                heading += " · " + tag
        if (reading.get("heading") != heading or reading.get("summary") != result["narrative"]
                or reading.get("standalone_summary") != heading + "\n\n" + result["narrative"]):
            raise GatewayError("归档的报告题头、独立摘要或正文与本次分析不一致。")
    path = archive_report(result)
    return GatewayResult(trace_id=request.trace_id, tool=request.tool, as_of=request.as_of,
                         source=request.source, data_id=request.data_id, summary="已归档中文风险报告。",
                         alert_level=result["alert_level"], payload={"report":result, "report_path":path})
