"""报告问答计算。模型发起取证，程序复核范围、权限及返回数据。"""
import asyncio
import json
import re
from time import monotonic

import yaml

from riskapp.qa.planning import agent_loop as qa_loop
from riskapp.qa.evidence import retrieval as qa_retrieval
from riskapp.qa.records import timeline
from riskapp.integrations.mcp.client import GatewayClient
from riskapp.integrations.mcp.qa_tools import HISTORY, SCENARIO, QAError
from riskapp.integrations.mcp.types import GatewayError
from riskapp.qa.calculations.local import local_compute, local_plan
from riskapp.qa.evidence.rules import _rules, _skill
from riskapp.qa.model_calls import _complete_bound
from riskapp.qa.planning import dependencies
from riskapp.qa.records.display import _Result
from riskapp.qa.records.validation import compose, explain_diagnosis
from riskapp.qa.calculations.history import history_demand, history_plan, validate_history_result
from riskapp.qa.calculations.limits import with_loss_limit
from riskapp.qa.records.execution import record_interpretation
from riskapp.qa.calculations.scenario import scenario_demand, scenario_plan, scenario_result_issue
from riskapp.qa.planning.scope import history_issue, proposal, scenario_issue

BASE_SKILL = "report_qa"
_TOOLS = {"history": HISTORY, "scenario": SCENARIO}
_SKILLS = {"history": "historical_statistics", "scenario": "scenario_analysis"}
_LABELS = {"local": "持仓补算", "history": "历史统计", "scenario": "情景试算"}
_STRENGTHS = {"light": "轻度", "medium": "中度", "strong": "重度", "standard": "标准"}
_DEMANDS = {"history": history_demand, "scenario": scenario_demand}
_CHECKS = {"history": history_issue, "scenario": scenario_issue}


def skill_dependencies():
    """供工作台展示的问答技能及其直接工具。映射来自问答执行时的同一份配置。"""
    return {BASE_SKILL: [], **{name: [_TOOLS[key]] for key, name in _SKILLS.items()}}


def candidates(question, quote, history, report, *, demands=None):
    # 只拆明确独立的子问。“其中多少天”及“合并后几次”仍留在同一次统计里。
    parts = re.split(r"(?:另外|另问|还有一个问题|再问一下)[，, ]*|(?<=[？?。])\s*(?=(?:过去|近\d|最近|全仓|\d+\s*月))",
                     question)
    # “这次为什么算不出？过去一个月出现过几次？”共享同一对象和缺失条件。
    if len(parts) > 1 and re.search(r"算不|缺失|缺项|没能|未参评|空白|横线|为空|没显示|没有(?:数值|数据|RR25)", parts[0]) and re.search("类似|这种|这样", parts[1]):
        parts = [question]
    # 历史频次与报告内的类似案例是两个证据来源，不能把后一句改变成同向幅度查询。
    if len(parts) == 1 and re.search("预警|交易日", question):
        parts = re.split(r"(?<=[？?。])(?=[^？?。]{0,22}(?:类似|相似|匹配)案例)", question)
    plans = {}
    for part in filter(str.strip, parts):
        args = part, quote, history, report
        sub = {k: v for k, v in (("history", history_plan(*args)), ("scenario", scenario_plan(*args))) if v}
        # “上回类似的是哪天”请求的是报告已匹配案例，不推定为全年同向幅度统计。
        if (re.search(r"(?:上回|上次|此前|最近一次).{0,10}(?:类似|相似)|(?:类似|相似).{0,6}案例", part)
                and not re.search(r"统计|过去|多少|频次|交易日|一个月|一年|走势|排名", part)):
            sub.pop("history", None)
        limited, limit_demand = with_loss_limit(*args, sub.get("scenario"))
        if limited:
            sub["scenario"] = limited
        trial = sub.get("scenario") or {}
        if trial.get("unsupported_shock") and history and history[-1].get("status") == "answered":
            prior = ((history[-1].get("usage") or {}).get("analysis") or {}).get("scenario") or {}
            if prior.get("quantities") and prior["quantities"] == trial["quantities"] and not prior.get("scenarios"):
                # 仅追加不支持的冲击，没有新张数要算。保留上一轮图表，避免再次调用或虚构结果。
                sub["scenario"] = {"clarify": "无法叠加自定义 IV 冲击。上一轮只改张数的试算仍可查看，"
                                              "其结果不包含这次冲击，不能据此推算冲击后的损益。"}
        if ("history" in sub and "scenario" in sub and
                re.search("假设|如果|若|冲击|叠加|调整后|减半后", part)):
            sub["history"] = {"clarify": "历史统计只适用于原市场，无法为假设变动后的指标计算历史结果。"}
        if not sub and (local := local_plan(*args)):
            if re.search("若|假定|假如|增减|缩小|扩大|调整后|调仓|一半|翻倍|减持|增持", part):
                sub["scenario"] = {"clarify": "请明确试算合约及目标张数，不能以原持仓替代调整后的结果。"}
            else:
                sub["local"] = local
        for key, params in sub.items():
            if key in plans and params != plans[key]:
                params = {"clarify": "请分开提问不同的" + _LABELS[key] + "条件。"}
            if demands is not None and key in _DEMANDS and "clarify" not in params:
                demands[key] = limit_demand if key == "scenario" and limit_demand else _DEMANDS[key](*args)
            plans[key] = params
    return plans


