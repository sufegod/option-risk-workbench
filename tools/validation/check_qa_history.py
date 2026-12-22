"""Q09 独立对照。先从合约报价插值和逐日分级表生成清单，随后才调用待测程序。"""
import csv
import json
from collections import defaultdict
from datetime import date
from itertools import count
from statistics import median

from riskapp.market.snapshots import load_snapshot
from riskapp.reports.archive import data_root

REFERENCE = "d3075056475631a89b044a3d4c2b4a2e2a032b90f0fb894992d5b358f0eb8f3f"
QUESTIONS = [
    "过去一年有多少天出现类似 RR25 下跌？合并连续日期后有几次？其中多少天期限结构也预警？",
    "过去一年 RR25 和期限结构同时预警有几天？",
]


def _interpolate(points, target, max_gap):
    # 独立找目标两侧最近的有效报价，不调用生产引擎的节点或日变化函数。
    low = max((x for x in points if x <= target), default=None)
    high = min((x for x in points if x >= target), default=None)
    if low is None or high is None or high - low > max_gap:
        return None
    if low == high:
        return median(points[low])
    w = (target - low) / (high - low)
    return median(points[low]) * (1 - w) + median(points[high]) * w


def _rr(ref):
    snapshot = load_snapshot(ref)
    day = date.fromisoformat(snapshot["as_of"])
    quotes = defaultdict(lambda: defaultdict(list))
    for row in snapshot["rows"]:
        if not row.get("expiry") or not row.get("strike") or not row.get("iv") or row["iv"] <= 0:
            continue
        days = (date.fromisoformat(row["expiry"]) - day).days
        delta = row.get("delta")
        if days > 0 and delta and 0 < delta * (1 if row["side"] == "C" else -1) <= 1:
            quotes[row["side"], days][delta].append(row["iv"])
    wings = []
    for side, target in (("C", .25), ("P", -.25)):
        nodes = {}
        for (cp, days), curve in quotes.items():
            if cp == side and (iv := _interpolate(curve, target, .35)) is not None:
                nodes[days] = [iv]
        wing = _interpolate(nodes, 30, 135)
        if wing is None:
            return None
        wings.append(wing)
    return wings[0] - wings[1]


def independent(report):
    folder = data_root() / "study_v5"
    dates = json.loads((folder / "calendar.json").read_bytes())["days"]
    with (folder / "features.csv").open(encoding="utf-8-sig", newline="") as stream:
        features = {r["day"]: r for r in csv.DictReader(stream)}
    day = report["as_of"]
    start = date.fromisoformat(day)
    start = start.replace(year=start.year - 1).isoformat()
    interval = [d for d in dates if start <= d < day]
    before = dates[dates.index(interval[0]) - 1]
    levels = {d: _rr(features[d]["data_id"]) for d in [before, *interval, day]}
    threshold = levels[day] - levels[interval[-1]]
    if threshold != report["features"]["rr25_change"]["value"] or threshold >= 0:
        raise AssertionError("参考报告日变化与独立对照不一致")
    rows = []
    previous_hit = False
    for previous, d in zip([before, *interval], interval):
        rr = None if None in (levels[previous], levels[d]) else levels[d] - levels[previous]
        rr_grade = features[d]["rr25_change_level"]
        term_grade = features[d]["term_spread_level"]
        a, b = int(rr_grade) if rr_grade else None, int(term_grade) if term_grade else None
        hit = None if rr is None else rr <= threshold
        joint = None if a is None or b is None else a >= 1 and b >= 1
        rows.append({"交易日": d, "RR25原值": levels[d], "有符号日变化": rr,
                     "RR25等级": a, "期限结构等级": b, "类似下跌": hit,
                     "连续事件起点": hit and not previous_hit, "联合预警": joint,
                     "类似下跌日是否联合预警": joint if hit else None})
        previous_hit = hit
    return rows


def compare(report, rows):
    from riskapp.qa.calculations.history import history_plan, history_stats

    checks = []
    for q in QUESTIONS:
        params = history_plan(q, "", [], report)
        result = history_stats(report, params)
        days = result.pop("daily")
        if len(rows) != len(days):
            raise AssertionError("独立清单与统计结果日数不同")
        for row, actual in zip(rows, days):
            expected = [row[k] for k in ("交易日", "有符号日变化", "RR25等级", "期限结构等级")]
            if actual != expected:
                raise AssertionError(f"逐日核对不符，独立值 {expected}，工具值 {actual}")
            row.update(工具日变化=actual[1], 工具RR25等级=actual[2], 工具期限结构等级=actual[3], 逐项相同=True)
        similar = params["operation"] == "similar"
        field = "类似下跌" if similar else "联合预警"
        matches = [row["交易日"] for row in rows if row[field]]
        valid = sum(row[field] is not None for row in rows)
        expected = {"有效日": valid, "缺失日": len(rows) - valid, "命中日数": len(matches),
                    "命中日期": "、".join(matches)}
        if similar:
            expected["合并事件数"] = sum(bool(row["连续事件起点"]) for row in rows)
            expected["命中日中分级缺失"] = sum(
                row["类似下跌日是否联合预警"] is None for row in rows if row["类似下跌"])
        if not expected.items() <= result["facts"].items():
            raise AssertionError(f"汇总核对不符，独立值 {expected}，工具值 {result['facts']}")
        checks.append({"question": q, "params": params, "independent": expected, "result": result})
    return checks


def main():
    path = data_root() / "reports" / REFERENCE / "report.json"
    report = json.loads(path.read_bytes())
    rows = independent(report)
    for version in count(1):
        output = data_root() / "checks" / f"qa_history_v{version}"
        try:
            output.mkdir(parents=True)
            break
        except FileExistsError:
            continue

    def save(name):
        with (output / name).open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    save("逐日独立清单_v1.csv")
    checks = compare(report, rows)
    save("逐日比对_v1.csv")
    record = {"reference": REFERENCE, "as_of": report["as_of"], "data_id": report["data_id"],
                  "compared_days": len(rows), "checks": checks}
    (output / "Q09_实测_v1.json").write_text(json.dumps(
        record, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    print(output)
    for check in checks:
        print(check["result"]["summary"])


if __name__ == "__main__":
    main()
