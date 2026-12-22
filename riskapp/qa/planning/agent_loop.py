"""问答取证的逐轮边界。用户的限制独立于模型建议，动作与模型调用分别计数。"""
import re

from riskapp.qa.evidence.metrics import METRICS
from riskapp.qa.records import timeline
from riskapp.qa.calculations.history import _metrics, history_demand, history_plan

MAX_CALLS = 3
MAX_ACTIONS = 3
LINK = """
统计对象必须根据当前持仓关联证据确定。先申请 {"evidence":["positions"]}。
不能在看见关联结果前申请 history 或根据等级猜测指标。若关键条件不明，可返回 {"clarify":"scope"}。
"""
REPLAN = """
你已经看过第一步的持仓关联，现有一次调整机会。以与预警位置重合的非零持仓笔数为比较依据。
根据用户原问题和新证据选择统计对象，仅允许从可选指标选取，不能使用综合预警。
需要继续统计时用 {"operations":["history"],"metric":"Conc","history":{"relation":"single","outputs":["count"]}} 格式，
用真实的指标键和用户要求的输出替换示例。若无合适的对象，仅返回 {"clarify":"metric"}。
禁止重读、改动时间区间或追加其他操作。
"""
_NO_HISTORY = r"(?:不要|不必|不用|不需要|无需|(?<!分)别|排除|不查|不看|不做)(?:再|去|查询|看|查|统计|分析|核查|回溯|调取|对比|算|计算|过去|以前|此前|的){0,5}(?:历史|过往|之前|过去|此前|近\d)|只(?:看|查|分析|讨论|问|要)(?:今天|本日|今日|当日|当天|报告日)"
_NO_POSITION = r"(?:不要|不必|不用|无需|不查|不看|排除|忽略|(?<!分)别)(?:再|查看|查询|调取|考虑|看|查|读取|分析|补查|我的|模拟|原|任何|涉及)*(?:持仓|组合|仓位)|(?:只|仅)(?:看|查|分析)市场"
_NO_CASE = r"(?:不看|不要|不用|无需|不查|排除|(?<!分)别)(?:再|看|查|查询|调取|读取|分析|匹配|历史)*案例"
_NO_SCENE = r"(?:不做|不要|不必|不需要|无需|不用|(?<!分)别|禁止|不)(?:再|去|做|进行|执行|模拟|任何|情景|假设)*(?:试算|减半|调整|调仓|减仓|改仓|改动张数|情景推演)"


def exclusions(question):
    q = re.sub(r"\s", "", question)
    return {name for name, rx in (("history", _NO_HISTORY), ("positions", _NO_POSITION),
                                 ("cases", _NO_CASE), ("scenario", _NO_SCENE)) if re.search(rx, q)}


_SKIP_TOTAL = re.compile(
    r"(?:不要|不用|不需要|不必|无需|(?<!分)别|不|排除|忽略)(?:再|采用|选择|看|用|拿|查|算|统计|按|考虑|包括|包含|展示|查询)*"
    r"(?:综合|整体)(?:市场)?(?:预警|评级|等级|指标|风险)?")
_NEGATIVE = re.compile(
    r"(?:排除|剔除|忽略|除去|除了|不含|不查|不算|不看|不计|不统计|不要|不用|不需要|无需|(?<!分)别)([^，,、。；;？?！!]{1,26})")


def excluded_metric(question):
    """只识别明确排除的指标。不能靠删除几个词后把剩余指代默认成综合预警。"""
    q = re.sub(r"\s", "", question)
    return bool(_SKIP_TOTAL.search(q) or any(_metrics(clause) for clause in _NEGATIVE.findall(q)))


