"""在已核实的逐笔归档上补算。这里不接收公式、历史数据或新情景。"""
import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field

_CODE = r"(?:SIM\d{6}[CP]\d{4}|\d{8})"
_CHINESE = {name: i for i, name in enumerate([*"一二三四五六七八九十", "十一", "十二"], 1)}
_MONTH = r"(?:\d{1,2}|十一|十二|[一二三四五六七八九十])"
_SCOPE = "请明确要补算的到期月份、剩余天数或各笔合约代码，避免把部分持仓当作全仓。"
_UNIT = "当前只支持原单位敞口、单笔 IV 转成百分数或两笔 IV 相减得到百分点差。"
_SHARE = "请明确要合并的月份或合约，以及是否计算其绝对敞口合计占全仓绝对敞口的比例。"


class _Calculation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    field: Literal["vega", "gamma", "delta", "iv"]
    operation: Literal["sum", "difference", "convert", "share"]
    months: list[Annotated[int, Field(ge=1, le=12)]] = Field(max_length=12)
    days: list[Annotated[int, Field(ge=1, le=999)]] = Field(default_factory=list, max_length=12)
    codes: list[Annotated[str, Field(pattern=rf"^{_CODE}$")]] = Field(max_length=12)
    sides: list[Literal["C", "P"]] = Field(max_length=2)
    directions: list[Annotated[int, Field(ge=-1, le=1)]] = Field(max_length=2)
    absolute: bool
    count: int | None = Field(default=None, ge=1, le=12)


def _validate(params):
    try:
        plan = _Calculation.model_validate(params)
    except ValueError:
        raise ValueError(_SCOPE) from None
    selectors = (plan.months, plan.days, plan.codes, plan.sides, plan.directions)
    if any(len(set(items)) != len(items) for items in selectors) or 0 in plan.directions:
        raise ValueError(_SCOPE)
    if plan.operation == "share" and (not plan.absolute or not any(selectors)):
        raise ValueError(_SHARE)
    if ((plan.field == "iv" and (plan.operation not in ("convert", "difference") or plan.absolute))
            or plan.field != "iv" and plan.operation == "convert"):
        raise ValueError(_UNIT)
    return plan


def _text(raw):
    text = re.sub(r"\s+", "", normalize("NFKC", raw or "")).lower().replace("隐含波动率", "iv")
    # “一、三月”和“1 月、3 月”指向相同的两组持仓。
    return re.sub(rf"(?<![\d一二三四五六七八九十])({_MONTH})(?=(?:[、,和与及]{_MONTH}){{0,3}}月)",
                  lambda m: str(_CHINESE.get(m[1], m[1])) + ("月" if text[m.end()] != "月" else ""), text)


def _scope(text):
    if re.search(r"除|以外|不含|剔除|近[端月]|远[端月]|下月|次月|上月|当月|明年|今年|去年|"
                 r"行权价|虚值|平值|实值|第.{1,3}(?:笔|份|腿)|\d{4}[-/年]|\d+月\d+日|或|至\d+月", text):
        raise ValueError(_SCOPE)
    months = list(dict.fromkeys(map(int, re.findall(r"(?<!\d)(\d{1,2})月", text))))
    days = list(dict.fromkeys(map(int, re.findall(r"(?<!\d)(\d{1,3})天", text))))
    codes = list(dict.fromkeys(re.findall(rf"(?<!\d){_CODE}(?!\d)", text.upper())))
    sides = list(dict.fromkeys("C" if x == "认购" else "P" for x in re.findall("认购|认沽", text)))
    directions = list(dict.fromkeys(-1 if x == "空头" else 1 for x in re.findall("空头|多头", text)))
    # 交叉条件不可拆成月份与方向的任意组合。按代码逐笔提问可以消除歧义。
    if not codes and len(months) + len(days) > 1 and (
            len(sides) > 1 or len(directions) > 1 or
            re.search(r"\d+[月天].{0,8}(?:认购|认沽|空头|多头).{0,8}\d+[月天]", text)):
        raise ValueError(_SCOPE)
    return {"months": months, "days": days, "codes": codes, "sides": sides, "directions": directions}


