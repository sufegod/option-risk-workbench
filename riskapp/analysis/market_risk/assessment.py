"""编排市场风险评估，按快照重建可见历史并支持同一基线下的批量模拟。"""
from copy import deepcopy
from datetime import date

# 统一提供工作台、案例回溯和问答模块共用的量化口径。
from .baseline import (
    EVENT_DAYS, HISTORY_DAYS, IV_MIN_OBS, IV_WINDOW, MIN_OBS, WINDOW,
    _consecutive, _iv_deviation, _rank, _rank_details, available_calendar,
    empty_day, history_slots, study_calendar,
)
from .grading import FEATURES, LEVEL_CUTS, UNIT, _score
from .indicators import (
    TENORS, _concentration, _day, _expiry_days, _feature, _number, _positive, _region,
)


RULE_VERSION = "50etf-daily-v5"


# 兼容原有逐合约输入，工作台的模拟组合另由持仓分析模块映射和汇总。
def _default_positions(snapshot):
    spot = snapshot.get("spot")
    if not _positive(spot):
        return []
    today = date.fromisoformat(snapshot["as_of"])
    candidates = [r for r in snapshot["rows"] if (_expiry_days(r.get("expiry"), today) or 0) > 0
                  and _positive(r.get("strike")) and _positive(r.get("multiplier"))]
    def proximity(row):
        days = (date.fromisoformat(row["expiry"]) - today).days
        return abs(days - 30), abs(row["strike"] / spot - 1), str(row["contract_id"])
    result = []
    for side, quantity in (("C", 2), ("P", -1)):
        contracts = [r for r in candidates if r.get("side") == side]
        if contracts:
            result.append({"contract_id": min(contracts, key=proximity)["contract_id"], "quantity": quantity})
    return result


def _portfolio(snapshot):
    if snapshot.get("simulation"):
        from riskapp.simulation.positions import evaluate_positions
        return evaluate_positions(snapshot)
    lookup = {r["contract_id"]: r for r in snapshot["rows"]}
    holdings = snapshot["positions"] if "positions" in snapshot else _default_positions(snapshot)
    step = snapshot.get("vega_iv_step")
    if step is None:
        step = {"per_iv_point": .01, "per_iv_decimal": 1.0}.get(snapshot.get("vega_unit"))
    if step is None and snapshot["source"] == "simulated":
        if "小数变动 1.0" in snapshot.get("units", {}).get("vega", ""):
            step = 1.0
    lines = []
    for holding in holdings:
        cid = holding.get("contract_id")
        qty = holding.get("quantity")
        shock = holding.get("iv_shock", .01)
        row = lookup.get(cid, {})
        count = qty * row["multiplier"] if _number(qty) and _positive(row.get("multiplier")) else None
        gamma = count * row["gamma"] if count is not None and _number(row.get("gamma")) else None
        vega = count * row["vega"] if count is not None and _number(row.get("vega")) else None
        pnl = vega * shock / step if vega is not None and _number(shock) and _positive(step) else None
        lines.append({"contract_id": cid, "quantity": qty, "multiplier": row.get("multiplier"),
                      "expiry": row.get("expiry"), "strike": row.get("strike"), "iv_shock": shock,
                      "gamma": gamma, "vega": vega, "scenario_pnl": pnl})
    def complete_sum(field):
        values = [p[field] for p in lines]
        return sum(values) if values and all(v is not None for v in values) else None
    return {"source": "simulated", "market_source": snapshot["source"],
            "positions": lines, "gamma": complete_sum("gamma"), "vega": complete_sum("vega"),
            "scenario_pnl": complete_sum("scenario_pnl"), "vega_iv_step": step,
            "assumption": "带符号模拟张数；默认局部 IV 冲击为 +0.01（一个波动率百分点）",
            "limitation": "缺少明确的 Vega 波动率单位，无法估算情景损益" if not _positive(step) else None}


