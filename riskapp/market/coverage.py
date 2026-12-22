"""整理真实日截面的研究样本，每个应有交易日只选取一个版本。"""
import csv
import io
import json
import os
import tempfile
from collections import Counter, deque
from pathlib import Path

from riskapp import paths
from riskapp.market.snapshots import list_snapshots, load_snapshot, trading_calendar

FIRST, LAST = "2022-01-01", "2026-11-30"
FIELDS = ("iv", "delta", "gamma", "vega", "theta", "rho", "expiry", "strike",
          "multiplier", "open_interest")
CALENDAR_SOURCE = "AKShare calendar_trade_date_hist_sina"


def study_dir() -> Path:
    return paths.data_dir() / "study_v5"


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                     newline="", delete=False) as temp:
        temp.write(content)
    try:
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def write_json(path: Path, value) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def study_days() -> list[str]:
    path = study_dir() / "calendar.json"
    if not path.exists():
        days = [d.isoformat() for d in trading_calendar() if FIRST <= d.isoformat() <= LAST]
        if not days:
            raise ValueError("交易日历未返回研究期间的数据")
        write_json(path, {"source": CALENDAR_SOURCE, "start": FIRST, "end": LAST, "days": days})
    saved = json.loads(path.read_bytes())
    days = saved["days"]
    if (saved["source"] != CALENDAR_SOURCE or (saved["start"], saved["end"]) != (FIRST, LAST)
            or not days or days != sorted(set(days)) or any(not FIRST <= d <= LAST for d in days)):
        raise ValueError("项目交易日历口径或日期序列异常")
    return days


def selected_refs(*, include_warmup=False) -> dict[str, str]:
    # 索引按保存时间排序。早期试采版本未记录 Theta/Rho 缺失计数，不能参加全期统计。
    result = {}
    first = FIRST
    if include_warmup:
        from riskapp.analysis.market_risk.assessment import study_calendar
        calendar = study_calendar()
        if not calendar or [d for d in calendar if FIRST <= d <= LAST] != study_days():
            raise ValueError("预热与研究期日历不一致，先执行 tools/data/warmup_history.py")
        first = calendar[0]
    for info in reversed(list_snapshots(source="real")):
        day = info["as_of"]
        if first <= day <= LAST and day not in result:
            snapshot = load_snapshot(info["data_id"])
            if set(FIELDS) <= set(snapshot["quality"]["missing_counts"]):
                result[day] = info["data_id"]
    return result


def coverage(days: list[str], selected: dict[str, str], errors: dict[str, str]) -> dict:
    rows, totals, years = [], Counter(), {}
    for day in days:
        year = years.setdefault(day[:4], {"expected": 0, "covered": 0, "contracts": 0})
        year["expected"] += 1
        row = {"day": day, "data_id": selected.get(day), "status": "missing",
               "error": errors.get(day, "无可用快照或已归档的请求结果，待补采")}
        if day in selected:
            s = load_snapshot(selected[day])
            assert s["as_of"] == day and s["source"] == "real"
            n = len(s["rows"])
            row.update(status="covered", error="", contracts=n, spot=s["spot"],
                       iv_nonpositive=s["quality"]["iv_nonpositive_count"])
            year["covered"] += 1
            year["contracts"] += n
            totals["contracts"] += n
            totals["iv_nonpositive"] += row["iv_nonpositive"]
            totals["spot_days"] += s["spot"] is not None
            for field in FIELDS:
                count = sum(r[field] is not None for r in s["rows"])
                if n - count != s["quality"]["missing_counts"][field]:
                    raise ValueError(f"{day} {field} 正文与质量元数据不一致")
                row[field + "_valid"] = count
                totals[field] += count
                year[field + "_valid"] = year.get(field + "_valid", 0) + count
        rows.append(row)
    columns = ["day", "data_id", "status", "error", "contracts", "spot", "iv_nonpositive",
               *(k + "_valid" for k in FIELDS)]
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)
    write_text(study_dir() / "coverage.csv", buf.getvalue())
    covered = sum(row["status"] == "covered" for row in rows)
    n = totals["contracts"]
    result = {
        "start": FIRST, "end": LAST, "calendar_source": CALENDAR_SOURCE,
        "expected_days": len(days), "covered_days": covered,
        "missing_days": [row["day"] for row in rows if row["status"] == "missing"],
        "missing_day_causes": dict(Counter((row["error"].split(":", 1)[0] if row["day"] in errors
                                            else "尚无请求结果") for row in rows if row["status"] == "missing")),
        "contracts": n, "by_year": years, "spot_available_days": totals["spot_days"],
        "spot_missing_days": len(days) - totals["spot_days"],
        "invalid_nonpositive_iv": totals["iv_nonpositive"],
        "fields": {field: {"valid": totals[field], "missing": n - totals[field]} for field in FIELDS},
    }
    write_json(study_dir() / "coverage.json", result)
    return result


