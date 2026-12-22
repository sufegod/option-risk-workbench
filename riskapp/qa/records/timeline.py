"""按问答轮次采集已发生的业务事件。仅保存枚举、计数及可复核的业务参数。"""
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from time import monotonic

from riskapp.qa.evidence.metrics import _FEATURES

_active = ContextVar("qa_timeline", default=None)
_STEPS = {
    "verify": ("check", "核对报告与快照"),
    "bind": ("check", "报告与原模型校验"),
    "intent": ("decision", "识别问题范围"),
    "skill": ("skill", "加载技能"),
    "rule": ("rule", "引用专业规则"),
    "summary": ("evidence", "读取评级摘要与资料目录"),
    "decision": ("decision", "模型取证选择"),
    "scope": ("validation", "取证范围校验"),
    "read": ("evidence", "补读原报告明细"),
    "plan": ("model", "模型规划"),
    "replan": ("model", "模型调整计划"),
    "route": ("route", "确认取证计划"),
    "action": ("action", "执行取证"),
    "adjust": ("adjust", "调整取证计划"),
    "stop": ("stop", "结束取证"),
    "explain": ("model", "模型解读"),
    "choose": ("model", "模型判断证据需求"),
    "gateway": ("gateway", "发起网关请求"),
    "receive": ("gateway", "网关返回"),
    "local": ("compute", "本地持仓补算"),
    "data": ("validation", "核验计算结果"),
    "answer": ("validation", "答复内容校验"),
    "finish": ("finish", "本轮结束"),
}
_STATE = {"start": "进行中", "loaded": "已加载", "referenced": "已引用", "ok": "成功",
          "done": "已完成", "passed": "通过", "partial": "部分通过", "rejected": "未通过",
          "failed": "失败", "timeout": "超时", "interrupted": "已中断", "denied": "未授权",
          "unavailable": "不可用", "busy": "服务繁忙", "auth": "鉴权失败", "incomplete": "结果不完整",
          "invalid": "参数无效", "audit": "审计异常", "answered": "已答复", "mixed": "部分表述已替换",
          "fallback": "采用程序结果", "clarification": "需澄清", "rule": "超出范围"}
_SKILLS = {"report_qa": "报告问答", "historical_statistics": "历史统计分析", "scenario_analysis": "情景推演",
           "comprehensive": "综合风险研判", "portfolio": "持仓风险与情景分析", "greeks": "Greeks 截面集中度分析",
           "surface": "波动率曲面分析", "case_review": "历史风险案例回溯", "report": "风险报告生成"}
_TOPICS = {"history": "历史统计", "scenario": "情景试算", "local": "持仓补算",
           "linked": "按持仓关联核查历史", "rank": "按贡献筛选持仓", "report": "原报告解读", "rule": "只读边界检查", "clarify": "补充问题条件",
           "cases": "历史案例明细", "positions": "持仓与异常关联", "source": "报告来源",
           "ratings": "评级依据", "direct": "现有材料直接回答", "rr25": "RR25 水平",
           "alert_level": "综合等级", **{k: v[0] for k, v in _FEATURES.items()}}
_TOOLS = {"history": ("Case", "case__history_stats"), "scenario": ("Risk", "risk__scenario_compare")}
_OPERATIONS = {"trend": "逐日走势", "diagnose": "逐日诊断", "similar": "类似事件", "alerts": "预警统计",
               "rank": "历史排名", "extremes": "区间极值", "change": "区间变化", "frequency": "发生频次"}
_ACTIONS = {"read": "读取报告明细", "rank": "筛选并排序持仓", "local": "补算持仓指标",
            "history": "核查历史数据", "scenario": "试算模拟持仓"}
_SCOPES = {"all": "全仓", "region": "预警区域内持仓", "linked": "关联持仓"}
_REASONS = {
    "supplement": "根据核算结果补查原报告中相关的明细",
    "linked": "依据持仓关联结果确定统计指标", "pending": "先核对持仓关联，再确定统计指标",
    "ranked": "沿用排序选出的持仓进行试算", "direct": "原报告证据已足够，直接回答",
    "enough": "证据已足够", "duplicate": "重复请求没有新增证据", "budget": "已达本轮调用或动作上限",
    "no_evidence": "指定范围内没有可用证据", "ambiguous": "需要补充或确认条件",
    "out_of_scope": "请求超出本轮允许范围", "tool_failed": "本轮核查未完成，详见调用时间线",
    "partial": "保留已核实的部分结果",
}


