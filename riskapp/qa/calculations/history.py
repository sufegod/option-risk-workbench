"""Case 的只读问答统计。以冻结行情和本地前序快照重建各交易日可见的指标。"""
import csv
import json
import math
import re
from bisect import bisect_left
from calendar import monthrange
from collections import Counter, deque
from datetime import date
from functools import lru_cache
from types import SimpleNamespace

from riskapp.analysis.market_risk import assessment as quant
from riskapp.market.coverage import CALENDAR_SOURCE, study_dir
from riskapp.market.live_data import live_refs
from riskapp.market.snapshots import REF, _storage, load_snapshot
from riskapp.qa.evidence.metrics import _FEATURES

_RR = "rr25_change"
_OVERALL = "alert_level"
_LABELS = {
    _RR: "RR25 日变化", "rr25": "RR25 水平", "term_spread": "期限利差",
    "iv_deviation": "IV 历史偏离", "curvature": "局部曲率",
    "concentration": "截面集中度", _OVERALL: "综合预警等级",
}
_PERIOD = re.compile(r"(?:过去|此前|最近|近|之前|前|回看|回溯|往前|上)的?([0-9一二两三四五六七八九十半]+)个?(交易日|月|年|天|日)")
_TREND = r"走势|趋势|画图|折线|逐日数据|逐日变化|曲线|绘图"
_RANK = r"排名|排第|排在第|位列|排[多几]"
_EXTREME = r"极值|最大值?|最小值?|最高|最低|峰值|谷值"
_COUNT = (r"(?<!哪)几[天日次回]|多少个?(?:交易日|天|日|次|回|事件)|(?<!哪)几个?(?:交易日|事件)"
          r"|(?:交易日|天数|日数|预警日|次数|事件)(?:一共|总共|共)?(?:有|是|为)?(?:多少|几个)|频率|频次|次数|天数|合并连续")
_DATES = r"哪(?:几|些|一)?个?(?:交易日|预警日|天|日)|日期|日子|时间清单"
_JOINT = r"同时|同日|同一天|同一交易日|一起|共同|联合|交集|都(?:触发|达到|预警)|均(?:触发|达到|预警)"
_SEPARATE = r"各自|分开|分项|分别|各(?:有|预警|触发|达到|几|多少|算|统计)|逐项统计"
_UNION = r"或(?!以上|更高)|任一|任意一|至少一(?:个|项|种)|并集|二者之一|两者之一"
_SIMILAR = (r"类似|相似|同向|不(?:小|低)于(?:本次|本日|今日|当天|报告日)"
            r"|(?:和|像|与)(?:本次|这次)一样|(?:这种|这样|本次|这次)的?(?:跌幅|涨幅)")
_GRADED = r"预警|报警|警报|触发|越线|过线"
_LEVEL = r"([0-9一二三]+)级"
_MISSING = (r"缺失|缺项|缺口|缺了|缺数|断档|横线|空白|空值|为空|空着|空的|未参评|未定级|未评级|未评估|算不出|算不来|算不了|"
            r"没(?:有)?算|没有(?:了)?(?=[，。！？?,.!]|$)|没有(?i:RR25)(?:的)?(?:数值|值|数据|结果)|"
            r"(?:没|未|无法|不能|不再|没有|没法)(?:有|能|法)?(?:算出|计算|出数|显示|参评|定级|评级|评估|数据|数值|值)")
_NEAR = r"(?:这|近|最近|过去|此前|前|之前|上)几(?:个)?(?:交易日|天|日)"
# “4/5”在风险报告里表示参评数量。4 月 5 日可明确写成“4月5日”“04/05”或完整日期。
_DAY = re.compile(r"(?<!\d)(?![0-5]/5(?!\d))(?:(\d{4})[年/-])?(\d{1,2})(?:月(\d{1,2})[日号]|[/-](\d{1,2})(?!\d|项|个|参评|有效))")
_AROUND = r"前后(?:各)?(几|[0-9一二两三四五六七八九十]+)个?(?:交易日|天|日)"
_AROUND_DATE = r"(?:报告日|当天|今天|今日|该日|那天)前后"
_FOLLOW_DAY = "|".join((_AROUND, _AROUND_DATE, _NEAR, r"昨天|昨日|上(?:一|一个|个)交易日|今年以来|年初至今"))


def validate_history_params(params: dict) -> dict:
    """只接收枚举及有限整数。报告日期、快照、跌幅基准均由服务重新取得。"""
    required = {"operation", "metrics", "period", "count"}
    if (type(params) is not dict or not required <= params.keys()
            or params.keys() - required - {"direction", "min_level", "window", "anchor"}):
        raise ValueError("历史统计只接受指定的指标、时段和统计条件。")
    op, names = params["operation"], params["metrics"]
    period, n = params["period"], params["count"]
    if (op not in ("similar", "alerts", "trend", "rank", "extremes", "diagnose")
            or type(names) is not list or not 1 <= len(names) <= len(quant.FEATURES)
            or any(type(k) is not str or k not in _LABELS for k in names)
            or len(set(names)) != len(names)):
        raise ValueError("历史指标或统计方式无效。")
    if (period not in ("months", "sessions") or type(n) is not int
            or not 1 <= n <= (12 if period == "months" else 500)):
        raise ValueError("时段应为此前 1 至 12 个月，或 1 至 500 个交易日。")
    window = params.get("window")
    if "window" in params:
        if (window not in ("around", "on", "ytd", "recent") or period != "sessions"
                or window in ("on", "ytd") and n != 1 or window == "around" and n > 249
                or op in ("similar", "rank")):
            raise ValueError("指定日、前后区间和年初至今仅支持核对走势、预警、极值或缺失情况。")
    if window in ("around", "on"):
        anchor = params.get("anchor")
        if type(anchor) is not str or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", anchor):
            raise ValueError("需要明确有效的查询日期。")
        try:
            date.fromisoformat(anchor)
        except ValueError:
            raise ValueError("查询日期无效。") from None
    elif "anchor" in params:
        raise ValueError("该时段不接受指定日期。")
    if op == "diagnose" and names[0] not in quant.FEATURES:
        raise ValueError("请指定要逐日核查的五项风险指标之一。")
    if op in ("alerts", "similar"):
        level = params.get("min_level", 1)
        if (type(level) is not int or not 1 <= level <= 3 or "rr25" in names
                or (_OVERALL in names and len(names) != 1)):
            raise ValueError("预警统计须使用可分级的指标，门槛为 1 至 3 级。")
    elif len(names) != 1 or "min_level" in params:
        raise ValueError("走势、排名及极值一次仅核对一项指标。")
    if op == "similar":
        if names[0] != _RR or params.get("direction", "same") not in ("same", "up", "down"):
            raise ValueError("类似变动须以本次 RR25 日变化为比较基准。")
    elif "direction" in params:
        raise ValueError("该统计方式不接受涨跌方向参数。")
    return params