class _CoverageError(ValueError):
    """仅使用本地核对生成的提示，不透传外部返回的原文。"""


async def _compute(key, params, task, report, *, priority=None):
    public = timeline.params_for(key, params)
    if key == "local":
        timeline.emit("local", "start", **public)
        value = local_compute(report, params)
    else:
        timeline.emit("gateway", "start", **public)
        started = monotonic()
        try:
            value = await GatewayClient().call_qa(_TOOLS[key], trace_id=task["trace_id"],
                                                   request_id=task["_qa_request_id"], data_id=report["data_id"],
                                                   params=params)
        except (QAError, GatewayError, OSError, ValueError, asyncio.CancelledError) as exc:
            failure = "interrupted" if isinstance(exc, asyncio.CancelledError) else "failed"
            timeline.emit("receive", getattr(exc, "status", failure), start=started, **public)
            raise
        timeline.emit("receive", "ok", start=started, **public)
        if key == "history" and not await asyncio.to_thread(validate_history_result, report, params, value):
            raise _CoverageError("逐日记录与统计区间、指标或明细不一致，本次未展示该组统计。")
        if key == "scenario" and (issue := scenario_result_issue(report, params, value)):
            raise _CoverageError(issue)
        if key == "scenario" and priority:
            value = dependencies.prioritize_scenario(value, priority)
    try:
        return _Result.model_validate(value)
    except ValueError as exc:
        raise _CoverageError("返回明细未通过格式校验，本次未展示该组结果。") from exc


def _values(key, params, result):
    """保留原值，同时用程序提供带单位的同值展示，模型无须自行换算。"""
    fields = {"核算结论": result.summary, **result.facts, "来源": result.source,
              "限制": " ".join(result.limitations)}
    if key == "history":
        days = {n for k, n in result.facts.items() if type(n) is int and
                (k.endswith(("有效日", "缺失日", "日数")) or k in ("交易日总数", "命中日中分级缺失"))}
        fields["天数"] = "、".join(f"{n} 天" for n in sorted(days))
        n = params.get("count")
        if params.get("window"):
            fields["请求区间"] = result.facts.get("核查范围", result.source)
        elif params.get("period") == "sessions":
            fields["请求区间"] = f"{n} 个交易日"
        elif n:
            fields["请求区间"] = "1 年" if n == 12 else f"{n} 个月"
        for k, v in result.facts.items():
            if type(v) is not float:
                continue
            unit = "个百分点" if "百分点" in k else result.facts.get("单位")
            if unit:
                fields[k + "展示"] = f"{v:.4f} {unit}（约 {v:.2f} {unit}）"
        if params["operation"] in ("similar", "alerts"):
            fields["预警门槛"] = f"{params.get('min_level', 1)} 级"
            # 表头里的单位不会随数字进入逐句校验。短名单直接从已核实的表格附上各项等级。
            if params["operation"] == "alerts" and "命中明细" in fields:
                table = result.tables[-1]
                fields["命中明细"] = "；".join(
                    row[0] + " " + "、".join(
                        f"{name.removesuffix('（级）')} {level} 级"
                        for name, level in zip(table.columns[1:], row[1:], strict=True))
                    for row in table.rows)
    elif key == "scenario":
        if params["scenarios"]:
            fields["本轮指定比较对象（另列的原情景仅供对照）"] = "、".join(
                s["scenario"] + " " + _STRENGTHS[s["strength"]] for s in params["scenarios"])
        for table in result.tables:
            if "试算张数" in table.columns:
                fields["调整明细"] = "，".join(
                    f"{r[0]} {r[1]} 持仓由 {abs(r[2])} 张变为 {abs(r[3])} 张" for r in table.rows)
    return fields