def begin(start, events):
    return _active.set((start, events))


def end(token):
    _active.reset(token)


def emit(step, state="ok", *, start=None, **data):
    ctx = _active.get()
    if ctx is None:
        return
    start_time, rows = ctx
    now = monotonic()
    item = {"code": step, "state": state, "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "ms": max(0, round((now - start_time) * 1000))}
    if start is not None:
        item["elapsed_ms"] = max(0, round((now - start) * 1000))
    rows.append(item | data)


def skill(name, version, *, rule=False):
    emit("rule" if rule else "skill", "referenced" if rule else "loaded", skill_id=name, version=version)


def _topics(value):
    if isinstance(value, list):
        return "、".join(_TOPICS[x] for x in value if isinstance(x, str) and x in _TOPICS)
    return ""


def params_for(key, params):
    """不记录原始请求、模型草稿、引用、完整合约或可能含敏感信息的返回体。"""
    result = {"action": key}
    if key == "history":
        result.update({k: params[k] for k in ("operation", "metrics", "period", "count", "window",
                                              "anchor", "min_level") if k in params})
    if key == "scenario":
        result["scenarios"] = [f"{s.get('scenario')}/{s.get('strength')}" for s in params.get("scenarios", [])]
    return result


def result_counts(output):
    keys = {"交易日总数": "days", "有效日": "valid", "缺失日": "missing", "未定级日": "ungraded"}
    counts = {keys[k]: v for k, v in output.facts.items() if k in keys and type(v) is int}
    dates = re.findall(r"\d{4}-\d{2}-\d{2}", output.source)
    if dates:
        counts["dates"] = dates[-2:]
    for table in output.tables:
        if table.title in ("逐日数据", "逐日核查") and table.rows:
            rows = table.rows
            counts.update(days=len(rows), dates=[rows[0][0], rows[-1][0]])
            missing = [r[0] for r in rows if len(r) > 1 and r[1] is None]
            counts.setdefault("missing", len(missing))
            counts.setdefault("valid", len(rows) - len(missing))
            counts["gaps"] = missing[:10]
            break
    return counts


def _day_list(values):
    if isinstance(values, list):
        return [d for d in values[:10] if isinstance(d, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
    return []


def _details(item):
    data = {}
    key = item.get("action")
    if isinstance(key, str) and key in _TOOLS:
        data["服务"], data["工具"] = _TOOLS[key]
    if key == "local":
        data["处理方式"] = "本地计算"
    if (metrics := _topics(item.get("metrics"))):
        data["指标"] = metrics
    op = item.get("operation")
    if isinstance(op, str) and op in _OPERATIONS:
        data["统计方式"] = _OPERATIONS[op]
    n = item.get("count")
    if type(n) is int and 0 < n < 10000:
        if item.get("window") == "around":
            data["请求范围"] = f"前后各 {n} 个交易日，最晚至报告日"
        elif item.get("window") == "ytd":
            data["请求范围"] = "年初至报告日"
        else:
            data["请求范围"] = str(n) + (" 个月" if item.get("period") == "months" else " 个交易日")
    if isinstance(item.get("scenarios"), list):
        scenarios = [s for s in item["scenarios"] if isinstance(s, str)
                     and re.fullmatch(r"S0[1-8]/(?:light|medium|strong|standard)", s)]
        if scenarios:
            data["模拟情景"] = "、".join(scenarios[:24])
    for field, title in [("anchor", "中心日期"), ("day", "报告日")]:
        if vals := _day_list([item.get(field)]):
            data[title] = vals[0]
    if item.get("source") in ("real", "simulated"):
        data["市场"] = "真实市场" if item["source"] == "real" else "【模拟市场】"
    if vals := _day_list(item.get("dates")):
        data["实际区间"] = " 至 ".join(vals)
    for field, title in [("days", "交易日"), ("valid", "有效日"), ("missing", "缺失日"),
                         ("ungraded", "未定级日"), ("kept", "保留条数"), ("replaced", "替换条数"),
                         ("min_level", "最低等级")]:
        if type(v := item.get(field)) is int and 0 <= v < 100000:
            data[title] = str(v)
    if vals := _day_list(item.get("gaps")):
        data["缺失日期（最多10日）"] = "、".join(vals)
    return data


def _loop_details(item, row, details):
    """仅投影程序认可的取证动作与依赖，计划本身不计为已执行或已调用。"""
    code = item["code"]
    reason = item.get("reason")
    if isinstance(reason, str) and reason in _REASONS:
        title = {"stop": "停止原因", "adjust": "调整依据"}.get(code, "依据")
        details[title] = _REASONS[reason]
    if code == "stop":
        for key, title in (("actions_used", "取证动作"), ("models_used", "模型调用")):
            if type(n := item.get(key)) is int and 0 <= n <= 3:
                details[title] = f"{n} / 3"
        return
    actions = item.get("actions")
    if code == "route" and isinstance(actions, list) and 0 < len(actions) <= 3 and all(
            isinstance(v, str) and v in _ACTIONS for v in actions):
        row["actions"] = [_ACTIONS[v] for v in actions]
        details["计划顺序"] = " → ".join(row["actions"])
    key = item.get("action")
    number = item.get("number")
    if code == "action" and isinstance(key, str) and key in _ACTIONS and type(number) is int and 1 <= number <= 3:
        row.update(number=number, label=_ACTIONS[key])
        if item["state"] == "partial":
            row["status"] = "部分完成"
    deps = item.get("depends_on")
    if type(deps) is int:
        deps = [deps]
    if isinstance(deps, list):
        valid = [f"第 {i} 步" for i in deps[:2] if type(i) is int and 1 <= i < row.get("number", 4)]
        if valid:
            details["依赖"] = "、".join(dict.fromkeys(valid)) + "的结果"
    scope = item.get("scope")
    if isinstance(scope, str) and scope in _SCOPES:
        details["范围"] = _SCOPES[scope]
    greek = item.get("greek")
    if greek in ("gamma", "vega", "delta"):
        details["排序依据"] = "绝对 " + greek.capitalize() + " 贡献"
    if type(n := item.get("top")) is int and 0 < n <= 100:
        details["选取"] = f"前 {n} 笔"
    if type(n := item.get("hits")) is int and 0 <= n < 100000:
        details["匹配"] = f"{n} 笔"


def public_timeline(events):
    """按入库顺序投影。实时进度和历史读取共用白名单，绝不根据旧摘要推测时间。"""
    result = []
    for item in events if isinstance(events, list) else ():
        if not isinstance(item, dict):
            continue
        code, state, ms = item.get("code"), item.get("state"), item.get("ms")
        if (not isinstance(code, str) or code not in _STEPS or not isinstance(state, str) or state not in _STATE
                or type(ms) is not int or ms < 0 or not isinstance(item.get("at"), str)):
            continue
        try:
            stamp = datetime.fromisoformat(item["at"])
            if not stamp.tzinfo:
                continue
        except ValueError:
            continue
        kind, label = _STEPS[code]
        row = dict(kind=kind, label=label, status=_STATE[state], ms=ms, at=stamp.isoformat(timespec="milliseconds"))
        if code == "finish":
            row["label"] = "答复完成" if state == "answered" else "本轮结束"
            if state == "partial":
                row["status"] = "部分完成"
        for field in ("call_index", "event_index", "elapsed_ms"):
            if type(v := item.get(field)) is int and 0 <= v < 2**53:
                row[field] = v
        details = _details(item)
        summary = _topics(item.get("topics"))
        if code in ("route", "action", "adjust", "stop"):
            _loop_details(item, row, details)
            main = [("依赖" if name == "依赖" else "匹配 " if name == "匹配" else "") + value
                    for name, value in details.items() if name not in ("服务", "工具")]
            if code == "stop":
                main = [details.get("停止原因", "")]
            summary = " · ".join(main) or summary
        sid = item.get("skill_id")
        if isinstance(sid, str) and sid in _SKILLS:
            row["skill_id"] = sid
            summary = _SKILLS[sid]
            version = item.get("version")
            if isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version):
                details["版本"] = "v" + version
            details["用途"] = "引用原报告同版解读规则" if code == "rule" else "执行本轮问答"
        if "有效日" in details and "缺失日" in details:
            summary = f"{details.get('实际区间', '')} · 有效 {details['有效日']} 日 · 缺失 {details['缺失日']} 日"
        if not summary:
            summary = " · ".join(f"{k} {v}" for k, v in list(details.items())[:4])
        if (code == "decision" and state in ("passed", "done") and summary
                and isinstance(item.get("topics"), list) and "direct" not in item["topics"]):
            summary = ("按提问条件规划 · " if item.get("guided") is True else "模型主动申请 · ") + summary
        row.update(details=details, summary=summary)
        result.append(row)
    return result
