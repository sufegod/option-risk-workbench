"""复跑七个固定模拟场景，保存工具输入、输出摘要和同源归档证据。"""
import hashlib
import json
import math
from datetime import date, timedelta
from pathlib import Path

from riskapp.integrations.mcp.business_tools import assess_market, get_iv_surface, history_for, save_report, search_cases
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.integrations.mcp.types import GatewayError
from riskapp.market.snapshots import load_snapshot
from riskapp.analysis.market_risk.assessment import assess
from riskapp.reports.archive import FEATURE_NAMES, assessment_for, canonical, data_root, display
from riskapp.simulation.scenarios import prepare_scenarios


SCENARIOS = {
    "normal": (0, []),
    "left": (3, ["iv_deviation", "rr25_change", "curvature"]),
    "term": (3, ["iv_deviation", "term_spread"]),
    "right": (3, ["iv_deviation", "rr25_change", "curvature"]),
    "missing": (3, ["iv_deviation", "rr25_change", "curvature"]),
    "kink": (3, ["iv_deviation", "term_spread", "curvature"]),
    "concentrated": (3, ["concentration"]),
}


def request(snap, trace, tool, arguments=None):
    return ToolRequest(trace_id=trace, as_of=snap["as_of"], source=snap["source"],
                       data_id=snap["data_id"], tool=tool, arguments=arguments or {})


def observed_nodes(snap):
    """本批固定截面恰好含 30D、60D 和 ±0.25 Delta，可直接从原记录核对。"""
    day = date.fromisoformat(snap["as_of"])
    def nodes(tenor, predicate):
        return [r for r in snap["rows"] if r["expiry"] == (day + timedelta(days=tenor)).isoformat()
                and predicate(r)]
    wings = {}
    for side, target in (("C", .25), ("P", -.25)):
        row, = nodes(30, lambda r: r["side"] == side and r["delta"] == target)
        wings[side] = {k: row[k] for k in ("contract_id", "expiry", "side", "delta", "iv")}
    atms = {}
    for tenor in (30, 60):
        rows = nodes(tenor, lambda r: r["strike"] == snap["spot"])
        assert {r["side"] for r in rows} == {"C", "P"} and len(rows) == 2
        atms[tenor] = sum(r["iv"] for r in rows) / 2
    return {"as_of": snap["as_of"], "wings": wings, "atm_30": atms[30], "atm_60": atms[60],
            "rr25": wings["C"]["iv"] - wings["P"]["iv"], "spread": atms[30] - atms[60]}


