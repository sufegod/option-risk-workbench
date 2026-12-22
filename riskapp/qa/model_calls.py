"""锁定原报告模型，核对请求和返回并记录每次调用。"""
import asyncio
from time import monotonic

from riskapp.integrations.models import client as models
from riskapp.qa.planning import agent_loop as qa_loop
from riskapp.qa.records import timeline

_MODEL_ERROR = "生成报告的原模型不可用或型号无法核实，已暂停提问。仍可查看已有问答。"
_COUNTS = ("input_tokens", "output_tokens", "reasoning_tokens", "total_tokens", "latency_ms")
_BINDING = ("provider", "model", "reasoning_effort")


def _binding(task, report):
    """档位、账号和型号必须显式存在，禁止回落到当前默认选择。"""
    try:
        result, analysis = task["result"], report["analysis"]
        selection = {key: task["inputs"][key] for key in _BINDING}
        calls = analysis["model_calls"]
        if (not all(isinstance(x, str) and x.strip() for x in selection.values())
                or task["model"] != selection["provider"] or report["model"] != selection["model"]
                or analysis["requested_model"] != selection["model"]
                or analysis["provider"] != selection["provider"]
                or analysis["reasoning_effort"] != selection["reasoning_effort"]
                or not calls or result["model_calls"] != calls
                or any(row[k] != v for row in (result, *calls) for k, v in selection.items())):
            raise ValueError
        actual = {row["actual_model"] for row in calls if row.get("actual_model")}
        spec, resolved = models._selection(**selection)
        if spec.checks.get("actual_model"):
            actual.add(spec.checks["actual_model"])
        if (len(actual) > 1 or resolved != selection or not models.provider_status(selection["provider"])["configured"]):
            raise ValueError
        return selection, next(iter(actual), None)
    except Exception:  # noqa: BLE001 隔离上游错误，避免把内部路径或凭据显示给用户
        raise ValueError(_MODEL_ERROR) from None


class QAModelError(ValueError):
    """保留脱敏的调用记录，失败不等于厂商用量为零。"""

    def __init__(self, message, usage):
        super().__init__(message)
        self.usage = usage


async def _complete_bound(selection, expected, instructions, payload, *, planning, usage, choosing=False, replan=False):
    calls = usage.get("calls", [])
    if len(calls) >= qa_loop.MAX_CALLS or replan and any(c["stage"] == "replan" for c in calls):
        qa_loop.stop(usage, "budget")
        raise QAModelError("本轮已达到模型调用或调整计划上限。", usage)
    stage = "choose" if choosing else "replan" if replan else "plan" if planning else "explain"
    timeline.emit(stage, "start")
    start = monotonic()
    reply = None
    status = "failed"
    try:
        reply = await models._complete(selection["provider"], instructions, payload, planning=planning,
                                       model=selection["model"], reasoning_effort=selection["reasoning_effort"])
    except asyncio.CancelledError:
        status = "interrupted"
        raise
    except Exception as exc:  # noqa: BLE001 不保存上游异常正文
        if isinstance(exc, TimeoutError) or isinstance(exc, models.ModelAccessError) and "超时" in str(exc):
            status = "timeout"
        raise QAModelError("原模型暂时无法回答，请稍后重试。未改用其他模型。", usage) from None
    else:
        if (any(getattr(reply, k, None) != v for k, v in selection.items())
                or expected and reply.actual_model and expected != reply.actual_model
                or reply.actual_effort and selection["reasoning_effort"] != reply.actual_effort):
            raise QAModelError(_MODEL_ERROR, usage)
        status = "ok"
        return reply
    finally:
        # 同题规划和解读分别计量。任一次缺项时该项整轮合计未知，已知分项仍保留。
        counts = {k: getattr(reply, k, None) for k in _COUNTS}
        if reply is None:
            counts["latency_ms"] = round((monotonic() - start) * 1000)
        calls = usage.setdefault("calls", [])
        calls.append({"stage": "replan" if replan else "plan" if planning else "explain", "status": status,
                      "model": selection["model"], "actual_model": getattr(reply, "actual_model", None),
                      "reasoning_effort": selection["reasoning_effort"], **counts})
        for k in _COUNTS:
            usage[k] = sum(c[k] for c in calls) if all(c[k] is not None for c in calls) else None
        timeline.emit(stage, status, start=start, call_index=len(calls)-1)
