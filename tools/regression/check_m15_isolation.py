"""M15 隔离复核。只读用户资料，在独立副本触发模拟预警并离线重算真实案例。"""
import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from riskapp.analysis.cases import index as case_index
from riskapp.market.coverage import FIRST, LAST
from riskapp.runtime.workbench.inputs import Selection
from riskapp.simulation.workspace import freeze_simulation
from riskapp.agent.executor import MARKET, REPORT, RISK, execute_task
from riskapp.analysis.market_risk.assessment import RULE_VERSION
from riskapp.reports.archive import canonical, data_root
from riskapp.runtime.records.tracing import TraceStore
from tools.regression import check_m15
from tools.regression.check_m15_reports import LocalBusiness, offline_plan, offline_reading


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def combined(manifest):
    return hashlib.sha256(canonical(manifest)).hexdigest()


def archive(root):
    receipt = root / "checks/m14-live-v10/result.json"
    rows = json.loads(receipt.read_bytes())
    assert len(rows) == 7 and len({x["report_path"] for x in rows.values()}) == 7
    hashes = {}
    for name, row in rows.items():
        path = (root / row["report_path"]).resolve()
        assert path.is_relative_to(root / "reports")
        assert json.loads(path.read_bytes())["rule_version"] == "50etf-daily-v4"
        hashes[name] = {ext: digest(path.with_suffix("." + ext)) for ext in ("json", "md")}
        assert all(value == row[ext + "_sha256"] for ext, value in hashes[name].items())
    return {"receipt": digest(receipt), "archive": combined(hashes), "files": hashes}


def inspect(root):
    folder = root / "study_v4"
    study = {f.relative_to(folder).as_posix(): digest(f) for f in folder.rglob("*") if f.is_file()}
    idx = root / "study_v5" / case_index.INDEX_FILENAME
    case_index._read_events.cache_clear()
    case_index._refs.cache_clear()
    refs = case_index.real_refs()
    result = case_index.browse(start=FIRST, end=LAST, indicator=None, level=None, direction=None,
                               offset=0, limit=10000)
    items = result["items"]
    assert data_root().resolve() == root and result["source"] == "real"
    assert result["total"] == len(items) == 487 and len({x["as_of"] for x in items}) == 394
    assert all(x["data_id"].startswith("mkt-real-") and refs[x["as_of"]] == x["data_id"] for x in items)
    assert json.loads(idx.read_bytes())["items"] == items
    return {"study_v4": combined(study), "study_v4_files": len(study),
            "index_v4": study["历史案例索引_v1.json"], "index_v5": digest(idx),
            "real_refs": combined(refs), "real_case_rows": len(items), "alert_days": 394,
            "simulated_case_rows": sum(x["data_id"].startswith("mkt-simulated-") for x in items)}


async def simulate(work):
    selection = Selection(market="simulated", scenario="S02", strength="strong", portfolio="P02")
    ref, doc = freeze_simulation(selection)
    gateway = LocalBusiness()
    task = await execute_task(trace_id="m15-isolation", as_of=doc["as_of"], data_id=ref, source="simulated",
                              simulation=doc["simulation"], provider="离线验证", gateway=gateway,
                              store=TraceStore(work / "tasks.sqlite3"), planner=offline_plan, narrator=offline_reading)
    assert task["status"] == "completed", task["status"]
    path = work / task["report_path"]
    report = json.loads(path.read_bytes())
    assert report["rule_version"] == RULE_VERSION and report["source"] == "simulated"
    assert report["alert_level"] == 3 and report["triggers"]
    assert gateway.calls == [MARKET, RISK, REPORT] and report["case"]["status"] == "not_requested"
    assert not report["case"]["matches"] and not (work / "market/index" / (ref + ".json")).exists()
    return {"scenario": "S02 strong P02", "level": report["alert_level"], "triggers": report["triggers"],
            "source": report["source"], "tools": gateway.calls, "case": report["case"]["status"],
            "matches": len(report["case"]["matches"]), "report_sha256": digest(path)}


def main():
    original = data_root().resolve()
    historical = archive(original)
    before = inspect(original)
    print("原始归档 14/14 文件与 m14-live-v10 回执一致，真实案例", before["real_case_rows"], flush=True)
    with tempfile.TemporaryDirectory(prefix="m15-isolation-") as temp:
        work = Path(temp).resolve()
        for folder in ("study_v4", "study_v5"):
            shutil.copytree(original / folder, work / folder)
        # 复制行情原文件和排序索引，禁止使用会共享写入的硬链接。
        (work / "market/index").mkdir(parents=True)
        for entry in (original / "market/index").glob("mkt-real-*.json"):
            shutil.copyfile(entry, work / "market/index" / entry.name)
            shutil.copyfile(entry.parent.parent / entry.name, work / "market" / entry.name)
        with patch.dict(os.environ, RISKAPP_DATA_DIR=str(work)):
            assert inspect(work) == before
            simulation = asyncio.run(simulate(work))
            after_sim = inspect(work)
            assert after_sim == before and archive(original) == historical
            print("模拟 3 级，未检索案例。真实案例索引与旧档一致，正在重算。", flush=True)
            with redirect_stdout(StringIO()):
                check_m15.main()
            after_compute = inspect(work)
            assert after_compute == before
            recalculated = json.loads((work / "study_v5/audit.json").read_bytes())
            assert recalculated["day_feature_checks"] == 5940
            assert recalculated == json.loads((original / "study_v5/audit.json").read_bytes())
    final, latest = inspect(original), archive(original)
    assert latest == historical and final == before
    evidence = {"rule": RULE_VERSION, "method": "临时副本，真实业务工具，离线受控规划解读",
                "receipt": "m14-live-v10/result.json", "archive_before": historical, "archive_after": latest,
                "before": before, "simulation": simulation, "after_simulation": after_sim,
                "after_rebuild": after_compute, "original_after": final, "recomputed_audit": recalculated}
    out = next(original / "checks" / f"M15_隔离复测_v{i}.json" for i in range(1, 1000)
               if not (original / "checks" / f"M15_隔离复测_v{i}.json").exists())
    with out.open("x", encoding="utf-8") as f:
        json.dump(evidence, f, ensure_ascii=False, indent=2)
    print(out.name, digest(out), historical["archive"], before, simulation)


if __name__ == "__main__":
    main()
