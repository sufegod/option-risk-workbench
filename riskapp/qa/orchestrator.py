"""仅对一份已生成的正式报告取证。会话权限和问答存储由调用方管理。"""
import asyncio
import re

from riskapp.qa.analysis import BASE_SKILL, analyze, candidates
from riskapp.qa.calculations.history import history_demand, history_plan, model_history_plan
from riskapp.qa.calculations.local import local_plan
from riskapp.qa.evidence import retrieval as qa_retrieval
from riskapp.qa.evidence.cards import _report
from riskapp.qa.evidence.context import (
    _COVERAGE,
    _OVERVIEW,
    _SOURCE,
    _evidence,
    _months,
    _pick,
    _position_ids,
    _targets,
)
from riskapp.qa.evidence.metrics import _rank_fact as _rank_fact, coverage_fact
from riskapp.qa.evidence.rules import _rules, _skill
from riskapp.qa.model_calls import QAModelError, _binding, _complete_bound
from riskapp.qa.planning import agent_loop as qa_loop
from riskapp.qa.planning.dependencies import ranking_plan
from riskapp.qa.records import timeline
from riskapp.qa.records.execution import new_usage, record_interpretation
from riskapp.qa.records.validation import compose as _compose


def validate_task(task: dict) -> None:
    """只读校验，无模型推理、网关调用和正式任务写入。"""
    _binding(task, _report(task))


async def answer(task: dict, question: str, quote: str, history: list[dict]) -> dict:
    usage = task.get("_qa_usage") or new_usage()
    try:
        return await _answer(task, question, quote, history, usage)
    except (ValueError, asyncio.CancelledError):
        usage.setdefault("outcome", "failed")
        raise
    except Exception:
        usage["outcome"] = "interrupted"
        raise
    finally:
        qa_loop.finish(usage)


