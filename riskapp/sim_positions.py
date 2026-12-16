"""M08 模拟持仓。局部波动率冲击由两张曲面逐合约相减，限额独立于市场分级。"""
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from math import fsum

from riskapp.quant import _expiry_days, _number, _positive, _region


# 同一模拟资金规模和单次损失容忍度用于全部标准用例及临时试算。预留 20% 缓冲用于提示。
# 本金与比例是模拟假设，不是根据样例的预期等级反推的机构限额。
POLICY_ID = "SIM-PNL-V1"
CAPITAL = 10_000_000
BUDGET_RATE = 0.01
BUDGET = CAPITAL * BUDGET_RATE
NOTICE_AT = 0.80
MAX_QUANTITY = 10_000

# 期限（日）、认购/认沽、行权价（元）、带符号模拟张数。每条腿唯一映射到当日合约。
_PRESETS = {
    "P01": ("均衡持仓", "小规模双翼价差与跨期对冲，作为常态对照。", (
        (14, "P", 2.55, 10), (14, "C", 3.48, 10),
        (30, "P", 2.76, -20), (30, "C", 3.21, -20),
        (60, "P", 2.91, 10), (60, "C", 3.09, 10),
    )),
    "P02": ("虚值认沽空头集中", "认沽空头集中在 30 天左翼，低行权价买入部分保护。", (
        (14, "P", 2.91, -300), (30, "P", 2.76, -800), (30, "P", 2.91, -600),
        (60, "P", 2.76, -400), (30, "P", 2.55, 300), (60, "C", 3.00, 100),
    )),
    "P03": ("虚值认购空头集中", "认购空头集中在 30 天右翼，高行权价买入部分保护。", (
        (14, "C", 3.09, -300), (30, "C", 3.21, -800), (30, "C", 3.09, -600),
        (60, "C", 3.21, -400), (30, "C", 3.48, 300), (60, "P", 3.00, 100),
    )),
    "P04": ("卖出跨式组合", "三个期限平值认购与认沽同时卖出，观察波动率普遍上升的影响。", (
        (14, "P", 3.00, -100), (14, "C", 3.00, -100),
        (30, "P", 3.00, -100), (30, "C", 3.00, -100),
        (60, "P", 3.00, -100), (60, "C", 3.00, -100),
    )),
    "P05": ("跨期错配组合", "近月卖出、远月买入，检验近端冲击下远端持仓的对冲局限。", (
        (14, "P", 3.00, -100), (14, "C", 3.00, -100),
        (30, "P", 3.00, -200), (30, "C", 3.00, -200),
        (60, "P", 3.00, 150), (60, "C", 3.00, 150),
        (90, "P", 3.00, 100), (90, "C", 3.00, 100),
    )),
    "P06": ("近月 Gamma 集中", "平值敏感度集中在近月，独立查看持仓 Gamma 的区域分布。", (
        (14, "C", 3.00, -200), (14, "P", 3.00, -200),
        (30, "C", 3.00, -500), (30, "P", 3.00, -500),
        (60, "C", 3.21, 50), (60, "P", 2.76, 50),
    )),
    "P07": ("远月 Vega 集中", "60 天及 90 天合约净卖出，观察远端波动率变化。", (
        (60, "C", 3.00, -400), (60, "P", 3.00, -200),
        (90, "C", 3.09, -300), (90, "P", 2.91, -300),
        (30, "C", 3.00, 100), (30, "P", 3.00, 100),
    )),
    "P08": ("复杂对冲组合", "同翼保护叠加跨期对冲，对比净敞口和各腿损益。", (
        (14, "P", 2.91, -100), (14, "C", 3.09, -100),
        (30, "P", 2.76, -400), (30, "P", 2.55, 350),
        (30, "C", 3.21, -400), (30, "C", 3.48, 350),
        (60, "P", 2.91, 150), (60, "C", 3.09, 150),
        (90, "P", 3.00, -50), (90, "C", 3.00, -50),
    )),
}


def catalog() -> list[dict]:
    return [{"id": key, "name": name, "description": description}
            for key, (name, description, _) in _PRESETS.items()]


def _validate_quantities(quantities, count):
    if (not isinstance(quantities, list) or len(quantities) != count
            or any(type(q) is not int or abs(q) > MAX_QUANTITY for q in quantities)):
        raise ValueError(f"模拟持仓须逐腿填写 {count} 个整数，绝对值不能超过 {MAX_QUANTITY} 张")
    if not any(quantities):
        raise ValueError("模拟持仓至少保留一笔非零张数")