def _quantity(text):
    if text.isdigit():
        return int(text) if len(text) <= 3 else 0
    digits = "零一二三四五六七八九"
    text = text.replace("两", "二")
    if len(text) == 1 and text in digits:
        return digits.index(text)
    if re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", text):
        tens, ones = text.split("十")
        return digits.index(tens or "一") * 10 + digits.index(ones or "零")
    return 0


def _metrics(text):
    found = {k: match.start() for k, (_, pat) in _FEATURES.items()
             if (match := re.search(pat, text, re.IGNORECASE))}
    if "集中度" in text:
        found.setdefault("concentration", text.index("集中度"))
    if not found and re.search("综合|整体|市场等级", text):
        return [_OVERALL]
    return sorted(found, key=found.get)


def _special_window(q, report):
    """所有相对日期均以归档报告日为锚点，模型不得直接提供查询日期。"""
    matches = [m for m in _DAY.finditer(q) if not re.match("到期|交割|行权的?合约", q[m.end():])]
    radius = re.search(_AROUND, q)
    around = radius or re.search(_AROUND_DATE, q) or (matches and q[matches[0].end():].startswith("前后"))
    if len(matches) > 1:
        return {"clarify": "请指定一个核查日期及其前后范围，或一个相对时段。"}
    if matches or around:
        try:
            cutoff = date.fromisoformat(report["as_of"])
            anchor = cutoff
            if matches:
                year, month, day, iso_day = matches[0].groups()
                anchor = date(int(year or cutoff.year), int(month), int(day or iso_day))
        except (ValueError, TypeError, KeyError):
            return {"clarify": "核查日期无法确认，请提供有效的年月日。"}
        if anchor > cutoff:
            return {"clarify": f"这份报告截至 {cutoff}，无法核查之后的行情。"}
        if not around and anchor == cutoff:
            # “12月18日前五个交易日”与“12月18日前后五个交易日”按不同范围处理。
            return _special_window(_DAY.sub("报告日", q), report)
        if _PERIOD.search(q):
            return {"clarify": "请指定一个核查日期及其前后范围，或一个相对时段。"}
        number = 5 if around else 1
        if radius and radius[1] != "几":
            number = _quantity(radius[1])
        return {"period": "sessions", "count": number, "window": "around" if around else "on",
                "anchor": anchor.isoformat()}
    if re.search("今年以来|年初至今", q):
        return {"period": "sessions", "count": 1, "window": "ytd"}
    if re.search("昨天|昨日|上(?:一|一个|个)交易日", q):
        if re.search("今天|今日|报告日", q) and not re.search("不含|不包括|不包含", q):
            return {"period": "sessions", "count": 2, "window": "recent"}
        return {"period": "sessions", "count": 1}
    if near := re.search(_NEAR, q):
        span = {"period": "sessions", "count": 5}
        if near[0].startswith(("这", "近", "最近")) and not re.search("不含|不包括|不包含", q):
            span["window"] = "recent"
        return span
    return {}


def _diagnosis(q, quote, history, report, prior):
    follow_up = prior and re.search("那几天|那些天|这些天|这些日期|上次|刚才|其中|逐日|哪些天|哪几天|哪几日|为什么没算", q)
    if not (_PERIOD.search(q) or _DAY.search(q) or re.search(_FOLLOW_DAY, q) or follow_up):
        return False
    if re.search(_EXTREME + "|" + _RANK, q):
        return False
    # 单纯请求历史图或缺失日清单沿用原统计口径；追问原因时保留逐日证据。
    if re.search(_MISSING, q):
        return bool(re.search(r"为什么|为何|原因|怎么|诊断|核查|核实|多少|几次|频率|没能|前后|未参评|评级", q)
                    or not re.search(_TREND + "|" + _DATES, q))
    if _metrics(q):
        return False
    if prior.get("operation") == "diagnose" and (follow_up or re.search(_FOLLOW_DAY, q)):
        return True
    if re.search(_FOLLOW_DAY, q):
        _, recent = _prior_history(history, quote, report, q)
        return bool(re.search(_MISSING, quote or recent.get("question", "")) and not re.search(_GRADED, q))
    return False


def _prior_history(history, quote, report, q):
    """只查最近两轮。明确引用、失败和报告切换均截断继承。"""
    if quote:
        return {}, {}
    recent = {}
    for item in reversed(history[-2:]):
        if (item.get("status", "answered") != "answered"
                or any(k in item and item[k] != report.get(k) for k in ("trace_id", "data_id"))):
            break
        recent = recent or item
        usage = item.get("usage") or {}
        prior = (usage.get("analysis") or {}).get("history")
        if prior and "clarify" not in prior:
            return prior, recent
        # 上一轮若是历史问题但只返回澄清，不允许越过该问题沿用更早的统计条件。
        previous_q = re.sub(r"\s+", "", item.get("question", ""))
        if (prior or "history" in (usage.get("scope") or {})
                or re.search(_GRADED, previous_q) and re.search(f"{_COUNT}|{_DATES}|统计", previous_q)):
            break
        if re.search("刚才那组|上一次|上一轮|上一个问题", q) or any(
                event.get("status") != "ok" for event in usage.get("events", [])):
            break
    return {}, recent