def check_formulas(snap, risk, record):
    features = risk["features"]
    assert set(features) == set(FEATURE_NAMES)
    iv, rr, term, curve, concentration = (features[k] for k in FEATURE_NAMES)
    loc = iv["location"]
    assert math.isclose(iv["value"], (loc["iv"] - loc["median"]) / (1.4826 * loc["mad"]))
    loc = rr["location"]
    previous_day = date.fromisoformat(snap["as_of"]) - timedelta(days=1)
    while previous_day.weekday() >= 5:
        previous_day -= timedelta(days=1)
    assert loc["previous_day"] == previous_day.isoformat()
    old = observed_nodes(load_snapshot(record["history_ids"][-1]))
    new = observed_nodes(snap)
    assert loc["tenor_days"] == 30 and loc["previous_day"] == old["as_of"]
    for side, tag in (("C", "call"), ("P", "put")):
        for prefix, obs in (("", new), ("previous_", old)):
            row = obs["wings"][side]
            assert [row["contract_id"]] == loc[prefix + tag + "_contracts"]
            assert row["iv"] == loc[prefix + tag + "_iv"]
    assert math.isclose(rr["value"], new["rr25"] - old["rr25"])
    loc = term["location"]
    assert (loc["short_days"], loc["long_days"]) == (30, 60)
    assert loc["short_atm_iv"] == new["atm_30"] and loc["long_atm_iv"] == new["atm_60"]
    assert math.isclose(term["value"], new["spread"])
    assert term["previous_day"] == old["as_of"] and math.isclose(term["previous_spread"], old["spread"])
    assert math.isclose(term["change"], new["spread"] - old["spread"])
    # 案例仅保留90日。全量500日分位独立从原截面精确节点复算，并补入前一日。
    raw_spreads = [observed_nodes(load_snapshot(ref))["spread"]
                   for ref in record["history_ids"][-risk["calibration"]["window"]-1:]]
    assert len(raw_spreads) == 501
    old_terms = [{"value": v, "change": v - u} for u, v in zip(raw_spreads, raw_spreads[1:])]
    def strict_fraction(samples, target):
        samples = [v for v in samples if v is not None]
        return sum(v < target for v in samples) / len(samples)
    inversion = strict_fraction([t["value"] for t in old_terms], new["spread"]) if new["spread"] > 0 else 0.
    change = strict_fraction([abs(t["change"]) for t in old_terms if t["change"] is not None], abs(term["change"]))
    assert (term["inversion_percentile"], term["change_percentile"], term["percentile"]) == (inversion, change, max(inversion, change))
    assert term["shape"] == ("inverted" if new["spread"] > 0 else "upward_term")
    assert term["ranking_basis"] == ("change" if change > inversion else "spread")
    expected_dir = ("slope_rise" if term["change"] > 0 else "slope_fall") if change > inversion else term["shape"]
    assert term["direction"] == expected_dir
    by_contract = {r["contract_id"]: r for r in snap["rows"]}
    loc = curve["location"]
    first, mid, last = (by_contract[c] for c in loc["contracts"])
    weight = (mid["strike"] - first["strike"]) / (last["strike"] - first["strike"])
    estimate = (1 - weight) * first["iv"] + weight * last["iv"]
    assert math.isclose(curve["value"], abs(mid["iv"] - estimate), abs_tol=1e-12)
    if concentration["value"] is not None:
        loc = concentration["location"]
        greek = loc["greek"]
        exposures = {cid: abs(r[greek]) for cid, r in by_contract.items()
                     if r["version"] == "M" and r["expiry"] >= snap["as_of"]}
        assert math.isclose(concentration["value"],
                            sum(exposures[c] for c in loc["contracts"]) / sum(exposures.values()))
        assert sum(b["count"] for b in loc["buckets"].values()) == concentration["coverage"]["valid_standard"]
        for g, peak in loc["peaks"].items():
            assert math.isclose(peak["denominator"], sum(b[g + "_sum"] for b in loc["buckets"].values()))
            assert math.isclose(peak["share"], loc["buckets"][peak["region"]][g + "_sum"] / peak["denominator"])
    cuts = risk["calibration"]["percentiles"]
    for feature in features.values():
        rank = feature["percentile"]
        assert feature["level"] == (sum(rank >= threshold for threshold in cuts) if rank is not None else None)
    return {"curvature_strikes": [row["strike"] for row in (first, mid, last)],
            "curvature_iv": [row["iv"] for row in (first, mid, last)],
            "neighbor_estimate": estimate, "calibration_thresholds": cuts,
            "rr_and_term_evidence": {"current": new, "previous": old, "rr25_change": rr["value"],
                                    "term_spread_change": term["change"], "inversion_rank": inversion,
                                    "change_rank": change, "shape": term["shape"], "rank_basis": term["ranking_basis"],
                                    "rank_direction": term["direction"], "term_level": term["level"],
                                    "previous_500_term_spread": [v["value"] for v in old_terms],
                                    "previous_500_term_change": [v["change"] for v in old_terms]}}


def check_case_rules():
    days = ["2026-01-" + day for day in ("05", "06", "07", "08", "09", "12", "13", "14", "15", "16", "19", "20")]

    def event(date, percentile, name="rr25_change", direction="put_wing", level=2):
        return {"as_of": date, "data_id": "fixture-" + date, "alert_level": level, "source": "simulated",
                "triggers": [name], "features": {name: {"value": -.10, "direction": direction,
                                                         "percentile": percentile, "location": "30D"}}}

    risk = event(days[-2], .95)
    history = [event(days[0], .75), event(days[1], .94), event(days[2], .95, direction="call_wing"),
               event(days[3], .90), event(days[4], .95, name="curvature"), event(days[5], .91),
               event(days[6], .95, level=0), event(days[8], .71), risk, event(days[-1], .95)]
    from riskapp.reports.archive import similar_cases
    matches = similar_cases(risk, history, days)
    assert [m["as_of"] for m in matches] == [days[1], days[5], days[3]]
    assert (matches[0]["start"], matches[0]["end"]) == (days[0], days[1])
    assert all(not similar_cases({**risk, "alert_level": grade}, history, days) for grade in (0, None))
    return {"reference": risk, "history": history, "trading_days": days, "matches": matches}