def local_plan(question, quote, history, report):
    text = _text(question)
    if re.search("假设|如果|减半|加仓|平仓|冲击|试算|过去|最近|走势|历史|昨天|前日|昨日|日变", text):
        return None
    fields = set(re.findall("gamma|vega|delta|iv", text))
    if not fields or not re.search(r"占[了比全总几多同该本\d]|合占|合计|加总|合起来|总和|相差|差多少|差值|iv差|月减|换算|转成", text):
        return None
    if re.search("rr25|平值|期限结构|期限利差|截面|集中度|峰值|曲率|预警|分位", text) and not re.search(
            r"持仓|组合|全仓|多头|空头|\d{8}|sim\d{6}[cp]\d{4}", text):
        return None
    if re.search("含义|定义|怎么理解|什么意思|解释一下|为什么", text) and not re.search("多少|合计|加总|总和", text):
        return None
    if len(fields) != 1:
        return {"clarify": "请指定要补算的一项指标，不能将不同单位的敞口合并。"}
    field = fields.pop()
    op = ("difference" if re.search("相差|差多少|差值|iv差|月减", text) else "share" if "占" in text
          else "convert" if re.search("换算|转成", text) else "sum")
    if (re.search("人民币|盈亏|损益|元|块钱|每张|单张|基点|bp|小数|千分", text)
            or op == "convert" and not re.search("百分数|百分比|百分率|%", text)
            or op == "difference" and re.search("百分之|百分比|%|绝对值", text)):
        return {"clarify": _UNIT}
    if re.search("分别|各自|各占|逐笔|每一?[笔份条]", text):
        if field == "iv":
            return {"clarify": "每次可换算一份合约的 IV，或按指定顺序计算两份合约的 IV 差。请先指定合约。"}
        metric = field.capitalize()
        note = "暂不计算净敞口占全仓绝对敞口的比例。" if "净" in text and "占" in text else ""
        months = list(dict.fromkeys(re.findall(r"(?<!\d)(1[0-2]|0?[1-9])月", text)))
        if len(months) == 2 and not re.search("多头|空头|认购|认沽|行权价|合约", text):
            basis = "绝对" if "绝对" in text and not note else "净"
            target = f"绝对 {metric} 占全仓多少？" if "占" in text and not note else f"{basis} {metric} 合计多少？"
            return {"clarify": f"一次只能补算一组。{note}可拆成“{months[0]} 月{target}”和“{months[1]} 月{target}”。"}
        return {"clarify": f"一次只能补算一组。{note}可按方向分两次问“多头净 {metric} 合计多少？”"
                           f"和“空头净 {metric} 合计多少？”，也可指定单个到期月。"}
    if "占" in text:
        numerator, _, denominator = text.partition("占")
        if (op != "share" or "绝对" not in text or "净" in text or
                re.search(r"\d|认购|认沽|空头|多头|当月|同月|该月|本月|部分|其中|除|剩余|占|近月|远月", denominator)):
            return {"clarify": _SHARE}
        text = numerator
    try:
        scope = _scope(text)
        if not any(scope.values()) and re.search("这两|上述|这几|它们|这笔|这些|这份|这组|那两|这[一二三四五六]", text):
            ref = quote or (history[-1]["question"] if history and history[-1].get("status") == "answered" else "")
            scope = _scope(_text(ref))
            if not any(scope.values()):
                raise ValueError(_SCOPE)
        count = re.search(r"([一二两三四五六七八九十]|\d{1,2})(?:笔|份|条腿)", text)
        expected = int(_CHINESE.get(count[1], count[1].replace("两", "2"))) if count else None
        if not any(scope.values()) and not re.search("全仓|全部|全组合|整个组合|所有|总持仓|组合|持仓", text):
            raise ValueError(_SCOPE)
        plan = _validate({"field": field, "operation": op, **scope, "absolute": "绝对" in text, "count": expected})
    except ValueError as exc:
        return {"clarify": str(exc)}
    return plan.model_dump()


def _number(value):
    if type(value) not in (int, float) or not Decimal(str(value)).is_finite():
        raise ValueError("逐笔数据缺失，无法核实这项补算。")
    return Decimal(str(value))


def _fmt(x):
    # 只在文字展示时消除浮点尾数，合计、分母与占比仍使用未舍入的逐笔值。
    places = max(6, 5 - x.adjusted()) if x else 6
    return f"{x:,.{places}f}".rstrip("0").rstrip(".")


