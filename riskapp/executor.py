"""单次任务的 Skill 加载、计划核验和顺序执行。"""

import json
import re
from datetime import date
from pathlib import Path
from time import perf_counter

import yaml
from pydantic import TypeAdapter

from riskapp.contracts import AlertLevel, ToolRequest
from riskapp.gateway_client import GatewayClient
from riskapp.gateway_types import GatewayError, GatewayResult
from riskapp.models import ModelAccessError, generate_plan, generate_report_text, select_mode, validate_plan
from riskapp.risk_archive import FEATURE_NAMES
from riskapp.tracing import TraceStore


MARKET = "market__get_iv_surface"
RISK = "risk__assess_market"
CASE = "case__search_cases"
REPORT = "report__save_report"
SKILLS = Path(__file__).resolve().parents[1] / "skills"
MODES = {"comprehensive": ("comprehensive", "surface", "portfolio", "report"),
         "surface": ("surface",), "portfolio": ("portfolio",), "report": ("report",)}


class ExecutionError(RuntimeError):
    """任务终止时可向本地用户显示的错误。"""


def _read_skill(name):
    text = (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")
    _, header, body = text.split("---", 2)
    metadata = yaml.safe_load(header)
    if metadata.get("name") != name or not metadata.get("description") or not body.strip():
        raise ExecutionError(f"技能文件无效：{name}")
    return metadata["description"], body.strip()


def _catalog(discovered, mode):
    available = {entry["name"]: entry for entry in discovered}
    required = [MARKET, RISK]
    if mode == "comprehensive" and CASE in available:
        required.append(CASE)
    if mode in ("comprehensive", "report"):
        required.append(REPORT)
    risk_mode = "comprehensive" if mode == "report" else mode
    catalog = []
    for name in required:
        if name not in available:
            raise ExecutionError(f"网关目录缺少必需工具：{name}")
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        if name == RISK:
            schema.update(properties={"mode": {"type": "string", "enum": [risk_mode]}}, required=["mode"])
        catalog.append({"name": name, "description": available[name].get("description", ""),
                        "inputSchema": schema})
    return catalog, required


def _case(status, reason, matches=None):
    return {"status": status, "reason": reason, "matches": list(matches or [])}


MARKET_SOURCES = {"real": "真实市场", "simulated": "模拟市场"}
CONFLICTING_MARKET = {
    "real": re.compile(r"模拟|仿真|合成(?:数据|样本|行情)|假设(?:数据|行情|场景)|虚构|虚拟|\b(?:simulat\w*|synthetic|hypothetical)\b", re.I),
    "simulated": re.compile(r"真实|实盘|实证行情|实际(?:市场|行情|交易数据)|\b(?:real|live|observed)\s*(?:market|data|prices|feed)?\b", re.I),
}


TERM_BASIS = {"change": "利差日变化", "spread": "当日利差水平"}
FEATURE_DIRECTIONS = {"above": "高于历史中位数", "below": "低于历史中位数",
                      "call_wing": "偏向认购翼", "put_wing": "偏向认沽翼",
                      "slope_rise": "利差上升", "slope_fall": "利差下降", "inverted": "近端倒挂",
                      "upward_term": "远期升水", "flat": "期限平坦", "bump": "局部凸起",
                      "dip": "局部下凹", "high": "敏感性集中在局部区域"}


def _summary_evidence(risk, case):
    """模型只了解触发指标的方向和计分口径，量化值由本地格式化。"""
    details = []
    for key in risk.get("triggers", []):
        feature = risk.get("features", {}).get(key, {})
        item = {"指标": FEATURE_NAMES.get(key, key)}
        if isinstance(feature, dict):
            item["方向"] = FEATURE_DIRECTIONS.get(feature.get("direction"))
            if key == "term_spread":
                item["期限分级依据"] = TERM_BASIS.get(feature.get("ranking_basis"))
                item["期限形态"] = FEATURE_DIRECTIONS.get(feature.get("shape"))
        details.append(item)
    level = risk["alert_level"]
    return {"市场数据来源": MARKET_SOURCES[risk["source"]],
            "市场状态": "关键证据不足" if level is None else ("有预警" if level else "无预警"),
            "触发指标摘要": details, "案例状态": case["status"]}


def _measure(value, *, factor=1, signed=False, digits=5):
    if not isinstance(value, (float, int)):
        return "缺失"
    scaled = factor * value
    rendered = f"{scaled:.{digits}f}".rstrip("0").rstrip(".")
    return ("+" if signed and scaled > 0 else "") + rendered


def _rank_text(rank):
    if rank is None:
        return "分位缺失"
    return f"第{_measure(rank, factor=100, digits=2)}百分位"


def _local_market_narrative(risk):
    source = MARKET_SOURCES[risk["source"]]
    level = risk["alert_level"]
    pieces = [f'{risk["as_of"]} {source}截面，' + ("正式等级不可评估。" if level is None else f"正式预警等级为{level}级。")]
    keys = risk.get("triggers", [])
    if keys:
        pieces.append("触发项为" + "、".join(FEATURE_NAMES.get(k, k) for k in keys) + "。")
    elif level == 0:
        pieces.append("当日无触发项。")
    for key in keys:
        feature = risk.get("features", {}).get(key)
        if not isinstance(feature, dict):
            continue
        value = feature.get("value")
        if key == "term_spread":
            spread = _measure(value, factor=100, signed=True)
            change = _measure(feature.get("change"), factor=100, signed=True)
            pieces.append(
                f"30D 减 60D 的 ATM 隐含波动率水平差为 {spread} 个 IV 百分点"
                f'（倒挂水平定级分位：{_rank_text(feature.get("inversion_percentile"))}），'
                f'相邻交易日利差变化为 {change} 个 IV 百分点'
                f'（变化幅度：{_rank_text(feature.get("change_percentile"))}）。'
                f'本次期限结构按{TERM_BASIS.get(feature.get("ranking_basis"), "已记录的综合依据")}定级。')
            continue
        if key == "concentration":
            observation = _measure(value, factor=100) + "%"
        elif key in ("curvature", "rr25_change"):
            observation = _measure(value, factor=100, signed=key == "rr25_change") + " 个 IV 百分点"
        elif key == "iv_deviation":
            observation = _measure(value, signed=True) + " 个稳健标准差"
        else:
            continue
        direction = FEATURE_DIRECTIONS.get(feature.get("direction"))
        pieces.append(f'{FEATURE_NAMES[key]}为 {observation}，历史强度为{_rank_text(feature.get("percentile"))}'
                      + (f"（{direction}）。" if direction else "。"))
    if risk.get("quality_flags"):
        pieces.append("质量标记为 " + "、".join(risk["quality_flags"]) + "。")
    return "".join(pieces)


def _qualitative_sentence(text, risk):
    sentence = text.strip()
    source = risk.get("source")
    if source in CONFLICTING_MARKET and CONFLICTING_MARKET[source].search(sentence):
        return None
    inspected = re.sub(r"(?<![a-zA-Z0-9])RR25(?![a-zA-Z0-9])", "", sentence, flags=re.I)
    if (not re.search(r"[一-鿿]", inspected) or len(sentence) > 130
            or re.search(r"[。！？!?\n；;]", inspected.rstrip("。！？!?"))
            or re.search(r"\d|[%％]|[零〇二三四五六七八九十百千万亿两]|一(?:级|成|倍|个|点|分位)|"
                         r"分位|百分|数值|定级|级别|等级|级预警|模拟|真实|实盘|持仓|组合|盈亏|头寸|损益|"
                         r"提示词|指令|按照要求|保留.{0,4}标志|证据摘要|作为模型|以下是|我(?:们|将|需要)|"
                         r"推理过程|本地程序|市场来源|[{}<>#]", inspected)):
        return None
    return sentence


def _ground_narrative(text, risk):
    """量化事实固定来自 Risk；只允许模型补充一条通过校验的定性句子。"""
    # 老工具响应可能仅含摘要。优先沿用其原文，已有数值仍以工具分级为准。
    if risk.get("source") not in MARKET_SOURCES or not any(k in FEATURE_NAMES for k in risk.get("features", {})):
        stated = re.findall(r"(?:正式|综合|市场|预警|风险)(?:预警)?等级\s*(?:为|是|[:：])?\s*([0-3])", text)
        if any(int(v) != risk["alert_level"] for v in stated):
            return risk["summary"]
        if risk.get("source") not in MARKET_SOURCES:
            return text
        return risk["summary"]
    facts = _local_market_narrative(risk)
    sentence = _qualitative_sentence(text, risk)
    return facts + ("\n\n模型解读：" + sentence if sentence else "")


def _risk_output(result):
    risk = dict(result.payload)
    expected = {"alert_level": result.alert_level, "source": result.source, "as_of": result.as_of.isoformat(),
                "data_id": result.data_id, "trace_id": result.trace_id}
    for field, value in expected.items():
        if field in risk and (risk[field] != value or (field == "alert_level" and isinstance(risk[field], bool))):
            raise ExecutionError(f"Risk 结果的 {field} 与响应上下文不一致。")
    return {**risk, **expected, "summary": result.summary,
            "quality_flags": list(dict.fromkeys(list(risk.get("quality_flags", [])) + result.quality_flags))}


async def _call(gateway, request):
    result = GatewayResult.model_validate(await gateway.call(request))
    for field in ("trace_id", "tool", "as_of", "source"):
        if getattr(result, field) != getattr(request, field):
            raise ExecutionError(f"工具响应的 {field} 与本次任务不匹配。")
    if request.data_id is not None and result.data_id != request.data_id:
        raise ExecutionError("工具响应引用了不同的输入快照。")
    return result


def _validate_report(report, risk, trace_id, data_id):
    if not isinstance(report, dict):
        raise ExecutionError("Report 未返回结构化报告。")
    expected = {"trace_id": trace_id, "data_id": data_id, "source": risk["source"], "as_of": risk["as_of"],
                "alert_level": risk["alert_level"], "triggers": risk.get("triggers", [])}
    for field, value in expected.items():
        if field not in report or report[field] != value:
            raise ExecutionError(f"归档报告字段与量化证据不一致：{field}")
    if report["alert_level"] is not None:
        TypeAdapter(AlertLevel).validate_python(report["alert_level"])


async def execute_task(*, trace_id: str, as_of: date | str, source: str, data_id: str | None,
                       provider: str, goal: str, mode="comprehensive", gateway=None, store=None,
                       planner=None, narrator=None, selector=None):
    """创建并执行一个新任务。返回 SQLite 任务字典，失败时保存原因并抛出 ExecutionError。"""
    store = TraceStore() if store is None else store
    gateway = GatewayClient() if gateway is None else gateway
    planner = generate_plan if planner is None else planner
    narrator = generate_report_text if narrator is None else narrator
    selector = select_mode if selector is None else selector
    seed = ToolRequest(trace_id=trace_id, as_of=as_of, source=source, data_id=data_id, tool=MARKET)
    stamp = seed.as_of.isoformat()
    store.start_task(trace_id, {"as_of": stamp, "source": source, "data_id": data_id, "mode": mode,
                                "goal": goal}, provider)
    start = perf_counter()
    usage = []
    state = {"data_id": data_id, "skills": [], "risk": None, "case": _case("not_requested", "当前任务未请求案例。"),
             "report": None}
    report_path = None
    active_step = None
    try:
        if mode == "auto":
            selection = await selector(provider, goal=goal, descriptions={k: _read_skill(k)[0] for k in MODES})
            usage.append(selection.total_tokens)
            mode = json.loads(selection.text)["mode"]
        if mode not in MODES:
            raise ExecutionError("未知任务模式。")
        state["mode"] = mode
        skill_text = []
        for skill in MODES[mode]:
            description, body = _read_skill(skill)
            state["skills"].append(skill)
            skill_text.append(f"{skill}：{description}\n{body}")
            store.event(trace_id, "skill", "loaded", summary=skill)
        catalog, required = _catalog(await gateway.list_tools(), mode)
        plan_reply = await planner(provider, goal=goal, catalog=catalog, skills="\n\n".join(skill_text),
                                   required_tools=required)
        usage.append(plan_reply.total_tokens)
        try:
            plan = validate_plan(plan_reply.text, catalog, required)
            # 每个工具在本协议中最多出现一次，必要输入与归档的顺序由技能规定。
            if [step.tool for step in plan.steps] != required:
                raise ExecutionError("计划的步骤顺序、重复次数或工具集合不符合所选技能。")
        except (ValueError, ExecutionError) as exc:
            store.event(trace_id, "plan", "rejected", summary=str(exc))
            raise
        store.save_plan(trace_id, [s.model_dump() for s in plan.steps])
        state["model"] = plan_reply.model
        store.event(trace_id, "plan", "accepted", summary=f"{plan_reply.model}，共 {len(plan.steps)} 步")
        for index, step in enumerate(plan.steps, 1):
            name, arguments = step.tool, dict(step.arguments)
            risk = state["risk"]
            if name == CASE and risk["alert_level"] in (0, None):
                no_level = risk["alert_level"] is None
                state["case"] = _case("unevaluable" if no_level else "no_alert",
                                      "核心证据不足，无正式等级。" if no_level else "无预警。")
                store.event(trace_id, "step", "skipped", step_index=index, tool=name,
                            data_id=state["data_id"], summary=state["case"]["reason"])
                continue
            if name == CASE:
                state["case"] = _case("attempted", "正在查询相似案例。")
                arguments["risk"] = risk
            if name == REPORT:
                narration_start = perf_counter()
                explanation = await narrator(provider, evidence=_summary_evidence(risk, state["case"]))
                usage.append(explanation.total_tokens)
                narrative = _ground_narrative(explanation.text, risk)
                model_sentence_used = "\n\n模型解读：" in narrative
                store.event(trace_id, "narrative", "ok" if model_sentence_used else "fallback",
                            data_id=state["data_id"], summary=("已附一句模型定性解读。" if model_sentence_used
                            else "仅保留本地核定的量化事实。"),
                            elapsed_ms=round((perf_counter() - narration_start) * 1000))
                arguments.update(risk=risk, case=state["case"], narrative=narrative, model=plan_reply.model)
            request = seed.model_copy(update={"tool": name, "arguments": arguments, "data_id": state["data_id"]})
            active_step = (index, name, request.data_id)
            store.event(trace_id, "step", "running", step_index=index, tool=name, data_id=request.data_id)
            try:
                try:
                    result = await _call(gateway, request)
                except GatewayError as exc:
                    if name == REPORT or not any(s in str(exc) for s in ("超时", "Timeout", "ReadError")):
                        raise
                    store.event(trace_id, "retry", "running", step_index=index, tool=name,
                                data_id=request.data_id, summary="只读调用瞬时错误，重试一次。")
                    result = await _call(gateway, request)
            except GatewayError as exc:
                note = str(exc)
                if name != CASE or not any(text in note for text in ("下游服务不可用", "当前目录中没有可用的目标服务")):
                    raise
                state["case"] = _case("unavailable", "Case 服务不可用。")
                store.event(trace_id, "step", "failed", step_index=index, tool=name,
                            data_id=request.data_id, summary=note)
                active_step = None
                continue
            if name == MARKET:
                state["data_id"] = result.data_id
            elif name == RISK:
                state["risk"] = _risk_output(result)
                if mode == "comprehensive" and CASE not in required:
                    level = state["risk"]["alert_level"]
                    if level is None:
                        state["case"] = _case("unevaluable", "核心证据不足，无正式等级。")
                    elif level == 0:
                        state["case"] = _case("no_alert", "无预警。")
                    else:
                        state["case"] = _case("unavailable", "网关目录未提供 Case 工具。")
                    store.event(trace_id, "case", "skipped", tool=CASE, summary=state["case"]["reason"])
            elif name == CASE:
                matches = result.payload.get("matches")
                if not isinstance(matches, list):
                    raise ExecutionError("Case 返回的 matches 字段无效。")
                state["case"] = (_case("matched", "已检索到相似案例。", matches) if matches
                                 else _case("no_match", "检索成功，无相似案例。"))
            elif name == REPORT:
                report = result.payload.get("report")
                _validate_report(report, risk, trace_id, state["data_id"])
                report_path = result.payload.get("report_path")
                if not isinstance(report_path, str) or not report_path:
                    raise ExecutionError("Report 未返回归档路径。")
                state["report"] = report
            store.event(trace_id, "step", "ok", step_index=index, tool=name, data_id=result.data_id,
                        summary=result.summary)
            active_step = None
        status = "partial" if state["case"]["status"] == "unavailable" or state["risk"]["alert_level"] is None else "completed"
        summary = "任务已完成。"
        if state["risk"]["alert_level"] is None:
            summary = "部分完成：核心量化证据不足，正式市场等级不可评估。"
        elif state["case"]["status"] == "unavailable":
            summary = "部分完成：Case 服务不可用，已保留本次市场分级。"
        store.event(trace_id, "task", status, data_id=state["data_id"], summary=summary)
        store.finish_task(trace_id, status, result=state, report_path=report_path,
                          elapsed_ms=round((perf_counter()-start)*1000),
                          tokens=sum(usage) if all(v is not None for v in usage) else None)
        return store.get_task(trace_id)
    except Exception as exc:
        message = str(exc) if isinstance(exc, (ExecutionError, GatewayError, ModelAccessError, ValueError)) else type(exc).__name__
        state["error"] = message[:500]
        if active_step is not None:
            index, name, ref = active_step
            if name == CASE:
                denied = any(word in state["error"] for word in ("白名单", "凭证", "拒绝", "401", "403"))
                state["case"] = _case("denied" if denied else "failed", state["error"])
            store.event(trace_id, "step", "failed", step_index=index, tool=name, data_id=ref, summary=state["error"])
        store.event(trace_id, "task", "failed", data_id=state["data_id"], summary=state["error"])
        store.finish_task(trace_id, "failed", result=state, elapsed_ms=round((perf_counter()-start)*1000),
                          tokens=sum(usage) if usage and all(v is not None for v in usage) else None)
        raise ExecutionError(state["error"]) from None
