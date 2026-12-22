"""一次前置规划与至多一次量化后选择。附加问题只读，不能生成工具参数。"""
import asyncio
import json
import re
from time import perf_counter

from riskapp.analysis.market_risk import diagnostics
from riskapp.agent.intent import intent_choices
from riskapp.analysis.market_risk.diagnostics import GAMMA, CURVE

_FEATURES = {GAMMA: "concentration", CURVE: "curvature"}
_LABELS = {GAMMA: "区域持仓 Gamma 贡献", CURVE: "同组曲率跨日拆解"}
_SOURCE = {"user": "用户要求", "conditional": "预设条件满足", "model": "量化后模型选择"}
_LIMIT = 2


def planning_index(specs, entries, *, simulated, portfolio):
    """规划时只给专业方向索引与适用的分析声明，量化后才核对当日证据。"""
    choices = intent_choices(specs)
    if simulated:
        choices.pop("case_review", None)
    index = {key: spec for key, spec in entries.items() if
             (key != GAMMA or portfolio) and (key != CURVE or not simulated)}
    return "\n本次任务的专业方向与只读补充分析目录\n" + json.dumps(
        {"专业方向": choices, "补充分析": list(index.values())}, ensure_ascii=False, separators=(",", ":"))


def _unique(obj):
    if len(obj) != len(set(k for k, _ in obj)):
        raise ValueError("规划结果含重复字段。")
    return dict(obj)


def unpack(raw):
    """仅拆出两个可选字段。steps 及其他顶层字段全部交给原严格校验。"""
    try:
        obj = json.loads(raw, object_pairs_hook=_unique)
    except (TypeError, ValueError):
        raise ValueError("模型计划不符合有序步骤 JSON 格式。") from None
    if not isinstance(obj, dict):
        raise ValueError("模型计划不符合有序步骤 JSON 格式。")
    skills, requested = obj.pop("skills", None), obj.pop("analyses", [])
    return json.dumps(obj, ensure_ascii=False), skills, requested


def _clauses(goal):
    return [text.strip() for text in re.split(r"[，、。；,;？?\n]|以及|同时|并且|另外|然后", goal.lower()) if text.strip()]


def _scope(goal):
    """明示的调查范围优先。限定和否定作用在对应问题，不能推及另一项独立要求。"""
    terms = {GAMMA: r"gamma|伽马|持仓|仓位|头寸|组合|预警区|峰值区|集中区",
             CURVE: r"曲率|下凹|凸起|凹陷|相邻行权价|中心.{0,4}两侧|三[份个只腿]合约"}
    asks = {GAMMA: r"哪[几两2]笔|前[两二2]|贡献最[大高重]|排序|排名|排在|top\s*2|贡献.{0,4}占比",
            CURVE: r"前日|昨天|昨日|上个交易日|跨日|两日|变[了化动]|谁|拆|分解|成因|主因|归因|哪[笔个份边]|为什么|原因|驱动|导致"}
    explicit, related, denied = [], set(), set()
    no_extra = other_topic = False
    previous = set()
    for clause in _clauses(goal):
        positions = {k: match.start() for k in terms if (match := re.search(terms[k]+"|"+k, clause))}
        topics = set(positions)
        unrelated = re.search(r"vega|delta|theta|rho|收益|盈亏|损益|损失|亏损|rr25|偏斜|期限结构|历史案例", clause)
        if not topics and re.search(r"(?:不(?:再|用|要|必)?|无需)(?:额外)?补[算查充]|不要额外|仅需结论|只报等级|无需补充", clause):
            # “其余不要额外补算”限制主动追加，保留本句前后独立点名的项目。
            no_extra = True
            previous = set()
            continue
        if unrelated and not re.search("gamma|伽马", clause):
            other_topic = True
            topics.discard(GAMMA)
            if not topics:
                previous = set()
                continue
        # “这处下凹，主要是谁变了？”只沿用紧邻、唯一且同主题的前句。
        if not topics and len(previous) == 1 and not unrelated:
            topics = {k for k in previous if re.search(asks[k], clause)}
        previous = topics
        if re.search(r"不要|无需|不用|别查|不必|不看|不涉及|不考虑|(?:不(?:再|用|要|必)?|无需)(?:额外)?补[算查充]|跳过|不分析|排除|忽略", clause):
            denied.update(topics)
            previous = set()
            continue
        related.update(topics)
        for key in sorted(topics, key=lambda k: positions.get(k, 0)):
            if (key in clause or re.search(asks[key], clause)) and key not in explicit:
                explicit.append(key)
    limited = re.search(r"只(?:要|看|查|需|分析|关心|关注|解释|说|回答|想|告诉)|仅|限于|别的不用", goal)
    requested = [x for x in explicit if x not in denied]
    if no_extra:
        return requested, set(requested), False
    if not related and (other_topic or denied):
        return [], set(), False
    if limited and re.search(r"几级|等级|级别|评级", goal) and not requested:
        return [], set(), False
    prioritize = bool(re.search(r"优先|重点核查|先查|先看|先核实|先排查|最值得|首要|主要风险|核查顺序", goal))
    scope = related if (limited or related) else (set(terms) if not goal or prioritize else set())
    return requested, scope - denied, prioritize


def _proposals(raw, entries, scope):
    """初始顺序即优先级。两个诊断均无用户可调参数，规范化参数恒为空。"""
    result = []
    rejected = False
    if not isinstance(raw, list) or len(raw) > 8:
        return [], True
    for key in raw:
        if not isinstance(key, str) or key not in entries or key not in scope:
            rejected = True
        elif key not in result:
            result.append(key)
    return result, rejected


