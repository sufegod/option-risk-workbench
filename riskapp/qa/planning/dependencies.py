"""问答中仅凭本轮问题与原报告，在取证、排序及试算之间传递范围。"""
import re
from decimal import Decimal
from fractions import Fraction
from math import isclose
from unicodedata import normalize

from riskapp.analysis.portfolio_risk import impact as portfolio_impact
from riskapp.qa.evidence.metrics import _FEATURES
from riskapp.qa.calculations.scenario import validate_scenario_params
from riskapp.analysis.market_risk.indicators import _number, _positive

_BOOK = "原报告的模拟持仓映射或逐笔明细不完整，无法确认范围。"
_LINK = "原报告的持仓关联证据不足，无法确认预警对应的合约。"
_SCOPE = "请明确在全仓或预警区域内，按哪一种绝对敞口贡献选取前几笔。"
_REDUCE = "请明确只对入选持仓减半、减少一定比例或减至一定比例。未执行试算。"
_FIELDS = ("gamma", "vega", "delta")


def _positions(report):
    book = report.get("portfolio") or {}
    legs = book.get("positions") or []
    if not legs:
        raise ValueError("原报告未导入模拟持仓。")
    if (book.get("source") != "simulated" or report.get("source") not in ("real", "simulated")
            or book.get("market_source") != report["source"]
            or any(type(leg.get("quantity")) is not int for leg in legs)):
        raise ValueError(_BOOK)
    active = [leg for leg in legs if leg["quantity"]]
    if not active:
        raise ValueError("原报告没有非零持仓。")
    if (book.get("active_count", len(active)) != len(active)
            or len({leg.get("contract_id") for leg in active}) != len(active)
            or any(not isinstance(leg.get("contract_id"), str) or not leg["contract_id"]
                   or not leg.get("matched", True) for leg in active)):
        raise ValueError(_BOOK)
    return active


def _links(report, active):
    """核对分项关联与原始预警位置。预警区域只对应集中度峰值，不能混入直接关联。"""
    impact = report["portfolio"].get("impact") or {}
    features = report.get("features") or {}
    rows = impact.get("by_feature") or []
    alerts = {key for key in _FEATURES if (features.get(key, {}).get("level") or 0) > 0}
    if (not impact.get("complete") or impact.get("status") == "unknown"
            or len(rows) != len(alerts) or {row["key"] for row in rows} != alerts):
        raise ValueError(_LINK)
    for row in rows:
        key = row["key"]
        feature = features[key]
        kind = "regional" if key == "concentration" else "direct"
        ids = {leg["contract_id"] for leg in active if portfolio_impact.hits(leg, feature, key)}
        if (not feature.get("location") or row["kind"] != kind or row["level"] != feature["level"]
                or row["count"] != len(ids) or len(row["contracts"]) != len(ids) or set(row["contracts"]) != ids):
            raise ValueError(_LINK)
    return rows


def association_evidence(report):
    """返回同一报告中有持仓重合的市场指标，保留并列，不以综合预警补缺。"""
    empty = {"metrics": [], "counts": {}, "leaders": []}
    try:
        rows = _links(report, _positions(report))
    except ValueError as exc:
        return {**empty, "clarify": str(exc)}
    except (AttributeError, KeyError, TypeError):
        return {**empty, "clarify": _LINK}
    if not rows:
        return {**empty, "clarify": "本次可评级的市场指标均未触发预警，无法按持仓关联指定历史指标。"}
    counts = {row["key"]: row["count"] for row in rows}
    metrics = sorted((k for k, n in counts.items() if n), key=counts.get, reverse=True)
    leaders = [k for k in metrics if counts[k] == counts[metrics[0]]]
    table = {"title": "持仓与各项预警的重合情况", "columns": ["预警指标", "等级", "关联方式", "笔数", "合约"], "rows": []}
    facts = {}
    for row in rows:
        key = row["key"]
        name = _FEATURES[key][0]
        kind = {"concentration": "区域重合", "curvature": "直接命中曲率中心"}.get(key, "参与节点计算")
        ids = "、".join(row["contracts"])
        facts[name] = f"{row['level']} 级，{kind} {row['count']} 笔"
        table["rows"].append([name, row["level"], kind, row["count"], ids or "无"])
    result = {"title": "持仓与预警关联", "source": "原报告 · 模拟持仓与预警明细", "tables": [table],
              "summary": "。".join(k + " " + v for k, v in facts.items()) + "。",
              "facts": facts, "metrics": metrics, "leaders": leaders, "counts": counts,
              "limitations": ["重合笔数仅说明关联范围，不能据此推断实际损益。"]}
    if not metrics:
        result["clarify"] = "没有非零持仓与本次预警重合。请指定要核查的市场指标。"
    return result


