"""离线复用 V4 冻结行情，生成 V5 研究结果及真实案例库，逐行核对口径变更。"""
from collections import Counter
import csv
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from riskapp.analysis.cases.index import INDEX_FILENAME, browse
from riskapp.market.coverage import FIRST, LAST, study_dir, write_json
from riskapp.analysis.market_risk.assessment import FEATURES, RULE_VERSION
from tools.data import build_case_index as build_m11_cases
from tools.regression import check_m07


def _rows(folder):
    with (folder / "features.csv").open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def main():
    current = study_dir()
    old = current.with_name("study_v4")
    current.mkdir(parents=True, exist_ok=True)
    for file in ("calendar.json", "history_calendar.json", "warmup.json", "expiry_calendar.json"):
        frozen = (old / file).read_bytes()
        target = current / file
        if not target.exists():
            with target.open("xb") as f:
                f.write(frozen)
        if target.read_bytes() != frozen:
            raise ValueError(f"原始冻结输入不符，停止重算。{file}")
    check_m07.main()
    checks, recovered, examples = 0, Counter(), {}
    for original, row in zip(_rows(old), _rows(current), strict=True):
        for k, v in original.items():
            if k not in ("level", "triggers"):
                assert row[k] == v, (row["day"], k)
        if original["level"]:
            assert row["level"] == original["level"] and row["triggers"] == original["triggers"]
        elif row["level"]:
            recovered[row["level"]] += 1
        if row["day"] in ("2025-11-28", "2026-11-23"):
            examples[row["day"]] = {"level": row["level"], "triggers": row["triggers"],
                                    "valid_indicator_count": int(row["valid_indicator_count"]),
                                    "valid_iv_nodes": int(row["valid_iv_nodes"]),
                                    "missing_indicators": json.loads(row["missing_indicators"])}
        checks += len(FEATURES)
    build_m11_cases.main()
    events = browse(start=FIRST, end=LAST, indicator=None, level=None, direction=None, offset=0, limit=10000)
    items = events["items"]
    index_path = current / INDEX_FILENAME
    assert items == json.loads(index_path.read_bytes())["items"]
    assert len({r["as_of"] for r in items}) == check_m07.read("features.json")["alert_days"]
    output = {"rule_version": RULE_VERSION, "same_indicator_checks": checks,
              "newly_rated": dict(recovered), "new_alert_days": sum(v for k, v in recovered.items() if k != "0"),
              "case_rows": events["total"], "index_sha256": hashlib.sha256(index_path.read_bytes()).hexdigest(),
              "examples": examples}
    write_json(current / "M15_复核_v2.json", output)
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
