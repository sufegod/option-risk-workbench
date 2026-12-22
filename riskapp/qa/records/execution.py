"""以单个问答请求为单位保存执行事实。回看时只使用当轮记录，不再查询配置、技能目录或审计库。"""
import re
from datetime import datetime
from typing import get_args

from riskapp.integrations.models import client as models
from riskapp.agent import skill_loader as skill_catalog
from riskapp.integrations.mcp.qa_tools import HISTORY, SCENARIO
from riskapp.qa.records.display import public_display
from riskapp.qa.records.timeline import emit, public_timeline

_SKILLS = {*skill_catalog.NAMES, "report_qa", "historical_statistics", "scenario_analysis"}
_KINDS = {"rule", "clarification", "report", "calculation"}
_OUTCOMES = {"answered", "rule", "clarification", "partial", "mixed", "fallback", "failed", "interrupted"}
_CALL_STATES = {"ok", "failed", "timeout", "interrupted"}
_EVENT_STATES = _CALL_STATES | {"incomplete", "denied", "unavailable", "auth", "invalid", "busy", "audit"}
_VALIDATION = {"passed", "partial", "rejected"}
_COUNTS = ("latency_ms", "input_tokens", "output_tokens", "reasoning_tokens", "total_tokens")
_MODEL_STEPS = {"原模型确认计算范围": "plan", "原模型调整计划": "replan",
                "原模型解读核算结果": "explain", "原模型解读报告": "explain"}
_EVENT_NAMES = {"local": "持仓补算", HISTORY: "历史统计", SCENARIO: "情景试算"}
_STEP_LABELS = {"核对报告与快照", "本轮未完成", "答复完成", *_MODEL_STEPS}
for _label in _EVENT_NAMES.values():
    _STEP_LABELS.update(("正在核算" + _label, _label + "已完成", _label + "未完成"))


def new_usage():
    # 明确记录空列表，避免把早期轮次缺失的字段误解成未调用。
    return {"calls": [], "events": [], "skills": {}}


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _choice(value, allowed, default="unknown"):
    return value if isinstance(value, str) and value in allowed else default


def _model(value):
    if (isinstance(value, str) and re.fullmatch(models.MODEL_ID, value)
            and not re.search(r"(?i)://|\.\./|(?:^|/)(?:sk[-_]|AIza|gh[pousr]_|bearer|api[_-]?key)", value)):
        return value
    return None


def _call(item):
    return {
        "stage": _choice(item.get("stage"), {"plan", "replan", "explain"}),
        "status": _choice(item.get("status"), _CALL_STATES),
        "validation": _choice(item.get("validation"), _VALIDATION),
        "model": _model(item.get("model")),
        "actual_model": _model(item.get("actual_model")),
        "reasoning_effort": _choice(item.get("reasoning_effort"), get_args(models.Effort), None),
        **{key: _count(item.get(key)) for key in _COUNTS},
    }


def _event(item):
    return {"operation": _choice(item.get("operation"), _EVENT_NAMES),
            "status": _choice(item.get("status"), _EVENT_STATES),
            "elapsed_ms": _count(item.get("elapsed_ms"))}


def _items(items, project):
    if isinstance(items, list) and all(isinstance(item, dict) for item in items):
        return [project(item) for item in items]
    return None


def _skills(versions):
    if not isinstance(versions, dict):
        return None
    result = []
    for name, version in versions.items():
        if name in _SKILLS:
            valid = isinstance(version, str) and re.fullmatch(skill_catalog.SKILL_VERSION_PATTERN, version)
            result.append({"id": name, "version": version if valid else None})
    return result if result or not versions else None


def interpretation(stats):
    """规划、模型接口和答复内容的核验分别计量。整段回退和逐句替换分开记录。"""
    if isinstance(stats, dict):
        if stats.get("fallback") is True or _choice(stats.get("summary_reason"),
                                                     {"evidence", "format", "coverage", "real_money"}, None):
            return "fallback"
        if _count(stats.get("replaced")):
            return "mixed" if _count(stats.get("kept")) else "fallback"
        if stats.get("fallback") is False and _count(stats.get("kept")):
            return "answered"
    return "unknown"