_NUM = r"(?:\d+|[一二两三四五六七八九十]+)"
_TOP = re.compile(rf"(?:前|top|最[大高]的?|排在最前的?)({_NUM})(?![\d一二两三四五六七八九十]|个?(?:交易日|[年月天日]))"
                  r"(?:个)?(?:笔|份|腿|合约|项|名|位)?")
_HALF = r"减(?:仓|少|至|到)?一?半|砍半|缩(?:小|减)一半|降至一半"
_RATIO = re.compile(rf"({_HALF})|(减仓至|缩减至|减少至|减至|降至|减到|降到|保留|减少|减仓|缩减|减)"
                    r"(?:(?:原来|原持仓|原仓)的?)?(\d{1,3}(?:\.\d{1,6})?)%(?![\d%])")
_OTHER_SCOPE = (r"除|以外|之外|区(?:域|间)?外|以[上下]|不(?:含|包括|计|在|看)|剔除|未关联|非预警|直接(?:关联|命中)|"
                r"近[端月]|远[端月]|到期|期限|当月|下月|月|天|日内|认[沽购]|看[跌涨]|[多空]头|[买卖]方|"
                r"卖出|买入|行权价|虚值|平值|实值|[正负](?:向|gamma|vega|delta)|为[正负]|[<>≥≤]|"
                r"[高低]于|[大小]于|超过|不满|至少|第.+?[笔份腿]|[左右]翼|\d{8}|\d{4}[-/年]|sim\d+|区间|"
                r"历史|过去|昨天|昨日|上轮|上次|上一轮|沿用|这次以外|最小|最低|倒数|从小到大|升序|"
                r"或|还是|只算其中|部分|单张|每张|单份|每份|按张数|每个|其他合约|s0\d|冲击|涨跌|曲率|rr25|偏离")


def _count(raw):
    if raw.isdigit():
        return int(raw) if len(raw) <= 2 else 0
    return {k: n for n, k in enumerate([*"一二三四五六七八九十", "十一", "十二"], 1)}.get(raw.replace("两", "二"), 0)


def _retained(text, selection):
    """比例须明确作用在入选集合上，禁止把模型提供的张数用作下一步参数。"""
    text = text[:selection.end()] + re.sub(r"(?:其余|其他)(?:合约|持仓)?(?:保持)?不变", "", text[selection.end():])
    if re.search(r"(?:不要|不用|不需要|无需|禁止|(?<!分)别|不必|暂不)(?:再|做|进行|执行|模拟|任何|情景)*"
                 r"(?:试算|减半|调整|调仓|减仓|修改持仓)", text):
        return None
    matches = list(_RATIO.finditer(text))
    if not matches:
        return None if not re.search(r"调整|试算|减|增加|加仓|翻倍|清仓|平仓|改成|改为|%|张", text) else ""
    if len(matches) != 1 or re.search(r"保存|修改原|提交|覆盖|执行交易|下单|加仓|再加|全部减仓|改成|清仓|平仓|翻倍|"
                                      r"百分之|\d+张|其中|分别减.+减|其余.*减|净(?:gamma|delta|vega)减", text):
        return ""
    match = matches[0]
    before = text[selection.end():match.start()]
    if match.start() < selection.end() or len(re.findall("%", text)) != (0 if match[1] else 1):
        return ""
    if re.search(r"不|无需|(?<!分)别|禁止|避免|取消|暂缓", text):
        return ""
    # 入选集后只允许指代同一组合，不能从“另一笔”“全仓”等跳到其他对象。
    if re.sub(rf"[，,。；;、?？]|再|然后|接着|如果|假设|若|把|将|让|对|仅|只|这|那|前|"
              rf"{_NUM}(?:个)?(?:笔|份|腿|合约)|的|合约|持仓|仓位|张数|头寸|它们|入选|选中|"
              r"各自|各|都|一起|分别|均|统一|等比例|按比例|试算|模拟", "", before):
        return ""
    if match[1]:
        return "50"
    percentage = Decimal(match[3])
    if not 0 < percentage < 100:
        return ""
    kept = percentage if match[2].endswith(("至", "到", "保留")) else 100 - percentage
    return format(kept, "f")