def dependent_history(question, report):
    """先确定是否存在待绑定的指代，不能让历史轮次或缺省综合预警替代待查对象。"""
    q = re.sub(r"\s", "", question)
    q = _SKIP_TOTAL.sub("", q)
    if ("history" in exclusions(q)
            or not (re.search("持仓|仓位|组合|手里", q) and re.search("关联|相关|涉及|命中|重合|影响|碰上", q)
                    and re.search("哪|什么|这项|这类|它|该项|此项|最|更", q)
                    and re.search("几天|多少天|几次|多少次|频率|反复|频繁|经常|频次|次数|哪几天|多少个交易日", q))):
        return None
    if excluded_metric(q):
        return {"clarify": "请直接指定本次要统计的指标，未查询被排除的指标。"}
    templates = re.findall(r"(?i)P\d+", q)
    filtered = re.search(
        r"认购|认沽|空头|多头|看涨|看跌|近[月端]|远[月端]|到期|行权|虚值|实值|平值|[一二三四五六七八九十\d]+月(?:份|持仓|合约)|"
        r"\d{8}|排除|剔除|除了|不含(?!报告日|当日|今天)|部分持仓|其他组合|另一(?:份|个)|第.{1,3}笔|仅限", q)
    if ("positions" in exclusions(q) or filtered
            or any(code.upper() != (report.get("portfolio") or {}).get("id") for code in templates)):
        return {"clarify": "请指定要核查的市场指标。当前不能按这一持仓子集确定关联对象。"}
    if _metrics(q):
        return None
    if re.search("试算|减半|增减|翻倍|减仓|增仓|调整张数|调仓|平仓|合计|案例|上次类似|另外|另问", q):
        return {"clarify": "请将持仓关联的历史频次和其他计算或案例查询分开提问。"}
    if len(re.findall(r"(?:此前|之前|近|过去)\d+个?(?:交易日|月|天)", q)) > 1:
        return {"clarify": "请指定一个统计区间，本轮只进行一次历史核查。"}
    if not re.search(r"过去|此前|之前|最近|近\d|交易日|历史|反复|经常|频繁", q):
        return None
    if report.get("source") != "real":
        return {"clarify": "模拟市场不能混用真实市场的历史预警统计。"}
    # 缺省指标在这一分支永远不能进入网关。时间、阈值仍由既有口径解析。
    fixed = re.sub("是否反复出现|反复出现|是否反复|频繁出现|经常出现|出现过几次|经常发生", "有几天预警", q)
    if not re.search("预警|报警", fixed):
        fixed += "预警"
    if re.search("各自|每项|分别|所有预警|不同指标|同时预警", fixed):
        return {"clarify": "请指定一项要核查的市场指标，本次不将多项预警合并统计。"}
    # 历史语法复用单项预警路径，不能以同时触发的多项指标提前选择查询对象。
    fixed = fixed.replace("这项", "该项").replace("这个指标", "该项").replace("指标", "项目")
    demand = history_demand(fixed, "", [], report)
    if not demand.get("period") or not demand.get("count"):
        return {"clarify": "请说明要回看多少个交易日或几个月。"}
    params = history_plan(fixed, "", [], report)
    if not params or params.get("operation") != "alerts" or "clarify" in demand:
        return {"clarify": (params or {}).get("clarify", "请明确预警频次的统计条件。")}
    return {"params": params | {"metrics": []}, "demand": demand | {"metrics": []}}


def follow_sources(question, params):
    """已核查历史且没有补过明细时，允许一次针对同一问题的回看。"""
    offered = set()
    if re.search("持仓|我手里|组合|仓位", question):
        offered.add("positions")
    if re.search("案例|匹配|相似事件|代表日", question):
        offered.add("cases")
    if re.search("当日|报告日|本次|今天|当前", question):
        offered.update(k for k, v in METRICS.items() if v in params.get("metrics", []))
    return sorted(offered - exclusions(question))


def check_reads(question, reads):
    blocked = exclusions(question)
    if blocked.intersection(reads):
        return False
    named = set(_metrics(question))
    if named and re.search(r"只(?:看|查|统计|问|分析|解释)|仅(?:查|统计|分析|看|限)|这一项|单独", question):
        allowed = {k for k, v in METRICS.items() if v in named}
        if "alert_level" in named:
            allowed.add("ratings")
        if re.search(r"持仓|仓位|组合|我手里", question):
            allowed.add("positions")
        if re.search("案例|代表日|相似事件", question):
            allowed.add("cases")
        return set(reads) <= allowed
    return True


def begin(usage, action, **detail):
    used = usage.setdefault("actions", [])
    if len(used) >= MAX_ACTIONS or action in used:
        stop(usage, "duplicate" if action in used else "budget")
        raise ValueError("本轮已核查过该项或已达取证上限。")
    used.append(action)
    event = dict(number=len(used), action=action, **detail)
    timeline.emit("action", "start", **event)
    return event


def stop(usage, reason):
    if usage.get("stop_reason"):
        return
    usage["stop_reason"] = reason
    timeline.emit("stop", "done", reason=reason, actions_used=len(usage.get("actions", [])),
                  models_used=len(usage["calls"]))


def finish(usage):
    if usage.get("stop_reason"):
        return
    outcome = usage.get("outcome")
    reason = {"clarification": "ambiguous", "rule": "out_of_scope", "failed": "tool_failed",
              "interrupted": "tool_failed", "partial": "partial"}.get(outcome)
    stop(usage, reason or ("enough" if usage.get("actions") else "direct"))