def _relation(q, direct, names, prior):
    levels = {_quantity(n) for n in re.findall(_LEVEL, q)}
    if (len(levels) > 1 or re.search(r"不同(?:的)?(?:预警)?(?:门槛|阈值|等级)|[123一二三][、和与及][123一二三]级", q)):
        return "mixed_threshold", True
    if re.search(_UNION, q):
        return "union", True
    # “分别”修饰日期清单时，不改变已明确的联合条件或上次查询的口径。
    joint = re.search(_JOINT, q)
    relation_text = q
    if joint or not direct or len(names) == 1:
        relation_text = re.sub(r"日期分别|分别(?:具体)?(?:是|为|在|有|都在)?(?:哪|列出|列举|给出)", "", q)
    if re.search(_SEPARATE, relation_text):
        return "separate", True
    if joint or (len(names) > 1 and re.search("其中.*也.*预警", q)):
        return "joint", True
    if len(names) == 1:
        return "single", bool(direct)
    if not direct and prior.get("metrics") == names and len(names) > 1:
        return "joint", False
    return "unspecified", False


def history_demand(question, quote, history, report) -> dict:
    """从原句和可继承的上下文提取需求，任何工具参数生成前即可核对。"""
    q = re.sub(r"\s+", "", question)
    prior, recent = _prior_history(history, quote, report, q)
    similar = re.search(_SIMILAR, q)
    direct, quoted = _metrics(q), _metrics(quote)
    names = direct or quoted
    previous = prior.get("metrics", [])
    diagnostic = _diagnosis(q, quote, history, report, prior)
    if not previous and recent and (diagnostic or re.search("这项|这个|这种|这样|它|类似|" + _FOLLOW_DAY, q)):
        previous = _metrics(recent.get("question", "")) or _metrics(recent.get("quote", ""))
    if diagnostic and not (names or previous):
        missing = [m["name"] for m in report.get("missing_indicators", []) if m.get("name") in quant.FEATURES]
        if len(missing) == 1 and re.search("这个|这项|横线|算不出|没能|缺失|它", q):
            previous = missing
    if ((similar or prior.get("operation") == "similar") and _RR in (quoted or previous)
            and _RR not in direct and "其中" in q):
        names = [_RR, *direct]
    if not names:
        names = previous or ([k for k in report.get("triggers", []) if k in quant.FEATURES]
                             if similar or re.search("这项|这个指标", q) else [])
    if not names and re.search("预警|报警", q) and not re.search("两项|同时|联合|各项|指标|各自|分别统计", q):
        names = [_OVERALL]
    if names == [_RR] and re.search(r"水平|绝对值", q) and not re.search(r"日变|变化|涨跌", q):
        names = ["rr25"]
    elif diagnostic and names == ["rr25"] and not re.search("水平", q):
        names = [_RR]
    elif not diagnostic and re.search(_TREND + "|" + _RANK + "|" + _EXTREME, q):
        target = q if direct else quote
        if names == [_RR] and target and not re.search("日变|变化|涨跌|变动|增减|跌幅|涨幅", target):
            names = ["rr25"]
    elif names == ["rr25"] and re.search(_GRADED, q):
        names = [_RR]
    relation, explicit = _relation(q, direct, names, prior)
    outputs = []
    if re.search(_COUNT, re.sub(_NEAR + r"|前后(?:各)?几(?:个)?(?:交易日|天|日)", "", q)):
        outputs.append("count")
    if re.search(_DATES, q.replace("合并连续日期", "")):
        outputs.append("dates")
    level = re.search(_LEVEL, q)
    demand = {"relation": relation, "explicit_relation": explicit, "outputs": outputs, "metrics": names,
              "min_level": _quantity(level[1]) if level else prior.get("min_level") if not direct else None,
              "period": prior.get("period"), "count": prior.get("count")}
    if period := _PERIOD.search(q):
        number, unit = period.groups()
        n = 6 if (number, unit) == ("半", "年") else _quantity(number) * (12 if unit == "年" else 1)
        demand.update(period="months" if unit in ("年", "月") else "sessions", count=n)
        if (diagnostic and demand["period"] == "sessions" and period[0].startswith(("最近", "近"))
                and not re.search("不含|不包括|不包含", q)):
            demand["window"] = "recent"
    elif prior and not re.search(r"今天|今日|本日|报告日", q):
        demand.update({k: prior[k] for k in ("window", "anchor") if k in prior})
    special = _special_window(q, report)
    if special:
        for key in ("window", "anchor"):
            demand.pop(key, None)
        demand.update(special)
    if diagnostic:
        demand.update(diagnose=True, min_level=None)
    return demand


_UNSUPPORTED = {
    "separate": "当前一次只能统计单项预警或多项同时预警。要分开统计，请按指标分次提问。",
    "union": "当前不支持任一指标预警的并集统计。可以单独查询某一项，或查询多项同时预警。",
    "mixed_threshold": "当前不支持为不同指标分别设定门槛。联合统计要求各项使用同一最低预警等级。",
}


