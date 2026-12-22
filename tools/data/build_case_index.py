"""核对主动检索与已冻结全样本的日期、等级、主因、分位，生成不含模拟行情的只读加速索引。"""
from collections import Counter
import csv
import hashlib
import json
import math

from riskapp.analysis.cases.index import DIRECTIONS, INDEX_FILENAME, build, index_key, real_refs
from riskapp.market.coverage import study_dir
from riskapp.analysis.market_risk.assessment import RULE_VERSION, available_calendar
from riskapp.reports.archive import canonical


def main():
    calendar, refs = available_calendar(), real_refs()
    items = build(calendar, refs)
    folder = study_dir()
    with (folder / "features.csv").open(encoding="utf-8-sig", newline="") as f:
        expected = {(r["day"], i): r for r in csv.DictReader(f)
                    for i in r["triggers"].split(",") if i}
    assert len(items) == len(expected) > 0
    assert {(i["as_of"], i["indicator"]) for i in items} == expected.keys()
    for item in items:
        row = expected[item["as_of"], item["indicator"]]
        assert item["data_id"] == row["data_id"] and item["data_id"].startswith("mkt-real-")
        assert item["level"] == int(row["level"]) and item["direction"] in DIRECTIONS
        assert item["valid_indicator_count"] == int(row["valid_indicator_count"])
        assert item["missing_indicators"] == json.loads(row["missing_indicators"])
        assert math.isclose(item["percentile"], float(row[item["indicator"] + "_rank"]), abs_tol=1e-12)
    payload = canonical({"key": index_key(calendar, refs), "rule_version": RULE_VERSION,
                         "digest": hashlib.sha256(canonical(items)).hexdigest(), "items": items})
    output = folder / INDEX_FILENAME
    if not output.exists():
        with output.open("xb") as f:
            f.write(payload)
    elif output.read_bytes() != payload:
        print("保留上一份索引。服务将按新行情在内存重建。")
    print("核验通过，真实预警日", len({r["as_of"] for r in items}), "触发记录", len(items),
          dict(Counter(i["indicator"] for i in items)), hashlib.sha256(payload).hexdigest())


if __name__ == "__main__":
    main()
