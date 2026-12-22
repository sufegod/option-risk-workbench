"""固定教学回归集。先算风险、后查预期。预期不传给量化计算、模型或用户试算。"""
from riskapp import paths
from hashlib import sha256
import json
from math import isclose
from pathlib import Path

from riskapp.market.snapshots import load_snapshot
from riskapp.analysis.market_risk.assessment import assess_batch
from riskapp.reports.storage import canonical

REFERENCE = paths.CONFIG / "模拟回归基准_v2.json"


def reference():
    ref = json.loads(REFERENCE.read_bytes())
    if (ref["suite"] != "SIM-REG-V2" or len(ref["markets"]) != 11
            or ref["portfolio_order"] != [f"P{i:02d}" for i in range(1, 9)]):
        raise ValueError("模拟回归基准不完整")
    return ref


def compare(snapshot, result, ref):
    sim = result["simulation"]
    if sim["custom"]:
        return None
    market_id, pid = sim["scenario"], sim["portfolio"]
    key = market_id if sim["strength"] == "standard" else market_id + "-" + sim["strength"]
    if key not in ref["markets"] or pid not in ref["portfolios"]:
        return None
    market = ref["markets"][key]
    index = ref["portfolio_order"].index(pid)
    amount = market["pnl_yuan"][index]
    target = "breach" if amount <= -100000 else "notice" if amount <= -80000 else "normal"
    expected = {"level": market["level"], "triggers": market["triggers"], "status": target, "scenario_pnl": amount}
    port = result["portfolio"]
    actual = {"level": result["alert_level"], "triggers": result["triggers"], "status": port["status"],
              "scenario_pnl": port["scenario_pnl"]}
    errors = []
    for k, text in (("level", "正式市场等级"), ("triggers", "全部并列触发项"), ("status", "持仓预算状态")):
        if expected[k] != actual[k]:
            errors.append(text + "与基准不符")
    if actual["scenario_pnl"] is None or not isclose(actual["scenario_pnl"], amount, abs_tol=.005, rel_tol=0):
        errors.append("一阶情景损益超出半分舍入容差")
    if [[p["contract_id"], p["quantity"]] for p in snapshot["positions"]] != ref["portfolios"][pid]:
        errors.append("持仓模板已变更")
    if sha256(canonical(snapshot["history_ids"])).hexdigest() != ref["history_sha256"]:
        errors.append("模拟历史引用已改变")
    if (result["rule_version"] != ref["market_rule"] or port["policy_id"] != ref["position_rule"]
            or port["budget"] != 100000 or port["notice_at"] != .8):
        errors.append("市场规则或教学预算已变更")
    if sim["degraded"] != (market_id == "S09") or result["quality_flags"] != (
            ["missing_concentration"] if market_id == "S09" else []):
        errors.append("降级标记或缺失原因与基准不符")
    features = result["features"]
    if market_id == "S09" and (result["valid_indicator_count"] != 4 or
            [item["name"] for item in result["missing_indicators"]] != ["concentration"] or
            features["concentration"]["level"] is not None):
        errors.append("缺失的集中度不应计入综合评级")
    if market_id in ("S02", "S03", "S08"):
        direction = "call_wing" if market_id == "S03" else "put_wing"
        if features["rr25_change"]["direction"] != direction:
            errors.append("认购与认沽翼方向不符")
    if market_id in ("S04", "S08") and features["term_spread"]["shape"] != "inverted":
        errors.append("未识别近端倒挂")
    if market_id == "S09" and pid == "P01" and (port["degraded"] is not True or port["gamma"] is not None):
        errors.append("未正确识别持仓 Gamma 缺失与降级")
    rid = list(ref["markets"]).index(key) * len(ref["portfolio_order"]) + index + 1
    return {**{k:sim[k] for k in ("scenario", "scenario_name", "portfolio", "portfolio_name", "strength", "degraded")},
            "suite": ref["suite"], "id": f"R{rid:02d}", "expected": expected, "actual": actual,
            "passed": not errors, "errors": errors}


def _signals(record):
    return (None if record["level"] is None else record["level"] > 0,
            None if record["status"] == "unavailable" else record["status"] in ("notice", "breach"))


def summarize(rows):
    """只统计实际可以判断的二元信号。缺失仍由逐项比较判定，不合并到无预警。"""
    fp = fn = 0
    for row in rows:
        for want, got in zip(_signals(row["expected"]), _signals(row["actual"])):
            if want is not None and got is not None:
                fp += int(got and not want)
                fn += int(want and not got)
    passes = sum(r["passed"] for r in rows)
    return {"source":"simulated", "suite":"SIM-REG-V2", "total":len(rows), "passed":passes,
            "failed":len(rows)-passes, "false_positives":fp, "false_negatives":fn, "rows":rows}


def run_suite():
    from riskapp.simulation.snapshot import SimulationInput, make_snapshot
    from riskapp.simulation import market as sim_market
    from riskapp.simulation import positions as sim_positions
    ref = reference()
    docs = [
        make_snapshot(SimulationInput(scenario=s["id"], strength=strength, portfolio=p["id"]))
        for s in sim_market.catalog() for strength in s["strengths"] for p in sim_positions.catalog()
    ]
    history = [load_snapshot(i) for i in docs[0]["history_ids"]]
    # 反向重放，重新装配输入，防止组合顺序或共享对象改变计算。
    results = assess_batch(docs, history)
    replay = assess_batch(list(reversed(docs)), history)
    rows, markets = [], {}
    for doc, risk, other in zip(docs, results, reversed(replay), strict=True):
        row = compare(doc, risk, ref)
        if row is None:
            raise ValueError("标准用例未登记")
        if any(risk[k] != other[k] for k in ("features","portfolio","alert_level","quality_flags","triggers")):
            row["errors"].append("逆序复跑结果不一致")
        key = (row["scenario"], row["strength"])
        if risk["features"] != markets.setdefault(key, risk["features"]):
            row["errors"].append("相同行情的市场特征随持仓变化")
        row["passed"] = not row["errors"]
        rows.append(row)
    if len({row["id"] for row in rows}) != 88 or len(rows) != 88:
        raise ValueError("模拟回归矩阵不完整")
    return summarize(rows)