def _contracts(snapshot):
    if snapshot.get("source") != "simulated":
        raise ValueError("模拟持仓只接受模拟市场快照")
    today = date.fromisoformat(snapshot["as_of"])
    lookup = {}
    for row in snapshot["rows"]:
        cid = row.get("contract_id")
        if not cid or cid in lookup:
            raise ValueError("模拟合约编号缺失或重复")
        lookup[cid] = (row, _expiry_days(row.get("expiry"), today))
    return lookup


def _shock(row):
    # 不信任持仓端预设的冲击，使用同一合约正常和当前 IV 计算。
    if _positive(row.get("iv")) and _positive(row.get("base_iv")):
        return row["iv"] - row["base_iv"]
    return None


def build_positions(snapshot: dict, portfolio: str, quantities: list[int] | None = None) -> list[dict]:
    if not isinstance(portfolio, str) or portfolio not in _PRESETS:
        raise ValueError("未知的模拟持仓组合")
    legs = _PRESETS[portfolio][2]
    if quantities is None:
        quantities = [leg[3] for leg in legs]
    _validate_quantities(quantities, len(legs))
    quotes = {}
    for row, days in _contracts(snapshot).values():
        key = (days, row["side"], row["strike"])
        if key in quotes:
            raise ValueError("同一模拟期限、方向、行权价匹配多份合约")
        quotes[key] = row
    positions = []
    for (days, side, strike, _), qty in zip(legs, quantities):
        row = quotes.get((days, side, strike))
        if not row:
            raise ValueError(f"模拟行情中缺少 {days} 天 {side} 行权价 {strike} 的合约")
        positions.append({"contract_id": row["contract_id"], "quantity": qty, "iv_shock": _shock(row)})
    return positions


def _complete_sum(lines, field, *, absolute=False):
    values = [p[field] for p in lines]
    if not values or None in values:
        return None
    return fsum(map(abs, values) if absolute else values)


def _buckets(active):
    groups = defaultdict(list)
    for line in active:
        groups[line["bucket"]].append(line)
    gross = {g: _complete_sum(active, g, absolute=True) for g in ("gamma", "vega")}
    result = []
    for bucket, lines in sorted(groups.items()):
        summary = {"bucket": bucket, "count": len(lines)}
        for field in ("gamma", "vega", "scenario_pnl"):
            summary[field] = _complete_sum(lines, field)
        for g, total in gross.items():
            summary[g + "_share"] = _complete_sum(lines, g, absolute=True) / total if total else None
        result.append(summary)
    return result


def limit_display(loss, budget, notice_at):
    """按精确到分的净损失区分触线与超限。呈现时避免舍入跨越状态边界。"""
    if loss is None or not budget:
        return {"status": "无法评估", "usage": "—"}
    ratio = loss / budget
    if loss > budget:
        state = "已超过限额"
    elif loss == budget:
        state = "已达到限额"
    elif ratio >= notice_at:
        state = "接近限额"
    else:
        state = "未达提示线"
    # 例如 99,999.99 元对应 99.99999%，不能显示为 100.00%。
    near = any(ratio != mark and f"{ratio:.2%}" == f"{mark:.2%}" for mark in (0, notice_at, 1))
    return {"status": state, "usage": f"{ratio:.5%}" if near else f"{ratio:.2%}"}


