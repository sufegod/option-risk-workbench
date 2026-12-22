"""采集或离线复查 T02 的多个真实交易日及单独标注的模拟样例。"""
import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from riskapp.market.snapshots import _storage, build_document, collect_real, list_snapshots, load_snapshot, save_snapshot
from riskapp.market.underlying import CLOSE_SOURCE, underlying_close

DATES = ("2022-01-04", "2024-06-26", "2026-11-13")


def simulated() -> str:
    sample = {"contract_id": "SAMPLE-C-001", "trading_code": "SIM-50ETF-C",
              "name": "教学用模拟认购合约", "side": "C", "version": "M", "expiry_month": "2026-11",
              "expiry": "2026-11-25", "expiry_basis": "fixture", "strike": 3.0,
              "strike_basis": "fixture", "iv": 0.2, "iv_raw": 0.2, "delta": 0.52,
              "gamma": 1.7, "vega": 0.33, "theta": None, "rho": None,
              "open_interest": 120, "multiplier": 10000, "multiplier_basis": "fixture"}
    return save_snapshot(build_document("2026-11-13", "simulated", [sample], 3.0, "模拟参数",
                                        "T02 固定模拟样例，不是实际行情"))


def inspect(data_id: str, audit: bool = False) -> None:
    data = load_snapshot(data_id)
    listed = list_snapshots(data["as_of"], data["source"])
    assert data_id in {item["data_id"] for item in listed}
    rows, quality = data["rows"], data["quality"]
    assert len({row["contract_id"] for row in rows}) == len(rows)
    if data["source"] == "real":
        assert all(r["trading_code"].startswith("510050") for r in rows)
        assert any(r["iv"] is not None for r in rows)
        assert all(r["iv"] == r["iv_raw"] for r in rows if r["iv"] is not None)
        assert all(r["iv"] is None for r in rows if r["iv_raw"] is None or r["iv_raw"] <= 0)
        assert all(r["multiplier"] is None for r in rows if r["version"] != "M")
        assert data["spot"] == underlying_close(data["as_of"])
    row = next(r for r in rows if r["iv"] is not None)
    keys = ("contract_id", "trading_code", "name", "side", "expiry", "expiry_basis", "strike",
            "iv_raw", "iv", "delta", "gamma", "vega", "theta", "rho", "open_interest", "multiplier")
    selected = {key: row[key] for key in keys}
    secondary = next((r for r in rows if r.get("expiry_basis") == "akshare_option_sse_expire_day_sina"), None)
    print(json.dumps({"data_id": data_id, "underlying": data["underlying"], "as_of": data["as_of"],
                      "source": data["source"], "provider": data["provider"],
                      "rows": len(rows), "spot": data["spot"], "quality": quality,
                      "row_example": selected,
                      "expiry_api_example": {key: secondary[key] for key in keys} if secondary else None},
                     ensure_ascii=False))
    if audit:
        index = _storage() / "index" / (data_id + ".json")
        path = _storage() / (data_id + ".json")
        stored = json.loads(path.read_bytes())
        assert data == {"data_id": data_id, **stored}
        assert len(rows) == json.loads(index.read_bytes())["row_count"]
        assert all(r["side"] in {"C", "P"} for r in rows)
        assert all(key in data["units"] for key in ("iv", "delta", "gamma", "theta", "rho", "vega"))
        if data["source"] == "real":
            assert data["spot_basis"] == CLOSE_SOURCE
        else:
            assert all("模拟" in data["units"][key] for key in ("delta", "gamma", "theta", "rho", "vega"))
        extra = []
        for predicate in (lambda r: r["side"] == "P", lambda r: r["version"] != "M",
                          lambda r: r["iv"] is None, lambda r: r["expiry_month"] == "2027-06"):
            r = next((r for r in rows if predicate(r)), None)
            if r and r not in extra:
                extra.append(r)
        print("index", index.relative_to(_storage()), index.read_text(encoding="utf-8"))
        print("disk metadata", path.name, json.dumps({k:v for k,v in stored.items() if k != "rows"}, ensure_ascii=False))
        print("SHA256", hashlib.sha256(path.read_bytes()).hexdigest(), "side_counts", dict(Counter(r["side"] for r in rows)))
        print("完整代表行", json.dumps(extra or rows[:1], ensure_ascii=False))
        print("list_snapshots", data["as_of"], data["source"], json.dumps(listed, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="经 AKShare 重取真实交易日；默认优先离线复查")
    parser.add_argument("--data-id", help="仅从 Market 读回一份已经保存的快照")
    parser.add_argument("--audit", action="store_true", help="展示索引、正文元信息、额外代表合约与哈希")
    args = parser.parse_args()
    if args.data_id:
        inspect(args.data_id, args.audit)
        return
    for day in DATES:
        existing = list_snapshots(day, "real")
        if existing and not args.refresh:
            data_id = existing[-1]["data_id"]
        else:
            price = underlying_close(day)
            print(f"在线取数 option_risk_indicator_sse 日期={day}，标的本地不复权收盘={price}", flush=True)
            data_id = collect_real(day, spot=price, spot_basis=CLOSE_SOURCE if price else None)
        inspect(data_id, args.audit)
    inspect(simulated(), args.audit)
    print("已核对真实与模拟来源、日期、唯一合约编码、IV 缺失处理、标的收盘和按引用读回。")


if __name__ == "__main__":
    main()