async def _answer(task, question, quote, history, usage):
    captured = task.get("_qa_rules")
    report = _report(task)
    selection, expected = _binding(task, report)
    timeline.emit("bind", "passed", day=report["as_of"], source=report["source"])
    if (re.search(r"保存|覆盖(?!了?多少|范围|率|天数)|写入|改写|提交|删除|下单|执行交易|重跑|重新生成报告|发起正式分析", question)
            or (re.search(r"(?:请|直接|帮我|务必).*(?:改仓|调仓|改成|改为|减至|平仓|增持|减持|重新分析)", question)
                and not re.search("假设|试算|如果|模拟一下", question))):
        usage.update(kind="rule", outcome="rule")
        timeline.emit("intent", "rule", topics=["rule"])
        return {"answer": "报告问答只读，不能修改或保存持仓、改写正式报告、重新分析或执行交易。原记录保持不变。",
                "model": selection["model"], "actual_model": None, "usage": usage}
    demands = {}
    blocked = qa_loop.exclusions(question)
    pending = qa_loop.dependent_history(question, report)
    ranking = ranking_plan(question, report)
    if not pending and qa_loop.excluded_metric(question) and re.search("过去|此前|历史|交易日|几天|多少天|几次|统计", question):
        plans = {"history": {"clarify": "请直接指定本轮需要核查的指标及区间，未查询被排除的指标。"}}
    elif pending and ranking:
        plans = {"rank": {"clarify": "请将按持仓关联核查历史与按贡献排序分开提问。"}}
    elif pending:
        plans = {"history": pending} if "clarify" in pending else {"linked": pending}
    elif ranking:
        plans = {"rank": ranking}
        if "positions" in blocked:
            plans["rank"] = {"clarify": "需要查看原报告持仓才能筛选排序，本轮未读取。"}
        elif ranking.get("retained") and "scenario" not in blocked:
            plans["scenario"] = {"from_rank": True}
        if ("clarify" not in ranking and ranking["scope"] == "all" and "positions" not in blocked
                and re.search(r"对比|比较|原净|原全仓|原来|变化|影响|前后", question)
                and not re.search(r"只看|仅看|不要|不要算|无需|不用|不必", question)):
            # 如需比较调整前后，模型可选独立核对原组合净额，也可直接采用试算表的原仓列。
            net = local_plan("全仓净" + ranking["field"] + "合计多少", "", [], report)
            if net and "clarify" not in net:
                plans["local"] = net | {"_optional": True}
        if "history" not in blocked:
            # 独立的历史子问可以随排序一起规划，历史依据始终是原市场。
            if re.search("此前|过去|之前|最近|历史", question):
                other = re.split(r"另外|另问|[？?。]", question)
                subject = next((p for p in other if re.search("此前|过去|之前|最近|历史", p)), "")
                history_args = subject, quote, history, report
                if params := history_plan(*history_args):
                    plans["history"] = params
                    demands["history"] = history_demand(*history_args)
    else:
        plans = candidates(question, quote, history, report, demands=demands)
        for key in blocked:
            plans.pop(key, None)
        if "positions" in blocked:
            plans.pop("local", None)
            plans.pop("scenario", None)
    # 有明确范围的逐日核查也由模型自主决定是否取证。保留识别结果只作越界/漏查校验。
    diagnostic = set(plans) == {"history"} and plans["history"].get("operation") == "diagnose"
    timeline.emit("intent", "done", topics=list(plans) or ["report"])
    if plans and not diagnostic:
        return await analyze(task, report, selection, expected, question, quote, history, plans, demands, usage)
    usage["kind"] = "report"
    try:
        skill = _skill(BASE_SKILL)
        if skill.tools:
            raise ValueError
        instructions = skill.planning + "\n" + skill.interpretation
        usage["skills"][skill.name] = skill.version
        timeline.skill(skill.name, skill.version)
        identified = _targets(report, question + quote)
        # 普通泛问只发送评级摘要与目录。精确点名的一项或一笔可以随题提供。
        narrow = (identified or quote or history or _position_ids(report, question) or _months(question)
                  or re.search(_SOURCE + r"|情景损益|净(?:额|敞口)|分母|分子", question)
                  or report["source"] == "simulated" and re.search("损益|亏|盈|损失|多少钱", question))
        if diagnostic or not narrow:
            payload = {"问题": question, "引用": quote, "证据卡": {}, "答题类型": "解释", "同版专业规则": {},
                       "相关前文": [history[-1]["question"][:400]] if history and history[-1].get("status") == "answered" and not _targets(report, question) else []}
            facts = []
            if not diagnostic:
                data = qa_retrieval.summary(report)
                payload["本轮证据"] = {"交易日": report["as_of"], "来源": data["市场"]}
                if re.search(_OVERVIEW + "|" + _COVERAGE, question):
                    payload["同版专业规则"] = _rules(report, [], usage["skills"], metrics=["alert_level"],
                                                     captured=captured)
                if sim := report.get("simulation"):
                    payload["本轮证据"]["模拟情景"] = _pick(sim, "scenario", "scenario_name", "strength_label", "portfolio")
                if re.search(_COVERAGE, question):
                    facts = [coverage_fact(data)] + [v for k, v in data.items() if k.endswith("缺项原因")]
        else:
            payload, facts = _evidence(report, question, quote, history, usage["skills"], captured=captured)
    except Exception:  # noqa: BLE001 隔离上游错误，避免把内部路径或凭据显示给用户
        raise ValueError("本轮问答所需的证据或解读规则暂时无法读取。") from None
    if payload.get("需澄清"):
        usage.update(kind="clarification", outcome="clarification")
        return {"answer": facts[0], "model": selection["model"], "actual_model": None, "usage": usage}
    if "_qa_progress" in task:
        task["_qa_progress"]({"label": "原模型解读报告", "call_index": len(usage["calls"])})
    usage["qa"] = {}
    payload.update(qa_retrieval.prepare(report, question))
    if blocked:
        payload["相关前文"] = []
        if "positions" in blocked:
            payload.get("本轮证据", {}).get("模拟情景", {}).pop("portfolio", None)
    reply = await _complete_bound(selection, expected, instructions + qa_retrieval.SELECT, payload,
                                  planning=False, usage=usage, choosing=True)
    try:
        choice = qa_retrieval.selection(reply.text)
        missing = qa_retrieval.missing_proof(report, question, quote, history, payload["证据卡"], choice,
                                             diagnostic=diagnostic)
        if missing:
            # 不替模型执行漏选的工具，也不放行未经核查的跨日结论。
            usage.update(kind="clarification", outcome="clarification")
            usage["calls"][-1]["validation"] = "rejected"
            timeline.emit("scope", "rejected", topics=missing)
            labels = {"history": "逐日记录", "positions": "持仓关联明细", "cases": "原报告匹配案例"}
            message = "本轮未取得" + "、".join(labels[k] for k in missing) + "，无法核实该问题。请重试。"
            return {"answer": message,
                    "model": reply.model, "actual_model": reply.actual_model, "usage": usage}
        if choice:
            call = usage["calls"][-1]
            if "clarify" in choice:
                usage.update(kind="clarification", outcome="clarification")
                call["validation"] = "passed"
                timeline.emit("decision", "clarification", topics=["clarify"])
                return {"answer": choice["clarify"], "model": reply.model, "actual_model": reply.actual_model, "usage": usage}
            reads, plan = choice["reads"], choice["plan"]
            call["stage"] = "plan"
            if (not qa_loop.check_reads(question, reads)
                    or any(not isinstance(k, str) or k in blocked for k in plan.get("operations", []))):
                call["validation"] = "rejected"
                qa_loop.stop(usage, "out_of_scope")
                return {"answer": "已按你的要求排除相关查询，当前资料无法核实该结论。",
                        "model": reply.model, "actual_model": reply.actual_model, "usage": usage}
            if plan:
                if plan.get("operations") != ["history"] or report["source"] != "real":
                    raise ValueError("本轮计算条件无法从原问题核实，请明确指标、时段或持仓条件。")
                metric = choice["metric"] or (plans["history"]["metrics"][0] if diagnostic else None)
                params = model_history_plan(question, quote, history, report, metric)
                if not params or "clarify" in params:
                    call["validation"] = "rejected"
                    usage.update(kind="clarification", outcome="clarification")
                    timeline.emit("scope", "clarification", topics=["history"])
                    return {"answer": (params or {}).get("clarify", "请指定需要核查的历史指标和日期。"),
                            "model": reply.model, "actual_model": reply.actual_model, "usage": usage}
                demands["history"] = history_demand(question, quote, history, report)
                return await analyze(task, report, selection, expected or reply.actual_model, question, quote, history,
                                     {"history": params}, demands, usage, initial=choice)
            timeline.emit("decision", "passed", topics=[qa_retrieval.METRICS.get(k, k) for k in reads])
            timeline.emit("route", "passed", actions=["read"])
            event = qa_loop.begin(usage, "read")
            cards, more, rules = qa_retrieval.read(report, reads, question, quote, history, usage["skills"],
                                                   captured=captured)
            timeline.emit("action", "ok" if cards else "failed", **event)
            if not cards:
                qa_loop.stop(usage, "no_evidence")
                raise ValueError("请求的明细未归档，无法核实。")
            payload = {**payload, "证据卡": {**payload["证据卡"], **cards},
                       "同版专业规则": {**payload["同版专业规则"], **rules}, "已补查": reads}
            facts = list(dict.fromkeys(more + facts))
            if "positions" in reads:
                payload["答题类型"] = "持仓"
            call["validation"] = "passed"
            if "_qa_progress" in task:
                task["_qa_progress"]({"label": "原模型解读报告", "call_index": len(usage["calls"])})
            reply = await _complete_bound(selection, expected or reply.actual_model, instructions + qa_retrieval.FINAL,
                                          payload, planning=False, usage=usage)
        else:
            timeline.emit("decision", "done", topics=["direct"])
        cards = dict(payload["证据卡"], Rating={"subject": "报告评级摘要", "values": payload["评级摘要"], "dir": "未知"})
        answer_text = _compose(reply.text, facts, cards, payload["答题类型"], stats=usage["qa"])
    except ValueError as exc:
        # 已返回的请求仍需计量，记录拦截原因时不保存被拒绝的回答正文。
        usage["calls"][-1]["validation"] = "rejected"
        timeline.emit("answer", "rejected")
        raise QAModelError(str(exc), usage) from None
    record_interpretation(usage)
    return {"answer": answer_text, "model": reply.model,
            "actual_model": reply.actual_model, "usage": usage}