def audit_coverage() -> dict:
    """独立对齐逐日清单、交易日历、合约数和缺失统计。"""
    directory = study_dir()
    with (directory / "coverage.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    summary = json.loads((directory / "coverage.json").read_bytes())
    days = study_days()
    verified = [row for row in rows if row["status"] == "covered"]
    missing = [row for row in rows if row["status"] == "missing"]
    if (len(verified) + len(missing) != len(days) or [r["day"] for r in rows] != days
            or summary["missing_days"] != [r["day"] for r in missing]
            or summary["expected_days"] != len(days) or summary["covered_days"] != len(verified)):
        raise ValueError("逐日核对的日期或覆盖状态不符")
    ids = [r["data_id"] for r in verified]
    if len(set(ids)) != len(ids):
        raise ValueError("多个日期引用了同一快照")
    total = sum(int(r["contracts"]) for r in verified)
    if total != summary["contracts"]:
        raise ValueError("合约记录数不符")
    for field in FIELDS:
        n = sum(int(r[field + "_valid"]) for r in verified)
        if summary["fields"][field] != {"valid": n, "missing": total - n}:
            raise ValueError(f"{field} 逐日可用数与汇总不符")
    return {k: v for k, v in summary.items() if k != "missing_days"}


def risk_statistics(events):
    """预警按综合等级>0计算。触发指标占比以预警日为分母，存在并列，合计可超过100%。"""
    from riskapp.analysis.market_risk.assessment import FEATURES

    total = len(events)
    grade = Counter("None" if e["alert_level"] is None else str(e["alert_level"]) for e in events)
    rated = total - grade["None"]
    alerts = rated - grade["0"]
    triggers, ties, runs = Counter(), Counter(), []
    ongoing = None
    for event in events:
        if event["alert_level"]:
            triggers.update(event["triggers"])
            if len(event["triggers"]) > 1:
                ties.update(["+".join(event["triggers"])])
            if ongoing is None:
                ongoing = {"start": event["as_of"], "days": 0}
                runs.append(ongoing)
            ongoing.update(end=event["as_of"], days=ongoing["days"] + 1)
        else:
            ongoing = None
    return {
        "expected_days": total, "rated_days": rated, "unrated_days": grade["None"],
        "grades": {g: grade[g] for g in ("0", "1", "2", "3", "None")},
        "share_all": {g: grade[g] / total if total else None for g in ("0", "1", "2", "3", "None")},
        "alert_days": alerts, "alerts_per_rated": alerts / rated if rated else None,
        "trigger_days": {name: triggers[name] for name in FEATURES},
        "trigger_share_of_alerts": {name: triggers[name] / alerts if alerts else None for name in FEATURES},
        "multiple_days": sum(ties.values()), "joint_triggers": dict(ties),
        "alert_run_count": len(runs), "run_length_counts": dict(Counter(str(r["days"]) for r in runs)),
        "longest_alert_run": max((r["days"] for r in runs), default=0),
        "alert_runs": runs,
    }


def feature_coverage(days, selected):
    """逐日使用分级引擎同一评分函数，按日期顺序推进窗口，不读取未来截面。"""
    from riskapp.analysis.market_risk.assessment import (FEATURES, HISTORY_DAYS, IV_MIN_OBS, IV_WINDOW, MIN_OBS, RULE_VERSION,
                               WINDOW, _day, _score, study_calendar, empty_day)
    previous, events = deque(maxlen=WINDOW), deque(maxlen=WINDOW)
    calendar = study_calendar()
    if not days or days != [d for d in calendar if FIRST <= d <= LAST]:
        raise ValueError("研究期与预热日历不一致，先执行 tools/data/warmup_history.py")
    warmup = [d for d in calendar if d < FIRST][-HISTORY_DAYS:]
    study_events, flags = [], Counter()
    value_counts, rank_counts = Counter(), Counter()
    sample_counts, valid_counts, reasons = Counter(), Counter(), Counter()
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(["day", "data_id", "level", "triggers", "flags", "standard", "used", "adjusted_excluded",
                     "expiry_day_included", *[f + "_level" for f in FEATURES],
                     "window_start", "window_end", "window_days", "iv_start", "iv_days",
                     *[f + "_count" for f in FEATURES], *[f + "_rank" for f in FEATURES],
                     "term_basis", "term_inversion_count", "term_change_count", "valid_indicator_count",
                     "missing_indicators", "valid_iv_nodes"])
    for day in [*warmup, *days]:
        if day in selected:
            snap = load_snapshot(selected[day])
            if snap["as_of"] != day or snap["source"] != "real" or snap["underlying"] != "510050":
                raise ValueError("研究快照来源或日期错误")
            today = _day(snap)
        else:
            today = empty_day(day)
        event = _score(today, list(previous), list(events))
        previous.append(today)
        events.append(event)
        if day < FIRST:
            continue
        study_events.append({k: event[k] for k in ("as_of", "alert_level", "triggers")})
        if day not in selected:
            event["quality_flags"] = ["missing_snapshot"]
        feats = event["features"]
        flags.update(event["quality_flags"])
        valid_counts[str(event["valid_indicator_count"])] += 1
        reasons.update(f"{i['name']}.{i['code']}" for i in event["missing_indicators"])
        for f in FEATURES:
            value_counts[f] += feats[f]["value"] is not None
            rank_counts[f] += feats[f]["level"] is not None
        counts = feats["concentration"].get("coverage", {})
        sample_counts.update({k: v for k, v in counts.items() if isinstance(v, int)})
        base, term = event["baseline"], feats["term_spread"]
        writer.writerow([day, selected.get(day), event["alert_level"], ",".join(event["triggers"]),
                         ",".join(event["quality_flags"]), counts.get("standard"), counts.get("valid_standard"),
                         counts.get("adjusted_excluded"), counts.get("expiry_day_included"),
                         *[feats[f]["level"] for f in FEATURES], base["start"], base["end"], base["count"],
                         base["iv_start"], base["iv_count"], *[feats[f]["baseline_count"] for f in FEATURES],
                         *[feats[f]["percentile"] for f in FEATURES], term.get("ranking_basis"),
                         term.get("inversion_baseline_count"), term.get("change_baseline_count"),
                         event["valid_indicator_count"],
                         json.dumps(event["missing_indicators"], ensure_ascii=False, separators=(",", ":")),
                         feats["iv_deviation"]["valid_grid_nodes"]])
    stats = risk_statistics(study_events)
    runs = stats.pop("alert_runs")
    summary = {"rule_version": RULE_VERSION, **stats,
               "warmup": {"expected": len(warmup), "covered": sum(d in selected for d in warmup)},
               "calibration": {"iv_window": IV_WINDOW, "iv_min_obs": IV_MIN_OBS,
                               "window": WINDOW, "min_obs": MIN_OBS},
               "valid_indicator_days": dict(valid_counts), "missing_primary_reason_days": dict(reasons),
               "quality_flag_days": dict(flags), "feature_value_days": dict(value_counts),
               "feature_graded_days": dict(rank_counts), "concentration_sample": dict(sample_counts)}
    write_json(study_dir() / "alert_runs.json", runs)
    write_text(study_dir() / "features.csv", out.getvalue())
    write_json(study_dir() / "features.json", summary)
    return summary


def replay_case(day: str, indicator: str, selected: dict[str, str], days: list[str]) -> dict:
    from riskapp.analysis.market_risk.assessment import HISTORY_DAYS, assess

    i = days.index(day)
    # 固定原始输入，按真实交易日截断。输出携带预热历史与最终滚动基线的引用。
    history_days = days[max(0, i - HISTORY_DAYS):i]
    absent = [d for d in history_days if d not in selected]
    snapshot = load_snapshot(selected[day])
    history = [load_snapshot(selected[d]) for d in history_days if d in selected]
    report = assess(snapshot, history, include_observations=True)
    feature = report["features"][indicator]
    location = feature["location"] or {}
    ids = sorted({cid for key in ("contracts", "call_contracts", "put_contracts")
                  for cid in location.get(key, [])})
    fields = ("contract_id", "trading_code", "side", "expiry", "strike", "iv", "delta", "open_interest")
    contracts = [{k: r[k] for k in fields} for r in snapshot["rows"] if r["contract_id"] in ids]
    if len(contracts) != len(ids):
        raise ValueError(f"{day} 指标关联的合约不在分析日快照中")
    base = report["baseline"]
    baseline = [d for d in history_days if base["start"] and base["start"] <= d <= base["end"]]
    if len(baseline) != base["count"] or any(s["as_of"] >= day for s in history):
        raise ValueError(f"{day} 基线与分级引擎不一致")
    observations = []
    previous = None
    for event in report["_baseline_events"]:
        if base["start"] and base["start"] <= event["as_of"] <= base["end"]:
            observed = event["features"][indicator]
            observations.append({k: event[k] for k in ("as_of", "data_id")} |
                                {"value": observed["value"], "change": observed.get("change")})
            if event["as_of"] == (location.get("previous_day") or feature.get("previous_day")):
                previous = {k: event[k] for k in ("as_of", "data_id")} | {"feature": observed}
    trigger_contracts = {}
    for trigger in report["triggers"]:
        loc = report["features"][trigger]["location"] or {}
        linked = {cid for k in ("contracts", "call_contracts", "put_contracts") for cid in loc.get(k, [])}
        entries = [{k: r[k] for k in (*fields, "version", "gamma", "vega")}
                   for r in snapshot["rows"] if r["contract_id"] in linked]
        if len(entries) != len(linked):
            raise ValueError(f"{day} {trigger} 存在失配合约")
        trigger_contracts[trigger] = entries
    concentration_history = [{"as_of": e["as_of"], "data_id": e["data_id"],
                              "value": e["features"]["concentration"]["value"]}
                             for e in report["_baseline_events"]
                             if base["start"] and base["start"] <= e["as_of"] <= base["end"]]
    return {
        "as_of": day, "data_id": snapshot["data_id"], "source": snapshot["source"],
        "spot": snapshot["spot"], "rule_version": report["rule_version"],
        "indicator": indicator, "indicator_detail": feature, "related_contracts": contracts,
        "trigger_contracts": trigger_contracts, "concentration_history": concentration_history,
        "features": report["features"], "alert_level": report["alert_level"],
        "triggers": report["triggers"], "quality_flags": report["quality_flags"],
        "valid_indicator_count": report["valid_indicator_count"], "missing_indicators": report["missing_indicators"],
        "formal_event": bool(report["alert_level"] and indicator in report["triggers"]),
        "open_interest_valid": sum(r["open_interest"] is not None for r in snapshot["rows"]),
        "contracts_total": len(snapshot["rows"]), "calibration": report["calibration"],
        "baseline": base, "baseline_observations": observations, "previous_observation": previous,
        "missing_history_days": absent,
        "history_inputs": [{k: s[k] for k in ("as_of", "data_id")} for s in history],
    }