def ranking_plan(question, report=None):
    """只解析本轮用户的排序目标和明确授权的缩仓假设，不能从引用或模型补出。"""
    text = re.sub(r"\s+", "", normalize("NFKC", question)).lower()
    # 独立的市场历史子问另行核对。不能用其指标覆盖排序字段，也不丢弃同句中的持仓限制。
    parts = re.split(r"另外|另问|[?。]", text)
    if len(parts) > 1:
        text = "。".join(part for part in parts if not re.search(r"此前|过去|之前|最近|历史", part)
                        or re.search(r"持仓|仓位|合约|全仓|组合|减|调仓|试算|预警区|贡献|排除|忽略", part))
    fields = set(re.findall("gamma|vega|delta", text))
    if not fields or not re.search(r"贡献|持仓|预警区|全仓|组合|合约", text):
        return None
    tops = list(_TOP.finditer(text))
    if not tops and not re.search(r"最[大高].{0,6}[笔份]|top\d|排序|排名前", text):
        return None
    regional = bool(re.search(r"(?:预警|异常)(?:的)?区(?:域|间)?", text))
    whole = bool(re.search(r"全仓(?!的?净)|全组合|整个组合|全部(?:模拟)?持仓|所有(?:模拟)?持仓", text))
    count = _count(tops[0][1]) if tops else 0
    templates = re.findall(r"p0\d", text)
    if templates and (not report or any(t.upper() != (report.get("portfolio") or {}).get("id") for t in templates)):
        return {"clarify": "只支持原报告的模拟组合，不能更换持仓模板。"}
    if (len(fields) != 1 or len(tops) != 1 or not 1 <= count <= 12 or whole == regional
            or "绝对" not in text or re.search(_OTHER_SCOPE, text)
            or re.search(r"什么意思|含义|定义|是否应该|该不该|建议|解释.{0,3}减半|为何减半|为什么减半", text)
            or any(_count(n) != count for n in re.findall(rf"({_NUM})(?:个)?(?:笔|份|腿|合约)", text))):
        return {"clarify": _SCOPE}
    retained = _retained(text, tops[0])
    if retained == "":
        return {"clarify": _REDUCE}
    return {"field": fields.pop(), "scope": "regional" if regional else "all",
            "count": count, "retained": retained}


def _ranked(report, plan):
    field, count, scope = (plan[k] for k in ("field", "count", "scope"))
    if field not in _FIELDS or type(count) is not int or not 1 <= count <= 12 or scope not in ("all", "regional"):
        raise ValueError(_SCOPE)
    active = _positions(report)
    if scope == "regional":
        rows = _links(report, active)
        region = next((row for row in rows if row["key"] == "concentration"), None)
        if not region:
            raise ValueError("截面集中度未触发预警，没有可用于排序的预警区域。")
        active = [leg for leg in active if leg["contract_id"] in region["contracts"]]
        if not active:
            raise ValueError("预警区域内没有非零持仓，未扩大到全仓。")
    if any(not _number(leg.get(field)) or not _positive(leg.get("multiplier")) for leg in active):
        raise ValueError(f"范围内存在缺失的 {field.title()} 或乘数，无法核实排名。")
    ranked = sorted(active, key=lambda leg: -abs(leg[field]))
    if len(ranked) < count or not ranked[count-1][field]:
        raise ValueError(f"指定范围内绝对 {field.title()} 贡献非零的持仓不足 {count} 笔。")
    if len(ranked) > count and isclose(abs(ranked[count-1][field]), abs(ranked[count][field]), rel_tol=1e-12):
        raise ValueError(f"第 {count} 名与下一笔并列，无法唯一确定入选范围。请指定合约。")
    return ranked[:count]


