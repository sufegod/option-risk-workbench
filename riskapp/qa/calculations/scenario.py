"""报告问答的只读试算。仅接受张数、预设情景和核对限额，不接受行情、文件名或公式。"""
import re
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from math import fsum
from typing import Annotated, Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from riskapp.runtime.workbench import inputs as desk
from riskapp.analysis.portfolio_risk import assessment as desk_quant
from riskapp.simulation import workspace as desk_sim
from riskapp.market import snapshots as market
from riskapp.analysis.market_risk import assessment as quant
from riskapp.simulation import positions as sim_positions


class _Preset(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    scenario: str = Field(pattern=r"^S0[1-8]$")
    strength: Literal["light", "medium", "strong", "standard"]


_Quantity = Annotated[int, Field(ge=-sim_positions.MAX_QUANTITY, le=sim_positions.MAX_QUANTITY)]
_Book = Annotated[list[_Quantity], Field(min_length=1, max_length=12)]


class _Plan(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    quantities: list[_Book] = Field(default_factory=list, max_length=2)
    scenarios: list[_Preset] = Field(default_factory=list, max_length=3)
    without_portfolio: bool = False
    unsupported_shock: bool = False
    # 限额以元传入，在浮点数仍能区分相邻分值的范围内核对。
    loss_limit: float | None = Field(default=None, gt=0, lt=2**46, allow_inf_nan=False)
    limit_source: Literal["user", "report"] | None = None
    compare_original: bool | None = None


def validate_scenario_params(params: dict) -> dict:
    """网关和服务两端都检查。服务另须按实际归档核对市场、腿数和合约。"""
    try:
        plan = _Plan.model_validate(params)
        presets = [(s.scenario, s.strength) for s in plan.scenarios]
        if (not (plan.quantities or presets or plan.without_portfolio)
                or (plan.quantities and plan.without_portfolio)
                or (plan.unsupported_shock and presets)
                or (plan.loss_limit is None) != (plan.limit_source is None)
                or (plan.compare_original is not None and plan.loss_limit is None)
                or (plan.compare_original and not plan.quantities)
                or (plan.loss_limit is not None and (plan.without_portfolio or plan.unsupported_shock
                                                    or Decimal(str(plan.loss_limit)).as_tuple().exponent < -2))
                or any(not any(book) for book in plan.quantities)
                or any(strength not in desk_sim.strengths(sid) for sid, strength in presets)
                or len(set(presets)) != len(presets)
                or len({tuple(q) for q in plan.quantities}) != len(plan.quantities)):
            raise ValueError
    except (ValidationError, ValueError):
        raise ValueError("试算只接受逐笔整数张数、适用的模拟预设和无持仓对照。") from None
    return plan.model_dump(exclude_none=True)


_MONTHS = {name: str(i) for i, name in enumerate(["一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"], 1)}
_HALF = r"减(?:仓|少|至|到)?一?半|砍半|缩(?:小|减)一半|降至一半"
_PERCENT_CHANGE = re.compile(
    r"(?:减|缩|降|砍|增|调|改为|按|保留|剩|变为|[+-])[^,。;?!%]{0,12}(?:%|百分之)"
    r"|\d+(?:\.\d+)?%(?:减|缩|调|持仓|仓位)"
    r"|(?:仓|仓位|头寸|组合)(?:全部|整体)?(?:减少|减至|减到|减仓)\d+(?:\.\d+)?(?=[,。;?!]|$|个百分点)")
_WHOLE_RATIO = re.compile(
    r"(?:全仓|原仓|(?:全部|所有|整个|每笔|各笔)?(?:原|模拟)?(?:持仓|仓位|头寸|组合)|全部合约|所有合约)"
    r"(?:全部|整体|各自|各|每笔|均|都|统一|等比例|同比例|按比例)*"
    r"(?P<action>减至|减到|降至|降到|减仓至|减仓到|减少至|减少到|缩减至|缩减到|减少|减仓|缩减|降低|减)"
    r"(?:(?:原来|原持仓|原仓)的?)?(?P<percent>\d{1,3}(?:\.\d{1,6})?)%(?![个百分点\d])")
_RATIO_HINT = "未执行比例调整。请明确按原持仓全仓减少多少或减至多少，例如“全仓减少 25%”或“全仓减至 25%”。"
_ACTION = re.compile(
    rf"(?P<half>{_HALF})|(?P<double>翻倍|加倍)|(?P<zero>清零|清仓|平仓)"
    r"|(?P<set>调整为|改为|改成|改到|调至|调到|减到|减至|降至|增至|加到|变为|设为|减仓至)"
    r"(?P<target>[-+]?\d{1,5})张|(?P<change>减少?|增加?|加仓|减仓|加)(?P<count>\d{1,5})张")
_NO_BOOK = r"不(?:再)?(?:导入|带|含|加载|考虑|加)(?:模拟)?持仓|无持仓|没有持仓|不持仓|空仓|去掉持仓"
_SHOCK = (r"(?:叠加|施加|追加|自定义|试算|加上|再加).{0,16}(?:冲击|IV|波动率)"
          r"|(?:假设|如果|若|再|把|让).{0,12}(?:IV|波动率).{0,6}[+减涨跌升降加-][\d一二两三四五六七八九十半]"
          r"|冲击.{0,5}\d+(?:%|个点|个百分点)")
_COUNT = re.compile(r"([一二两三四五六七八九十]|(?<![A-Z\d])\d{1,2})(?:种|个|组)?((?:冲击)?强度|档(?:位)?|情景|场景|预设)")
_REFER_COUNT = re.compile(r"[这那]([一二两三123])(?:种|个|组)(?=[,。?的呢]|$)")
_REFERENCE = r"(?:上(?:一轮|轮|次)|刚才|前面|之前|这|那)(?:的)?(?:一?组|些|几档|[一二两三123](?:种|档|个|组))|按刚才|沿用上轮"
_GROUP = r"(?:刚才|上一轮|上轮|上次)(?:的)?[那这]?一?组|那一?组"
_EXCLUDED = re.compile(r"(?:排除|去掉|不(?:看|要|含|包括|比较|对比))([轻中重][度档](?:[、和及与/][轻中重][度档])*)")
_LABELS = {"轻": "light", "中": "medium", "重": "strong"}
_REAL_LIMIT = "真实交易日只支持改模拟持仓张数，不能叠加 IV 冲击。Vega 冲击单位未核准，不能换算人民币损益。"
_SIM_LIMIT = "独立模拟只支持既定场景及其预设强度，不能用相近预设代替自定义冲击。"


def _text(value):
    text = re.sub(r"\s+", "", normalize("NFKC", value or "")).replace("−", "-").upper()
    text = re.sub(r"(十二|十一|[一二三四五六七八九十])月", lambda m: _MONTHS[m[1]] + "月", text)
    return re.sub(r"(?<!\d)(\d{1,2})(?=[、和与及]\d{1,2}月)", r"\1月", text)


def _ratio_request(text):
    # 普通问答中的 −3.83%、分位下降和“限额降低”不能启动调仓。
    if _WHOLE_RATIO.search(text):
        return True
    change = _PERCENT_CHANGE.search(text)
    if not change or re.search(r"(?:限额|上限|损失|亏损|损益|分位|RR25|IV|波动率)下?$", text[:change.start()]):
        return False
    return bool(re.search(r"仓|多头|空头|头寸|组合|合约|张数|认购|认沽|第.{1,3}[笔腿]|"
                          r"SIM\d{6}[CP]\d{4}|(?<!\d)\d{8}(?!\d)|S0\d", text) or
                re.match(r"(?:那|若|如果|假设)?(?:减少|减至|减到|减仓|减持|缩减)", text))


def _recent(history, report):
    """上层按会话与报告隔离。最多回看两轮，遇到失败或不匹配记录立即止步。"""
    for row in reversed((history or [])[-2:]):
        if row.get("status", "answered") != "answered" or any(
                row.get(k) and report.get(k) and row[k] != report[k] for k in ("data_id", "trace_id", "report_id")):
            break
        usage = row.get("usage") or {}
        if any(event.get("status") != "ok" and event.get("operation") == "risk__scenario_compare"
               for event in usage.get("events", [])):
            break
        saved = (usage.get("analysis") or {}).get("scenario")
        if saved:
            try:
                yield validate_scenario_params(saved)
            except ValueError:
                break
        elif ("scenario" in (usage.get("scope") or {}) or _ratio_request(_text(row.get("question")))
              or re.search(r"S0\d|三档|冲击强度|减半|不导入持仓", row.get("question", ""), re.IGNORECASE)):
            # 近期试算只得到澄清或限制提示，不能当成成功结果，也不能跳过去沿用更早一组。
            break


def _levels(text):
    if re.search(r"轻(?:度)?(?:到|至)重", text):
        return list(_LABELS.values())
    # 列举时允许共享或省略“度”，例如“轻、中、重三档”和“轻度和重”。
    groups = re.findall(r"[轻中重][度档]?(?:[、,和及与/]?[轻中重][度档]?){1,2}|[轻中重][度档]", text)
    labels = [char for group in groups for char in group if char in _LABELS]
    return list(dict.fromkeys(_LABELS[x] for x in labels))


def _resolve_targets(demand, recent, sim):
    """先核对用户指定的比较对象，最后才允许使用单个报告场景作默认对象。"""
    codes, levels = demand["explicit_scenarios"], demand["explicit_levels"]
    count, dim = demand["requested_count"], demand["dimension"]
    prior = [p["scenarios"] for p in recent if p["scenarios"]]
    groups = [(list(dict.fromkeys(s["scenario"] for s in group)),
               list(dict.fromkeys(s["strength"] for s in group))) for group in prior]
    if not (codes or levels or count):
        if (demand["reference"] or demand["portfolio_mode"] == "without") and recent:
            if recent[0]["scenarios"]:
                return groups[0]
            if recent[0]["quantities"]:
                return [], []
        if demand["reference"]:
            raise ValueError("请明确要沿用的情景编号和强度，最近两轮没有可用的试算条件。")
        return [], []
    if not codes and demand["reference"] and levels and groups:
        if len(groups[0][0]) != 1:
            raise ValueError("上一组包含多个情景，请明确这次要看哪个情景的强度。")
        codes = groups[0][0]
    if not codes and demand["reference"] and groups:
        matching = [(s, l) for s, l in groups if not count or max(len(s), len(l)) == count]
        if len({len(s) > 1 for s, _ in matching}) > 1:
            raise ValueError("前两轮分别对比了同一情景的不同强度和多个情景，请明确要对比的情景编号。")
        if dim == "scenario":
            matching = [(s, l) for s, l in matching if len(s) > 1]
        elif dim == "strength":
            matching = [(s, l) for s, l in matching if len(s) == 1]
        if matching:
            codes, inherited = matching[0]
            levels = levels or inherited
            if dim == "unspecified":
                dim = "scenario" if len(codes) > 1 else "strength"
        elif len(groups[0][0]) == 1 and dim == "strength":
            codes = groups[0][0]
        else:
            raise ValueError("请明确要比较的情景编号和强度，前文没有唯一匹配的比较对象。")
    if not codes:
        if dim != "strength" and count:
            raise ValueError("请指明各情景编号，或说明要比较同一情景的哪几档强度。")
        codes = [sim["scenario"]]
    if len(codes) > 3 or any(sid not in desk_sim._SCENES for sid in codes):
        raise ValueError("每次可比较至多三个 S01 至 S08 的模拟情景。")
    if dim == "strength" and not levels and count == 3:
        levels = list(_LABELS.values())
    if len(codes) > 1 and (len(levels) > 1 or dim == "strength"):
        raise ValueError("多个情景只能比较同一档强度，请指定统一强度。")
    if count and count != (len(codes) if dim == "scenario" else len(levels)):
        raise ValueError("指定的数量与情景或强度不一致，请列明要比较的情景编号及档位。")
    return codes, levels or ["standard"]


def scenario_demand(question, quote, history, report) -> dict:
    """独立提取问句中的范围，明确列举、数量和前文补全分别保留。引用不得发起试算。"""
    text = _text(question)
    codes = list(dict.fromkeys(re.findall(r"S\d+", text))) or [
        sid for sid, (name, _, _) in desk_sim._SCENES.items() if _text(name) in text]
    levels = _levels(_EXCLUDED.sub("", text))
    excluded = {level for phrase in _EXCLUDED.findall(text) for level in _levels(phrase)}
    match = _COUNT.search(text)
    number = match or _REFER_COUNT.search(text)
    if len(levels) > 1 or match and match[2] not in ("情景", "场景", "预设"):
        dim = "strength"
    elif len(codes) > 1 or match:
        dim = "scenario"
    else:
        dim = "strength" if levels else "scenario" if codes else "unspecified"
    count = (int(_MONTHS.get(number[1], number[1].replace("两", "2"))) if number
             else (len(codes) if dim == "scenario" else len(levels)) or None)
    reference = bool(re.search(_REFERENCE, text) or re.search(_GROUP, text)
                     or (levels or count) and re.match(r"那|接着|继续|改成|改为|再|沿用", text))
    mode = ("without" if re.search(_NO_BOOK, text) else
            "adjust" if _ratio_request(text) or _ACTION.search(text) or re.search(r"只改持仓|只改张数", text) else
            "unchanged" if re.search(r"原持仓|持仓不变|不改持仓|保持持仓|原仓", text) else "unspecified")
    demand = {"dimension": dim, "requested_count": count, "explicit_levels": levels, "explicit_scenarios": codes,
              "portfolio_mode": mode, "reference": reference, "resolved_scenarios": [], "resolved_levels": []}
    if sim := report.get("simulation"):
        try:
            recent = list(_recent(history[-1:] if history and re.search(_GROUP, text) else history, report))
            if reference and not codes and history and not recent:
                raise ValueError("最近未找到可沿用的试算条件，请明确本次要比较的情景编号和强度。")
            scenes, strengths = _resolve_targets(demand, recent, sim)
            if excluded and (not levels or excluded.intersection(strengths)):
                raise ValueError("请明确列出要保留的强度，排除的档位不会作为试算请求。")
            demand.update(resolved_scenarios=scenes, resolved_levels=strengths)
            if scenes and dim == "unspecified":
                demand["dimension"] = "scenario" if len(scenes) > 1 else "strength"
        except ValueError as exc:
            demand["clarify"] = str(exc)
    return demand


def _selectors(text, legs):
    """只按合约的实际到期日或天数匹配，禁止由模拟模板期限推断真实到期月。"""
    codes = set(re.findall(r"SIM\d{6}[CP]\d{4}|(?<!\d)\d{8}(?!\d)", text))
    months = {str(int(m)) for m in re.findall(r"(?<!\d)(\d{1,2})月", text)}
    years = set(re.findall(r"(\d{4})年", text))
    days = set(re.findall(r"(?<!\d)(\d{1,3})天", text))
    dates = set(re.findall(r"\d{4}-\d{2}-\d{2}", text))
    indices = set(re.findall(r"第([一二三四五六七八九十]|\d{1,2})(?:笔|腿|份)", text))
    indices = {_MONTHS.get(n, n) for n in indices}
    side = {key for key, word in (("P", "认沽"), ("C", "认购")) if word in text}
    short, long = "空头" in text, "多头" in text
    if re.search(r"近月|远月|次月|近端|远端|行权价|明年|今年|后年|当月|下月|虚值|平值|实值|或|除外|以外", text):
        raise ValueError("请用实际到期月、剩余天数或具体合约代码指明要调整的持仓。")
    if not (codes or months or days or dates or indices or side or short or long or
            re.search(r"全仓|全部|所有|整体|整个组合|每[条笔份腿]|各腿|各笔|持仓|张数|组合|P0[1-8]", text)):
        return None
    selected = {i for i, leg in enumerate(legs) if leg["quantity"]}
    filters = ((codes, lambda i: legs[i]["contract_id"]),
               (months, lambda i: (legs[i].get("expiry") or "")[5:7].lstrip("0")),
               (years, lambda i: (legs[i].get("expiry") or "")[:4]),
               (dates, lambda i: legs[i]["expiry"]),
               (days, lambda i: str(legs[i].get("days"))),
               (indices, lambda i: str(i + 1)), (side, lambda i: legs[i]["side"]))
    if short != long:
        selected = {i for i in selected if (legs[i]["quantity"] < 0) == short}
    for wanted, key in filters:
        if wanted:
            selected = {i for i in selected if key(i) in wanted}
    if any(wanted and wanted != {key(i) for i in selected} for wanted, key in filters):
        raise ValueError("原持仓中找不到所有指定合约，请核对实际到期月、天数、方向或代码。")
    count = re.search(r"([一二两三四五六七八九十]|\d{1,2})(?:笔|份|条腿)", text)
    if (not selected or (count and not indices and
                         int(_MONTHS.get(count[1], count[1].replace("两", "2"))) != len(selected))):
        raise ValueError("原持仓中符合条件的笔数不符，请明确要调整的合约。")
    return selected


def _change(base, selected, action, scope):
    result = base.copy()
    if len(selected) > 1 and (action["target"] or action["count"]) and not re.search(r"各|每|均|都", scope):
        raise ValueError("涉及多笔持仓，请说明每笔调整到多少张，或指定具体合约。")
    for i in selected:
        qty = base[i]
        sign = 1 if qty > 0 else -1
        if action["half"]:
            if qty % 2:
                raise ValueError("有持仓减半后不是整数张，请逐笔指定目标张数。")
            result[i] = qty // 2
        elif action["double"]:
            result[i] = 2 * qty
        elif action["zero"]:
            result[i] = 0
        elif target := action["target"]:
            result[i] = int(target) if target.startswith(("-", "+")) else sign * int(target)
            if (("减" in action["set"] or "降" in action["set"]) and abs(result[i]) > abs(qty)
                    or ("加" in action["set"] or "增" in action["set"]) and abs(result[i]) < abs(qty)):
                raise ValueError("目标张数与增减方向不符，请核对。")
        else:
            diff = int(action["count"]) * (-1 if action["change"].startswith("减") else 1)
            if abs(qty) + diff < 0:
                raise ValueError("减仓超过原张数，请核对目标持仓。")
            result[i] = qty + sign * diff
    if result == base:
        raise ValueError("指定张数没有改变，试算结果与原条件相同。")
    return result


def _books(text, quote, legs, previous, actions):
    if not legs:
        raise ValueError("这份报告没有导入模拟持仓，无法调整张数。")
    if len(actions) > 2 or re.search(r"分别减至|分别改|不要减|不减半|(?:或|还是).{0,6}(?:张|一半|减半)", text):
        raise ValueError("请分开指定每组要改的合约和目标整数张数。")
    base = [leg["quantity"] for leg in legs]
    books = previous.get("quantities", [])
    start = 0
    for action in actions:
        scope = text[start:action.start()]
        selected = _selectors(scope, legs)
        if not selected and quote and re.search(r"这|上述|该", scope):
            selected = _selectors(quote, legs)
        if not selected and len(books) == 1 and re.search("继续|再|它们|这几笔|原来那", scope):
            selected = {i for i, n in enumerate(base) if n != books[0][i]}
        if not selected:
            raise ValueError("请说明要调整的到期月、合约代码，或明确调整全部持仓。")
        chained = bool(re.search(r"基础上|接着|继续|沿用|叠加|再(?!次)", scope))
        ambiguous = "也" in scope
        independent = bool(re.search(r"只|仅|单独|从原|独立|不叠加", scope))
        if start and not ambiguous:
            chained = True
        if not independent and (chained or ambiguous) and books:
            if len(books) != 1 or len(books[0]) != len(base):
                raise ValueError("前一轮有多种调整口径，请明确本次以哪组持仓为起点。")
            books = [_change(books[0], selected, action, scope)]
            if ambiguous and not chained:
                books.append(_change(base, selected, action, scope))
        else:
            books = [_change(base, selected, action, scope)]
        start = action.end()
    return books


def _scaled_book(text, legs):
    """只接受明确相对原仓的单一全仓调整，保留方向，逐腿验证整张。"""
    match = _WHOLE_RATIO.search(text)
    if (not match or text.count("%") != 1 or "百分之" in text or
            re.search(r"不要|不减|不变|保持|不改|不调整|或|还是|分别|在此基础|沿用|上次|上一轮|继续|再减", text)):
        raise ValueError(_RATIO_HINT)
    if not any(leg["quantity"] for leg in legs):
        raise ValueError("原报告没有可用持仓，未执行比例调整。")
    if re.search(r"部分|其中|空头|多头|认购|认沽|除去|剔除|第.+?[笔份腿]|"
                 r"SIM\d{6}[CP]\d{4}|(?<!\d)\d{8}(?!\d)|\d+[月天]|近月|远月|次月", text):
        raise ValueError("比例调整仅支持全仓。未执行本次调整，请指定合约和调整后的整数张数。")
    ratio = Fraction(match["percent"]) / 100
    if not 0 < ratio < 1:
        raise ValueError("未执行比例调整。比例须大于 0% 且小于 100%，若要清仓请明确说明。")
    if not match["action"].endswith(("至", "到")):
        ratio = 1 - ratio
    book = []
    for leg in legs:
        count, remainder = divmod(leg["quantity"] * ratio.numerator, ratio.denominator)
        if remainder:
            raise ValueError("未执行比例调整。部分持仓调整后不是整数张，请逐笔指定目标张数。")
        book.append(count)
    return book


def _presets(text, demand):
    if "clarify" in demand:
        raise ValueError(demand["clarify"])
    codes, levels = demand["resolved_scenarios"], demand["resolved_levels"]
    targets = []
    for sid in codes:
        if (("近端" in text and sid not in ("S04", "S08")) or ("左翼" in text and sid not in ("S02", "S08"))
                or ("右翼" in text and sid != "S03") or ("全曲面" in text and sid != "S07")):
            raise ValueError("冲击范围与预设不符，请指定对应的模拟情景编号和强度。")
        for level in levels:
            if level not in desk_sim.strengths(sid):
                raise ValueError("请明确预设和适用强度。S01、S06 只有固定情景，其他预设可选轻度、中度或重度。")
            targets.append({"scenario": sid, "strength": level})
    return targets


def scenario_plan(question, quote, history, report) -> dict | None:
    """只识别明确的新假设。引用仅可补充合约对象，不能据此执行任何操作。"""
    text = _text(question)
    sim = report.get("simulation") or {}
    # “IV 减半”属于市场冲击，不能误当成“持仓减半”。
    market_change = (rf"(?:IV|波动率|VEGA|GAMMA|DELTA)(?:也|都|各|全部|再)?"
                     rf"(?:{_HALF}|翻倍|加倍|(?:减少|减至|降低|下降|下调|上升|增加|上涨|减)\d+(?:\.\d+)?%)")
    text = re.sub(market_change, "自定义冲击", text)
    actions = list(_ACTION.finditer(text))
    ratio = _ratio_request(text)
    without = bool(re.search(_NO_BOOK, text) and re.search("不导入|不带|去掉|不考虑|如果|假设|呢|对比|试算|若", text))
    shock = bool(re.search(_SHOCK, text) or actions and re.search(r"(?:IV|波动率|冲击).{0,6}[+减涨跌升降加-]\d", text))
    demand = scenario_demand(text, quote, history, report)
    repeat = bool(sim and re.search(_GROUP, text))
    preset = bool(_COUNT.search(text) or (sim and (_REFER_COUNT.search(text) or _EXCLUDED.search(text)))
                  or len(demand["explicit_levels"]) > 1 or
                  len(demand["explicit_scenarios"]) > 1 or repeat or
                  ((demand["explicit_scenarios"] or demand["explicit_levels"]) and
                   (actions or ratio or re.search("比较|对比|切换|切到|换成|改成|换到|改为|改到|改用|调至|试算|如果|假设|"
                                         "换为|叠加|呢|再算|改至|会怎样|会如何|若|只看", text))))
    if preset and demand["portfolio_mode"] == "without":
        without = True
    ambiguous = bool(re.search(r"减仓|加仓|减半|改(?:变|一下)?(?:持仓|张数)|(?:减|调|改|加|增).{0,5}\d+张|持仓调整", text))
    if not (actions or ratio or shock or preset or without or ambiguous):
        return None
    if re.search("保存|写入|覆盖|提交|下单|交易指令|执行交易|改写|修改原", text):
        return {"clarify": "问答只做临时试算，不能修改或保存正式持仓、执行交易。"}
    if report.get("scenario") or (report.get("workbench") or {}).get("scenario"):
        return {"clarify": "旧版真实行情叠加场景只供回看，不能试算。"}
    try:
        previous = next(_recent(history, report), {})
        portfolio = report.get("portfolio") or {}
        if any(code != portfolio.get("id") for code in re.findall(r"P0\d", text)):
            raise ValueError("只支持调整原组合的张数，不能更换持仓模板。")
        if (actions or ratio) and without:
            raise ValueError("请分别说明调整已有持仓与不导入持仓的比较条件。")
        if ratio and actions:
            raise ValueError(_RATIO_HINT)
        if ambiguous and not (actions or ratio or without or preset or shock):
            if previous.get("quantities") and re.search("只改持仓|只改张数|刚才|上次", text):
                return validate_scenario_params({"quantities": previous["quantities"],
                                                 "scenarios": previous["scenarios"] if "同时" in text else []})
            raise ValueError("请指定合约或月份和调整幅度，例如“全部持仓减半”或“第一笔改为 10 张”。")
        legs = portfolio.get("positions", [])
        if ratio:
            books = [_scaled_book(text, legs)]
        else:
            books = _books(text, _text(quote), legs, previous, actions) if actions else []
        if books == [[0] * len(portfolio.get("positions", []))]:
            without, books = True, []
        if (not (books or without) and demand["portfolio_mode"] != "unchanged"
                and (repeat or re.search("叠加|再加|在此基础|沿用|加上|继续", text))):
            books = previous.get("quantities", [])
            without = previous.get("without_portfolio", False)
        presets = []
        custom = bool(re.search(r"自定义|\d+(?:\.\d+)?(?:个百分点|个点|BP)"
                                r"|(?:IV|波动率).{0,6}(?:[-+加升降涨跌]\d|\d+%)", text))
        unsupported = (preset or shock) and (not sim or custom or not preset)
        if unsupported and not books and not without:
            return {"clarify": _SIM_LIMIT if sim else _REAL_LIMIT}
        if sim and (preset or without) and not unsupported:
            presets = _presets(text, demand)
        return validate_scenario_params({"quantities": books, "scenarios": presets, "without_portfolio": without,
                                         "unsupported_shock": unsupported})
    except ValueError as exc:
        return {"clarify": str(exc)}


def _check_book(report, rebuilt):
    archived = report["portfolio"]
    fields = ("contract_id", "expiry", "side", "strike", "days", "multiplier",
              "quantity", "delta", "gamma", "vega", "scenario_pnl")
    if (any(archived[k] != rebuilt[k] for k in ("id", "delta", "gamma", "vega", "scenario_pnl"))
            or len(archived["positions"]) != len(rebuilt["positions"])
            or any(any(a[k] != b[k] for k in fields) for a, b in zip(archived["positions"], rebuilt["positions"]))):
        raise ValueError("持仓合约或原始敞口与冻结快照不一致，未执行试算。")


def _retained_share(legs, book):
    """只有每一笔（包括原来零张的合约）均能还原时，才给出相对于原持仓的百分比。"""
    for i, leg in enumerate(legs):
        if leg["quantity"]:
            share = Decimal(100 * book[i]) / Decimal(leg["quantity"])
            numerator, denominator = share.as_integer_ratio()
            if 0 < share < 100 and all(n * 100 * denominator == p["quantity"] * numerator
                                       for p, n in zip(legs, book, strict=True)):
                return share
            break
    return None


def _ratio_facts(report, plan):
    facts = {}
    for i, book in enumerate(plan.quantities, 1):
        share = _retained_share(report["portfolio"]["positions"], book)
        if share is not None:
            facts[f"等比调整 {i}"] = f"保留原仓 {share:f}%，较原仓减少 {100 - share:f}%"
    return facts


def _profile_label(legs, book, simulated):
    """按实际变动描述假设，避免同一月只改一笔却显示成整月调整。"""
    if len(legs) != len(book):
        raise ValueError("张数必须与原报告的持仓笔数逐一对应。")
    changed = [i for i, leg in enumerate(legs) if leg["quantity"] != book[i]]
    if not changed:
        raise ValueError("试算张数与原报告一致。")
    if any(not legs[i]["contract_id"] or not legs[i]["expiry"] for i in changed):
        raise ValueError("待调整合约未能匹配，无法试算。")
    share = _retained_share(legs, book)
    if share is not None:
        return "全仓减半" if share == 50 else f"保留原仓 {share:f}%"
    if all(2 * book[i] == legs[i]["quantity"] for i in changed):
        labels = []
        for expiry in sorted({legs[i]["expiry"] for i in changed}):
            at_expiry = [i for i, leg in enumerate(legs) if leg["expiry"] == expiry and leg["quantity"]]
            indices = [i for i in at_expiry if i in changed]
            first = legs[indices[0]]
            period = f'{first["days"]} 天' if simulated else f'{int(expiry[5:7])} 月'
            if indices == at_expiry:
                labels.append(period)
            elif indices == [i for i in at_expiry if legs[i]["quantity"] * first["quantity"] > 0]:
                labels.append(period + ("空头" if first["quantity"] < 0 else "多头"))
            else:
                labels.extend(legs[i]["contract_id"] for i in indices)
        return ("仅 " if len(labels) == 1 else "") + "、".join(labels) + "减半"
    if len(changed) == 1:
        i = changed[0]
        return f'{legs[i]["contract_id"]} 改为 {book[i]:+d} 张'
    return "、".join(f"第{i + 1}笔 {book[i]:+d} 张" for i in changed)


def _real_books(snapshot, report, plan):
    choice = snapshot["workbench"]
    if (report.get("scenario") or choice["scenario"] or choice["strength"] or plan.scenarios
            or choice != report["workbench"] or "simulation" in snapshot):
        raise ValueError(_REAL_LIMIT)
    base = desk.verify_frozen(snapshot)
    months = desk_quant._months(base)
    # 只重算当前持仓。市场及其历史分位一律沿用原报告，不查询当前交易日索引。
    profiles = {}
    for i, quantities in enumerate([choice["quantities"], *plan.quantities]):
        spec = dict(choice, quantities=quantities)
        desk_quant._validate(base, spec)
        book = desk_quant._portfolio(base, spec, months, report, None, {})
        if not i:
            _check_book(report, book)
        label = _profile_label(report["portfolio"]["positions"], quantities, False) if i else "原持仓"
        profiles[label] = book
    return profiles


def _simulated(snapshot, report, plan):
    sim = snapshot["simulation"]
    if (sim["version"] != desk_sim.VERSION or report["simulation"]["version"] != desk_sim.VERSION
            or "workbench" in snapshot or any(report["simulation"][k] != sim[k]
                                              for k in ("scenario", "strength", "portfolio", "quantities"))):
        raise ValueError("独立模拟版本或原情景不一致，不能比较。")
    original = (sim["scenario"], sim["strength"])

    def make(key, quantities, *, without=False):
        spec = desk.Selection(market="simulated", scenario=key[0], strength=key[1],
                              portfolio=None if without else sim["portfolio"], quantities=None if without else quantities)
        return desk_sim._make(spec)

    if make(original, sim["quantities"]) != {k: v for k, v in snapshot.items() if k not in {"data_id", "history_ids"}}:
        raise ValueError("模拟曲面、持仓或单位与冻结快照不一致，不能比较。")
    _check_book(report, sim_positions.evaluate_positions(snapshot))
    targets = [(s.scenario, s.strength) for s in plan.scenarios]
    if original not in targets:
        targets.insert(0, original)
    # 从原任务的历史引用准备一次基线。每个市场只评估一次，张数变化永远不触发市场重算。
    markets = {original: report}
    if len(targets) > 1:
        refs = snapshot["history_ids"]
        if len(refs) != quant.HISTORY_DAYS:
            raise ValueError("原任务的模拟历史引用不完整。")
        history = [market.load_snapshot(ref) for ref in refs]
        desk_sim.check_history(history)
        days, events = quant._prepare_baseline(snapshot, history)
        for key in targets:
            # 市场只依赖模拟曲面，移除持仓可以独立核对市场分级。
            result = quant._assess_current(make(key, None, without=True), days, events, "comprehensive", False)
            if key == original and any(result[k] != report[k] for k in ("features", "alert_level", "baseline")):
                raise ValueError("模拟历史基准与归档结果不一致，不能比较。")
            markets[key] = result
    branches = []
    for key in targets:
        profiles = {}
        for i, quantities in enumerate([sim["quantities"], *plan.quantities]):
            label = _profile_label(report["portfolio"]["positions"], quantities, True) if i else "原持仓"
            profiles[label] = sim_positions.evaluate_positions(make(key, quantities, without=plan.without_portfolio))
        name = f"{key[0]} {desk_sim.strengths(key[0])[key[1]].split(' · ')[0]}"
        branches.append((name + ("（原情景）" if key == original else ""), markets[key], profiles))
    return branches


def _table(title, columns, rows):
    return {"title": title, "columns": columns, "rows": rows}


def _chart(title, unit, rows, column):
    return {"title": title, "kind": "bar", "unit": unit, "labels": [r[0] for r in rows], "values": [r[column] for r in rows]}


def _amount(value):
    return round(value, 2) if value is not None else None


def _difference(after, before):
    return None if after is None or before is None else _amount(after - before)


def _signed(value):
    return "缺数据" if value is None else f"{value:+,.2f}".removesuffix(".00")


def _exposures(legs):
    values = [leg["vega"] for leg in legs if leg["quantity"]]
    if None in values:
        return None, None
    return _amount(fsum(values)), _amount(fsum(map(abs, values)))


def _leg_table(profiles):
    columns = ["合约", "到期日", "类型", "行权价"] + [label + "（张）" for label in profiles]
    rows = []
    for legs in zip(*(book["positions"] for book in profiles.values()), strict=True):
        leg = legs[0]
        rows.append([leg["contract_id"], leg["expiry"], "认购" if leg["side"] == "C" else "认沽",
                     leg["strike"], *(x["quantity"] for x in legs)])
    return _table("试算持仓，正数为多头，负数为空头", columns, rows)


def _book_record(book, original, row):
    quantities = [p["quantity"] for p in book["positions"]]
    return {"portfolio": book["id"], "quantities": quantities,
            "baseline": quantities == [p["quantity"] for p in original["positions"]], "row": row.copy()}


def _real_result(report, profiles, plan):
    portfolio = report["portfolio"]["id"]
    label = f"{portfolio} 模拟持仓" if portfolio and not plan.without_portfolio else "未导入持仓"
    out = {"title": "真实日模拟持仓试算", "source": f'{report["as_of"]} 真实行情 · {label}',
           "formulas": [], "limitations": [_REAL_LIMIT], "tables": [], "charts": [], "facts": {}, "records": []}
    if plan.without_portfolio or not report["portfolio"]["positions"]:
        out["summary"] = "不导入持仓时只保留原市场五项指标和等级，不计算组合敞口或损益。"
        out["facts"]["持仓"] = "未导入"
        return out
    out["formulas"] = ["逐笔 Vega = 合约 Vega 原值 × 合约乘数 × 带符号张数",
                       "全仓净 Vega = 逐笔 Vega 之和，绝对敞口 = 逐笔 Vega 绝对值之和"]
    rows, groups, lines, statements = [], [], [], []
    original = report["portfolio"]
    out["facts"].update(_ratio_facts(report, plan))
    for label, book in profiles.items():
        net, gross = _exposures(book["positions"])
        delta = _difference(book["vega"], original["vega"])
        rows.append([label, net, delta, gross, _amount(book["gamma"]), _amount(book["delta"])])
        out["records"].append(_book_record(book, original, rows[-1]))
        out["facts"][label] = (f"净 Vega {_signed(net)}，相对原持仓 {_signed(delta)}，绝对敞口 {_signed(gross)}，"
                               f"净 Gamma {_signed(book['gamma'])}，净 Delta {_signed(book['delta'])}")
        statements.append(f"{label} {_signed(net)}")
        by_expiry = defaultdict(list)
        for before, after in zip(original["positions"], book["positions"], strict=True):
            by_expiry[after["expiry"]].append(after)
            if before["quantity"] != after["quantity"]:
                lines.append([label, after["contract_id"], before["quantity"], after["quantity"],
                              _amount(before["vega"]), _amount(after["vega"]), _difference(after["vega"], before["vega"])])
        groups.extend([[label, expiry, *_exposures(legs)] for expiry, legs in by_expiry.items()])
        if net is None and len(out["limitations"]) == 1:
            out["limitations"].append("部分合约缺少敏感度或乘数，未把缺项计作零。")
    prefix = "真实日不支持叠加冲击，以下仅调整张数。" if plan.unsupported_shock else ""
    out["summary"] = (prefix + f"原持仓的全仓净 Vega 为 {_signed(original['vega'])}。"
                      "固定原行情和单份合约敏感度，" + "，".join(statements[1:]) + "。")
    out["tables"] = [
        _table("全仓敞口，按行情原单位", ["假设", "净 Vega", "较原持仓", "绝对 Vega", "净 Gamma", "净 Delta"], rows),
        _table("分到期日敞口", ["假设", "到期日", "净 Vega", "绝对 Vega"], groups),
        _table("调整合约的 Vega", ["假设", "合约", "原张数", "试算张数", "原 Vega", "试算 Vega", "差额"], lines)]
    out["charts"] = [_chart("全仓净 Vega", "行情原单位", rows, 1)]
    return out


def _settled(pnl):
    """与模拟持仓的限额同口径，逐笔汇总完成后才四舍五入到分。"""
    return float(Decimal(str(pnl)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if pnl is not None else None


def _limit_evidence(report, plan, records):
    """核对提问指定的情景和持仓，不自动计入附带的基准对照行。"""
    portfolio = report["portfolio"]
    budget, limit = portfolio.get("budget"), plan.loss_limit
    if report["source"] != "simulated" or not portfolio["positions"]:
        raise ValueError("只有独立模拟市场且已导入持仓时，才能核对模拟净损失限额。")
    if plan.limit_source == "report" and (type(budget) not in (float, int) or budget != limit):
        raise ValueError("报告限额缺失或与试算条件不符，无法按报告限额核对。")
    source = "报告" if plan.limit_source == "report" else "本次假设"
    basis = f"按{source}的模拟净损失限额 {limit:,.2f} 元"
    facts = {"本轮限额": basis, "限额万元口径": f"{Decimal(str(limit)) / 10000:f} 万元"}
    if type(budget) in (float, int):
        facts["报告限额"] = f"报告限额 {budget:,.2f} 元" + ("（本次另设假设限额）" if budget != limit else "")
    rows, statements, critical = [], [], []
    for record in records:
        if not record["requested"] and plan.scenarios:
            continue
        for book in record["books"]:
            if book["baseline"] and plan.quantities and not plan.compare_original:
                continue
            name, label, pnl = book["row"][:3]
            status, gap, detail = "无法核对", None, "一阶模拟损益缺失，无法核对"
            if pnl is not None:
                loss = max(Decimal(0), -Decimal(str(pnl)))
                difference = loss - Decimal(str(limit))
                gap = float(abs(difference))
                if difference > 0:
                    status, result = "超限", f"超限 {gap:,.2f} 元"
                elif difference == 0:
                    status, result = "恰好到限", "恰好达到限额，未超过"
                else:
                    status, result = "未超限", f"未超限，剩余额度 {gap:,.2f} 元"
                detail = f"一阶模拟损失 {loss:,.2f} 元，{result}"
            rows.append([name, label, pnl, limit, status, gap])
            sentence = f"{name} {label}的{detail}"
            facts[f"限额核对 {len(rows)}"] = sentence
            statements.append(sentence)
            if status != "未超限":
                critical.append(sentence)
    if not rows:
        raise ValueError("未取得所问情景和持仓，无法核对限额。")
    if len(rows) == 1:
        summary = basis + "，" + statements[0] + "。"
    elif not critical:
        summary = basis + "核对，所问各组均未超限。"
    else:
        summary = basis + "核对。" + "。".join(critical) + "。"
        if len(critical) < len(rows):
            summary += "其余所问组合均未超限。"
    columns = ["情景", "持仓", "模拟损益（元）", "损失限额（元）", "限额状态", "超出或剩余（元）"]
    return _table("一阶损益与限额核对", columns, rows), facts, summary


def _sim_result(report, branches, plan):
    sim = report["simulation"]
    with_book = bool(sim["portfolio"] and not plan.without_portfolio)
    out = {"title": "独立模拟市场试算", "source": f'{sim["version"]} · {sim["portfolio"] if with_book else "未导入持仓"}',
           "formulas": [], "limitations": ["沿用同一模拟基准和历史样本。只改张数不改变市场五项指标或等级。"],
           "tables": [], "charts": [], "facts": {}, "records": []}
    if plan.unsupported_shock:
        out["limitations"].insert(0, _SIM_LIMIT)
    out["facts"].update(_ratio_facts(report, plan))
    market_rows, features, rows, levels, details = [], [], [], [], []
    original_books = next(profiles for _, risk, profiles in branches
                          if risk["simulation"]["scenario"] == sim["scenario"]
                          and risk["simulation"]["strength"] == sim["strength"])
    for name, risk, profiles in branches:
        desc = risk["simulation"]
        grade = risk["alert_level"]
        levels.append(f"{name} {grade} 级" if grade is not None else name + "未评级")
        market_rows.append([name, desc["description"], desc["strength_label"], grade])
        out["facts"][name] = f'{desc["description"]}，{desc["strength_label"]}，{levels[-1]}'
        features.append([name, *[risk["features"][k]["value"] for k in quant.FEATURES]])
        # 编号和强度只取当前已评估市场，持仓身份只取逐笔计算结果。原情景也可能是指定档。
        key = (desc["scenario"], desc["strength"])
        record = {"scenario": key[0], "strength": key[1],
                  "requested": any(key == (s.scenario, s.strength) for s in plan.scenarios),
                  "baseline": key == (sim["scenario"], sim["strength"]),
                  "market": market_rows[-1].copy(), "features": features[-1].copy(), "books": []}
        out["records"].append(record)
        if not with_book:
            if any(book["id"] or book["positions"] for book in profiles.values()):
                raise ValueError("无持仓对比中出现了组合数据。")
            continue
        for label, book in profiles.items():
            pnl = book["scenario_pnl"]
            delta = _difference(pnl, report["portfolio"]["scenario_pnl"])
            shock = _difference(pnl, original_books[label]["scenario_pnl"])
            settled = _settled(pnl)
            rows.append([name, label, settled, delta, shock, _amount(book["vega"]),
                         _amount(book["gamma"]), _amount(book["delta"])])
            record["books"].append(_book_record(book, report["portfolio"], rows[-1]))
            money = f"{settled:+,.2f} 元" if settled is not None else "缺少损益依据"
            loss = f"（模拟净损失 {-settled:,.2f} 元）" if settled is not None and settled < 0 else ""
            out["facts"][name + " · " + label] = (f"一阶模拟损益 {money}{loss}，较原报告 {_signed(delta)} 元，"
                                                f"相对同持仓原情景 {_signed(shock)} 元")
            details.append(f"{name} {label} {money}")
    out["tables"] = [
        _table("预设冲击与市场等级", ["情景", "范围", "预设幅度", "市场等级"], market_rows),
        _table("五项市场指标", ["情景", *(f"{desk_quant.FEATURE_NAMES[k]}（{quant.UNIT[k]}）"
                                        for k in quant.FEATURES)], features)]
    out["charts"] = [_chart("模拟市场等级", "级", market_rows, 3)]
    summary = "独立模拟市场下，" + "，".join(levels) + "。"
    if with_book:
        out["tables"].append(_table("一阶模拟损益及敞口",
                                   ["情景", "持仓", "模拟损益（元）", "较原报告（元）", "较同持仓原情景（元）",
                                    "净 Vega（每 IV 小数单位）", "净 Gamma", "净 Delta"], rows))
        if plan.quantities:
            out["tables"].append(_leg_table(original_books))
        out["formulas"] = ["一阶模拟损益 = 各合约带符号 Vega × 相对模拟常态的 IV 小数变化量，再逐笔求和"]
        out["limitations"].append("模拟损益仅反映一阶 Vega 影响，不含标的价格、时间及高阶效应，不能用于真实市场。")
        summary += "一阶模拟损益为 " + "，".join(details) + "。"
    else:
        summary += "未导入持仓，仅比较市场指标和等级，不估算组合损益。"
        out["facts"]["持仓"] = "未导入"
    if plan.loss_limit is not None:
        table, facts, summary = _limit_evidence(report, plan, out["records"])
        out["tables"].append(table)
        out["facts"].update(facts)
    out["summary"] = (_SIM_LIMIT if plan.unsupported_shock else "") + summary
    return out


def _check_profiles(records, portfolio, quantities):
    if len(records) != len(quantities):
        return False
    for i, (actual, expected) in enumerate(zip(records, quantities)):
        if (actual["portfolio"] != portfolio or actual["baseline"] is not (i == 0)
                or actual["quantities"] != expected or any(type(n) is not int for n in actual["quantities"])):
            return False
    return True


def _check_scenario_result(report, params, result):
    plan = validate_scenario_params(params)
    portfolio = report["portfolio"]
    quantities = [[p["quantity"] for p in portfolio["positions"]], *plan["quantities"]]
    if plan["without_portfolio"] or not portfolio["positions"]:
        quantities = []
        if plan["quantities"]:
            return "无持仓时不能调整张数。"
    records, tables, charts = result["records"], result["tables"], result["charts"]
    if report["source"] == "real":
        if "loss_limit" in plan:
            return "真实交易日不能核对模拟损失限额。"
        if plan["scenarios"] or not _check_profiles(records, portfolio["id"], quantities):
            return "真实日持仓试算未覆盖原仓及要求的张数。"
        if not quantities:
            return "" if not tables and not charts else "无持仓时不应返回组合试算。"
        rows = [r["row"] for r in records]
        changed = [[r["row"][0], leg["contract_id"], leg["quantity"], n] for r in records[1:]
                   for leg, n in zip(portfolio["positions"], r["quantities"], strict=True) if leg["quantity"] != n]
        if [row[:4] for row in tables[2]["rows"]] != changed:
            return "调整明细与原合约或试算张数不一致，已暂停这组比较。"
        complete = len(tables) == 3 and tables[0]["rows"] == rows and charts == [
            _chart(charts[0]["title"], charts[0]["unit"], rows, 1)]
        return "" if complete else "持仓试算表图与实际计算记录不一致。"

    sim = report["simulation"]
    baseline = (sim["scenario"], sim["strength"])
    requested = {(p["scenario"], p["strength"]) for p in plan["scenarios"]}
    actual = [(r["scenario"], r["strength"]) for r in records]
    required = requested | {baseline}
    missing = required.difference(actual)
    if missing:
        names = [sid + " " + desk_sim.strengths(sid)[level].split(" · ")[0] for sid, level in sorted(missing)]
        return "试算结果缺少" + "、".join(names) + "，已暂停这组比较。"
    if len(actual) != len(required):
        return "试算结果包含重复或未请求的情景，已暂停这组比较。"
    for key, record in zip(actual, records):
        if record["requested"] is not (key in requested) or record["baseline"] is not (key == baseline):
            return "试算结果对指定情景和原情景的标记不符。"
        if not _check_profiles(record["books"], portfolio["id"], quantities):
            return "情景与持仓组合未完整对应，已暂停这组比较。"
    # 仅按机器身份核对覆盖范围。按计算时保存的对应行核对表图，不解析展示名。
    rows = [r["market"] for r in records]
    expected = [rows, [r["features"] for r in records]]
    if quantities:
        expected.append([b["row"] for r in records for b in r["books"]])
    if plan["quantities"]:
        legs = tables[3]["rows"]
        if ([row[4:] for row in legs] != [list(q) for q in zip(*quantities, strict=True)]
                or [row[0] for row in legs] != [p["contract_id"] for p in portfolio["positions"]]):
            return "试算逐笔数量与指定持仓不符。"
    if "loss_limit" in plan:
        table, facts, summary = _limit_evidence(report, _Plan.model_validate(plan), records)
        if (table != tables[-1] or result["summary"] != summary
                or any(result["facts"].get(k) != v for k, v in facts.items())):
            return "限额、核对范围或超限金额与试算不符，已暂停这组比较。"
        tables = tables[:-1]
    if (len(tables) != len(expected) + bool(plan["quantities"])
            or any(t["rows"] != group for t, group in zip(tables, expected))
            or charts != [_chart(charts[0]["title"], charts[0]["unit"], rows, 3)]):
        return "情景试算表图与实际计算记录不一致，已暂停这组比较。"
    return ""


def scenario_result_issue(report, params, result) -> str:
    """核对原始工具响应。缺少记录与有记录但数值为空是两种情况。"""
    try:
        return _check_scenario_result(report, params, result)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return "试算记录不完整，无法核对本组比较。"


def validate_scenario_result(report, params, result) -> bool:
    return not scenario_result_issue(report, params, result)


def scenario_compare(report, params) -> dict:
    """在已完成任务绑定校验后调用。所有引用只来自原归档和其内容寻址快照。"""
    plan = _Plan.model_validate(validate_scenario_params(params))
    if plan.loss_limit is not None and (report["source"] != "simulated" or not report["portfolio"]["positions"]):
        raise ValueError("只有独立模拟市场且已导入持仓时，才能核对模拟净损失限额。")
    try:
        snapshot = market.load_snapshot(report["data_id"])
        if (report["rule_version"] != quant.RULE_VERSION or snapshot["underlying"] != "510050"
                or any(snapshot[k] != report[k] for k in ("data_id", "as_of", "source"))):
            raise ValueError("市场快照或量化规则版本不符。")
        if report["source"] == "real":
            return _real_result(report, _real_books(snapshot, report, plan), plan)
        if report["source"] == "simulated":
            return _sim_result(report, _simulated(snapshot, report, plan), plan)
    except (OSError, KeyError, TypeError, IndexError, ValidationError):
        raise ValueError("原任务快照、合约或基线不完整，已停止试算。") from None
    raise ValueError("当前报告没有可用的试算基准。")