def history_plan(question, quote, history, report) -> dict | None:
    """明确的统计请求才补查。引用和上次成功参数只补本轮省略的对象与时段。"""
    q = re.sub(r"\s+", "", question)
    prior, _ = _prior_history(history, quote, report, q)
    period = _PERIOD.search(q)
    trend, rank, extreme = [re.search(p, q) for p in (_TREND, _RANK, _EXTREME)]
    demand = history_demand(q, quote, history, report)
    count = demand["outputs"] or re.search("统计|哪些", q)
    period_only = period and re.fullmatch(r"(那就?|改成|改看|换成|只看)?(呢|的呢|如何|怎么样)?[？?。！!]*", _PERIOD.sub("", q))
    level_change = prior.get("operation") == "alerts" and re.search(_LEVEL, q) and re.search("至少|以上|不低于", q)
    relation_change = re.search("各自|分开|分项|分别统计|任一|并集|不同门槛|不同阈值", q)
    follow = prior and (period_only or level_change or demand["outputs"] or relation_change
                        or re.search("合并|交集|其中.*预警|分级齐全", q))
    similar = re.search(_SIMILAR, q)
    diagnosed = demand.get("diagnose")
    special = _special_window(q, report)
    if not period and not special and not (trend or rank or extreme) and (
            re.search(r"今天|今日|当天|当日|报告日", q) or _DAY.search(q)):
        return None
    history_scope = (period or similar or special or re.search("历史上|连续日期|今年|去年", q)
                     or (demand["outputs"] or "统计" in q) and re.search(_GRADED, q))
    if not (trend or rank or follow or (count or extreme) and history_scope or diagnosed or special and demand["metrics"]):
        return None
    if report.get("source") != "real":
        return {"clarify": "这份报告来自模拟市场，不能混用真实行情统计历史频次或走势。"}
    if "clarify" in special:
        return special
    if demand["relation"] in _UNSUPPORTED:
        return {"clarify": _UNSUPPORTED[demand["relation"]]}
    time_scope = re.sub(r"(?:不|未)(?:包括|包含|含|算上)(?:当天|今天|当日|报告日)", "", q)
    if (re.search(r"今年(?!以来)|去年|上年|上周|本周|上月|本月|(?:包括|包含|含|算上)(?:当天|今天|当日|报告日)", time_scope)
            or re.search(r"(?:最近|近|过去|此前)(?:[一二三四五六七八九十\d]+个?)?(?:周|季度|年半|自然日)", q)
            or len(_PERIOD.findall(q)) > 1 or period and special and period[0] not in ("上一交易日", "上一个交易日")):
        return {"clarify": "历史统计只支持报告日前的相对时段，不含报告日。请指定此前几个月或几个交易日。"}
    direct, names = _metrics(q), demand["metrics"]
    if not names or (len(names) < 2 and re.search("两项|两者|两个指标", q)):
        return {"clarify": "请指明要统计的指标，例如 RR25 日变化、期限结构，或这两项的联合预警。"}
    plan = {"period": demand["period"] or "months", "count": 12 if demand["count"] is None else demand["count"]}
    plan.update({k: demand[k] for k in ("window", "anchor") if k in demand})
    # “哪天涨幅最大”问的是极值日期。交易日清单本身不构成预警次数请求。
    series_dates = ("dates" in demand["outputs"] and "count" not in demand["outputs"]
                    and not (similar or re.search(_GRADED, q)))
    if diagnosed:
        if not demand.get("period") or demand.get("count") is None:
            return None  # 单份报告内已能核实，无需再调历史工具。
        if len(names) != 1:
            return {"clarify": "请先指定一项要逐日核查的指标。"}
        plan.update(operation="diagnose", metrics=names)
    elif trend or rank or (extreme and (not count or series_dates)):
        op = "trend" if trend else "rank" if rank else "extremes"
        plan.update(operation=op, metrics=names)
    elif series_dates and direct and period and "缺" in q:
        plan.update(operation="trend", metrics=names)
    elif follow and not direct and not (similar or level_change or re.search("预警|下跌|上涨", q)):
        plan = {**{k: v for k, v in prior.items() if k not in ("window", "anchor")}, **plan}
    elif special and not (similar or re.search(_GRADED, q)):
        plan.update(operation="trend", metrics=names)
    else:
        again = prior.get("operation") == "similar" and re.search("其中|这几天|上面|这些", q)
        if similar or again:
            if _RR not in names and not again:
                return {"clarify": "同向且幅度不小于本次的比较目前适用于 RR25 日变化。"}
            if re.search(r"[0-9.]+个?(?:百分点|%|％|基点)", q):
                return {"clarify": "类似涨跌按本次未舍入的 RR25 日变化比较，暂不支持指定另一幅度。"}
            direction = ("down" if re.search("下跌|跌幅|下降|回落|下行", q) else
                         "up" if re.search("上涨|涨幅|上升|上行", q) else
                         prior.get("direction", "same") if again else "same")
            plan.update(operation="similar", metrics=[_RR, *(k for k in names if k != _RR)], direction=direction)
        elif level_change or re.search(_GRADED, q):
            if re.search("未预警|不预警|没有预警|不同时|未同时|没有同时", q):
                return {"clarify": "当前只支持单项或多项同时达到最低预警等级的统计，无法统计未预警的日期。"}
            plan.update(operation="alerts", metrics=names)
        else:
            return {"clarify": "请说明要统计达到预警线的日期，还是与本次同向且幅度不小于本次的 RR25 变化。"}
        level = re.search(_LEVEL, q)
        if level:
            if not re.search("达到|及以上|以上|至少|不低于|或更高", q):
                return {"clarify": "预警等级按最低门槛统计，请说明要统计达到几级及以上的交易日。"}
            plan["min_level"] = _quantity(level[1])
        elif demand["min_level"] is not None:
            plan["min_level"] = demand["min_level"]
    try:
        return validate_history_params(plan)
    except ValueError as error:
        return {"clarify": str(error)}


def model_history_plan(question, quote, history, report, metric):
    """首轮模型申请补查时再核对其选择。不能从模型生成新日期、跨报告补对象或扩大窗口。"""
    q = re.sub(r"\s+", "", question)
    plan = history_plan(q, quote, history, report)
    if plan and "clarify" in plan:
        return plan
    demand = history_demand(q, quote, history, report)
    if (metric not in quant.FEATURES or report.get("source") != "real" or report.get("simulation")
            or demand.get("metrics") != [metric] or demand["relation"] not in ("single", "unspecified")):
        return {"clarify": "请确认需要逐日核查的真实市场指标。"}
    if plan:
        return plan
    if (not demand.get("period") or not demand.get("count")
            or not (_PERIOD.search(q) or _special_window(q, report))):
        return {"clarify": "请明确要核查的日期或交易日范围。"}
    params = {k: demand[k] for k in ("period", "count", "metrics", "window", "anchor") if k in demand}
    try:
        return validate_history_params({**params, "operation": "diagnose"})
    except ValueError as error:
        return {"clarify": str(error)}


def _window(as_of, params):
    """不能调用会在文件缺失时联网并落盘的 study_days()。"""
    calendar = quant.available_calendar()
    study = json.loads((study_dir() / "calendar.json").read_bytes())
    if (study["source"] != CALENDAR_SOURCE or as_of < study["start"] or as_of not in calendar
            or [d for d in calendar if study["start"] <= d <= study["end"]] != study["days"]):
        raise ValueError("报告日与本地交易日历无法对齐。")
    end = bisect_left(calendar, as_of)
    n = params["count"]
    window = params.get("window")
    if window in ("on", "around"):
        anchor = params["anchor"]
        center = bisect_left(calendar, anchor)
        if anchor > as_of or center >= len(calendar) or calendar[center] != anchor:
            raise ValueError("核查日期必须是原报告日或之前的有效交易日。")
        radius = n if window == "around" else 0
        offset = max(0, center - radius)
        end = min(end, center + radius) + 1
        start = calendar[offset]
        incomplete = center < radius
    elif window == "ytd":
        start = as_of[:4] + "-01-01"
        offset = bisect_left(calendar, start)
        end += 1
        incomplete = calendar[0] > start and calendar[0][:4] == as_of[:4] and calendar[0] > study["start"]
    elif params["period"] == "months":
        today = date.fromisoformat(as_of)
        y, m = divmod(today.year * 12 + today.month - 1 - n, 12)
        start = date(y, m + 1, min(today.day, monthrange(y, m + 1)[1])).isoformat()
        offset = bisect_left(calendar, start)
        incomplete = calendar[0] > start
    else:
        if window == "recent":
            end += 1
        offset = max(0, end - n)
        start = calendar[offset]
        incomplete = end < n
    if offset >= end:
        raise ValueError("报告日前的指定时段没有可核实的交易日。")
    return calendar, offset, end, start, incomplete


