"""真实日报告问答。仅解释归档持仓的 IV 影响，不重做定价或修改持仓。"""
from collections import defaultdict
from dataclasses import dataclass
import math
import re


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def _leg(row):
    """归档 Vega 已含持仓方向。叠加情景下仍用真实日的 base_iv 核对日变。"""
    iv = row.get("base_iv", row.get("iv"))
    before, change, vega = (row.get(k) for k in ("previous_iv", "iv_change", "vega"))
    if not _number(before):
        return None, "缺少前一交易日 IV"
    if not _number(iv) or not _number(change) or not math.isclose(iv - before, change, abs_tol=1e-10):
        return None, "的 IV 日变化无法核实"
    if not _number(vega):
        return None, "缺少 Vega，无法判断影响方向"
    effect = vega * change
    return change, "承压" if effect < 0 else "受益" if effect > 0 else "一阶影响为零"


def _contract(row):
    side = {"C": "认购", "P": "认沽"}.get(row.get("side"), "合约")
    return f"{side} {row.get('contract_id') or ''}".strip()


def _points(change):
    points = abs(change) * 100
    return f"{points:.3f}".rstrip("0").rstrip(".") if points >= 0.001 else "不足 0.001"


def _move(change):
    if change == 0:
        return "持平"
    return ("上升" if change > 0 else "下降") + f" {_points(change)} 个百分点"


@dataclass(frozen=True)
class _Month:
    label: str
    effect: str
    exposure: float
    detail: str


def _month(label, legs):
    side = "持仓"
    if all(leg["quantity"] < 0 for leg in legs):
        side = "空头"
    elif all(leg["quantity"] > 0 for leg in legs):
        side = "多头"
    checks = [_leg(leg) for leg in legs]
    effects = {effect for _, effect in checks}
    changes = [change for change, _ in checks]
    gap = None in changes
    effect = "待核实" if gap else next(iter(effects)) if len(effects) == 1 else "影响分化"
    gross = sum(abs(leg["vega"]) for leg in legs if _number(leg.get("vega")))
    if (not gap and len(effects) > 1 and len(legs) == 2 and min(changes) < 0 < max(changes)
            and {leg.get("side") for leg in legs} == {"C", "P"}):
        by_side = {leg["side"]: state for leg, (_, state) in zip(legs, checks)}
        detail = f"{label}两份合约的 IV 一升一降，认沽{by_side['P']}、认购{by_side['C']}"
    elif gap or len(effects) > 1:
        # 同月合约不能相互补缺，也不能用净 Vega 抹掉相反的逐笔影响。
        lines = []
        for leg, (change, state) in zip(legs, checks):
            message = state if change is None else f"IV {_move(change)}，{state}"
            lines.append(f"{_contract(leg)} {message}")
        detail = label + "的" + "。".join(lines)
    else:
        n = len(legs)
        count = {1: "一", 2: "两"}.get(n, str(n))
        if n == 1:
            move = _move(changes[0])
        elif min(changes) > 0 or max(changes) < 0:
            direction = "上升" if changes[0] > 0 else "下降"
            amounts = "、".join(_points(change) for change in changes)
            move = f"均{direction}（{amounts} 个百分点）"
        elif not any(changes):
            move = "均持平"
        else:
            move = "分别" + "、".join(_move(change) for change in changes)
        detail = f"{label}{count}份合约的 IV {move}，{side}{effect}"
    return _Month(label + side, effect, gross, detail + "。")


def _linkage(report, legs):
    """对当前选择的合约取交集，明确区分直接命中和落在同一区域。"""
    impact = (report.get("portfolio") or {}).get("impact") or {}
    if not impact:
        return ""
    if impact.get("status") == "no_alert":
        return "本次可评级的市场指标均未触发预警。"
    ids = {leg["contract_id"] for leg in legs if leg.get("contract_id")}
    direct = ids.intersection((impact.get("direct") or {}).get("contracts", []))
    regional = ids.intersection((impact.get("regional") or {}).get("contracts", [])) - direct
    lines = []
    if direct:
        lines.append("、".join(sorted(map(str, direct))) + " 直接命中预警位置")
    if regional:
        lines.append("、".join(sorted(map(str, regional))) + " 仅与预警区域重合")
    if not impact.get("complete") or len(ids) != len(legs) or impact.get("status") == "unknown":
        lines.append("部分预警关联无法核实")
    if not lines:
        scope = "就可评级的指标看，" if report.get("missing_indicators") else ""
        return f"{scope}{len(legs)} 份持仓均未直接命中预警位置。"
    return "，".join(lines) + "。"


def _gross_vega(portfolio):
    """只有全仓分母能从非零持仓复核时，才报告绝对敞口占比。"""
    gross = portfolio.get("gross_vega")
    active = [leg for leg in portfolio.get("positions") or [] if leg.get("quantity")]
    if (not _number(gross) or gross <= 0 or not active
            or not all(_number(leg.get("vega")) for leg in active)):
        return None
    total = sum(abs(leg["vega"]) for leg in active)
    return gross if math.isclose(gross, total) else None


