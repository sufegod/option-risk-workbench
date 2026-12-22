"""离线重放当前规则，独立核对逐日分位、案例与研究统计。"""
import csv
import hashlib
import json
import sys
from bisect import bisect_left
from collections import Counter
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from riskapp.market.coverage import (FIRST, audit_coverage, coverage, feature_coverage, selected_refs,
                              study_days, study_dir, write_json, write_text)
from riskapp.market.snapshots import load_snapshot
from riskapp.analysis.market_risk.assessment import FEATURES, RULE_VERSION, _day, study_calendar, empty_day
from riskapp.reports.archive import FEATURE_NAMES
from tools.regression.check_t08 import evaluate_cases, verify_cases


def read(name):
    return json.loads((study_dir() / name).read_bytes())


def verify_percentiles(calendar, refs):
    """仅共用当日截面节点。用排序后二分定位重建全部分位、等级与并列触发。"""
    with (study_dir() / "features.csv").open(encoding="utf-8", newline="") as stream:
        by_day = {r["day"]: r for r in csv.DictReader(stream)}
    history, measures = [], {k: [] for k in (*FEATURES, "term_delta")}
    checks = 0
    histogram = Counter()
    for i, day in enumerate(calendar):
        current = _day(load_snapshot(refs[day])) if day in refs else empty_day(day)
        previous = history[-1] if history else None
        nodes = []
        for key, (value, _) in current["grid"].items():
            series = [s["grid"][key][0] for s in history[-60:] if key in s["grid"]]
            if len(series) < 40:
                continue
            mid = median(series)
            mad = median([abs(mid - x) for x in series])
            if mad:
                nodes.append(abs(value - mid) / (1.4826 * mad))

        def change(name):
            if previous and previous[name] is not None and current[name] is not None:
                return abs(current[name] - previous[name])
            return None

        values = {"iv_deviation": max(nodes, default=None), "rr25_change": change("rr"),
                  "term_spread": current["spread"], "term_delta": change("spread"),
                  "curvature": current["curvature"]["value"],
                  "concentration": current["concentration"]["value"]}
        if day >= FIRST:
            row = by_day[day]
            assert row["data_id"] == refs.get(day, "")
            assert row["window_start"] == calendar[i - 500] and row["window_end"] == calendar[i - 1]
            assert row["window_days"] == "500" and row["iv_start"] == calendar[i - 60]
            scores = {}
            counts = {}
            for k, v in values.items():
                sorted_values = sorted(x for x in measures[k][-500:] if x is not None)
                n = counts[k] = len(sorted_values)
                score = None if v is None or n < 250 else bisect_left(sorted_values, v) / n
                if k == "term_spread" and score is not None and v <= 0:
                    score = 0.
                scores[k] = score
            delta = scores.pop("term_delta")
            if delta is not None and (scores["term_spread"] is None or scores["term_spread"] < delta):
                scores["term_spread"] = delta
                counts["term_spread"] = counts["term_delta"]
            levels = {}
            for k, p in scores.items():
                expected = None if p is None else 3 if p >= .99 else 2 if p >= .95 else 1 if p >= .90 else 0
                levels[k] = expected
                assert row[k+"_rank"] == ("" if p is None else str(p)), (day, k, row[k+"_rank"], p)
                assert row[k+"_level"] == ("" if expected is None else str(expected)), (day, k)
                assert int(row[k+"_count"]) == counts[k], (day, k, "有效数不符")
                checks += 1
            valid = [v for v in levels.values() if v is not None]
            grade = max(valid, default=None)
            assert int(row["valid_indicator_count"]) == len(valid)
            assert int(row["valid_iv_nodes"]) == len(nodes)
            missing = json.loads(row["missing_indicators"])
            assert [issue["name"] for issue in missing] == [k for k, v in levels.items() if v is None]
            assert all(issue["code"] and issue["reason"] for issue in missing)
            histogram[str(grade)] += 1
            expected_triggers = [k for k in FEATURES if grade and levels[k] == grade]
            assert row["level"] == ("" if grade is None else str(grade)) and row["triggers"] == ",".join(expected_triggers)
        for k, v in values.items():
            measures[k].append(v)
        history.append(current)
    assert read("features.json")["grades"] == {g: histogram[g] for g in ("0", "1", "2", "3", "None")}
    return checks