def _frozen_refs(report):
    snap = load_snapshot(report["data_id"])
    if (snap["as_of"] != report["as_of"] or snap["source"] != "real" or snap["underlying"] != "510050"
            or snap.get("workbench") != report.get("workbench")):
        raise ValueError("历史统计与原报告的日期、标的或快照不一致。")
    if "workbench" in snap:
        refs = snap["history_ids"]
    else:
        # 直接运行的正式报告将历史引用保存在量化证据中，不能改读当前索引。
        from riskapp.reports.archive import assessment_for

        request = SimpleNamespace(trace_id=report["trace_id"], data_id=report["data_id"],
                                  as_of=date.fromisoformat(report["as_of"]), source="real")
        refs = assessment_for(request, report)["history_ids"]
    frozen = {}
    for ref in refs:
        if ref is None:
            continue
        match = REF.fullmatch(ref)
        if not match or match[1] != "real":
            raise ValueError("原报告历史中含不同来源的快照。")
        day = date.fromisoformat(match[2]).isoformat()
        if day in frozen or day >= report["as_of"]:
            raise ValueError("原报告的历史快照日期重复或越过截止日。")
        frozen[day] = ref
    if not frozen:
        raise ValueError("原报告没有可核实的历史快照引用。")
    return frozen


_REASONS = {
    "delta_span": "Delta 插值跨度超限", "delta_outside": "报价未覆盖目标 Delta",
    "strike_outside": "行权价未覆盖平值位置", "tenor_coverage": "未覆盖目标期限",
    "tenor_span": "期限插值跨度超限", "incomplete_window": "历史窗口不足",
    "insufficient_baseline": "基线样本不足", "missing_snapshot": "行情快照缺失",
}


def _supplement(refs, days):
    """仅补查冻结输入之前的预热段，不用另一个版本填补冻结窗口内的缺口。"""
    earliest = min(refs)
    required = {d for d in days if d < earliest}
    if not required:
        return 0
    warmup = study_dir() / "warmup.json"
    extra = {}
    if warmup.exists():
        extra.update({d: ref for d, ref in json.loads(warmup.read_bytes())["refs"].items() if d in required})
    coverage = study_dir() / "coverage.csv"
    if coverage.exists():
        with coverage.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                if row["day"] in required and row["status"] == "covered":
                    if row["day"] in extra:
                        raise ValueError("本地历史清单包含重复交易日。")
                    extra[row["day"]] = row["data_id"]
    for day, ref in live_refs().items():
        if day in required:
            if day in extra:
                raise ValueError("本地历史清单包含重复交易日。")
            extra[day] = ref
    refs.update(extra)
    return len(extra)


@lru_cache(maxsize=1200)
def _snapshot_day(ref, folder, modified, size):
    # 只缓存不可变快照的衍生截面，按数据根目录隔离。文件变动后重新核验哈希。
    snap = load_snapshot(ref)
    if (snap["underlying"] != "510050" or snap["source"] != "real"
            or "workbench" in snap or "simulation" in snap):
        raise ValueError("历史原始快照与统计标的或来源不符。")
    return quant._day(snap)


def _read_day(day, ref):
    if not ref:
        return quant.empty_day(day)
    match = REF.fullmatch(ref)
    if not match or match[1] != "real" or match[2] != day.replace("-", ""):
        raise ValueError("历史快照与统计日期、来源不符。")
    folder = _storage()
    try:
        stat = (folder / (ref + ".json")).stat()
        return _snapshot_day(ref, folder, stat.st_mtime_ns, stat.st_size)
    except FileNotFoundError:
        return quant.empty_day(day)


def _diagnostic_row(day, value, level, event, name):
    item = event["features"][name]
    issue = next((m for m in event["missing_indicators"] if m["name"] == name), {})
    if value is None and item["value"] is not None:
        issue = {"code": "missing_history", "reason": "缺少计算原值所需的前序行情。"}
    elif level is None and not issue:
        issue = {"code": "missing_history", "reason": "分级所需的前序行情不全。"}
    return [day, value, level, issue]