def _lead(months, question, previous_claim):
    missing = any(m.effect == "待核实" for m in months)
    adverse = [m for m in months if m.effect == "承压"]
    favorable = [m for m in months if m.effect == "受益"]
    text = question + previous_claim
    together = (len(months) > 1 and re.search("都|同时|一起|两个月|两组", text)
                and re.search("承压|亏损|损失|亏了", text))
    conditional = re.search("如果|假设|若|一旦|特定条件", text)
    if together:
        if missing:
            lead = "证据不足，不能确认这些到期月同时承压。"
        elif len(adverse) == len(months):
            lead = "只看隐含波动率（IV）变化，这些到期月的持仓都承压。"
        else:
            lead = "按实际 IV 变化，这些到期月的持仓没有全部承压。"
        if conditional:
            return "同时承压是特定条件下的风险。" + lead
        if (len(adverse) != len(months) and re.search("同时承压|都承压", previous_claim)
                and not re.search("无法|不足|不能|未能|尚未|没有|不确定|待核|可能|不一定", previous_claim)):
            return "前述同时承压的判断需要更正。" + lead
        return lead
    if adverse:
        main = adverse[0]
        priority = len(months) > 1 and not missing and re.search("关注|重点|影响|风险", question)
        target = "这组持仓" if priority else main.label
        lead = f"只看隐含波动率（IV）的变化，{target}承压"
        if favorable:
            lead += f"，{favorable[0].label}受益"
        if priority:
            lead = f"重点关注 {main.label}。" + lead
        return lead + "。"
    if missing:
        return "部分合约缺少可核实的数据，只能判断其余持仓的 IV 影响。"
    if len(favorable) == len(months):
        return "只看隐含波动率（IV）变化，所查持仓均受益。"
    if all(m.effect == "一阶影响为零" for m in months):
        return "按 Vega 估算，IV 变化的一阶影响为零。"
    return "各笔持仓受到的 IV 影响不同，不能用全仓净 Vega 推断整体方向。"


def build_portfolio_facts(report, question, rows, previous_claim="") -> list[str]:
    """按月汇总当前查询的真实持仓，返回结论、逐月证据和必要的范围说明。"""
    active = [leg for leg in rows if _number(leg.get("quantity")) and leg["quantity"]]
    grouped = defaultdict(list)
    for leg in active:
        expiry = leg.get("expiry") or ""
        if re.match(r"^\d{4}-(0[1-9]|1[012])(?:-|$)", expiry):
            grouped[expiry[:7]].append(leg)
        else:
            grouped[""].append(leg)
    if not active:
        return ["缺少可比较的逐笔 IV 证据，无法判断持仓是否承压。"]
    year = str(report.get("as_of") or "")[:4]
    months = []
    for key, legs in sorted(grouped.items()):
        if not key:
            months.append(_Month("到期月不明的持仓", "待核实", 0, "部分合约缺少到期月，不能按月判断。"))
            continue
        prefix = ""
        if year.isdigit() and year != key[:4]:
            prefix = "次年 " if int(key[:4]) == int(year) + 1 else key[:4] + " 年 "
        months.append(_month(f"{prefix}{int(key[-2:])} 月", legs))
    # 只在方向明确的月份间比较绝对敞口，不能把 Vega 乘以日变换算成人民币。
    priority = {"承压": 0, "受益": 1}
    months.sort(key=lambda m: (priority.get(m.effect, 2), -m.exposure))
    p = report.get("portfolio") or {}
    gross = _gross_vega(p)
    lead = _lead(months, question, previous_claim)
    details = [m.detail for m in months]
    for i, month in enumerate(months):
        focus = i == 0 and month.effect == "承压" and re.search("关注|重点|影响|风险", question)
        if (gross and 0 < month.exposure <= gross and month.effect != "待核实"
                and (focus or re.search("敞口|占比|集中|Vega", question, re.IGNORECASE))):
            details[i] += f"这组占全仓绝对 Vega 的 {month.exposure / gross:.2%}。"
    facts = [lead, "\n".join(details)]
    if re.search("关注|影响|市场|风险|关联|命中|重合|预警", question):
        if linkage := _linkage(report, active):
            facts.append(linkage)
    return facts


def _hit_values(leg, impact):
    """逐合约保留关联指标及命中位置，区域重合单列。"""
    cid = leg.get("contract_id")
    if not cid:
        return {"直接命中": "合约未映射"}
    values = {}
    for kind, label in (("direct", "直接命中"), ("regional", "区域重合")):
        links = [link for link in leg.get("links") or [] if link.get("kind") == kind]
        if links:
            for i, link in enumerate(links):
                key = label if i == 0 else f"{label}{i + 1}"
                values[key] = link.get("name") or link.get("key") or "是"
                if link.get("basis"):
                    values[key + "位置"] = link["basis"]
        elif cid in (impact.get(kind) or {}).get("contracts", []):
            values[label] = "是"
    if "直接命中" not in values:
        known = impact.get("complete") and impact.get("status") != "unknown"
        values["直接命中"] = "否" if known else "未知"
    return values


