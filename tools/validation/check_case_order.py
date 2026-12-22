"""用受控的双指标输入复现案例并列排序，运行 python -m tools.validation.check_case_order。"""
import json
from datetime import date, timedelta

from riskapp.reports.archive import similar_cases


def check_case_order():
    iv, term = "iv_deviation", "term_spread"
    directions = {iv: "above_median", term: "slope_rise"}

    def event(day, ranks):
        level = {0.90: 1, 0.95: 2, 1.00: 3}
        features = {name: {"direction": directions[name], "value": 2.0, "percentile": p, "location": "30D"}
                    for name, p in ranks.items()}
        return {"as_of": day, "data_id": f"fixture-{day}", "alert_level": max(level[p] for p in ranks.values()),
                "triggers": list(ranks), "features": features, "source": "simulated"}

    risk = event("2026-11-13", {term: .95, iv: .95})
    inputs = [event("2026-09-10", {term: .90}), event("2026-09-22", {iv: .90}),
              event("2026-10-09", {term: 1.00}), event("2026-10-12", {term: .90}),
              event("2026-10-20", {term: 1.00, iv: 1.00})]
    start = date.fromisoformat(inputs[0]["as_of"])
    # 受控样本用工作日作为日历，覆盖周五 10-09 和下周一 10-12。
    dates = [start + timedelta(days=i) for i in range((date.fromisoformat(risk["as_of"]) - start).days)]
    days = [day.isoformat() for day in dates if day.weekday() < 5]
    matches = similar_cases(risk, inputs, days)
    evidence = [{k: row[k] for k in ("as_of", "indicator", "distance", "start", "end")} for row in matches]
    assert [(row["as_of"], row["indicator"]) for row in matches] == [
        ("2026-10-20", iv), ("2026-10-12", term), ("2026-09-22", iv)]
    assert all(row["distance"] == .05 for row in matches)
    assert (matches[1]["start"], matches[1]["end"]) == ("2026-10-09", "2026-10-12")
    assert matches == similar_cases({**risk, "triggers": [iv, term]}, inputs[::-1], days[::-1])
    history_summary = [{"date": row["as_of"], "percentiles": {
        name: feature["percentile"] for name, feature in row["features"].items()}} for row in inputs]
    return {"reference": {"as_of": risk["as_of"], "percentiles": {iv: .95, term: .95}},
            "history": history_summary, "matches": evidence, "same_after_reordering": True}


if __name__ == "__main__":
    print(json.dumps(check_case_order(), ensure_ascii=False, indent=2))