def local_compute(report, params):
    plan = _validate(params)
    field, op, absolute = plan.field, plan.operation, plan.absolute
    months, codes, sides, directions = plan.months, plan.codes, plan.sides, plan.directions
    unit = {"vega": "Vega", "gamma": "Gamma", "delta": "Delta", "iv": "IV"}[field]
    book = report.get("portfolio") or {}
    positions = [p for p in book.get("positions", []) if _number(p.get("quantity"))]
    if not positions:
        raise ValueError("本次报告没有可用于补算的持仓。")
    if any(not p.get("expiry") or not p.get("contract_id") or not p.get("matched", True) for p in positions):
        raise ValueError("持仓映射不完整，无法核实计算范围。")
    filters = ((months, lambda p: date.fromisoformat(p["expiry"]).month),
               (plan.days, lambda p: p.get("days")),
               (codes, lambda p: str(p["contract_id"])), (sides, lambda p: p.get("side")),
               (directions, lambda p: 1 if p["quantity"] > 0 else -1))
    selected = [p for p in positions if all(not wanted or key(p) in wanted for wanted, key in filters)]
    if (not selected or plan.count and len(selected) != plan.count
            or months and len({p["expiry"][:7] for p in selected}) != len(months)
            or codes and len(selected) != len(codes)
            or any(wanted and {key(p) for p in selected} != set(wanted) for wanted, key in filters)):
        raise ValueError("指定的月份或合约无法在当前持仓中逐一匹配，请核对到期月和合约代码。")
    # 显式跨月顺序优先。同月两笔按代码或购沽的提问顺序相减，不能沿用归档顺序。
    for wanted, key in filters:
        if len(wanted) > 1:
            selected.sort(key=lambda p: wanted.index(key(p)))
            break
    label = ("绝对 " if absolute else "净 " if field != "iv" else "") + unit
    scope = "、".join(f"{m} 月" for m in months) if months and not codes else ""
    if codes or sides or directions or plan.days:
        scope = "、".join(str(p["contract_id"]) for p in selected)
    scope = scope or "全仓"
    values = [_number(p.get(field)) for p in selected]
    if absolute:
        values = [abs(v) for v in values]
    legs = [str(p["contract_id"]) for p in selected]
    notes = []
    if field == "iv":
        values = [v * 100 for v in values]
        unit = "%"
    elif field == "vega" and not book.get("vega_iv_step"):
        notes.append("Vega 沿用报告敞口单位，不能直接换算人民币损益。")
    if op == "difference":
        if len(selected) != 2:
            raise ValueError("差值需要两份明确的合约，请指定代码或到期月与认购、认沽方向。")
        delta = values[0] - values[1]
        mark = "%" if field == "iv" else ""
        result = f"{delta:+,.2f}" + (" 个百分点" if mark else "")
        formula = f"{values[0]:,.2f}{mark} − ({values[1]:,.2f}{mark}) = {result}"
        summary = f"{legs[0]} 减 {legs[1]} 的 {label} 差为 {result}。"
    elif op == "convert":
        if len(values) != 1:
            raise ValueError("请指定需要换算 IV 的一份合约。")
        formula = f"{values[0] / 100} × 100% = {values[0]:.2f}%"
        summary = f"{legs[0]} 的 IV 为 {values[0]:.2f}%。"
    else:
        total = sum(values)
        if op == "share":
            denominator = sum(abs(_number(p.get(field))) for p in positions)
            if not denominator:
                raise ValueError("全仓绝对敞口为零，无法计算占比。")
            ratio = total / denominator * 100
            formula = f"{_fmt(total)} ÷ {_fmt(denominator)} ≈ {ratio:.2f}%"
            summary = (f"{scope}的{label} 合计 {_fmt(total)}，占全仓 {_fmt(denominator)} 的 {ratio:.2f}%。"
                       "逐笔取绝对值后求和，多空不抵消。")
        else:
            formula = " + ".join(f"({_fmt(v)})" if v < 0 else _fmt(v) for v in values) + " = " + _fmt(total)
            summary = f"{scope}的{label} 合计为 {_fmt(total)}。"
    rows = [[code, p["expiry"], p["quantity"], float(value)] for code, p, value in zip(legs, selected, values, strict=True)]
    columns = ["合约", "到期日", "张数", label + (" (%)" if field == "iv" else "")]
    facts = {"算式": formula, "合约": "、".join(legs)}
    if op == "difference" and field == "iv":
        strikes = [p.get("strike") for p in selected]
        if None in strikes:
            notes.append("行权价资料不完整，不能直接把报价差当作市场期限利差。")
        elif strikes[0] != strikes[1]:
            notes.append("两笔行权价不同，报价差不能代表市场期限利差。")
        columns.insert(-1, "行权价")
        details = []
        for row, strike in zip(rows, strikes, strict=True):
            row.insert(-1, strike)
            details.append(f"{row[0]} 为 " + (_fmt(_number(strike)) if strike is not None else "缺失"))
        facts["行权价"] = "、".join(details)
    return {"title": "问答补算", "summary": summary, "facts": facts,
            "source": f"{report['as_of']} · {book.get('id') or '本报告'} 归档逐笔模拟持仓",
            "limitations": notes, "formulas": [formula],
            "tables": [{"title": "参与计算的持仓", "columns": columns, "rows": rows}],
            "charts": [{"title": label, "kind": "bar", "labels": legs, "unit": unit,
                        "values": [row[-1] for row in rows]}] if len(rows) > 1 else []}
