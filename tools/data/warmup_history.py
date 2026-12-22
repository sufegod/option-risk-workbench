"""为首个研究日及其 90 个案例候选日准备同源预热截面，保留旧版日历、价格及历史结果。"""
import csv
import json
import math
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from riskapp.market.coverage import CALENDAR_SOURCE, FIRST, LAST, FIELDS, study_dir, write_json
from riskapp.market.snapshots import list_snapshots, load_snapshot, trading_calendar
from riskapp.analysis.market_risk.assessment import HISTORY_DAYS
from riskapp.market.underlying import CLOSE_SOURCE, collect
from tools.regression.check_t08 import collect_days


def prepare(history_length):
    path = study_dir()
    previous = path.with_name("study")
    calendar = path / "expiry_calendar.json"
    legacy = previous / "expiry_calendar.json"
    if not calendar.exists():
        if legacy.exists():
            write_json(calendar, json.loads(legacy.read_bytes()))
        else:
            write_json(calendar, {"source": CALENDAR_SOURCE,
                                  "days": [d.isoformat() for d in trading_calendar()]})
    raw = json.loads(calendar.read_bytes())
    days = raw["days"]
    if (raw["source"] != CALENDAR_SOURCE or days != sorted(set(days)) or days[-1] < LAST):
        raise ValueError("交易日历覆盖、顺序或来源有误")
    warm = [d for d in days if d < FIRST][-history_length:]
    dates = [d for d in days if FIRST <= d <= LAST]
    if len(warm) != history_length:
        raise ValueError("预热日历缺失")
    if (previous / "calendar.json").exists() and dates != json.loads((previous / "calendar.json").read_bytes())["days"]:
        raise ValueError("新旧研究期日历不一致")
    write_json(path / "calendar.json", {"source": CALENDAR_SOURCE, "start": FIRST, "end": LAST, "days": dates})
    write_json(path / "history_calendar.json", {"source": CALENDAR_SOURCE, "days": warm + dates})
    prices_path = path / "预热收盘价_v1.csv"
    if not prices_path.exists():
        collect(first=date.fromisoformat(warm[0]), last=date.fromisoformat(warm[-1]), output=prices_path)
    with prices_path.open(encoding="utf-8", newline="") as stream:
        prices = {r["date"]: float(r["close"]) for r in csv.DictReader(stream)}
    if sorted(prices) != warm or any(not math.isfinite(p) or p <= 0 for p in prices.values()):
        raise ValueError("预热未复权价格与交易日历不符")
    error_path = path / "warmup_errors.json"
    selected = {r["as_of"]: r["data_id"] for r in list_snapshots(source="real") if r["as_of"] in warm}
    errors = json.loads(error_path.read_bytes()) if error_path.exists() else {}
    errors = {day: error for day, error in errors.items() if day not in selected}
    collect_days(warm, selected, errors, price_at=prices.get, log_name=error_path.name)
    contracts = 0
    providers = set()
    for day, key in sorted(selected.items()):
        snap = load_snapshot(key)
        assert snap["as_of"] == day and snap["source"] == "real" and snap["underlying"] == "510050"
        assert snap["spot"] == prices[day] and snap["spot_basis"] == CLOSE_SOURCE
        assert set(FIELDS) <= set(snap["quality"]["missing_counts"])
        assert all(row["trading_code"].startswith("510050") for row in snap["rows"])
        for k in FIELDS:
            assert sum(r[k] is None for r in snap["rows"]) == snap["quality"]["missing_counts"][k]
        contracts += len(snap["rows"])
        providers.add(snap["provider"])
    summary = {"start": warm[0], "end": warm[-1], "expected": len(warm),
               "covered": len(selected), "contracts": contracts, "sources": sorted(providers),
               "spot_source": CLOSE_SOURCE, "missing": sorted(set(warm) - set(selected))}
    write_json(path / "warmup.json", {**summary, "refs": dict(sorted(selected.items()))})
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    prepare(HISTORY_DAYS)