def _observations(params, calendar, offset, end, refs, report=None):
    """每个交易日只使用可见的过去数据。保留 [日期，原值，各项等级…] 和空槽。"""
    names = params["metrics"]
    name = names[0]
    diagnostic = params["operation"] == "diagnose"
    graded = names if params["operation"] in ("similar", "alerts", "diagnose") or name == _OVERALL else []
    columns = ["day", name, *(k + "_level" for k in graded)]
    if diagnostic:
        columns.append("gap")
    # 分级需要 500 日窗口，每个基线观测还要前一日或 IV 的 60 日输入。
    lookback = quant.IV_WINDOW if "iv_deviation" in names or _OVERALL in names else 1
    warmup = (quant.WINDOW if graded else 0) + lookback
    first = max(0, offset - warmup)
    extra = _supplement(refs, calendar[first:offset])
    past, events = deque(maxlen=quant.WINDOW), deque(maxlen=quant.WINDOW)
    available = deque(maxlen=warmup + 1)
    daily, reasons = [], Counter()
    for i in range(first, end):
        day = calendar[i]
        if report and day == report["as_of"]:
            # 报告日不重建。只读归档的原值、等级和逐项缺失证据。
            if i != end - 1:
                raise ValueError("核查区间超出原报告截止日。")
            value = _reference(report, name)
            levels = [report["alert_level"] if k == _OVERALL else report["features"][k]["level"] for k in graded]
            daily.append(_diagnostic_row(day, value, levels[0], report, name)
                         if diagnostic else [day, value, *levels])
            break
        cur = _read_day(day, refs.get(day))
        available.append(cur["data_id"] is not None)
        event = quant._score(cur, list(past), list(events))
        if i >= offset:
            features = event["features"]
            if name == _OVERALL:
                value = event["alert_level"]
            elif name == "rr25":
                value = cur["rr"]
            else:
                value = features[name]["value"]
            levels = []
            if graded:
                if len(available) != warmup + 1 or not all(available):
                    levels = [None] * len(graded)
                    if not diagnostic:
                        reasons["分级所需前序行情不全"] += 1
                    if name == _OVERALL:
                        value = None
                else:
                    levels = [event["alert_level"] if k == _OVERALL else features[k]["level"] for k in graded]
            if name == "iv_deviation" and not all(list(available)[-quant.IV_WINDOW-1:]):
                value = None
            if not diagnostic and (value is None or None in levels):
                issues = [m["code"] for m in event["missing_indicators"] if m["name"] in names]
                if not issues and value is None:
                    reasons["当日或前序行情节点不足"] += 1
                reasons.update(_REASONS.get(code, "指标计算条件不足") for code in issues)
            daily.append(_diagnostic_row(day, value, levels[0], event, name)
                         if diagnostic else [day, value, *levels])
        events.append(event)
        past.append(cur)
    notes = []
    if reasons:
        notes.append("缺失原因包括" + "、".join(reasons) + "。缺失日不按零值或未预警处理。")
    return daily, notes, extra, columns


def _unit(name):
    if name == _OVERALL:
        return "级", 1
    if name == "iv_deviation":
        return "稳健标准差", 1
    return ("%" if name == "concentration" else "个百分点"), 100


def _reference(report, name):
    if name == _OVERALL:
        value = report.get("alert_level")
    elif name == "rr25":
        value = report["features"][_RR].get("current_rr25")
    else:
        value = report["features"][name].get("value")
    return value if type(value) in (int, float) and math.isfinite(value) else None


def _short_missing(facts, dates):
    """给解读和回退同一份短名单，长名单按原逐日明细核对。"""
    if 0 < len(dates) <= 8:
        facts["缺失日期"] = "、".join(dates)
        return f"（{facts['缺失日期']}）"
    return ""


def _series(report, params, daily, result):
    name = params["metrics"][0]
    unit, scale = _unit(name)
    title = _LABELS[name]
    facts = result["facts"]
    pairs = [(v, d) for d, v, *_ in daily if v is not None]
    missing = [d for d, v, *_ in daily if v is None]
    dates = _short_missing(facts, missing)
    facts.update(有效日=len(pairs), 缺失日=len(missing))
    result["title"] = title + {"trend": "走势", "rank": "排名", "extremes": "极值"}[params["operation"]]
    if not pairs:
        result["summary"] = f"所选 {len(daily)} 天的{title}均缺失{dates}，无法统计。"
        return
    lo, lo_day = min(pairs)
    hi, hi_day = max(pairs, key=lambda pair: pair[0])
    facts.update(单位=unit, 最低值=lo * scale, 最低日期=lo_day, 最高值=hi * scale, 最高日期=hi_day,
                 首个有效日=pairs[0][1], 首值=pairs[0][0] * scale,
                 末个有效日=pairs[-1][1], 末值=pairs[-1][0] * scale)
    summary = (f"{title}最低为 {lo * scale:.5g} {unit}（{lo_day}），"
               f"最高为 {hi * scale:.5g} {unit}（{hi_day}）。")
    if params["operation"] == "rank":
        ref = _reference(report, name)
        result["formulas"].append("降序名次 = 1 + 历史原值严格大于报告日原值的天数。相等并列。")
        if ref is None:
            summary = f"报告日{title}缺失，无法确定当日排名。" + summary
        else:
            rank = 1 + sum(v > ref for v, _ in pairs)
            facts.update(本次原值=ref * scale, 插入名次=rank)
            summary = (f"报告日{title}为 {ref * scale:.5g} {unit}，与此前 {len(pairs)} 个有效值"
                       f"按原值从高到低比较，排第 {rank}。")
    # 趋势图保留首尾和逐日值，文字即使回退到程序摘要也能直接报出极值和缺失日期。
    result["summary"] = summary + f"共 {len(pairs)} 个有效日，{len(missing)} 个缺失日{dates}。"
    rows = [[d, v * scale if v is not None else None] for d, v, *_ in daily]
    result["tables"].append({"title": "逐日数据", "columns": ["交易日", f"{title}（{unit}）"], "rows": rows})
    result["charts"].append({"title": title, "kind": "line", "unit": unit, "labels": [r[0] for r in rows],
                                 "values": [r[1] for r in rows]})


def _events(mask):
    """False 和未知日均断开事件，周末等非交易日不占槽。"""
    return sum(bool(v) and not (i and mask[i - 1]) for i, v in enumerate(mask))