def check_holdings(snap, risk):
    modified = {**snap, "positions": [{**p, "quantity": -p["quantity"]} for p in snap["positions"]]}
    reversed_risk = assess(modified, history_for(snap))
    assert all(reversed_risk[key] == risk[key] for key in ("alert_level", "features", "triggers"))
    portfolio = risk["portfolio"]
    assert len(portfolio["positions"]) == 2 and portfolio["source"] == "simulated"
    by_contract = {r["contract_id"]: r for r in snap["rows"]}
    assert portfolio["vega_iv_step"] == 1. and snap["vega_unit"] == "per_iv_decimal"
    day = date.fromisoformat(snap["as_of"])
    bounds = {}
    for row in by_contract.values():
        days = (date.fromisoformat(row["expiry"]) - day).days
        upper = snap["spot"] * math.sqrt(days / 365) / math.sqrt(2 * math.pi)
        assert 0 < row["vega"] <= upper
        bounds[days] = {"per_unit_upper": upper,
                        "max_fixture_vega": max(row["vega"], bounds.get(days, {}).get("max_fixture_vega", 0))}
    leg_bounds = []
    for p in portfolio["positions"]:
        days = (date.fromisoformat(p["expiry"]) - day).days
        cap = abs(p["quantity"] * p["multiplier"] * p["iv_shock"]) * bounds[days]["per_unit_upper"]
        assert abs(p["scenario_pnl"]) <= cap
        leg_bounds.append({"contract_id": p["contract_id"], "raw_vega": by_contract[p["contract_id"]]["vega"],
                           "pnl": p["scenario_pnl"], "upper_absolute_pnl": cap,
                           "notional": abs(p["quantity"]) * p["multiplier"] * snap["spot"]})
    expected = sum(p["quantity"] * by_contract[p["contract_id"]]["multiplier"]
                   * by_contract[p["contract_id"]]["vega"] * p["iv_shock"] / portfolio["vega_iv_step"]
                   for p in portfolio["positions"])
    assert math.isclose(portfolio["scenario_pnl"], expected)
    for key in ("scenario_pnl", "gamma", "vega"):
        assert math.isclose(reversed_risk["portfolio"][key], -portfolio[key])
    return {"base": portfolio, "sign_reversed": reversed_risk["portfolio"],
            "original_level": risk["alert_level"], "reversed_level": reversed_risk["alert_level"],
            "triggers_after_reversal": reversed_risk["triggers"], "market_features_equal": True,
            "vega_unit": snap["units"]["vega"], "all_contracts_checked": len(by_contract),
            "per_tenor_bounds": bounds, "per_leg_nominal_checks": leg_bounds}