def _budget(pnl):
    if pnl is None:
        return {"status": "unavailable", "loss": None, "usage": None,
                "limit_display": limit_display(None, BUDGET, NOTICE_AT),
                "reasons": ["部分持仓缺少情景损益估算依据，无法评估限额占用情况。"]}
    # 限额判断沿用精确到分的组合净损失，保留各合约原始精度。
    loss = float(Decimal(str(max(0.0, -pnl))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    usage = loss / BUDGET
    status = "breach" if usage >= 1 else "notice" if usage >= NOTICE_AT else "normal"
    display = limit_display(loss, BUDGET, NOTICE_AT)
    return {"status": status, "loss": loss, "usage": usage, "limit_display": display,
            "reasons": [f"模拟净损失 {loss:,.2f} 元，限额占用率 {display['usage']}，{display['status']}。"]}


def evaluate_positions(snapshot: dict) -> dict:
    """按模拟局部 ΔIV 聚合一阶 Vega 损益。各列独立对待缺失，零张合约不参与汇总。"""
    quotes = _contracts(snapshot)
    holdings = snapshot["positions"]
    sim = snapshot.get("simulation") or {}
    desk = sim.get("version") == "SIM-DESK-V2"
    if desk and not sim.get("portfolio") and not holdings:
        return {"source": "simulated", "market_source": "simulated", "id": None, "name": "未导入持仓",
                "positions": [], "active_count": 0, "mapped_count": 0, "buckets": [], "main_contributors": [],
                "status": "未导入持仓", "assumption": "未导入模拟持仓，不评估损益和限额。",
                "gamma": None, "vega": None, "delta": None, "scenario_pnl": None,
                "degraded": False, "limitation": None, "reasons": []}
    _validate_quantities([p["quantity"] for p in holdings], len(holdings))
    if len({p["contract_id"] for p in holdings}) != len(holdings):
        raise ValueError("模拟持仓含重复合约")
    step = snapshot.get("vega_iv_step")
    if not _positive(step) or step != {"per_iv_decimal": 1.0, "per_iv_point": .01}.get(snapshot.get("vega_unit")):
        step = None
    spot = snapshot.get("spot")
    lines, issues = [], []
    for leg in holdings:
        cid, qty = leg["contract_id"], leg["quantity"]
        if cid not in quotes:
            raise ValueError("找不到模拟持仓对应合约")
        row, days = quotes[cid]
        strike = row.get("strike")
        multiplier = row.get("multiplier")
        valid_region = days is not None and days > 0 and _positive(spot) and _positive(strike)
        bucket = _region(days, strike, spot) if valid_region else "区域不可用"
        shock = _shock(row)
        size = qty * multiplier if _positive(multiplier) else None
        gamma = size * row["gamma"] if size is not None and _number(row.get("gamma")) else None
        vega = size * row["vega"] if size is not None and _number(row.get("vega")) else None
        pnl = vega * shock / step if vega is not None and shock is not None and step else None
        if qty:
            missing = [name for name, valid in (
                ("分桶依据", valid_region), ("乘数", size is not None), ("Gamma", _number(row.get("gamma"))),
                ("Vega", _number(row.get("vega"))), ("当前或基准 IV", shock is not None)) if not valid]
            if missing:
                issues.append(f"{cid} 缺少有效的{'、'.join(missing)}")
        lines.append({"contract_id": cid, "quantity": qty, "multiplier": multiplier,
                      "expiry": row.get("expiry"), "side": row["side"], "days": days, "strike": strike,
                      "bucket": bucket, "base_iv": row.get("base_iv"), "iv": row.get("iv"),
                      "iv_shock": shock, "gamma": gamma, "vega": vega, "scenario_pnl": pnl})
        if desk:
            lines[-1]["delta"] = size * row["delta"] if size is not None and _number(row.get("delta")) else None
            if qty and lines[-1]["delta"] is None:
                issues.append(f"{cid} 缺少有效的 Delta")
    if step is None:
        issues.append("缺少或无法核对 Vega 单位与 IV 步长")
    active = [line for line in lines if line["quantity"]]
    totals = {k: _complete_sum(active, k) for k in ("gamma", "vega", "scenario_pnl")}
    if desk:
        totals.update(id=sim["portfolio"], name=sim["portfolio_name"], active_count=len(active),
                      mapped_count=len(active), delta=_complete_sum(active, "delta"))
    contributors = sorted((p for p in active if p["scenario_pnl"]),
                          key=lambda p: (-abs(p["scenario_pnl"]), p["contract_id"]))
    return {"source": "simulated", "market_source": snapshot["source"], "positions": lines,
            **totals, "vega_iv_step": step, "buckets": _buckets(active),
            "main_contributors": [p["contract_id"] for p in contributors[:3]],
            "degraded": bool(issues), "limitation": "；".join(issues) if issues else None,
            "policy_id": POLICY_ID, "capital": CAPITAL, "budget_rate": BUDGET_RATE,
            "budget": BUDGET, "notice_at": NOTICE_AT, **_budget(totals["scenario_pnl"]),
            "assumption": "【模拟持仓】根据情景与基准隐含波动率之差及各合约 Vega 估算一阶损益，"
                          "不计标的价格、时间和高阶效应。模拟情景净损失限额仅用于本次情景评估。"}