def _denies_coverage(answer, confirmed, report):
    """已逐项核对的市场档位不能被表述成工具漏返。真正缺少评级仍可说明。"""
    params = confirmed.get("scenario") or {}
    if not params.get("scenarios") or not report.get("simulation"):
        return False
    named = "|".join(_STRENGTHS[s["strength"]] for s in params["scenarios"])
    target = rf"(?:{named}|第[一二三123](?:种|档)(?:冲击)?(?:强度)?)"
    missing = r"(?:缺少|缺失|未提供|没有提供|没有返回|未返回|未给出|没有可用)"
    return bool(re.search(rf"{missing}.{{0,6}}{target}|{target}(?:的试算|情景|档位|数据|结果|本次|暂时)*{missing}", answer))


async def resolve_subject(task, report, question, pending, usage, infer, base):
    """模型先请求关联明细，再决定是否按新证据补查。用户的时段和门槛跨步骤保持不变。"""

    calls = usage["calls"]
    timeline.emit("route", "passed", actions=["read"], reason="pending")
    event = qa_loop.begin(usage, "read", scope="linked")
    raw = dependencies.association_evidence(report)
    leaders = raw.get("leaders", [])
    hits = raw.get("counts", {})
    timeline.emit("action", "ok", **event, hits=max(hits.values(), default=0), metrics=leaders)
    timeline.emit("read", "done", topics=["positions"])
    data = raw.get("summary") or raw.get("clarify") or "没有可核实的关联明细。"
    if raw.get("summary"):
        output = _Result.model_validate(raw)
        usage["display"].append(output.model_dump(exclude={"summary", "facts"}))
    rules = _rules(report, ["portfolio"], usage["skills"], metrics=list(hits), captured=task.get("_qa_rules"))
    if raw.get("clarify") or not leaders:
        qa_loop.stop(usage, "no_evidence")
        return None, data + " 未确定统计对象，未查询历史。", rules
    if len(leaders) != 1:
        qa_loop.stop(usage, "ambiguous")
        return None, data + " 多项并列，请指明希望核查哪一项的历史。", rules
    options = {k: v for k, v in qa_retrieval.METRICS.items() if v in leaders}
    context = {"问题": question, "已核实": data, "各预警重合笔数": hits, "可选指标": options,
               "约束": pending["params"], "剩余动作": qa_loop.MAX_ACTIONS - len(usage["actions"])}
    task.get("_qa_progress", lambda _: None)({"label": "原模型调整计划", "call_index": len(calls)})
    call_index = len(calls)
    reason = None
    try:
        text = await infer(base.planning + qa_loop.REPLAN, context, True, replan=True)
    except ValueError:
        # 可能在调用登记前就已耗尽预算，不能将上一轮规划改判成失败。
        revision = None
        reason = usage.get("stop_reason") or "tool_failed"
    else:
        try:
            revision = qa_retrieval.selection(text) if isinstance(text, str) else None
        except ValueError:
            revision = None
    revision = revision if isinstance(revision, dict) else {}
    plan = revision.get("plan")
    if not reason:
        if "positions" in (revision.get("reads") or []):
            reason = "duplicate"
        elif set(revision) == {"clarify"} and revision["clarify"]:
            reason = "ambiguous"
        elif (revision.get("clarify") or revision.get("reads") != [] or revision.get("metric") != leaders[0]
              or not isinstance(plan, dict) or plan.get("operations") != ["history"]
              or not proposal(json.dumps(plan), {"history": True})
              or plan["history"]["relation"] not in ("single", "unspecified")):
            reason = "out_of_scope"
    if reason:
        if len(calls) > call_index and calls[call_index].get("stage") == "replan":
            current = calls[call_index]
            if current.get("status") == "ok":
                current["validation"] = "passed" if reason == "ambiguous" else "rejected"
        timeline.emit("adjust", "passed" if reason == "ambiguous" else "rejected", reason=reason)
        qa_loop.stop(usage, reason)
        return None, data + " 未能确认对应的历史指标，未执行统计。", rules
    timeline.emit("adjust", "passed", reason="linked", metrics=leaders, hits=hits[leaders[0]], depends_on=[1])
    return revision, data, rules