def analysis_notes(summary, old, new):
    warm = read("warmup.json")
    notes = ["# 50ETF 期权预警全样本复核", "",
             f"研究期为 2022 年 1 月至 2026 年 11 月，共 {summary['expected_days']:,} 个交易日。"
             f"其中 {summary['rated_days']:,} 日有正式等级，{summary['unrated_days']} 日证据不足。"
             f"可评级日中 {summary['alert_days']} 日触发预警，占 {summary['alerts_per_rated']:.2%}。", "",
             f"规则版本为 `{RULE_VERSION}`。预热期为 {warm['start']} 至 {warm['end']}，"
             f"使用 {warm['covered']}/{warm['expected']} 个交易日、{warm['contracts']:,} 条同源 50ETF 期权合约记录。"
             "预热数据仅供节点基线、历史分位和90个交易日的案例检索使用，未计入研究期统计。", "",
             "## 综合预警等级", "", "| 等级 | 交易日 | 占研究期比重 |", "|---|---:|---:|"]
    for k, n in summary["grades"].items():
        label = "不可评级" if k == "None" else f"{k} 级"
        notes.append(f"| {label} | {n} | {summary['share_all'][k]:.2%} |")
    notes.extend(["", "其中" + "、".join(f"{n} 日有 {k} 项可定级"
                  for k, n in sorted(summary["valid_indicator_days"].items(), reverse=True))
                  + "。缺项不计零，缺项日的结论仅覆盖可定级指标。逐日分级表保留原因和有效指标数。"])
    longest = [r for r in read("alert_runs.json") if r["days"] == summary["longest_alert_run"]]
    notes.extend(["", f"全期预警共 {summary['alert_run_count']} 段，最长连续 {summary['longest_alert_run']} 个交易日"
                  + "，对应" + "、".join(f" {r['start']} 至 {r['end']}" for r in longest)
                  + "。0 级及不可评级日均中断连续预警。", "",
                  "## 预警触发项", "", "| 指标 | 参与触发天数 | 占预警日比重 |", "|---|---:|---:|"])
    for k, n in summary["trigger_days"].items():
        notes.append(f"| {FEATURE_NAMES[k]} | {n} | {summary['trigger_share_of_alerts'][k]:.2%} |")
    notes.extend(["", f"其中 {summary['multiple_days']} 日存在并列触发，表中占比可合计超过 100%。", "",
                  "## 原案例重评与展示日期", "", "| 原日期 | 原主因 | 新等级 | 新触发项 | 展示日期 | 展示日等级 |",
                  "|---|---|---:|---|---|---:|"])
    for before, after in zip(old, new):
        grade = before["alert_level"]
        notes.append(f"| {before['as_of']} | {FEATURE_NAMES[before['indicator']]} | "
                     f"{grade if grade is not None else '不可评级'} | "
                     f"{'、'.join(FEATURE_NAMES[x] for x in before['triggers']) or '无'} | "
                     f"{after['as_of']} | {after['alert_level']} |")
    notes.extend(["", "原主因仍参与正式触发时保留原案例。否则在两例之后选择首个同主因的 3 级交易日，两个样本不重复。", ""])
    for case in new:
        detail = case["indicator_detail"]
        basis = detail.get("ranking_basis")
        label = {"rr25_change": "30 天 RR25 日变化", "term_spread": "30 天减 60 天平值 IV 利差"}.get(case["indicator"])
        value = detail["value"]
        if basis == "change":
            label += "的日变化"
            value = detail["change"]
        base = case["baseline"]
        notes.extend([f"### {case['as_of']}　{FEATURE_NAMES[case['indicator']]}", "",
                      f"{label}为 {100*value:+.5f} 个 IV 百分点。定级序列历史分位为 {detail['percentile']:.2%}。"
                      f"此前 500 个交易日为 {base['start']} 至 {base['end']}，有效观测 {detail['baseline_count']} 个。"
                      f"当日触发项为{'、'.join(FEATURE_NAMES[x] for x in case['triggers'])}。", ""])
    notes.extend(["## 计算与证据", "",
                  "- 各节点使用此前 60 个交易日内的有效观测计算中位数及 MAD，少于 40 个或 MAD 为零时排除该节点。保留绝对稳健 Z 值最大的节点。",
                  "- 分位仅比较此前完整 500 个交易日，每个定级序列至少 250 个有效值，分子仅计严格小于当前强度的历史值。期限结构选倒挂与利差日变化两者中较高的有效分位。",
                  "- 在可定级指标中取最高等级。仅当全部无法定级时留空。90%、95%、99% 是单项分级阈值。综合 3 级的实际频率受多项指标共同影响，不能直接按 1% 推算。",
                  "- 数据来源为 AKShare 上交所合约风险截面、腾讯未复权标的收盘价和新浪交易日历。Gamma/Vega 集中度反映标准合约敏感度分布，不代表实际市场持仓。",
                  "- [逐日分级](features.csv) · [统计与质量标记](features.json) · [连续预警区间](alert_runs.json) · [原样本重评](original_cases.json) · [展示案例](cases.json) · [复核记录](audit.json)", ""])
    write_text(study_dir() / "全样本风险复盘_v2.md", "\n".join(notes))


def main():
    days, calendar = study_days(), study_calendar()
    refs = selected_refs(include_warmup=True)
    assert list(calendar[-len(days):]) == days and len(calendar) - len(days) == 650
    assert read("warmup.json")["refs"] == {d: key for d, key in refs.items() if d < FIRST}
    coverage(days, refs, {})
    count = audit_coverage()
    summary = feature_coverage(days, refs)
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    old, new = evaluate_cases(refs)
    verify_cases()
    with (study_dir() / "features.csv").open(encoding="utf-8", newline="") as f:
        by_day = {r["day"]: r for r in csv.DictReader(f)}
    for case in [*old, *new]:
        r = by_day[case["as_of"]]
        assert r["level"] == ("" if case["alert_level"] is None else str(case["alert_level"]))
        assert r["triggers"] == ",".join(case["triggers"])
        assert len(case["baseline_observations"]) == 500
        assert all(s["as_of"] < case["as_of"] for s in case["history_inputs"])
    checked = verify_percentiles(calendar, refs)
    files = ["features.csv", "features.json", "warmup.json", "history_calendar.json", "coverage.csv",
             "original_cases.json", "cases.json", "alert_runs.json"]
    audit = {"rule_version": RULE_VERSION, "days": len(days), "contracts": count["contracts"],
             "day_feature_checks": checked, "frozen_replays": 4,
             "sha256": {f: hashlib.sha256((study_dir() / f).read_bytes()).hexdigest() for f in files}}
    write_json(study_dir() / "audit.json", audit)
    analysis_notes(summary, old, new)
    print(json.dumps(audit, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