def run_scenario(name, ref, version):
    snap = load_snapshot(ref)
    trace = f"t05-{name}-{ref[-10:]}-{version[:10]}"
    def req(tool, arguments=None):
        return request(snap, trace, tool, arguments)
    market = get_iv_surface(req("market__get_iv_surface"))
    assert market.data_id == ref and market.payload["row_count"] == len(snap["rows"])
    risk_req = req("risk__assess_market", {"mode": "comprehensive"})
    risk = assess_market(risk_req).payload
    assert assess_market(risk_req).payload == risk
    assert (risk["alert_level"], risk["triggers"]) == SCENARIOS[name]
    fs = risk["features"]
    if name in {"left", "right"}:
        assert fs["rr25_change"]["direction"] == {"left": "put_wing", "right": "call_wing"}[name]
    if name == "missing":
        assert fs["concentration"]["value"] is None and fs["concentration"]["level"] is None
        assert sum(f["value"] is not None for f in fs.values()) == 4 and "missing_concentration" in risk["quality_flags"]
        assert fs["curvature"]["level"] == 3 and fs["rr25_change"]["level"] > 0
    record = assessment_for(risk_req, risk)
    assert risk["baseline"]["end"] < snap["as_of"] and all(d < snap["as_of"] for d in record["history_days"])
    assert all(e["baseline"]["end"] is None or e["baseline"]["end"] < e["as_of"] for e in record["history_events"])
    formulas = check_formulas(snap, risk, record)
    matches = []
    if risk["alert_level"]:
        matches = search_cases(req("case__search_cases", {"risk": risk})).payload["matches"]
        assert len(matches) <= 3 and [m["distance"] for m in matches] == sorted(m["distance"] for m in matches)
        for i, match in enumerate(matches):
            indicator = match["indicator"]
            assert match["start"] <= match["as_of"] <= match["end"] < snap["as_of"]
            assert indicator in risk["triggers"] and match["direction"] == fs[indicator]["direction"]
            assert math.isclose(match["distance"], abs(match["percentile"] - fs[indicator]["percentile"]))
            assert all(match["end"] < other["start"] or match["start"] > other["end"] for other in matches[:i])
        status = "matched" if matches else "no_match"
    else:
        status = "no_alert" if risk["alert_level"] == 0 else "unevaluable"
    args = {"risk": risk, "case": {"status": status, "matches": matches}, "model": "T05 固定说明",
            "narrative": "本次按固定规则核对模拟截面，组合敞口和损益使用模拟持仓。"}
    report_req = req("report__save_report", args)
    archived = save_report(report_req).payload
    assert save_report(report_req).payload == archived
    path = data_root() / archived["report_path"]
    md = path.with_suffix(".md").read_text(encoding="utf-8")
    doc = json.loads(path.read_bytes())
    assert doc == archived["report"] and all(doc[k] == risk[k] for k in ("trace_id", "data_id", "source", "as_of", "features", "alert_level", "triggers", "evidence_ref"))
    level = "不可评估" if doc["alert_level"] is None else f'{doc["alert_level"]} 级'
    title = f'{doc["as_of"]} · 模拟场景 · {level}'
    triggers = "触发项：" + ("、".join(FEATURE_NAMES[k] for k in doc["triggers"]) or "无")
    assert all(item in md.splitlines() for item in [title, triggers, "## 模拟持仓及情景损益"])
    assert all(f'{FEATURE_NAMES[k]}：{display(f["value"])}，等级 {display(f["level"])}' in md for k, f in fs.items())
    try:
        save_report(req("report__save_report", {**args, "narrative": "另一份冲突说明"}))
    except GatewayError as exc:
        conflict = str(exc)
    else:
        raise AssertionError("同任务冲突归档未被拒绝")
    result = {"trace_id": trace, "data_id": ref, "as_of": snap["as_of"], "source": snap["source"],
              "row_count": len(snap["rows"]), "evidence_ref": risk["evidence_ref"],
              "identical_replay": True, "alert_level": risk["alert_level"], "triggers": risk["triggers"],
              "features": fs, "quality_flags": risk["quality_flags"], "baseline": risk["baseline"],
              "history_first": record["history_days"][0], "history_last": record["history_days"][-1],
              "history_count": len(record["history_ids"]), "last_historical_event": record["history_events"][-1],
              "history_refs_sha256": hashlib.sha256(canonical(record["history_ids"])).hexdigest(),
              "calibration": risk["calibration"], "rule_version": risk["rule_version"],
              "formula_checks": formulas, "case_status": status, "case_matches": matches,
              "report_json": archived["report_path"], "report_md": path.with_suffix(".md").relative_to(data_root()).as_posix(),
              "report_json_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
              "report_md_sha256": hashlib.sha256(path.with_suffix(".md").read_bytes()).hexdigest(),
              "report_markdown_grade_and_triggers": [title, triggers], "report_replay_equal": True,
              "report_conflict": conflict}
    if name == "left":
        result["holdings_comparison"] = check_holdings(snap, risk)
    return result


def main():
    refs = prepare_scenarios()
    package = Path(__file__).resolve().parents[2]
    sources = ["riskapp/simulation/scenarios.py", "riskapp/analysis/market_risk/assessment.py", "riskapp/integrations/mcp/business_tools.py",
               "riskapp/reports/archive.py", "tools/regression/check_t05.py"]
    source_digests = {p: hashlib.sha256((package / p).read_bytes()).hexdigest() for p in sources}
    version = hashlib.sha256(canonical(source_digests)).hexdigest()
    evidence = {"source_sha256": source_digests, "case_rule_control": check_case_rules(),
                "scenarios": {name: run_scenario(name, refs[name], version) for name in SCENARIOS}}
    destination = data_root() / "T05_实测摘要_v5.json"
    destination.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    for name, row in evidence["scenarios"].items():
        print(f'{name:12} level={row["alert_level"]} triggers={row["triggers"]} case={row["case_status"]} matched={len(row["case_matches"])}')
    print(destination)


if __name__ == "__main__":
    main()