def position_cards(report, rows) -> dict[str, dict]:
    """为选定持仓提供独立事实。方向仅表示 IV 对带符号 Vega 的一阶影响。"""
    book = report.get("portfolio") or {}
    active = [row for row in rows if _number(row.get("quantity")) and row["quantity"]]
    if not active:
        state = "无匹配持仓" if book.get("positions") else "未导入持仓"
        return {"P": {"subject": "所查持仓", "values": {"状态": state}, "dir": "未知"}}
    simulated = report.get("source") == "simulated"
    as_of = report.get("as_of") or ""
    gross = _gross_vega(book)
    cards, groups = {}, defaultdict(list)

    def exposure(values, legs):
        if not all(_number(row.get("vega")) for row in legs):
            values["Vega"] = "缺失"
            return
        net = sum(row["vega"] for row in legs)
        values["Vega" if len(legs) == 1 else "净Vega"] = f"{net:+.4f}".rstrip("0").rstrip(".")
        absolute = sum(abs(row["vega"]) for row in legs)
        if gross and (absolute <= gross or math.isclose(absolute, gross)):
            values["占全仓绝对Vega"] = f"{absolute / gross:.2%}"

    def month_name(month):
        if not month:
            return "到期月未知"
        prefix = "" if month[:4] == as_of[:4] else month[:4] + " 年 "
        return f"{prefix}{int(month[5:7])} 月"

    for idx, leg in enumerate(active, 1):
        qty = leg["quantity"]
        expiry = leg.get("expiry") or ""
        month = expiry[:7] if re.match(r"^\d{4}-(0[1-9]|1[012])(?:-|$)", expiry) else ""
        subject = month_name(month) + _contract(leg)
        values = {"方向": "空头" if qty < 0 else "多头", "数量": f"{abs(qty)} 张"}
        if as_of:
            values["交易日"] = as_of
        if month:
            values["到期日"] = expiry
        exposure(values, [leg])
        values.update(_hit_values(leg, book.get("impact") or {}))
        if simulated:
            iv, before, delta = leg.get("iv"), leg.get("base_iv"), leg.get("iv_shock")
            if _number(delta) and _number(leg.get("vega")):
                effect = leg["vega"] * delta
                direction = "受益" if effect > 0 else "承压" if effect < 0 else "持平"
            else:
                direction = "未知"
        else:
            iv, before = leg.get("base_iv", leg.get("iv")), leg.get("previous_iv")
            delta, state = _leg(leg)
            direction = "未知" if delta is None else "持平" if state == "一阶影响为零" else state
            # Vega 缺失只影响敞口判断，仍可列出能从两日 IV 原值核实的变动。
            if (not _number(leg.get("vega")) and _number(iv) and _number(before)
                    and _number(leg.get("iv_change")) and math.isclose(iv - before, leg["iv_change"], abs_tol=1e-10)):
                delta = leg["iv_change"]
            if leg.get("previous_day"):
                values["前交易日"] = leg["previous_day"]
        values["基准IV" if simulated else "前日IV"] = f"{before:.2%}" if _number(before) else "缺失"
        values["情景IV" if simulated else "当日IV"] = f"{iv:.2%}" if _number(iv) else "缺失"
        values["情景IV冲击" if simulated else "IV日变"] = _move(delta) if _number(delta) else "未知"
        cards[f"L{idx}"] = {"subject": subject, "values": values, "dir": direction}
        if month:
            groups[month].append((leg, direction))

    months = sorted(month for month, group in groups.items() if len(group) > 1)
    for idx, month in enumerate(months, 1):
        group = groups[month]
        states = {state for _, state in group}
        direction = "未知" if "未知" in states else "分化" if len(states) > 1 else states.pop()
        values = {"合约数": f"{len(group)} 份"}
        exposure(values, [leg for leg, _ in group])
        cards[f"M{idx}"] = {"subject": month_name(month) + "持仓", "values": values, "dir": direction}

    if len(active) == sum(bool(leg.get("quantity")) for leg in book.get("positions") or []):
        values = {"合约数": f"{len(active)} 份"}
        exposure(values, active)
        for field, label in (("delta", "净Delta"), ("gamma", "净Gamma"), ("gross_gamma", "绝对Gamma合计"),
                             ("gross_vega", "绝对Vega合计")):
            if _number(book.get(field)):
                values[label] = str(book[field])
        step = book.get("vega_iv_step")
        if simulated and _number(book.get("scenario_pnl")) and _number(step) and step > 0:
            values["模拟情景损益"] = f"{book['scenario_pnl']:.2f} 元"
        elif not _number(step) or step <= 0:
            values["Vega 冲击单位"] = "未核准"
        cards["P"] = {"subject": "模拟持仓全仓", "values": values, "dir": "未知"}
    return cards