def _diagnose(params, daily, result):
    """日变依赖当日与上一交易日；同一节点影响两天时，摘要只解释一次。"""
    name = params["metrics"][0]
    title = _LABELS[name]
    unit, scale = _unit(name)
    missing = [d for d, value, *_ in daily if value is None]
    ungraded = [d for d, v, level, _ in daily if v is not None and level is None]
    usable = len(daily) - len(missing)
    first, last = daily[0][0], daily[-1][0]
    interval = first if first == last else f"{first} 至 {last}"
    facts = result["facts"]
    facts.update(核查范围=interval, 有效日=usable, 缺失日=len(missing), 未定级日=len(ungraded),
                 缺失段数=_events([v is None for _, v, *_ in daily]))
    dates = _short_missing(facts, missing)
    summary = f"{interval}，{title}共核查 {len(daily)} 个交易日，{usable} 天有值，{len(missing)} 天缺失{dates}。"
    if ungraded:
        summary += f"有值的交易日中另有 {len(ungraded)} 天无法定级。"
    if len(missing) != len(daily) and missing and missing[-1] < last:
        recovery = next(d for d, *_ in daily if d > missing[-1])
        facts["最近一次恢复日"] = recovery
        summary += f"最近一次缺失后，{recovery} 恢复计算。"
    rows, causes, inherited = [], {}, []
    for day, value, level, gap in daily:
        state = "指标值缺失" if value is None else "有值未定级" if level is None else "已定级"
        reason = gap.get("reason", "")
        if value is None and name == _RR and gap.get("details"):
            if all(item.get("as_of") and item["as_of"] < day for item in gap["details"]):
                inherited.append(day)
            for item in gap["details"]:
                source_day = item.get("as_of") or day
                causes.setdefault((source_day, item["reason"]), source_day + "，" + item["reason"])
        elif reason:
            causes[(day, reason)] = day + "，" + reason
        rows.append([day, value * scale if value is not None else None, level, state, reason])
    if 0 < len(causes) <= 6 and sum(map(len, causes.values())) <= 620:
        summary += "".join(causes.values())
    elif causes:
        summary += "各日具体原因见逐日核查表。"
    if missing and name == _RR:
        summary += "30 天 RR25 日变化需要当日和上一交易日的 RR25 水平均有效。"
        if inherited:
            affected = "、".join(inherited) if len(inherited) <= 4 else f"其中 {len(inherited)} 个交易日"
            summary += f"{affected}当日水平可算，因上一交易日缺失而无法计算日变化。"
    result.update(title=title + "逐日核查", summary=summary)
    result["tables"].append({"title": "逐日核查", "columns": ["交易日", f"{title}（{unit}）", "等级",
                                                           "状态", "原因"], "rows": rows})
    if usable and len(rows) > 1:
        result["charts"].append({"title": title, "kind": "line", "unit": unit, "labels": [r[0] for r in rows],
                                 "values": [r[1] for r in rows]})


def _frequency(report, params, daily, result):
    names = params["metrics"]
    level = params.get("min_level", 1)
    facts, formulas = result["facts"], result["formulas"]
    similar = params["operation"] == "similar"
    labels = ["期限结构" if k == "term_spread" else _LABELS[k] for k in names]
    title = "、".join(labels)
    size = len(daily)
    coverage = []

    def sample(label, n, *, show=True):
        if show:
            coverage.append([label, n, size - n])
        facts[label + "有效日"] = n
        facts[label + "缺失日"] = size - n

    for j, label in enumerate(labels):
        sample(label + "分级", sum(row[j + 2] is not None for row in daily))
    joint = [None if None in row[2:] else min(row[2:]) >= level for row in daily]
    valid_joint = sum(v is not None for v in joint)
    if len(names) > 1:
        sample("各项共同分级", valid_joint)
        all_missing = sum(all(v is None for v in row[2:]) for row in daily)
        facts.update(至少缺一项的日数=size - valid_joint, 全部缺失的日数=all_missing)
        facts["分级覆盖说明"] = (f"有 {size - valid_joint} 天至少缺一项分级，"
                                 f"其中 {all_missing} 天全部分级都缺失。")
    if similar:
        ref = _reference(report, _RR)
        direction = params.get("direction", "same")
        if not ref or direction == "down" and ref > 0 or direction == "up" and ref < 0:
            raise ValueError("报告日 RR25 日变化缺失、为零或与指定方向不符，无法按本次幅度统计。")
        mask = [None if v is None else (v <= ref if ref < 0 else v >= ref) for _, v, *_ in daily]
        title = "RR25 类似" + ("下跌" if ref < 0 else "上涨")
        facts["本次变化（百分点）"] = ref * 100
        formulas.append(f"筛选同向且幅度不小于本次的变动。本次约 {ref * 100:+.4f} 个百分点，按未舍入值比较。")
        # 日变化可用并不代表有足够历史分级。仅当两列逐日可用性一致时才合并展示。
        same_days = all((row[1] is None) == (row[2] is None) for row in daily)
        sample("RR25 日变化", sum(v is not None for v in mask), show=not same_days)
        if same_days:
            coverage[0][0] = "RR25 日变化与分级"
    else:
        mask = joint
        title = "综合预警" if names == [_OVERALL] else title + ("同时预警" if len(names) > 1 else "预警")
    if not similar or len(names) > 1:
        formulas.append(f"预警要求各项当日等级均 ≥ {level} 级，逐项核对，不限定最高等级主因。")
    formulas.append("交易日连续命中合并为一次，未命中或缺失都会断开。")
    result["title"] = title
    valid = sum(v is not None for v in mask)
    indices = [i for i, hit in enumerate(mask) if hit]
    days = [daily[i][0] for i in indices]
    n, events = len(days), _events(mask)
    facts.update(有效日=valid, 缺失日=size - valid)
    dates = _short_missing(facts, [row[0] for row, hit in zip(daily, mask, strict=True) if hit is None])
    if not valid:
        summary = f"所选 {size} 个交易日内没有可核实的{title}样本，不能确定次数。"
    else:
        facts.update(命中日数=n, 合并事件数=events, 命中频率=f"{n / valid:.2%}")
        summary = f"{title}在 {valid} 个有效日中命中 {n} 天，合并为 {events} 次。"
        if 0 < n <= 8:
            facts["命中日期"] = "、".join(days)
            summary += "命中日期为 " + facts["命中日期"] + "。"
    if not similar and len(names) > 1 and valid < size:
        summary += facts["分级覆盖说明"]
        if dates:
            summary += f"至少缺一项的日期为{facts['缺失日期']}。"
    elif size > valid:
        summary += f"另有 {size - valid} 天缺失{dates}。" if valid else f"共 {size} 天缺失{dates}。"
    if similar and len(names) > 1 and valid and not indices:
        summary += "有效样本中没有命中日，因此也没有同时预警的命中日。"
    if similar and len(names) > 1 and indices:
        observed = sum(joint[i] is not None for i in indices)
        hits = sum(joint[i] is True for i in indices)
        facts.update(命中日中各项分级齐全=observed, 命中日中分级缺失=n-observed)
        if observed:
            facts["其中确认联合预警日数"] = hits
            summary += f"其中 {observed} 天分级齐全，{hits} 天同时预警。"
        if observed < n:
            missing = "、".join(label for j, label in enumerate(labels)
                               if any(daily[i][j + 2] is None for i in indices))
            note = f"{n-observed} 个命中日缺少{missing}分级，无法确定其中同时预警的总天数。"
            summary += note
            facts["交集限制"] = note
            result["limitations"].insert(0, note)
    result["summary"] = summary
    result["tables"].append({"title": "交易日覆盖", "columns": ["统计口径", "有效日", "缺失日"], "rows": coverage})
    if not indices:
        return
    columns = ["交易日"] + (["RR25 变化（百分点）"] if similar else []) + [s + "（级）" for s in labels]
    rows = []
    for i in indices:
        day, value, *levels = daily[i]
        rows.append([day] + ([value * 100] if similar else []) + levels)
    result["tables"].append({"title": "命中明细", "columns": columns, "rows": rows})
    if n <= 8:
        facts["命中明细"] = json.dumps([columns, *rows], ensure_ascii=False)