def _prepare_baseline(snapshot, history):
    """仅纳入当时可见且同源同标的的历史，缺日不删槽。"""
    history_by_date = {}
    for s in history:
        if (s["source"] == snapshot["source"] and s["underlying"] == snapshot["underlying"]
                and s["as_of"] < snapshot["as_of"]):
            history_by_date.setdefault(s["as_of"], s)
    dates = history_slots(snapshot, history_by_date)
    all_days = [_day(history_by_date[t]) if t in history_by_date else empty_day(t, snapshot["source"])
                for t in dates]
    events = []
    for i, current in enumerate(all_days):
        start = max(0, i - WINDOW)
        events.append(_score(current, all_days[start:i], events[start:i]))
    return all_days, events


def _assess_current(snapshot, days, events, mode, include_observations):
    report = _score(_day(snapshot), days[-WINDOW:], events[-WINDOW:])
    if include_observations:
        report["_baseline_events"] = events[-WINDOW:]
    portfolio = _portfolio(snapshot)
    if snapshot.get("simulation"):
        sim = snapshot["simulation"]
        # 汇总降级原因，持仓字段缺失不改变市场等级。
        degraded = (bool(sim.get("degraded")) or bool(report["quality_flags"]) or report["alert_level"] is None
                    or portfolio["degraded"] or portfolio["status"] == "unavailable")
        report["simulation"] = {**sim, "degraded": degraded}
        if sim.get("version") == "SIM-DESK-V2" and portfolio["positions"]:
            from riskapp.analysis.portfolio_risk.impact import analyze
            portfolio["impact"] = analyze(report, portfolio["positions"])
    report.update(rule_version=RULE_VERSION, mode=mode, portfolio=portfolio,
                  calibration={"window": WINDOW, "min_observations": MIN_OBS, "percentiles": list(LEVEL_CUTS),
                               "iv_window": IV_WINDOW, "iv_min_observations": IV_MIN_OBS,
                               "full_window_required": True, "rank_comparison": "<",
                               "overall_rule": "取全部有效指标的最高等级，保留并列预警项。无有效指标时不评级。",
                               "tenors_days": list(TENORS), "mad_scale": 1.4826,
                               "concentration_bins": "≤45D / 46–90D / >90D，按 K/S 以 0.97、1.03 分桶",
                               "concentration_basis": "未过期的标准 M 合约（含到期日）每份等权；分别按 |Gamma|、|Vega| 求桶占比，取两者峰值。这是合约敏感度分布，不代表市场实际持仓敞口。"},
                  _history_events=events[-EVENT_DAYS:])
    return report


def assess(snapshot, history, *, mode="comprehensive", include_observations=False):
    """只使用同标的、同来源、分析日前的截面。历史事件与分析日均按各自可见数据分级。"""
    days, events = _prepare_baseline(snapshot, history)
    return _assess_current(snapshot, days, events, mode, include_observations)


def assess_batch(snapshots: list[dict], history: list[dict]) -> list[dict]:
    """批量模拟回归只复用相同历史的中间计算，逐样本复用单次评估逻辑。"""
    if not snapshots:
        return []
    first = snapshots[0]
    ids = [s.get("data_id") for s in history]
    if (not ids or any(not i for i in ids) or len(set(ids)) != len(ids)
            or len({s["as_of"] for s in history}) != len(history)
            or any(s["source"] != "simulated" or s["underlying"] != first["underlying"]
                   or s["as_of"] >= first["as_of"] for s in history)):
        raise ValueError("模拟历史必须来自同一标的、分析日之前，日期及引用不可重复")
    if any(s["source"] != "simulated" or s["as_of"] != first["as_of"]
           or s["underlying"] != first["underlying"] or s.get("history_ids") != ids for s in snapshots):
        raise ValueError("批量模拟要求相同的交易日、标的和模拟基线引用")
    days, events = _prepare_baseline(first, history)
    reports = [_assess_current(s, days, events, "comprehensive", False) for s in snapshots]
    # 回放层可添加逐行说明，避免某行改动串入另一行的历史案例。
    for report in reports:
        report["_history_events"] = deepcopy(report["_history_events"])
    return reports
