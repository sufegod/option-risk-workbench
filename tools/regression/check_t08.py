"""采集研究期间真实 50ETF 日截面，或离线核对所有日期的覆盖。"""
import argparse
import csv
import json
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from riskapp.market.coverage import (CALENDAR_SOURCE, audit_coverage, coverage, feature_coverage, replay_case,
                              selected_refs, study_days, study_dir, write_json)
from riskapp.market.snapshots import collect_real, trading_calendar
from riskapp.analysis.market_risk.assessment import available_calendar
from riskapp.market.underlying import CLOSE_SOURCE, underlying_close


def collect_days(days: list[str], selected: dict[str, str], errors: dict[str, str],
                 *, price_at=underlying_close, log_name="collection_errors.json") -> None:
    absent = set(days) - set(selected)
    # 先试没有请求结果的日期，再按错误记录先后重试；单日持续异常不挡住其它日期。
    missing = [day for day in days if day in absent and day not in errors]
    missing.extend(day for day in errors if day in absent)
    if not missing:
        return
    import akshare as ak
    ak.set_timeout((8, 20))
    calendar_path = study_dir() / "expiry_calendar.json"
    if calendar_path.exists():
        record = json.loads(calendar_path.read_bytes())
        if record["source"] != CALENDAR_SOURCE:
            raise ValueError("到期日历来源不一致")
        calendar = tuple(date.fromisoformat(d) for d in record["days"])
    else:
        try:
            calendar = trading_calendar()
            write_json(calendar_path, {"source": CALENDAR_SOURCE, "days": [d.isoformat() for d in calendar]})
        except OSError:
            calendar = tuple(date.fromisoformat(d) for d in days)
            print("已加载归档的真实交易日历；区间外到期日交由原 AKShare 回退接口核实。", flush=True)
    lock = threading.Lock()
    last = 0.0

    def fetch(day: str) -> str:
        nonlocal last
        with lock:
            time.sleep(max(0, last + 0.45 - time.monotonic()))
            last = time.monotonic()
        price = price_at(day)
        return collect_real(day, spot=price, spot_basis=CLOSE_SOURCE if price is not None else None,
                            calendar=calendar)

    print(f"应有 {len(days)}，已复用 {len(days) - len(missing)}，缺日 {len(missing)}", flush=True)
    # 停止后下次只以第一个未成功的真实交易日探测；成功再开放三个并发槽位。
    count = 0
    consecutive_errors = 0
    queue = iter(missing)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = next(queue)
        futures = {pool.submit(fetch, first): first}
        stop = False
        while futures:
            ready, _ = wait(futures, return_when=FIRST_COMPLETED)
            for fut in ready:
                count += 1
                day = futures.pop(fut)
                try:
                    selected[day] = fut.result()
                    errors.pop(day, None)
                    consecutive_errors = 0
                except Exception as e:
                    errors.pop(day, None)
                    errors[day] = f"{type(e).__name__}: {e}"[:220]
                    connection_failure = isinstance(e, (OSError, json.JSONDecodeError))
                    consecutive_errors = consecutive_errors + 1 if connection_failure else 0
                    if (count == 1 and connection_failure) or consecutive_errors >= 5:
                        stop = True
                        print(f"源端连续失败或恢复探测未通过，停止派发；{day} {type(e).__name__}", flush=True)
            while not stop and len(futures) < 3:
                day = next(queue, None)
                if day is None:
                    break
                futures[pool.submit(fetch, day)] = day
            if count % 40 == 0 or not futures:
                write_json(study_dir() / log_name, errors)
                print(f"本轮已尝试 {count}，已有快照 {len(selected)}，已记录失败 {len(errors)}", flush=True)


ORIGINAL = [("2022-05-06", "rr25_change"), ("2022-06-06", "term_spread")]


def evaluate_cases(refs):
    """两份旧案例先重评。如原主因退出触发清单，选后续首个同主因且完整窗口的三级样本。"""
    root = study_dir()
    calendar = available_calendar()
    original = [replay_case(day, indicator, refs, calendar) for day, indicator in ORIGINAL]
    write_json(root / "original_cases.json", original)
    with (root / "features.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    cases = []
    for case in original:
        candidate = case
        if not case["formal_event"]:
            day = next(row["day"] for row in rows if row["day"] > ORIGINAL[-1][0]
                       and row["day"] not in [x["as_of"] for x in cases]
                       and row["level"] == "3" and case["indicator"] in row["triggers"].split(","))
            candidate = replay_case(day, case["indicator"], refs, calendar)
        if not candidate["formal_event"]:
            raise ValueError("所选事件在冻结输入重放时未触发")
        cases.append(candidate)
    write_json(root / "cases.json", cases)
    return original, cases


def verify_cases():
    days = available_calendar()
    for name in ("original_cases.json", "cases.json"):
        cases = json.loads((study_dir() / name).read_bytes())
        for case in cases:
            fixed = {s["as_of"]: s["data_id"] for s in [*case["history_inputs"], case]}
            actual = replay_case(case["as_of"], case["indicator"], fixed, days)
            if actual != case:
                raise ValueError(f"{case['as_of']} 与冻结的结果不一致")
            print(f"{name} {case['as_of']} 逐字段相符，正式等级={case['alert_level']}，触发项={case['triggers']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true", help="只采缺日，成功的不可变快照在中断后可复用")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--cases", action="store_true", help="离线复演两个不同异常指标的真实候选日期")
    actions.add_argument("--verify-cases", action="store_true", help="从已存案例冻结的快照和基线引用复算并逐字段比对")
    actions.add_argument("--audit", action="store_true", help="离线核对逐日清单与汇总")
    actions.add_argument("--features", action="store_true", help="逐日回放真实分级并核对各指标的可算天数")
    args = parser.parse_args()
    if args.audit:
        print(json.dumps(audit_coverage(), ensure_ascii=False, indent=2))
        return
    days = study_days()
    if args.verify_cases:
        verify_cases()
        return
    refs = selected_refs(include_warmup=args.features or args.cases)
    if args.features:
        print(json.dumps(feature_coverage(days, refs), ensure_ascii=False, indent=2))
        return
    error_path = study_dir() / "collection_errors.json"
    errors = json.loads(error_path.read_bytes()) if error_path.exists() else {}
    errors = {day: error for day, error in errors.items() if day not in refs}
    if args.collect:
        collect_days(days, refs, errors)
    if args.cases:
        original, cases = evaluate_cases(refs)
        for case in [*original, *cases]:
            print(json.dumps({k: case[k] for k in ("as_of", "alert_level", "triggers", "indicator",
                                                  "formal_event", "baseline")}, ensure_ascii=False))
    else:
        print(json.dumps(coverage(days, refs, errors), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