def history_stats(report, params) -> dict:
    """只读 Case 入口。执行时重新核对参数和报告，不使用问答文本指定的数据源。"""
    validate_history_params(params)
    if report.get("source") != "real" or report.get("simulation"):
        raise ValueError("模拟市场不能混用真实行情统计历史。")
    if report.get("rule_version") != quant.RULE_VERSION:
        raise ValueError("原报告与本地统计规则版本不同，暂不能重建历史。")
    try:
        cutoff = report["as_of"]
        calendar, offset, end, start, incomplete = _window(cutoff, params)
        refs = _frozen_refs(report)
        if params.get("window") in ("on", "around") and calendar[offset] < min(refs):
            raise ValueError("核查日期超出原报告保留的历史快照范围，无法按报告当时的证据核实。")
        daily, notes, extra, columns = _observations(params, calendar, offset, end, refs, report)
    except (KeyError, OSError, TypeError, csv.Error, json.JSONDecodeError, IndexError):
        raise ValueError("本地历史快照或日历缺失、格式不符，无法核实统计区间。") from None
    if incomplete:
        notes.insert(0, "本地交易日历未覆盖全部请求时段，仅列出可核实区间。")
    result = _summarize(report, params, start, daily, notes, extra)
    result.update(daily=daily, daily_columns=columns, warmup_days=extra)
    return result


def _summarize(report, params, start, daily, notes, extra):
    """从逐日记录生成汇总及展示。此处不再读取行情或进行评级。"""
    cutoff = report["as_of"]
    source = (f"真实 50ETF 期权，按原报告冻结行情与本地 v5 交易日历逐日复算。"
              f"从 {start} 起至 {cutoff} 前，不含报告日。"
              f"交易日为 {daily[0][0]} 至 {daily[-1][0]}，共 {len(daily)} 天。")
    facts = {"区间起点": start, "截止日不含": cutoff, "首个交易日": daily[0][0], "末个交易日": daily[-1][0],
                 "交易日总数": len(daily)}
    if window := params.get("window"):
        includes_report = daily[-1][0] == cutoff
        facts.pop("截止日不含")
        facts.update(报告日=cutoff, 包含报告日="是" if includes_report else "否")
        source = (f"真实 50ETF 期权，同源行情与 v5 交易日历。核查 {daily[0][0]} 至 {daily[-1][0]}，"
                  f"共 {len(daily)} 个交易日。")
        if includes_report:
            source += "报告日使用原报告，之前各日按冻结行情复算。"
        if window == "around":
            right = sum(d > params["anchor"] for d, *_ in daily)
            if right < params["count"]:
                notes.append(f"核查截至原报告日 {cutoff}，未覆盖之后的交易日。")
            facts["核查基准日"] = params["anchor"]
    if extra:
        source += f"另从本地同源快照补查 {extra} 个更早交易日用于预热。"
    result = {"source": source, "facts": facts, "limitations": notes, "formulas": [], "charts": [], "tables": []}
    if params["operation"] in ("similar", "alerts"):
        _frequency(report, params, daily, result)
    elif params["operation"] == "diagnose":
        _diagnose(params, daily, result)
    else:
        _series(report, params, daily, result)
    return result


def validate_history_result(report, params, result) -> bool:
    """按日历核对逐日原值、分级列和空槽，再由逐日记录独立复核汇总、清单和图表。"""
    try:
        validate_history_params(params)
        if (report["source"] != "real" or report.get("simulation")
                or report["rule_version"] != quant.RULE_VERSION):
            return False
        if params["operation"] == "diagnose":
            # 诊断文字可能涉及两个日期与不同购沽端，逐项复核冻结来源，不按数字集合放行。
            expected = history_stats(report, params)
            return json.dumps(expected, sort_keys=True, allow_nan=False) == json.dumps(
                result, sort_keys=True, allow_nan=False)
        calendar, offset, end, start, incomplete = _window(report["as_of"], params)
        daily = result["daily"]
        name = params["metrics"][0]
        columns = ["day", name]
        if params["operation"] in ("similar", "alerts") or name == _OVERALL:
            columns.extend(k + "_level" for k in params["metrics"])
        extra = result["warmup_days"]
        if (type(daily) is not list or len(daily) != end - offset or result["daily_columns"] != columns
                or type(extra) is not int or not 0 <= extra <= quant.WINDOW + quant.IV_WINDOW):
            return False
        for i, row in enumerate(daily, offset):
            if type(row) is not list or len(row) != len(columns) or row[0] != calendar[i]:
                return False
            value = row[1]
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                return False
            if any(v is not None and (type(v) is not int or not 0 <= v <= 3) for v in row[2:]):
                return False
            if name == _OVERALL and value != row[2]:
                return False
            if row[0] == report["as_of"] and (value != _reference(report, name) or any(
                    level != (report["alert_level"] if metric == _OVERALL else report["features"][metric]["level"])
                    for metric, level in zip(params["metrics"], row[2:]))):
                return False
        notes = ["本地交易日历未覆盖全部请求时段，仅列出可核实区间。"] if incomplete else []
        expected = _summarize(report, params, start, daily, notes, extra)
        if type(result["limitations"]) is not list or any(note not in result["limitations"] for note in notes):
            return False
        # 缺失原因由行情计算给出。校验时只用返回的原值和等级，不能把缺失当成零。
        expected.pop("limitations")
        actual = {key: result[key] for key in expected}
        # 严格区分 JSON 布尔值与整数，以及命中为零和没有可用样本。
        return json.dumps(expected, sort_keys=True, allow_nan=False) == json.dumps(actual, sort_keys=True, allow_nan=False)
    except (KeyError, IndexError, TypeError, ValueError, OSError, OverflowError, RecursionError):
        return False