def record_interpretation(usage):
    outcome = interpretation(usage["qa"])
    usage["outcome"] = outcome
    usage["calls"][-1]["validation"] = {
        "answered": "passed", "fallback": "rejected", "mixed": "partial",
    }.get(outcome, "unknown")
    stats = usage["qa"]
    emit("answer", usage["calls"][-1]["validation"], kept=stats.get("kept"), replaced=stats.get("replaced"))


def _outcome(row, usage, events):
    if row["status"] == "pending":
        return "pending"
    outcome = _choice(usage.get("outcome"), _OUTCOMES)
    if outcome != "unknown":
        return outcome
    # 早期版本仅按已有的失败标记、已核验内容和分项结果提供结论。
    if row["status"] == "failed":
        return "partial" if row.get("answer") else "failed"
    if events and any(e["status"] == "ok" for e in events) and any(
            e["status"] not in ("ok", "unknown") for e in events):
        return "partial"
    return interpretation(usage.get("qa"))


def execution(row, usage):
    """单向公开投影。缺项保留为 null，不回填当前模型或根据答案文本猜测执行过程。"""
    calls = _items(usage.get("calls"), _call)
    events = _items(usage.get("events"), _event)
    if calls is None:
        total = _count(usage.get("total_tokens"))
    elif all(c["total_tokens"] is not None for c in calls):
        total = _count(sum(c["total_tokens"] for c in calls))
    else:
        total = None
    created = row.get("created_at")
    try:
        datetime.fromisoformat(created)
    except (ValueError, TypeError):
        created = None
    return {
        "kind": _choice(usage.get("kind"), _KINDS),
        "outcome": _outcome(row, usage, events),
        "created_at": created, "elapsed_ms": _count(row.get("elapsed_ms")),
        "total_tokens": total, "skills": _skills(usage.get("skills")), "calls": calls, "events": events,
    }


def public_steps(steps, detail=None):
    """只有显式关联且与本轮相符的阶段才公开索引。旧轮次和实时进度保留原有里程碑。"""
    if not isinstance(steps, list):
        return []
    calls = detail and detail["calls"] or []
    events = detail and detail["events"] or []
    linked, starts, result = set(), {}, []
    for raw in steps:
        if not isinstance(raw, dict):
            continue
        label = _choice(raw.get("label"), _STEP_LABELS, None)
        ms = _count(raw.get("ms"))
        if not label or ms is None:
            continue
        step = {"label": label, "ms": ms}
        result.append(step)
        call = _count(raw.get("call_index"))
        event = _count(raw.get("event_index"))
        if call is not None and call < len(calls) and "event_index" not in raw:
            if call not in linked and _MODEL_STEPS.get(label) == calls[call]["stage"]:
                step["call_index"] = call
                linked.add(call)
        elif event is not None and event < len(events) and "call_index" not in raw:
            item = events[event]
            name = _EVENT_NAMES.get(item["operation"])
            if name and label == "正在核算" + name and event not in starts:
                step["event_index"] = event
                starts[event] = ms
            elif (name and starts.get(event) is not None and starts[event] <= ms and item["status"] != "unknown"
                  and label == name + ("已完成" if item["status"] == "ok" else "未完成")):
                step["event_index"] = event
                starts[event] = None
    return result


def public_row(row):
    item = {key: row[key] for key in ("request_id", "question", "quote", "answer", "detail", "status")}
    usage = row.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    item["execution"] = execution(row, usage)
    if usage.get("timeline"):
        item["timeline"] = public_timeline(usage["timeline"])
    steps = public_steps(usage.get("steps"), item["execution"])
    if steps:
        item["steps"] = steps
    if isinstance(usage.get("display"), list) and usage["display"]:
        item["display"] = public_display(usage["display"])
    return item