def _choice(raw, candidates):
    try:
        answer = json.loads(raw, object_pairs_hook=_unique)
    except (TypeError, ValueError, RecursionError):
        return False
    if not isinstance(answer, dict) or set(answer) != {"id", "basis"}:
        return False
    key = answer["id"]
    if key is None and answer["basis"] == "sufficient":
        return None
    if not isinstance(key, str) or key not in candidates:
        return False
    return key if answer["basis"] == {GAMMA:"position_overlap", CURVE:"quote_change"}[key] else False


def _candidate(key, entry, risk):
    f = risk["features"][_FEATURES[key]]
    return {"id":key, "业务目标":entry["goal"], "主责":entry["owner"], "等级":f.get("level"),
            "历史分位":f.get("percentile"), "方向":f.get("direction"),
            "核实条件":"峰值区域有多笔模拟持仓" if key == GAMMA else "同组三份合约可跨日比较"}


def _failure(key):
    return "未能核验" + _LABELS[key] + "所需的同源证据。"


async def _inspect(risk, keys):
    # 只读取本次 Risk 的证据。无法完成核对时禁止模型主动选择。
    try:
        return await asyncio.to_thread(diagnostics.availability, risk, keys)
    except Exception:
        return {key:dict(available=False, eligible=False, reason=_failure(key)) for key in keys}


async def _run_one(key, risk):
    try:
        result = await asyncio.to_thread(diagnostics.compute, key, risk)
        return "ok", result["summary"], result["facts"]
    except diagnostics.DiagnosticError as exc:
        return "unavailable", str(exc), {}
    except Exception:
        return "failed", "本次未完成" + _LABELS[key] + "，其余分析结果保留。", {}


async def supplement(*, risk, entries, goal, proposals, choose, load_skill, log):
    """同一任务的两个登记项均无外部参数。只在本函数中分配一次执行名额。"""
    requested, scope, priority = _scope(goal)
    required = [k for k in requested if k in entries]
    offered, rejected = _proposals(proposals, entries, scope)
    if offered:
        log("selection", "accepted", "规划候选，待核对条件 · " + "、".join(_LABELS[k] for k in offered))
    if rejected:
        log("selection", "skipped", "忽略目录外、范围外或格式不符的可选项目。")
    if set(requested) - entries.keys():
        log("selection", "skipped", "所问的补充分析未在本次技能目录登记。")
    keys = list(dict.fromkeys(required + offered + (sorted(scope & entries.keys()) if priority else [])))
    if not keys:
        log("selection", "skipped", "沿用本次基础评估，无补充计算。")
        return None
    checks = await _inspect(risk, keys)
    selected = dict.fromkeys(required[:_LIMIT], "user")
    eligible = [k for k in keys if k not in selected and checks[k]["available"] and checks[k]["eligible"]]
    note = ""
    if len(selected) < _LIMIT and eligible:
        # 先用前置计划给出的顺序。若只剩一项相关方向，无须向模型重复询问。
        first = next((k for k in offered if k in eligible), None)
        if first or len(eligible) == 1:
            selected[first or eligible[0]] = "conditional"
        elif priority and choose:
            log("selection", "running", "多个方向均符合条件，按目标选择优先核查项。")
            candidates = [_candidate(k, entries[k], risk) for k in eligible]
            pick = False
            try:
                reply = await choose(candidates)
                pick = _choice(reply.text, eligible)
                if pick is False:
                    note = "补充选择未通过校验，不执行该建议。"
                elif pick is None:
                    note = "现有证据足够，未追加计算。"
                else:
                    selected[pick] = "model"
            except asyncio.CancelledError:
                raise
            except Exception:
                note = "本轮补充选择未返回可用结果，保留已确定的分析。"
            if note:
                log("selection", "skipped" if pick is None else "fallback", note)
    if not selected:
        if not note:
            log("selection", "skipped", "候选分析未满足主动核查条件，保留基础评估。")
        return None
    selection = "、".join(_SOURCE[source] + " · " + _LABELS[k] for k, source in selected.items())
    if "model" in selected.values():
        selection += " · " + ("峰值区域涉及多笔持仓，先辨别主要贡献。" if selected.get(GAMMA) == "model"
                              else "同组合约可跨日对照，先区分中心与相邻报价的影响。")
    log("selection", "accepted", selection)
    items = []
    # 当前两个 ID 的唯一合法参数为 {}。日期、组合及快照由本次任务注入。
    for key, source in selected.items():
        spec = entries[key]
        # 缺项也要按主责规则解释证据限制，并在归档时核验主责与引用来源。
        load_skill(spec["owner"], "补充分析 · " + _LABELS[key])
        for name in spec["rules_refs"]:
            load_skill(name, "补充分析引用规则 · " + _LABELS[key])
        start = perf_counter()
        if not checks[key]["available"]:
            status, summary, facts = "unavailable", checks[key]["reason"], {}
        else:
            log("diagnostic", "running", _LABELS[key] + " · 本地只读")
            status, summary, facts = await _run_one(key, risk)
        log("diagnostic", "skipped" if status == "unavailable" else status,
            _LABELS[key] + " · " + summary, round((perf_counter()-start)*1000))
        items.append(dict(id=key, owner=spec["owner"], goal=spec["goal"], source=source,
                          status=status, summary=summary, result=facts))
    return dict(trace_id=risk["trace_id"], data_id=risk["data_id"], items=items,
                selection=" ".join(filter(None, (selection, note))))
