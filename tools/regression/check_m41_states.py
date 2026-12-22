"""M41 回归。随机端口提供网页、MCP 网关及四项服务，Edge 直接载入真实归档。"""
import asyncio
import hashlib
import json
import os
import secrets
import shutil
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from playwright.async_api import async_playwright

from riskapp.analysis.market_risk import diagnostics
from riskapp.agent import executor
from riskapp.integrations.models import client as models
from riskapp.app import STATIC, app
from riskapp.runtime.workbench.inputs import Selection, freeze
from riskapp.market.live_data import live_refs
from riskapp.market.snapshots import load_snapshot
from riskapp.reports.archive import as_markdown
from riskapp.runtime.records.tracing import TraceStore
from tools.support.mcp_server import serve
from tools.regression.check_m40_flow import (CASES, F, VAR, archived, controlled_pick, controlled_plan,
                                  controlled_read, prepare, start)

STATES = {"ok": "成功", "failed": "失败", "unavailable": "缺项"}
HEADINGS = {"ok": "已完成", "failed": "未完成", "unavailable": "依据不足"}
EVENTS = {"running": "运行中", "ok": "成功", "failed": "失败", "skipped": "跳过"}
ARCHIVE = VAR / "reports/05042739b87d2e992ece73d8b3dc2551b6e09203931196b0ddc8af3d3307fd51/report.json"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def generate(store, root, inputs, state, info):
    tid = "web-" + uuid4().hex
    compute = diagnostics.compute
    calls = []

    def diagnostic(key, risk):
        calls.append(key)
        if state == "failed" and key == diagnostics.CURVE:
            raise RuntimeError("M41 controlled fault")
        return compute(key, risk)

    inputs.update(provider_name="隔离测试", model_name="离线替身")
    with patch.object(diagnostics, "compute", diagnostic), patch.object(
            models, "resolve_selection", return_value=inputs):
        task = await executor.execute_task(
            trace_id=tid, store=store, planner=controlled_plan, narrator=controlled_read,
            supplement_selector=controlled_pick, **inputs)
    assert task["status"] == "completed", task["status"]
    report = task["result"]["report"]
    assert report["alert_level"] == 2 and len(report["features"]) == 5
    items = report["supplemental"]["items"]
    assert [x["status"] for x in items] == [state, "ok"]
    assert [x["id"] for x in items] == [diagnostics.CURVE, diagnostics.GAMMA]
    assert calls == ([diagnostics.GAMMA] if state == "unavailable" else [diagnostics.CURVE, diagnostics.GAMMA])
    assert state == "ok" or items[0]["result"] == {}
    path = root / task["report_path"]
    assert json.loads(path.read_bytes()) == report
    md = path.with_suffix(".md").read_text(encoding="utf8")
    assert md == as_markdown(report) and all(md.count(x["summary"]) == 1 for x in items)
    assert "M41 controlled fault" not in path.read_text(encoding="utf8") + md
    steps = [x["tool"] for x in store.events(tid) if x["event_type"] == "step" and x["status"] == "ok"]
    assert steps == ["market__get_iv_surface", "risk__assess_market", "case__search_cases", "report__save_report"]
    info.update(日期=report["as_of"], 预设=report["workbench"]["portfolio"], 评级=report["alert_level"],
                主流程=steps, 实际调用本地计算=calls, 归档与任务及Markdown同源=True,
                明细=[{key: x[key] for key in ("id", "status", "summary")} for x in items],
                摘要=[digest(path), digest(path.with_suffix(".md"))])
    return tid, report


async def read_http(client, tid, report, info):
    url = "/api/tasks/" + tid
    responses = [await client.get(url + suffix) for suffix in ("", "/timeline", "/report.json", "/report.md")]
    assert all(x.status_code == 200 for x in responses)
    row, events, saved = [r.json() for r in responses[:3]]
    assert row["result"]["report"] == saved == report
    assert responses[-1].content.decode("utf-8-sig").replace("\r\n", "\n") == as_markdown(report)
    observed = [event for event in events if event["event_type"] == "diagnostic"]
    states = [x["status"] for x in observed]
    expected = info["明细"][0]["status"]
    assert states == (["skipped"] if expected == "unavailable" else ["running", expected]) + ["running", "ok"]
    info.update(任务时间线JSON及Markdown返回码=[x.status_code for x in responses], 计算事件=states)
    return observed


