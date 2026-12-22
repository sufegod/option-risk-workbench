"""单次任务的 Skill 加载、计划核验和顺序执行。"""

import asyncio
import json
import re
from copy import deepcopy
from datetime import date
from time import perf_counter

import httpx
from pydantic import TypeAdapter

from riskapp.agent import planning as analysis_loop
from riskapp.integrations.models import client as models
from riskapp.agent import skill_loader as skill_catalog
from riskapp.integrations.mcp.contracts import AlertLevel, ToolRequest
from riskapp.integrations.mcp.client import GatewayClient
from riskapp.integrations.mcp.types import GatewayError, GatewayResult
from riskapp.integrations.models.client import (ModelAccessError, generate_task_plan as generate_plan, generate_report_text,
                            select_mode, validate_plan)
from riskapp.reports.formatting import CASE_NAMES, FEATURE_NAMES
from riskapp.reports.storage import canonical
from riskapp.runtime.records.tracing import TraceStore


from riskapp.agent.skill_loader import (MARKET, RISK, CASE, REPORT, DEFAULT_GOAL, ROOT as SKILLS, load_catalog)
from riskapp.agent.intent import highlights, intent_choices, requested_skills, specialist_keys
from riskapp.reports.interpretation import prepare_reading, assemble, unsupported_scope


class ExecutionError(RuntimeError):
    """任务终止时可向本地用户显示的错误。"""


_REQUIRED = (MARKET, RISK, REPORT)
_CASE_SKIPPED = ("disabled", "unauthorized", "unavailable")


def _tool_block(snapshot, tool):
    """只看网关内置服务和完整工具名，管理目录中的未授权项不属于分析目录。"""
    service = snapshot["services"].get(tool.split("__", 1)[0])
    if not service:
        return "unavailable"
    if not service["enabled"] or service["status"] == "disabled":
        return "disabled"
    if tool not in snapshot["allowlist"]:
        return "unauthorized"
    if service["status"] != "online" or tool not in snapshot["tools"]:
        return "unavailable"
    return None


async def check_analysis_tools():
    """在网页接纳任务前读取当前网关目录，不执行金融工具、不调用模型。"""
    gateway = GatewayClient()
    try:
        if hasattr(gateway, "status"):
            snapshot = await gateway.status()
            blocks = {tool: _tool_block(snapshot, tool) for tool in _REQUIRED}
        else:
            # 兼容仅提供 MCP 发现与调用的离线执行器。
            available = {item["name"] for item in await gateway.list_tools()}
            blocks = {tool: "unavailable" for tool in _REQUIRED if tool not in available}
    except (GatewayError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, TimeoutError):
        raise ExecutionError("无法核对必需工具，请检查 MCP 网关连接。") from None
    reasons = {"disabled": "所属服务已停用", "unauthorized": "工具未授权", "unavailable": "服务离线或工具不可用"}
    blocked = [f"{tool}（{reasons[code]}）" for tool, code in blocks.items() if code]
    if blocked:
        raise ExecutionError("无法开始综合分析，请在 MCP 网关管理中检查必需工具 " + "、".join(blocked) + "。")


async def _case_block(gateway):
    """当 Case 未进入已授权目录或调用期间发生状态变化时才读取管理状态。"""
    if not hasattr(gateway, "status"):
        return None
    try:
        return _tool_block(await gateway.status(), CASE)
    except (GatewayError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, TimeoutError):
        return None


