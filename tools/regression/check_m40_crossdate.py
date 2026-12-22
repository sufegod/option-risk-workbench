"""用同一目标复验 12 月 21 日的缺项隔离，运行 python -B -m tools.regression.check_m40_crossdate。"""
import asyncio
import json
import os
import secrets
import shutil
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from riskapp.agent import executor
from riskapp.qa import orchestrator as report_qa
from riskapp.runtime.records.tracing import TraceStore
from tools.regression.check_m40_flow import (CASES, F, VAR, archived, controlled_pick, controlled_plan,
                                  controlled_read, prepare, start)
from riskapp.market.live_data import live_refs
from riskapp.market.snapshots import load_snapshot
from riskapp.runtime.workbench.inputs import Selection, freeze


async def crosscheck():
    task=archived()
    inner=secrets.token_hex(24)
    with TemporaryDirectory() as folder, patch.dict(os.environ,RISKAPP_DATA_DIR=folder,RISK_DB_PATH=str(Path(folder)/"tasks.sqlite3"),RISK_SERVICE_KEY=inner):
        root=Path(folder)
        store=TraceStore(root/"tasks.sqlite3")
        prepare(root,store)
        (root/"market/index").mkdir(exist_ok=True)
        for file in (root/"market").glob("mkt-real-*.json"):
            idx=VAR/"market/index"/file.name
            if idx.exists():
                shutil.copyfile(idx,root/"market/index"/file.name)
        day="2026-12-21"
        base=load_snapshot(live_refs()[day])
        frozen,workbench=freeze(base,Selection(market="real",portfolio="P05"))
        assert len(load_snapshot(frozen)['history_ids'])>=560
        async with AsyncExitStack() as stack:
            await start(root,stack,inner,store)
            inputs=dict(task['inputs'],workbench=workbench,as_of=day,data_id=frozen,goal=CASES['both'])
            tid="web-"+uuid4().hex
            row=await executor.execute_task(trace_id=tid,store=store,planner=controlled_plan,narrator=controlled_read,supplement_selector=controlled_pick,**inputs)
            events=store.events(tid)
            assert row["status"]=="completed", [(e['event_type'],str(e['summary'])[:100]) for e in events[-9:]]
            report_qa.validate_task(row)
            report=row["result"]["report"]
            items=report["supplemental"]["items"]
            assert len(report['features'])==5 and len(items)==2 and items[0]['status']=='unavailable'
            assert all(i['summary'] in (root/row["report_path"]).with_suffix('.md').read_text(encoding='utf8') for i in items)
            checks=dict(范围="真实交易日及 P05 模拟持仓，临时目录与隔离网关，受控模型，沿用 both 目标",日期=day,目标=CASES['both'],快照=frozen,等级=report["alert_level"],触发项=report["triggers"],工具=[e["tool"] for e in events if e["event_type"]=="step" and e["status"]=="ok"],补充分析=[{k:item[k] for k in ("id","source","status","summary")} for item in items],重读及Markdown核实=True,摘要=F)
            assert items[1]['status'] == 'ok' and '64.94%' in items[1]['summary']
            path = next(p for i in range(1,1000)
                        if not (p:=VAR/f"checks/M40_M41_更换快照_v{i}.json").exists())
            with path.open("x",encoding="utf8") as out:
                json.dump(checks,out,ensure_ascii=False,indent=2)
            print(path.name)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("请启用测试断言。")
    asyncio.run(crosscheck())