async def capture(browser, url, tid, info, events, folder, width):
    page = await browser.new_page(viewport={"width": width, "height": 960}, service_workers="block",
                                  reduced_motion="reduce", locale="zh-CN")
    page.set_default_timeout(12000)
    errors, seen = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("response", lambda res: seen.append((res.url, res.status)))
    try:
        await page.goto(url)
        await page.wait_for_function("$('trade-day').options.length > 0")
        await page.evaluate("id=>replayTask(id)", tid)
        loc = page.locator
        panel = loc("#supplemental")
        await panel.wait_for(state="visible")
        items = info["明细"]
        status = items[0]["status"]
        prefix = STATES[status] + "_" + str(width)
        texts = [i["summary"] for i in items]
        assert await panel.locator("article > p").all_inner_texts() == texts
        assert await panel.locator("details").count() == (2 if status == "ok" else 1)
        if status != "ok":
            assert HEADINGS[status] in await panel.inner_text()
        await page.evaluate("()=>document.querySelectorAll('#supplemental details').forEach(e=>e.open=true)")
        await panel.screenshot(path=folder/f"{prefix}_报告.png")
        await page.evaluate("id=>taskRecords.inspect(id)", tid)
        checks = loc("#analysis-checks")
        await checks.wait_for(state="visible")
        await page.evaluate("()=>document.querySelectorAll('#analysis-checks details').forEach(e=>e.open=true)")
        assert await loc("#plan li").count() == 4 and await checks.locator("details").count() == 2
        assert await checks.locator("details .evt-detail").all_inner_texts() == texts
        headings = await checks.locator("summary").all_inner_texts()
        assert all(HEADINGS[i["status"]] in heading for i, heading in zip(items, headings))
        await checks.screenshot(path=folder/f"{prefix}_记录.png")
        rows = loc("#events li").filter(has=loc(".evt-name", has_text="本地补充分析"))
        names = await rows.locator(".evt-head span:last-child").all_inner_texts()
        details = await rows.locator(".evt-detail").all_inner_texts()
        assert names == [EVENTS[e["status"]] for e in events], names
        assert all(e["summary"] in line for e, line in zip(events, details))
        await rows.first.evaluate("e=>e.scrollIntoView({block:'start',behavior:'instant'})")
        await loc("#record-scroll").screenshot(path=folder/f"{prefix}_时间线.png")
        dims = await page.evaluate("""ids => ids.map(id=>{
            const el=$(id); return [id,el.clientWidth,el.scrollWidth]
        })""", ["report-block","supplemental","record-scroll","analysis-checks","events"])
        assert all(0 < w and w + 1 >= scroll for _, w, scroll in dims), dims
        assert any(path == url + "/api/tasks/" + tid and code == 200 for path, code in seen)
        assert any(path == url + "/api/tasks/" + tid + "/timeline" and code == 200 for path, code in seen)
        assert not errors, errors
        info[str(width)] = dict(报告与执行记录逐字一致=True, 记录标题=headings, 时间线=names,
                                事件摘要逐条一致=True, 页面和记录宽度=dims, 脚本异常=errors,
                                非成功请求=[code for _, code in seen if code >= 400])
    finally:
        await page.close()


async def main():
    out = next(p for i in range(1,1000) if not (p:=VAR/f"checks/M41_状态复验_v{i}").exists())
    out.mkdir()
    print(out.name, flush=True)
    proof = dict(范围="真实临时网页、MCP 网关及四业务服务。隔离任务库和归档。规划和解读为受控替身，"
                      "12/18 失败组仅在本地曲率计算注入一次 RuntimeError，12/21 缺项源自真实报价不齐。"
                      "Edge 通过 HTTP 读取实际网页和报告，无请求接管，直接调用页面函数，无模拟键鼠。",
                 摘要={**F, **{key: digest(STATIC/key) for key in ("core/app.js","records/records.js","core/style.css","index.html")}})
    start_hash = digest(ARCHIVE)
    task = archived()
    inner = secrets.token_hex(24)
    with TemporaryDirectory() as temp, patch.dict(os.environ, RISKAPP_DATA_DIR=temp, RISKAPP_MARKET_SYNC="0",
            RISK_DB_PATH=str(Path(temp)/"tasks.sqlite3"), RISK_SERVICE_KEY=inner), \
            patch.object(models, "ACCESS_FILE", Path(temp)/"model_access.json"):
        root = Path(temp)
        store = TraceStore(root/"tasks.sqlite3")
        original = prepare(root, store)
        base = original["workbench"]["base_data_id"] + ".json"
        shutil.copyfile(VAR/"market"/base, root/"market"/base)
        (root/"market/index").mkdir(exist_ok=True)
        for file in (root/"market").glob("mkt-real-*.json"):
            idx = VAR/"market/index"/file.name
            if idx.exists():
                shutil.copyfile(idx,root/"market/index"/file.name)
        current = "2026-12-21"
        frozen, book = freeze(load_snapshot(live_refs()[current]), Selection(market="real", portfolio="P05"))
        assert len(load_snapshot(frozen)["history_ids"]) >= 560
        async with AsyncExitStack() as stack:
            await start(root, stack, inner, store)
            address = (await stack.enter_async_context(serve(app))).removesuffix("/mcp")
            assert app.state.traces.path.resolve() == (root/"tasks.sqlite3").resolve()
            client = await stack.enter_async_context(httpx.AsyncClient(base_url=address, trust_env=False, timeout=10))
            engine = await stack.enter_async_context(async_playwright())
            browser = await engine.chromium.launch(channel="msedge", headless=True,
                                                    args=["--disable-background-networking"])
            stack.push_async_callback(browser.close)
            proof["Edge"] = browser.version
            for state in ("failed", "unavailable", "ok"):
                params = dict(task["inputs"], goal=CASES["both"])
                if state == "unavailable":
                    params.update(as_of=current, workbench=book, data_id=frozen)
                info = proof[state] = {}
                tid, report = await generate(store, root, params, state, info)
                events = await read_http(client, tid, report, info)
                for w in (1366, 390):
                    await capture(browser, address, tid, info, events, out, w)
                print(state, info["计算事件"], flush=True)
    assert digest(ARCHIVE) == start_hash
    proof["原报告字节未变"] = True
    proof["截图摘要"] = {file.name:digest(file) for file in sorted(out.glob("*.png"))}
    assert len(proof["截图摘要"]) == 18
    (out/"结果.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("请启用测试断言。")
    asyncio.run(main())