def _scenario(report, selected, retained):
    if report.get("scenario") or (report.get("workbench") or {}).get("scenario"):
        raise ValueError("旧版真实行情叠加场景只供回看，不能试算。")
    if not isinstance(retained, str) or not re.fullmatch(r"\d{1,3}(?:\.\d{1,6})?", retained):
        raise ValueError(_REDUCE)
    ratio = Fraction(retained) / 100
    if not 0 < ratio < 1:
        raise ValueError(_REDUCE)
    quantities = []
    for leg in report["portfolio"]["positions"]:
        qty = leg["quantity"]
        if qty and leg["contract_id"] in selected:
            qty, remainder = divmod(qty * ratio.numerator, ratio.denominator)
            if remainder:
                raise ValueError("入选持仓按该比例调整后不是整数张，请逐笔指定目标张数。")
        quantities.append(qty)
    return validate_scenario_params({"quantities": [quantities]})


def rank_positions(report, plan):
    """在原档上取绝对贡献前 N 笔。不能整张调整时，仍保留已经确认的排名。"""
    try:
        top = _ranked(report, plan)
    except ValueError as exc:
        return {"clarify": str(exc)}
    except (AttributeError, KeyError, TypeError):
        return {"clarify": _BOOK}
    field = plan["field"]
    scope = "全仓" if plan["scope"] == "all" else "预警区域内"
    title = f"{scope}绝对 {field.title()} 贡献前 {len(top)} 笔"
    selected = [leg["contract_id"] for leg in top]
    table = {"title": title, "columns": ["合约", "原张数", f"{field.title()} 贡献", "绝对贡献"],
             "rows": [[leg["contract_id"], leg["quantity"], leg[field], abs(leg[field])] for leg in top]}
    facts = {f"第 {i} 笔": f"{code}，持仓 {qty:+d} 张，{field.title()} 贡献 {value:+,.6f}".rstrip("0").rstrip(".")
             for i, (code, qty, value, _) in enumerate(table["rows"], 1)}
    out = {"title": title, "selected": selected, "source": "原报告 · 模拟持仓逐笔带符号贡献",
           "facts": facts, "summary": f"{title}为 " + "、".join(selected) + "。",
           "tables": [table], "scenario": None}
    if plan.get("retained") is not None:
        try:
            out["scenario"] = _scenario(report, selected, plan["retained"])
        except ValueError as exc:
            out["clarify"] = str(exc)
    return out


def prioritize_scenario(result, field):
    """在原始工具响应完成核验后，仅调整本轮单组张数试算的展示重点。"""
    if field not in _FIELDS:
        return result
    label = "净 " + field.title()
    for table in result["tables"]:
        columns, rows = table["columns"], table["rows"]
        if "假设" not in columns and "持仓" not in columns:
            continue
        index = next((i for i, name in enumerate(columns) if name.split("（")[0] == label), None)
        if index is None or len(rows) != 2:
            continue
        before, after = (row[index] for row in rows)
        if not (_number(before) and _number(after)):
            raise ValueError(f"净 {field.title()} 数据不完整，未将缺项当作零。")
        facts = {f"原全仓{label}": before, f"调整后全仓{label}": after, **result["facts"]}
        comparisons = [f"{n:+,.2f}".removesuffix(".00") for n in (before, after)]
        summary = f"仅调整入选模拟持仓张数后，全仓{label} 由 {comparisons[0]} 变为 {comparisons[1]}。"
        chart = {"title": "全仓" + label, "kind": "bar", "unit": "原始单位",
                 "labels": ["原持仓", "试算持仓"], "values": [before, after]}
        return {**result, "summary": summary, "facts": facts, "charts": [chart]}
    raise ValueError(f"本次试算未返回可核实的全仓{label}对比。")