async def analyze(task, report, selection, expected, question, quote, history, plans, demands, usage, *, initial=None):

    progress = task.get("_qa_progress", lambda _: None)
    pending = plans.pop("linked", None)
    ranking = plans.get("rank") if "clarify" not in plans.get("rank", {}) else None
    issues = [p["clarify"] for p in plans.values() if "clarify" in p]
    plans = {k: p for k, p in plans.items() if "clarify" not in p}
    usage.update(kind="calculation", display=[], analysis={})
    calls, events, display = usage["calls"], usage["events"], usage["display"]
    guided = initial is None
    actual = usage["calls"][-1].get("actual_model") if initial else None

    async def infer(instructions, payload, planning, *, replan=False, choosing=False):
        nonlocal actual
        reply = await _complete_bound(selection, expected or actual, instructions, payload, planning=planning,
                                      usage=usage, replan=replan, choosing=choosing)
        actual = reply.actual_model or actual
        return reply.text

    def result(answer="", detail="", outcome=None):
        if outcome:
            usage["outcome"] = outcome
        elif detail:
            usage["outcome"] = "failed"
        return {"answer": answer, "detail": detail, "model": selection["model"],
                "actual_model": actual, "usage": usage}

    if pending:
        plans["history"] = pending["params"]
        demands["history"] = pending["demand"]
    if not plans:
        usage["kind"] = "clarification"
        return result("\n\n".join(issues), outcome="clarification")
    try:
        base = _skill(BASE_SKILL)
        if base.tools:
            raise ValueError
        if base.name not in usage["skills"]:
            timeline.skill(base.name, base.version)
        usage["skills"][base.name] = base.version
    except (ValueError, OSError, TypeError, yaml.YAMLError):
        return result(detail="无法读取报告问答规则。")
    specialists = {}
    for key in list(plans):
        if key not in _SKILLS:
            continue
        try:
            skill = _skill(_SKILLS[key])
            if skill.tools != [_TOOLS[key]]:
                raise ValueError
            specialists[key] = skill
            usage["skills"][skill.name] = skill.version
            timeline.skill(skill.name, skill.version)
        except (ValueError, OSError, TypeError, yaml.YAMLError):
            issues.append(_LABELS[key] + "规则暂不可用。")
            del plans[key]
    if not plans:
        return result(detail="\n".join(issues))
    # 阶段开始时间包含准备上下文的时间。真实调用耗时另由模型或计算事件记录。
    if not initial:
        progress({"label": "原模型确认计算范围", "call_index": len(calls)})
    context = {"问题": question, "引用": quote, "候选": list(plans), "报告日": report["as_of"],
               "市场": report["source"], "已排除": list(issues)}
    if ranking:
        context["排序范围"] = ranking
        if plans.get("local", {}).get("_optional"):
            context["可选补查"] = "如确需核对原全仓净额可选 local，试算结果已有原仓对照时可以省略。"
    if plans.get("scenario", {}).get("unsupported_shock"):
        context["已排除"].append("已经拒绝自定义冲击。scenario 只请求在原行情下计算明确指定的持仓调整。")
    if "scenario" in plans:
        context["基准持仓"] = [[p.get("contract_id"), p.get("expiry"), p.get("quantity")]
                            for p in (report.get("portfolio") or {}).get("positions", [])]
        context["原情景"] = {k: v for k, v in (report.get("simulation") or {}).items()
                          if k in ("scenario", "strength", "portfolio")}
        if plans["scenario"].get("loss_limit"):
            context["本次损失限额（元）"] = plans["scenario"]["loss_limit"]
    recent = []
    for row in reversed(history[-2:]):
        if row.get("status") != "answered":
            break
        confirmed = (row.get("usage") or {}).get("analysis") or {}
        if not confirmed:
            break
        if confirmed.keys() & plans.keys() & _DEMANDS.keys():
            recent.append(row.get("question", "")[:400])
    if recent:
        context["相关前文（从旧到新）"] = recent[::-1]
    try:
        if initial is None:
            context.update(qa_retrieval.prepare(report, question))
            rules = "\n".join(s.planning for s in specialists.values())
            if pending:
                context["候选"] = ["positions"]
                context["待定统计"] = pending["params"]
                prompt = base.planning + qa_loop.LINK
            else:
                prompt = (base.planning + "\n" + rules + qa_retrieval.SELECT +
                          "\n本轮明确要求计算。只输出取证 JSON，遵守所问范围。")
                if ranking:
                    prompt += "\n已给出排序范围，rank 直接读取持仓，勿另取明细。按比例调整选中持仓需在同一份计划中附上 scenario。"
            text = await infer(prompt, context, True)
            initial = qa_retrieval.selection(text)
    except ValueError as exc:
        if calls:
            calls[-1]["validation"] = "rejected"
        timeline.emit("scope", "rejected")
        return result(detail=str(exc))
    if initial and "clarify" in initial:
        calls[-1]["validation"] = "passed"
        timeline.emit("decision", "clarification", topics=["clarify"])
        return result(initial["clarify"], outcome="clarification")
    cards, facts, extra_rules = {}, [], {}
    if pending:
        if not initial or initial["plan"] or initial["reads"] != ["positions"]:
            calls[-1]["validation"] = "rejected"
            timeline.emit("scope", "rejected", topics=["positions"])
            qa_loop.stop(usage, "out_of_scope")
            return result("必须先核对各项预警与持仓的关联，未以综合等级替代。", outcome="clarification")
        calls[-1]["validation"] = "passed"
        initial, summary, extra_rules = await resolve_subject(task, report, question, pending, usage, infer, base)
        if not initial:
            return result(summary, outcome="partial" if display else "clarification")
        # 模型只能在唯一重合项上确认统计意图，时间、门槛和精确参数始终取自用户原问题。
        names = [initial["metric"]]
        plans["history"] = pending["params"] | {"metrics": names}
        demands["history"] = pending["demand"] | {"metrics": names}
        facts.append(summary)
        cards["linked"] = {"subject": "持仓与预警关联", "dir": "未知", "values": {"关联结论": summary}}
    requested = proposal(json.dumps(initial["plan"]), plans) if initial else None
    if not requested or (initial["metric"] and initial["metric"] not in plans.get("history", {}).get("metrics", [])
                         and not (initial["metric"] == "rr25_change" and "rr25" in plans.get("history", {}).get("metrics", []))):
        timeline.emit("scope", "rejected")
        calls[-1]["validation"] = "rejected"
        ops = initial["plan"].get("operations") if initial else None
        duplicate = isinstance(ops, list) and len(set(map(str, ops))) != len(ops)
        qa_loop.stop(usage, "duplicate" if duplicate else "out_of_scope")
        return result(detail="原模型未能确认本轮计算范围。请明确指标、时段或持仓条件后再试。")
    reads = initial["reads"]
    selected = requested["operations"]
    banned = qa_loop.exclusions(question)
    allowed_reads = qa_loop.check_reads(question, reads)
    if allowed_reads and ranking and "positions" in reads:
        reads = [k for k in reads if k != "positions"]
    ordered = [*(["read"] if reads else []), *selected]
    over_budget = len(ordered) + len(usage.get("actions", [])) > qa_loop.MAX_ACTIONS
    required = {k for k, v in plans.items() if not v.get("_optional")}
    if (not required.issubset(selected) or banned.intersection(selected) or not allowed_reads
            or ranking and ("rank" not in selected or "scenario" in selected and selected.index("rank") > selected.index("scenario"))
            or over_budget):
        calls[-1]["validation"] = "rejected"
        timeline.emit("scope", "rejected")
        qa_loop.stop(usage, "budget" if over_budget else "out_of_scope")
        return result("取证顺序、范围或动作数未通过核对，请分开提问或明确要核查的条件。", outcome="clarification")
    plans = {k: {p: v for p, v in plans[k].items() if p != "_optional"} for k in selected}
    timeline.emit("decision", "done", guided=guided, topics=requested["operations"] + [qa_retrieval.METRICS.get(k, k) for k in reads])
    for key in list(plans):
        if ranking and key == "scenario":
            if requested[key] != {"portfolio_mode": "adjust", "dimension": "unspecified", "requested_count": None,
                                  "explicit_levels": [], "explicit_scenarios": []}:
                calls[-1]["validation"] = "rejected"
                timeline.emit("scope", "rejected")
                qa_loop.stop(usage, "out_of_scope")
                return result("排序试算只允许对选中的持仓按指定比例调整张数。", outcome="clarification")
        elif key in _CHECKS:
            issue = _CHECKS[key](demands[key], requested[key], plans[key])
            usage.setdefault("scope", {})[key] = {"asked": demands[key], "model": requested[key], "issue": issue}
            if issue:
                timeline.emit("scope", "rejected", topics=[key])
                issues.append(issue)
                del plans[key]
    if not plans:
        calls[-1]["validation"] = "rejected"
        return result("\n\n".join(facts + issues), outcome="partial" if facts else "clarification")
    calls[-1]["validation"] = "passed" if len(plans) == len(requested["operations"]) else "partial"
    if not pending:
        timeline.emit("route", "passed", actions=[k for k in ordered if k == "read" or k in plans])
    if reads:
        event = qa_loop.begin(usage, "read")
        cards, facts, extra_rules = qa_retrieval.read(report, reads, question, quote, history, usage["skills"],
                                                      captured=task.get("_qa_rules"))
        timeline.emit("action", "ok", **event)
    linked_step = None
    for key, params in plans.items():
        if key == "rank":
            event = qa_loop.begin(usage, key, scope="all" if params["scope"] == "all" else "region",
                                  greek=params["field"], top=params["count"])
            ranked = dependencies.rank_positions(report, params)
            selected_ids = ranked.get("selected", [])
            timeline.emit("action", "partial" if ranked.get("clarify") else "ok", **event, hits=len(selected_ids))
            if ranked.get("summary"):
                output = _Result.model_validate(ranked)
                display.append(output.model_dump(exclude={"summary", "facts"}))
                facts.append(output.summary)
                cards[key] = {"subject": output.title, "dir": "未知", "values": _values(key, params, output)}
                usage["analysis"][key] = params
            if ranked.get("clarify") or ("scenario" in plans and not ranked.get("scenario")):
                qa_loop.stop(usage, "ambiguous" if ranked.get("summary") else "no_evidence")
                return result("\n\n".join(dict.fromkeys(facts + [ranked.get("clarify") or "无法确定试算范围。"])),
                              outcome="clarification")
            if "scenario" in plans:
                linked_step = event["number"]
                plans["scenario"] = ranked["scenario"]
            continue
        depends = [1] if pending else [linked_step] if key == "scenario" and linked_step else []
        action = qa_loop.begin(usage, key, depends_on=depends, metrics=params.get("metrics", []),
                               count=params.get("count"), period=params.get("period"),
                               operation=params.get("operation"), window=params.get("window"),
                               reason="ranked" if linked_step and key == "scenario" else "linked" if pending else "")
        timeline.emit("scope", "passed", **timeline.params_for(key, params))
        event_index = len(events)
        progress({"label": "正在核算" + _LABELS[key], "event_index": event_index})
        start = monotonic()
        status = "interrupted"
        try:
            output = await _compute(key, params, task, report, priority=ranking["field"] if ranking and key == "scenario" else None)
            if key == "history" and ("scenario" in plans or issues):
                output.limitations.insert(0, "历史统计仅针对原报告的市场条件，不包含假设变动。")
        except QAError as exc:
            status = exc.status
            issues.append(_LABELS[key] + "未完成。" + str(exc))
        except _CoverageError as exc:
            status = "incomplete"
            issues.append(str(exc))
        except (GatewayError, OSError, TypeError, KeyError, ValueError) as exc:
            status = "failed"
            issues.append(str(exc) if key == "local" and type(exc) is ValueError
                          else _LABELS[key] + "结果无法核实。")
        else:
            status = "ok"
            usage["analysis"][key] = params
            display.append(output.model_dump(exclude={"summary", "facts"}))
            timeline.emit("data", "passed", event_index=event_index, start=start, **timeline.result_counts(output))
            if key == "scenario" and linked_step:
                facts.insert(0, output.summary)
            else:
                facts.append(output.summary)
            if key == "history" and params["operation"] == "diagnose":
                # 当日缺口独立于此前 N 日的分母，问到两者时分别说明原报告与复算结果。
                name = params["metrics"][0]
                gap = next((g.get("reason") for g in report.get("missing_indicators", []) if g.get("name") == name), None)
                if (gap and output.facts.get("末个交易日") != report["as_of"] and
                        re.search("这次|本次|今天|当日|报告日", question)):
                    dated = f"当日（{report['as_of']}）"
                    facts.insert(0, "报告日" + gap[2:] if gap.startswith(dated) else f"报告日（{report['as_of']}）{gap}")
                facts.extend(n for n in output.limitations if "未覆盖之后" in n)
            cards[key] = {"subject": output.title, "dir": "未知", "values": _values(key, params, output)}
        finally:
            if status != "ok" and (key == "local" or status == "incomplete"):
                timeline.emit("local" if key == "local" else "data", status,
                              event_index=event_index, start=start, topics=[key])
            timeline.emit("action", "ok" if status == "ok" else "failed", **action)
            events.append({"operation": _TOOLS.get(key, "local"), "status": status,
                           "elapsed_ms": round((monotonic() - start) * 1000)})
        progress({"label": _LABELS[key] + ("已完成" if status == "ok" else "未完成"), "event_index": event_index})
    if not display:
        if cards and issues:
            known = facts or [str(card["values"].get("缺口")) for card in cards.values() if card["values"].get("缺口")]
            if known:
                return result("\n\n".join(known + issues), outcome="partial")
        return result(detail="\n".join(issues))
    if issues:
        display[0]["limitations"] = issues + display[0]["limitations"]
        # 失败的子问不能让模型改用推断补齐。已经核实的结论和图表照常显示。
        return result("\n\n".join(facts), outcome="partial")
    follow = (qa_loop.follow_sources(question, plans["history"]) if not pending and not ranking and not reads
              and "history" in cards and len(calls) == 1 and len(usage["actions"]) < qa_loop.MAX_ACTIONS
              and plans["history"].get("operation") != "diagnose" else [])
    progress({"label": "原模型解读核算结果", "call_index": len(calls)})
    instructions = "\n".join([base.planning, *(s.interpretation for k, s in specialists.items() if k in cards),
                              base.interpretation, ("按卡中核算结论先回答全部所问结果。表、图、算式、来源和限制由页面附列。"
                                                    "不猜测未核实的部分。对计算条件及关键缺项给出简短解释。"
                                                    "普通比较直接说结果和原因，不重复页面附列的通用限制或无关指标。"
                                                    "用户要求只给结果时直接给数值和必要单位。问过的具体日期、限额状态与超额必须正面回答。"
                                                    "若有多组对照，概括规律和关键例外即可，避免逐行复述。问算式时保留一次。"
                                                    "额外附列的原情景仅供对照，不算作另一个请求档位。"
                                                    "对比时每个等级或幅度都带上相应单位，不合用末项的单位。"
                                                    "问到具体日期且有短名单时直接列出日期，缺失样本单独说明。")])
    names = []
    if "scenario" in cards or "local" in cards or "rank" in cards:
        names.append("portfolio")
    metrics = plans["history"]["metrics"] if "history" in cards else []
    instructions += qa_retrieval.FINAL
    if pending:
        instructions += "\n分别用 linked、history 两张证据卡回答持仓重合和该项市场预警天数。不能将预警日数解释为持仓损失日数。"
    if ranking:
        instructions += ("\n先用 scenario 卡原样引用净额前后值，再用 rank 卡给出入选合约代码。"
                         "没有试算时只报筛选结果。只使用条件式，例如‘若将入选持仓减半，组合净额将…’。"
                         "不写系统操作、免责声明或任何已执行动作的表述。")
    diagnostic = plans.get("history", {}).get("operation") == "diagnose"
    if diagnostic:
        instructions += ('\n系统负责逐日数据和原因原文。只返回 [{"id":"history","t":"引用逐日核查"}]。'
                         '若证据显示 Delta 跨度超过上限且用户追问原因，则将 t 改为“解释插值限制”。'
                         '不得复述逐日事实。只有另有持仓或案例子问，才附上引用其对应证据卡的条目。')
    payload = {"问题": question, "引用": quote, "本轮证据": facts, "证据卡": cards, "不可计算": issues,
               "答题类型": "问答计算", "同版专业规则": extra_rules | _rules(
                   report, names, usage["skills"], metrics=metrics, captured=task.get("_qa_rules"))}
    try:
        if follow:
            prompt = instructions.replace(qa_retrieval.FINAL, "") + (
                '\n现有证据足够就按答案格式直接回答。若还需核对同一问题中的原报告明细，'
                '仅允许一次从可补查中申请，格式为 {"evidence":["目录键"]}。不能再申请计算。')
            text = await infer(prompt, payload | {"可补查": follow}, False, choosing=True)
            extra = qa_retrieval.selection(text)
            if (extra and extra.get("reads") and not extra.get("plan") and set(extra["reads"]) <= set(follow)
                    and qa_loop.check_reads(question, extra["reads"])):
                calls[-1].update(stage="replan", validation="passed")
                topics = [qa_retrieval.METRICS.get(k, k) for k in extra["reads"]]
                source_step = usage["actions"].index("history") + 1
                timeline.emit("adjust", "passed", reason="supplement", topics=topics, depends_on=[source_step])
                event = qa_loop.begin(usage, "read", depends_on=[source_step], topics=topics)
                added, more, rules = qa_retrieval.read(report, extra["reads"], question, quote, history,
                                                        usage["skills"], captured=task.get("_qa_rules"))
                timeline.emit("action", "ok" if added else "failed", **event)
                if not added:
                    qa_loop.stop(usage, "no_evidence")
                    return result("\n\n".join(facts + ["原报告未提供所需明细。"]), outcome="partial")
                cards.update(added)
                facts.extend(more)
                payload["同版专业规则"].update(rules)
                progress({"label": "原模型解读核算结果", "call_index": len(calls)})
                text = await infer(instructions, payload, False)
        else:
            text = await infer(instructions, payload, False)
        stats = usage["qa"] = {}
        unexpected = qa_retrieval.selection(text)
        if unexpected:
            repeated = (any(k in usage.get("actions", []) for k in unexpected.get("plan", {}).get("operations", ()))
                        or unexpected.get("reads") and "read" in usage.get("actions", []))
            qa_loop.stop(usage, "duplicate" if repeated else "budget" if len(calls) == qa_loop.MAX_CALLS else "out_of_scope")
            raise ValueError("取证已结束，不执行额外请求。")
        if diagnostic:
            answer = explain_diagnosis(text, cards, facts, stats)
        else:
            answer = compose(text, facts, cards, "问答计算", stats=stats)
        reason = ("evidence" if stats["replaced"] else "format" if stats["fallback"]
                  else "coverage" if _denies_coverage(answer, usage["analysis"], report)
                  else "real_money" if report["source"] == "real" and re.search(
                      r"[\d一二三四五六七八九十百千万亿]\s*(?:万|亿)?元", answer) else "")
        if pending and not reason:
            days = cards["history"]["values"].get("命中日数")
            if (not re.search("关联|重合|命中.{0,6}笔|持仓|仓位", answer) or
                    not re.search(rf"(?<!\d){days if days is not None else r'[0-9]+'}\s*(?:天|个?交易日)", answer)):
                reason = "coverage"
        if linked_step and "scenario" in cards and not reason:
            field = ranking["field"].title()
            values = cards["scenario"]["values"]
            before, after = [values[k + field] for k in ("原全仓净 ", "调整后全仓净 ")]
            flat = answer.replace(",", "").replace("−", "-")
            nums = re.findall(r"(?<![\d.])[+-]?\d+(?:\.\d+)?", flat)
            amounts = [float(v) for v in nums]
            if (not all(round(v, 2) in amounts for v in (before, after))
                    or amounts.index(round(before, 2)) > amounts.index(round(after, 2))
                    or not all(str(code) in flat for code in selected_ids)):
                reason = "coverage"
        if reason:
            stats["summary_reason"] = reason
            answer = "\n\n".join(facts)
            display[0]["limitations"].append("模型表述未能完整核实，展示程序核算结果。")
        for block in display:
            block["limitations"] = [note for note in block["limitations"] if note not in answer]
        record_interpretation(usage)
        return result(answer)
    except ValueError as exc:
        timeline.emit("answer", "fallback")
        rejected = calls[-1]["status"] == "ok"
        if rejected:
            calls[-1]["validation"] = "rejected"
            if facts and (ranking or pending or usage.get("stop_reason")):
                usage["qa"] = {"fallback": True, "kept": 0, "replaced": 0}
                display[0]["limitations"].append("答复表述未通过核对，展示程序核算结果。")
                return result("\n\n".join(facts), outcome="fallback")
        return result("\n\n".join(facts), "解读未完成，仅展示程序核算结果。" + str(exc),
                      outcome="fallback" if rejected else "partial")
