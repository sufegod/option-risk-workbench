"""M41 同一归档只读复算、跨日对比及 S06 隔离演示。运行 python -B -m tools.regression.check_m41_diagnostics。"""
import hashlib
import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from riskapp.integrations.mcp.business_tools import assess_market
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.runtime.workbench.inputs import Selection
from riskapp.simulation.workspace import _make, freeze_simulation
from riskapp.analysis.market_risk.diagnostics import CURVE, GAMMA, availability, compute, match_previous
from riskapp.reports.archive import data_root


def read(risk):
    initial = deepcopy(risk)
    status = availability(risk)
    analyses = {key: compute(key, risk) for key, info in status.items() if info["available"]}
    assert risk == initial
    return {"日期": risk["as_of"], "等级": risk["alert_level"], "适用性": status, "计算": analyses}


def check_real(root):
    cases = {("2026-12-18", "P05"), ("2026-12-17", "P01"), ("2026-12-21", None)}
    results = {}
    for path in sorted((root / "reports").glob("*/report.json")):
        body = path.read_bytes()
        report = json.loads(body)
        if not report.get("workbench") or report.get("source") != "real":
            continue
        key = (report["as_of"], report["workbench"]["portfolio"])
        if key not in cases:
            continue
        cases.remove(key)
        evidence = root / "assessments" / (report["evidence_ref"] + ".json")
        record = json.loads(evidence.read_bytes())
        result = read(report)
        if key[0] == "2026-12-18":
            assert all(item["eligible"] for item in result["适用性"].values())
            gamma = result["计算"][GAMMA]["facts"]
            assert [leg["contract_id"] for leg in gamma["top"]] == ["10012992", "10013001"]
            assert gamma["top_abs_gamma"] == 22721000 and gamma["regional_abs_gamma"] == 38143000
            assert gamma["portfolio_abs_gamma"] == 48402000
            assert [round(100 * gamma[k], 2) for k in ("regional_share", "portfolio_share")] == [59.57, 46.94]
            curve = result["计算"][CURVE]["facts"]
            assert match_previous(record, curve)
            assert [round(curve[k + "_change_pp"], 2) for k in ("center", "neighbor", "residual")] == [
                -18.50, 1.55, -20.05]
        elif key[0] == "2026-12-17":
            assert not result["适用性"][CURVE]["eligible"] and set(result["计算"]) == {CURVE}
        else:
            assert not result["计算"] and "IV 不全" in result["适用性"][CURVE]["reason"]
        assert body == path.read_bytes() and report["evidence_ref"] == hashlib.sha256(evidence.read_bytes()).hexdigest()
        result.update(模拟持仓=key[1], 归档与量化证据未变=True)
        results[key[0]] = result
    if cases:
        raise RuntimeError("缺少所需原归档。")
    return results


def check_s06():
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, RISKAPP_DATA_DIR=folder):
        options = dict(market="simulated", portfolio="P05", strength="standard")
        normal = _make(Selection(**options, scenario="S01"))
        data_id, scene = freeze_simulation(Selection(**options, scenario="S06"))
        assert normal["positions"] == scene["positions"]
        assert [q["iv"] for q in normal["rows"]] == [q["iv"] for q in scene["rows"]]
        assert any(x["gamma"] != y["gamma"] for x, y in zip(normal["rows"], scene["rows"], strict=True))
        req = ToolRequest(trace_id="m41-simulated", tool="risk__assess_market", as_of=scene["as_of"],
                          data_id=data_id, source="simulated", arguments={"mode": "comprehensive"})
        risk = assess_market(req).payload
        with patch("riskapp.analysis.market_risk.diagnostics.load_snapshot", side_effect=AssertionError("不应查历史")):
            result = read(risk)
        assert result["适用性"][GAMMA]["eligible"] and set(result["计算"]) == {GAMMA}
        result.update(模拟持仓="P05", 相对常态持仓与IV未变=True, 跨日取数次数=0)
        return result


if __name__ == "__main__":
    base = data_root()
    note = dict(范围="直接调用两项本地只读计算，不涉及规划模型、MCP 网关或新建正式任务。",
                真实归档=check_real(base), 独立模拟市场S06=check_s06(),
                诊断程序摘要=hashlib.sha256((Path(__file__).resolve().parents[2] / "riskapp/analysis/market_risk/diagnostics.py").read_bytes()).hexdigest())
    folder = base / "checks"
    folder.mkdir(parents=True, exist_ok=True)
    target = next(p for i in range(1, 1000) if not (p := folder / f"M41_诊断核对_v{i}.json").exists())
    with target.open("x", encoding="utf8") as file:
        json.dump(note, file, ensure_ascii=False, indent=2, allow_nan=False)
    print(target.name)
