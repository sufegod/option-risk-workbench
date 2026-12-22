"""只读已有 v4 数据，核对模拟行情、局部冲击、历史分位和新旧市场输出。"""
import hashlib
import json
from pathlib import Path

from riskapp.market.snapshots import load_snapshot
from riskapp.analysis.market_risk.assessment import assess, assess_batch
from riskapp.reports.archive import canonical, data_root
from riskapp.simulation.market import catalog, market_snapshot
from riskapp.simulation.positions import build_positions
from tools.regression.check_t08 import verify_cases


def _hash(payload):
    return hashlib.sha256(payload).hexdigest()


def audit():
    root = data_root()
    manifest = root / "scenarios_v4.json"
    before = _hash(manifest.read_bytes())
    print("M08 模拟行情核验 · .venv/Scripts/python.exe -X utf8 -m tools.regression.check_m08_market")
    print("SHA256", {p: _hash(Path(p).read_bytes()) for p in (
        "riskapp/simulation/market.py", "riskapp/analysis/market_risk/assessment.py", "tests/simulation/test_market.py", "tools/regression/check_m08_market.py")})
    docs = []
    for scenario in catalog():
        for strength in scenario["strengths"]:
            doc = market_snapshot(scenario["id"], strength)
            doc["simulation"] = {"scenario": scenario["id"], "strength": strength}
            doc["positions"] = build_positions(doc, "P02")
            docs.append(doc)
    history = [load_snapshot(ref) for ref in docs[0]["history_ids"]]
    batch = assess_batch(docs, history)
    assert len(docs) == len(batch) == 11
    assert batch == assess_batch(docs[::-1], history)[::-1]
    print("同一模拟历史，按时间排序的前序工作日", history[0]["as_of"], "至", history[-1]["as_of"],
          len(history), "日。引用序列 SHA256", _hash(canonical(docs[0]["history_ids"])))
    print("同一 P02 持仓。IV、冲击与日变化均为小数。下表为程序实测，逐行单次结果等于批量（含案例历史和持仓）。")
    print("场景 强度 非零冲击合约数 最大ΔIV 等级 最高触发项 质量标记 RR25日变动 分位(严格小于数/有效数) P02损益元")
    days = [d for d in history] + [docs[0]]
    # 网格含有精确的 ±25Δ 节点，用固定到期与行权价独立复算，不调用 quant 的 RR 辅助函数。
    def rr(day):
        from datetime import date
        rows = {row["delta"]: row["iv"] for row in day["rows"]
                if (date.fromisoformat(row["expiry"]) - date.fromisoformat(day["as_of"])).days == 30}
        return rows[.25] - rows[-.25]

    values = [rr(day) for day in days[:-1]]
    ref = [abs(v - u) for u, v in zip(values[-501:-1], values[-500:])]
    assert len(ref) == 500
    for doc, scored in zip(docs, batch, strict=True):
        assert scored == assess(doc, history)
        shocks = [row["iv"] - row["base_iv"] for row in doc["rows"]]
        assert shocks == [row["iv_shock"] for row in doc["rows"]]
        change = rr(doc) - values[-1]
        below = sum(v < abs(change) for v in ref)
        feature = scored["features"]["rr25_change"]
        assert change == feature["value"] and below / 500 == feature["percentile"]
        print(doc["scenario"], doc["simulation"]["strength"], sum(bool(x) for x in shocks),
              f"{max(shocks):.5f}", scored["alert_level"], ",".join(scored["triggers"]) or "-",
              ",".join(scored["quality_flags"]) or "-", f"{change:+.10f}", f"{below}/500",
              f"{scored['portfolio']['scenario_pnl']:.2f}")
    print("11/11 批量、倒序、单次深比较及独立 RR25 分位均相同。")

    old = json.loads((root / "T05_实测摘要_v4.json").read_bytes())["scenarios"]
    keys = ("quality_flags", "baseline", "portfolio")
    for name, case in old.items():
        original = (root / case["report_json"]).read_bytes()
        assert _hash(original) == case["report_json_sha256"]
        report = json.loads(original)
        sample = load_snapshot(case["data_id"])
        assert sample["history_ids"] == docs[0]["history_ids"]
        result = assess(sample, history)
        assert all(result[k] == report[k] for k in keys) and "simulation" not in result
        for field, feature in report["features"].items():
            assert all(result["features"][field][k] == v for k,v in feature.items())
        assert all(result["calibration"][k] == v for k,v in report["calibration"].items())
        if name == "missing":
            assert result["alert_level"] == 3 and result["triggers"] == ["iv_deviation", "rr25_change", "curvature"]
            assert report["alert_level"] is None and report["triggers"] == []
        else:
            assert all(result[k] == report[k] for k in ("alert_level", "triggers"))
    assert len(old) == 7 and _hash(manifest.read_bytes()) == before
    print("T05 模拟样本 7/7 归档哈希和单项计算相符，仅缺项样本综合评级由空改为 3 级。")
    print("原有 scenarios_v4.json 运行前后 SHA256 均为", before)
    verify_cases()


if __name__ == "__main__":
    audit()