def _catalog(discovered, mode, skill):
    from riskapp.integrations.mcp.plugins import BUSINESS_TOOLS

    available = {entry["name"] for entry in discovered}
    required = [name for name in skill.tools if name != CASE or name in available]
    risk_mode = mode if mode in ("surface", "portfolio") else "comprehensive"
    catalog = []
    for name in required:
        if name not in available:
            raise ExecutionError(f"网关目录缺少必需工具：{name}")
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        if name == RISK:
            schema.update(properties={"mode": {"type": "string", "enum": [risk_mode]}}, required=["mode"])
        service, operation = name.split("__")
        catalog.append({"name": name, "description": BUSINESS_TOOLS[service][operation][0],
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


def _quality_label(code):
    if code == "incomplete_500_day_window":
        return "此前不足 500 个交易日"
    for prefix, reason in (("missing_", "缺少有效观测"), ("insufficient_baseline_", "历史有效观测不足")):
        if code.startswith(prefix) and code[len(prefix):] in FEATURE_NAMES:
            return FEATURE_NAMES[code[len(prefix):]] + reason
    return code


def _local_market_narrative(risk):
    source = MARKET_SOURCES[risk["source"]]
    level = risk["alert_level"]
    pieces = [f'{risk["as_of"]} {source}截面，' + ("正式等级不可评估。" if level is None else f"正式预警等级为{level}级。")]
    keys = risk.get("triggers", [])
    if keys:
        pieces.append("触发项为" + "、".join(FEATURE_NAMES.get(k, k) for k in keys) + "。")
    elif level == 0:
        pieces.append("当日有效指标均未触发预警。" if risk.get("missing_indicators") else "当日无触发项。")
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
    if risk.get("quality_flags") and not risk.get("missing_indicators"):
        pieces.append("质量说明为" + "、".join(_quality_label(code) for code in risk["quality_flags"]) + "。")
    return "".join(pieces)


def _qualitative_sentence(text, risk):
    sentence = text.strip()
    if unsupported_scope(sentence, risk):
        return None
    source = risk.get("source")
    if source in CONFLICTING_MARKET and CONFLICTING_MARKET[source].search(sentence):
        return None
    inspected = re.sub(r"(?<![a-zA-Z0-9])RR25(?![a-zA-Z0-9])", "", sentence, flags=re.I)
    if (not re.search(r"[一-鿿]", inspected)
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


def _validate_report(report, risk, trace_id, data_id, *, analysis, case, narrative):
    if not isinstance(report, dict):
        raise ExecutionError("Report 未返回结构化报告。")
    expected = {"trace_id": trace_id, "data_id": data_id, "source": risk["source"], "as_of": risk["as_of"],
                "alert_level": risk["alert_level"], "triggers": risk.get("triggers", []),
                "analysis": dict(analysis), "case": case, "narrative": narrative}
    if "reading" in analysis:
        expected["reading"] = expected["analysis"].pop("reading")
    if "supplemental" in analysis:
        expected["supplemental"] = expected["analysis"].pop("supplemental")
    elif "supplemental" in report:
        raise ExecutionError("归档报告含有未申请的补充分析。")
    # 所有归档路径都必须保留原始风险证据，包含空值及模拟/情景标记。
    expected.update({k:risk[k] for k in ("simulation", "portfolio", "features", "quality_flags",
                                          "workbench", "scenario", "rule_version", "evidence_ref",
                                          "provider", "baseline", "calibration", "valid_indicator_count",
                                          "missing_indicators") if k in risk})
    for field, value in expected.items():
        if field not in report or canonical(report[field]) != canonical(value):
            raise ExecutionError(f"归档报告字段与量化证据不一致：{field}")
    if any(k in report and k not in risk for k in ("simulation", "scenario", "workbench", "portfolio")):
        raise ExecutionError("归档报告含有当前任务未提供的情景或工作台信息。")
    if report["alert_level"] is not None:
        TypeAdapter(AlertLevel).validate_python(report["alert_level"])


def _check_desk(risk, workbench, frozen_id):
    """绑定真实基准、所选持仓与可选叠加分支，防止分支串用。"""
    port = risk.get("portfolio") or {}
    sc = risk.get("scenario")
    # data_id 对应行情、历史及配置的整体冻结包。base_data_id 对应其中的原始行情，
    # Risk 先通过 verify_frozen 逐字段核对，两者内容不同，散列也必须不同。
    if (not frozen_id or risk.get("data_id") != frozen_id or not workbench.get("base_data_id")
            or workbench["base_data_id"] == frozen_id or risk.get("source") != "real"
            or canonical(risk.get("workbench")) != canonical(workbench)
            or port.get("id") != workbench["portfolio"] or port.get("source") != "simulated"):
        raise ExecutionError("风险评估与工作台持仓或基准输入不一致。")
    if workbench["scenario"] is None:
        if "scenario" not in risk or sc is not None:
            raise ExecutionError("未选择叠加场景，风险返回与工作台输入不一致。")
    elif (not isinstance(sc, dict) or sc.get("id") != workbench["scenario"]
          or sc.get("strength") != workbench["strength"] or sc.get("source") != "simulated"
          or sc.get("base_data_id") != workbench["base_data_id"] or not sc.get("branch_id")):
        raise ExecutionError("模拟情景与工作台输入不一致。")


async def execute_task(*, trace_id: str, as_of: date | str, source: str, data_id: str | None,
                       provider: str, goal: str = "", mode="comprehensive", gateway=None, store=None,
                       model=None, reasoning_effort=None, simulation=None, workbench=None,
                       planner=None, narrator=None, selector=None, provider_name=None, model_name=None,
                       supplement_selector=None, capture_rules=None):
    """创建并执行一个新任务。返回 SQLite 任务字典，失败时保存原因并抛出 ExecutionError。"""
    store = TraceStore() if store is None else store
    gateway = GatewayClient() if gateway is None else gateway
    if planner is None or model is not None or reasoning_effort is not None:
        from riskapp.integrations.models.client import resolve_selection
        choice = resolve_selection(provider, model, reasoning_effort)
        model, reasoning_effort = choice["model"], choice["reasoning_effort"]
    options = {"model": model, "reasoning_effort": reasoning_effort} if model else {}
    # 网页任务沿用入队时的名称，直接调用执行器则在本次任务开始时取值。
    # 名称只随任务与报告归档，不传入规划或解读请求。
    names = {}
    if model:
        names = ({"provider_name": provider_name, "model_name": model_name}
                 if provider_name and model_name else models.selection_names(provider, model))
    goal = goal.strip()
    if planner is None and supplement_selector is None:
        supplement_selector = models.select_analysis
    planner = generate_plan if planner is None else planner
    narrator = generate_report_text if narrator is None else narrator
    selector = select_mode if selector is None else selector
    seed = ToolRequest(trace_id=trace_id, as_of=as_of, source=source, data_id=data_id, tool=MARKET)
    stamp = seed.as_of.isoformat()
    info = {"simulation": simulation} if source == "simulated" and simulation else {}
    simulated_desk = bool(simulation and simulation.get("version") == "SIM-DESK-V2")
    if workbench is not None:
        info["workbench"] = workbench
    store.start_task(trace_id, {"as_of": stamp, "source": source, "data_id": data_id, "mode": mode,
                                "goal": goal, "provider": provider, **options, **names, **info}, provider)
    start = perf_counter()
    usage = []
    state = {"data_id": data_id, "skills": [], "risk": None, "case": _case("not_requested", "当前任务未请求案例。"),
             "report": None}
    state.update(provider=provider, skill_reasons={}, skill_versions={}, highlights=[], model_calls=[], **options, **names)
    report_path = None
    active_step = None
    prompts = {}
    reasons = {}

    def record_call(stage, reply):
        usage.append(reply.total_tokens)
        details = {k: getattr(reply, k, None) for k in ("actual_model", "input_tokens", "output_tokens",
                                                          "total_tokens", "reasoning_tokens", "latency_ms")}
        state["model_calls"].append(dict(details, stage=stage, model=getattr(reply, "model", model),
                                         reasoning_effort=reasoning_effort, provider=provider))

    async def choose(candidates):
        started = perf_counter()
        try:
            reply = await supplement_selector(provider, goal=goal, candidates=candidates, **options)
            if not isinstance(getattr(reply, "text", None), str):
                raise ValueError("补充选择缺少返回文本。")
            record_call("补充选择", reply)
        except asyncio.CancelledError:
            raise
        except Exception:
            usage.append(None)
            state["model_calls"].append(dict(stage="补充选择", model=model, provider=provider,
                status="failed", reasoning_effort=reasoning_effort, actual_model=None, total_tokens=None,
                latency_ms=round((perf_counter() - started)*1000)))
            raise
        return reply

    def log_selection(kind, status, summary, elapsed_ms=None):
        store.event(trace_id, kind, status, data_id=state["data_id"], summary=summary, elapsed_ms=elapsed_ms)

    def load_skill(name, reason):
        # 一个原因可能包含多个用顿号分隔的指标。按完整原因去重，保留触发顺序。
        entries = reasons.setdefault(name, [])
        if reason in entries:
            return
        entries.append(reason)
        state["skill_reasons"][name] = "、".join(entries)
        if name in prompts:
            store.event(trace_id, "focus", "accepted", summary=f"{specs[name].title} · {reason}")
            return
        prompts[name] = specs[name].prompt(SKILLS)
        state["skills"].append(name)
        # 规划前选用和风险评估后补载都只记录首次使用的版本，沿用本任务读取的目录。
        state["skill_versions"][name] = specs[name].version
        store.event(trace_id, "skill", "loaded", summary=name)

    try:
        specs = load_catalog(SKILLS)
        if simulated_desk and (source != "simulated" or mode != "comprehensive" or workbench):
            raise ExecutionError("独立模拟市场只允许使用已锁定的模拟数据进行综合评估。")
        if workbench is not None and (source != "real" or mode != "comprehensive" or simulation):
            raise ExecutionError("工作台任务必须使用真实行情和综合评估。")
        if mode == "auto":
            # 仅供兼容旧版独立排程。已用一次选择预算，不能再请求后置选择。
            supplement_selector = None
            selection = await selector(provider, goal=goal or DEFAULT_GOAL,
                                       descriptions={k: v.description for k, v in specs.items()}, **options)
            record_call("独立技能选择", selection)
            try:
                picked = json.loads(selection.text)
            except (TypeError, ValueError):
                picked = None
            mode = picked.get("mode") if isinstance(picked, dict) else None
            if not isinstance(mode, str) or mode not in specs:
                mode = "comprehensive"
                store.event(trace_id, "intent", "fallback", summary="无法确认独立技能，改用完整综合评估。")
        if mode not in specs:
            raise ExecutionError("未知任务模式。")
        state["mode"] = mode
        main = specs[mode]
        # 规划使用实际可调用的内置目录。预检与执行之间的停用也在模型请求前拦截。
        discovered = await gateway.list_tools()
        if simulated_desk:
            discovered = [t for t in discovered if t["name"] != CASE]
        catalog, required = _catalog(discovered, mode, main)
        load_skill(mode, "默认综合评估" if mode == "comprehensive" else "独立专业任务")
        for name in main.defaults:
            load_skill(name, "默认报告归档" if name == "report" else "技能配置要求")
        if simulated_desk:
            if simulation.get("portfolio"):
                load_skill("portfolio", "独立模拟市场 · 情景损益估算与模拟情景净损失限额")
            sid = simulation["scenario"]
            load_skill("greeks" if sid == "S06" else "surface", "独立模拟市场 · " + sid)
        elif "simulation" in info and mode == "comprehensive":
            load_skill("portfolio", "模拟预警测试 · 各合约损益与模拟情景净损失限额")
        if workbench:
            if workbench["portfolio"]:
                load_skill("portfolio", "已导入模拟持仓 · 合约匹配与净敞口")
            if sid := workbench["scenario"]:
                load_skill("greeks" if sid == "S06" else "surface", "已叠加模拟情景 · " + sid)
        combined = mode == "comprehensive"
        entries = skill_catalog.analysis_catalog(specs) if combined else {}
        portfolio = bool((workbench or simulation or {}).get("portfolio"))
        choices = intent_choices(specs) if combined else {}
        if simulated_desk:
            choices.pop("case_review", None)
        # 明确关键词可在规划前加载。其余专业方向随本次规划解析，不额外询问模型。
        wanted = [k for k in requested_skills(specs, goal) if k in choices] if combined else []
        for name in wanted:
            load_skill(name, "用户分析目标")
        # 在综合任务中说明单项技能只提供解释，不能以单项参数缩减量化范围。
        instructions = "\n\n".join(prompts.values()) + "\n本次计划必须遵守工具目录的参数约束，按以下顺序各调用一次：" + " → ".join(required)
        if mode == "comprehensive":
            instructions += "。无论用户的关注点如何，Risk 始终使用 comprehensive。Case 只在目录可用时列入计划。"
        if simulated_desk:
            instructions += " 当前为独立模拟市场，不调用 Case，不使用真实行情，模拟情景净损失限额不参与市场分级。"
        elif "simulation" in info:
            instructions += " 当前为模拟预警测试，市场与持仓使用同一模拟快照。模拟情景净损失限额的占用情况不参与正式分级。"
        if workbench:
            instructions += " 当前为真实市场。只对已导入的模拟持仓分析敞口，只有真实市场正式预警可触发案例检索。"
        if not simulated_desk and CASE in main.tools and CASE not in required:
            instructions += " 本次目录没有可用的 Case 工具，计划中省略此步，照常评估并保留市场结论。"
        if combined:
            instructions += analysis_loop.planning_index(specs, entries, simulated=source == "simulated",
                                                         portfolio=portfolio)
        plan_reply = await planner(provider, goal=goal or DEFAULT_GOAL, catalog=catalog, skills=instructions,
                                   required_tools=required, **options)
        record_call("规划", plan_reply)
        try:
            raw, focus, proposals = (analysis_loop.unpack(plan_reply.text) if combined
                                     else (plan_reply.text, None, []))
            plan = validate_plan(raw, catalog, required)
            # 每个工具在本协议中最多出现一次，必要输入与归档的顺序由技能规定。
            if [step.tool for step in plan.steps] != required:
                raise ExecutionError("计划的步骤顺序、重复次数或工具集合不符合所选技能。")
        except (ValueError, ExecutionError) as exc:
            store.event(trace_id, "plan", "rejected", summary=str(exc))
            raise
        if combined and goal:
            if (isinstance(focus, list) and 0 < len(focus) <= len(choices)
                    and all(isinstance(k, str) and k in choices for k in focus)
                    and len(set(focus)) == len(focus) and ("comprehensive" not in focus or len(focus) == 1)):
                for name in requested_skills(specs, goal, focus):
                    if name not in wanted:
                        wanted.append(name)
                        load_skill(name, "用户分析目标 · 联合规划")
            else:
                store.event(trace_id, "intent", "fallback", summary="规划未提供有效专业方向，沿用技能关键词。")
        state["intent"] = ("、".join(specs[k].title for k in wanted)
                           or ("独立模拟市场风险研判" if simulated_desk else
                               "模拟市场与持仓联动测试" if "simulation" in info else
                               "当日市场与模拟情景对照" if workbench and workbench["scenario"] else
                               "当日市场与模拟持仓联动" if workbench and workbench["portfolio"] else
                               "默认综合分析" if not goal else main.title))
        store.event(trace_id, "intent", "accepted", summary=state["intent"])
        store.save_plan(trace_id, [s.model_dump() for s in plan.steps])
        state["model"] = plan_reply.model
        store.event(trace_id, "plan", "accepted", summary=f"{plan_reply.model}，共 {len(plan.steps)} 步")
        for index, step in enumerate(plan.steps, 1):
            name, arguments = step.tool, dict(step.arguments)
            risk = state["risk"]
            if name == CASE and risk["alert_level"] in (0, None):
                no_level = risk["alert_level"] is None
                state["case"] = _case("unevaluable" if no_level else "no_alert",
                                      "无可定级指标，未自动检索。" if no_level else "无预警。")
                store.event(trace_id, "step", "skipped", step_index=index, tool=name,
                            data_id=state["data_id"], summary=state["case"]["reason"])
                continue
            if name == CASE:
                state["case"] = _case("attempted", "正在查询相似案例。")
                arguments["risk"] = risk
            if name == REPORT:
                state["highlights"] = highlights(specs, state["skills"], risk, state["case"])
                for section in state["highlights"]:
                    store.event(trace_id, "focus", "ok", data_id=state["data_id"],
                                summary=section["title"] + " · " + section["text"].splitlines()[0])
                narration_start = perf_counter()
                reading = None
                rich = simulated_desk or (risk.get("rule_version") in ("50etf-daily-v4", "50etf-daily-v5")
                                          and source == "real" and not risk.get("scenario"))
                expertise = [specs[k].explanation() for k in prompts]
                if rich:
                    body, evidence = prepare_reading(risk, state["case"], state["intent"], expertise)
                else:  # 兼容早期仅有摘要的工具与离线回归
                    evidence = _summary_evidence(risk, state["case"])
                    evidence.update(解读重点=state["intent"], 专业口径=expertise)
                if extra := state.get("supplemental"):
                    evidence["补充核查"] = [{"事项": i["goal"], "状态": i["status"], "核查结果": i["summary"]}
                                        for i in extra["items"]]
                failure = None
                try:
                    explanation = await narrator(provider, evidence=evidence, **options)
                    record_call("报告解读", explanation)
                    raw_text = explanation.text
                except (ModelAccessError, TimeoutError) as exc:
                    denied = (getattr(exc,"status_code",None) in (401,403)
                              or re.search(r"401|403|unauthori[sz]ed|api[\s_-]*key|forbidden|authenticat|"
                                           r"invalid[\s_-]*token|permission denied|access denied|鉴权|认证|授权|权限|凭证|拒绝",
                                           str(exc), re.I))
                    if not rich or denied:
                        raise
                    timeout = isinstance(exc,TimeoutError) or re.search("超时|time[ -]?out|timed out",str(exc),re.I)
                    failure = ("报告解读超时" if timeout else "报告解读调用未完成") + "，采用本地解读"
                    raw_text = ""
                    usage.append(None)
                    state["model_calls"].append(dict(stage="报告解读", model=model, provider=provider,
                        status="fallback", reasoning_effort=reasoning_effort, actual_model=None,
                        total_tokens=None, latency_ms=round((perf_counter()-narration_start)*1000)))
                if rich:
                    reading = assemble(risk, state["case"], body, evidence, raw_text, failure)
                    narrative = reading["summary"]
                    used = reading["generation"] == "model"
                    note = reading["fallback_reason"] or "已核验并生成分段风险解读。"
                else:
                    narrative = _ground_narrative(raw_text, risk)
                    used = "\n\n模型解读：" in narrative
                    note = "已核对补充说明。" if used else "仅保留本地核定的量化事实。"
                store.event(trace_id, "narrative", "ok" if used else "fallback",
                            data_id=state["data_id"], summary=note,
                            elapsed_ms=round((perf_counter() - narration_start) * 1000))
                metadata = {key: state[key] for key in ("intent", "skills", "skill_reasons", "skill_versions",
                                                          "highlights", "model_calls", "provider")}
                metadata.update(**names, reasoning_effort=reasoning_effort, requested_model=plan_reply.model,
                                tokens=sum(usage) if all(v is not None for v in usage) else None,
                                latency_ms=sum(c["latency_ms"] for c in state["model_calls"])
                                if all(c["latency_ms"] is not None for c in state["model_calls"]) else None)
                if reading:
                    metadata["reading"] = reading
                if extra:
                    metadata["supplemental"] = extra
                # 归档返回值须与本地原始记录比较，避免进程内工具改写同一个对象。
                arguments.update(risk=risk, case=state["case"], narrative=narrative, model=plan_reply.model,
                                 analysis=deepcopy(metadata))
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
                if name != CASE:
                    raise
                offline = any(text in note for text in ("下游服务不可用", "当前目录中没有可用的目标服务",
                                                         "连接超时", "Timeout", "ReadError"))
                # 仅在网关能证实本工具的停用或撤权时处理权限变更。真实认证失败或证据异常仍终止。
                if not offline and not any(text in note for text in ("白名单", "未授权", "已停用")):
                    raise
                blocked = await _case_block(gateway)
                if not offline and blocked not in ("disabled", "unauthorized"):
                    raise
                code = blocked or "unavailable"
                state["case"] = _case(code, CASE_NAMES[code] + "。")
                store.event(trace_id, "step", "failed", step_index=index, tool=name,
                            data_id=request.data_id, summary=note)
                active_step = None
                continue
            if name == MARKET:
                state["data_id"] = result.data_id
            elif name == RISK:
                state["risk"] = evaluated = _risk_output(result)
                if simulated_desk and any(evaluated.get("simulation",{}).get(k) != simulation.get(k)
                                          for k in ("version","quantities","scenario","portfolio","strength","custom")):
                    raise ExecutionError("模拟输入与量化响应不一致。")
                if "simulation" in info and any(evaluated.get("simulation", {}).get(k) != simulation[k]
                                for k in ("scenario", "strength", "portfolio", "custom")):
                    raise ExecutionError("模拟测试场景或组合与任务输入不符。")
                if workbench:
                    _check_desk(evaluated, workbench, state["data_id"])
                state["rule_version"] = evaluated.get("rule_version")
                if mode == "comprehensive":
                    for result_set, context in ((evaluated, "单项异常"), (evaluated.get("scenario"), "模拟叠加异常")):
                        if not result_set:
                            continue
                        for key in specialist_keys(specs):
                            alarms = [k for k in specs[key].indicators if k in result_set.get("triggers", [])
                                      or (result_set.get("features", {}).get(k, {}).get("level") or 0) > 0]
                            if alarms:
                                load_skill(key, context + " · " + "、".join(FEATURE_NAMES[k] for k in alarms))
                    if evaluated["alert_level"] and not simulated_desk:
                        load_skill("case_review", "正式市场预警 · 核对同源历史事件" if CASE in required
                                   else "正式市场预警 · 记录跳过自动检索的原因")
                if CASE in main.tools and CASE not in required:
                    level = state["risk"]["alert_level"]
                    if simulated_desk:
                        state["case"] = _case("not_requested", "独立模拟市场不启动真实案例回溯。")
                    elif level is None:
                        state["case"] = _case("unevaluable", "无可定级指标，未自动检索。")
                    elif level == 0:
                        state["case"] = _case("no_alert", "无预警。")
                    else:
                        code = await _case_block(gateway) or "unavailable"
                        state["case"] = _case(code, CASE_NAMES[code] + "。")
                    store.event(trace_id, "case", "skipped", tool=CASE, summary=state["case"]["reason"])
            elif name == CASE:
                matches = result.payload.get("matches")
                if not isinstance(matches, list):
                    raise ExecutionError("Case 返回的 matches 字段无效。")
                state["case"] = (_case("matched", "已检索到相似案例。", matches) if matches
                                 else _case("no_match", "检索成功，无相似案例。"))
            elif name == REPORT:
                report = result.payload.get("report")
                _validate_report(report, risk, trace_id, state["data_id"], analysis=metadata,
                                 case=state["case"], narrative=narrative)
                report_path = result.payload.get("report_path")
                if not isinstance(report_path, str) or not report_path:
                    raise ExecutionError("Report 未返回归档路径。")
                state["report"] = report
            store.event(trace_id, "step", "ok", step_index=index, tool=name, data_id=result.data_id,
                        summary=result.summary)
            active_step = None
            if name == RISK and combined:
                extra = await analysis_loop.supplement(
                    risk=state["risk"], entries=entries, goal=goal, proposals=proposals,
                    choose=choose if supplement_selector else None, load_skill=load_skill, log=log_selection)
                if extra:
                    state["supplemental"] = extra
        if REPORT not in required:
            state["highlights"] = highlights(specs, state["skills"], state["risk"], state["case"])
        case_status = state["case"]["status"]
        status = "partial" if case_status in _CASE_SKIPPED or state["risk"]["alert_level"] is None else "completed"
        summary = "任务已完成。"
        if state["risk"]["alert_level"] is None:
            summary = "部分完成：核心量化证据不足，正式市场等级不可评估。"
        elif case_status in _CASE_SKIPPED:
            reason = "Case 服务不可用" if case_status == "unavailable" else CASE_NAMES[case_status]
            summary = f"部分完成：{reason}。已保留本次市场分级。"
        store.event(trace_id, "task", status, data_id=state["data_id"], summary=summary)
        store.finish_task(trace_id, status, result=state, report_path=report_path,
                          elapsed_ms=round((perf_counter()-start)*1000),
                          tokens=sum(usage) if all(v is not None for v in usage) else None)
        if capture_rules and state["report"]:
            try:
                capture_rules(trace_id, skill_catalog.capture_rules(specs, state["skills"]))
            except Exception:
                # 正式归档已经结束，会话缓存异常不能把已完成的分析改为失败。
                store.event(trace_id, "skill", "warning", summary="本次问答未能留存专业规则，保留已核验的报告。")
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
