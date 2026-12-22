"""在隔离工作目录用 Edge 检查指标抽屉；仅本地试算，不连接模型或生产服务。"""
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def browser(base, out):
    import json
    from playwright.sync_api import expect, sync_playwright

    errors, posts, requests, archive = [], [], [], {}
    data = {"错误": errors, "本地试算请求": posts, "五项": {}, "宽度": {}}

    def route(action):
        req = action.request
        if not req.url.startswith(base + "/"):
            errors.append("阻止非本机请求")
            return action.abort()
        path = req.url[len(base):].split("?")[0]
        requests.append(path)
        if path in archive:
            return action.fulfill(json=archive[path])
        if req.method == "POST":
            assert path == "/api/desk/preview"
            posts.append(req.post_data_json)
        action.continue_()

    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        data["Edge"] = edge.version
        page = edge.new_page(viewport={"width": 1440, "height": 900}, service_workers="block", reduced_motion="reduce")
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/*", route)
        page.set_default_timeout(15000)
        loc = page.locator
        dialog = loc("#metric-dialog")
        links = loc("#features .metric-link")
        selector = loc("#metric-key")

        def capture(name):
            page.screenshot(path=out / (name + ".png"), animations="disabled")

        def preview():
            with page.expect_response("**/api/desk/preview", timeout=45000) as result:
                loc("#start-task").click()
            response = result.value
            assert response.ok, response.text()[:300]
            expect(loc("#start-task")).to_be_enabled()
            expect(links).to_have_count(5)
            return response.json()["risk"]

        def date(day):
            for name, value in zip(("year", "month", "day"), day.split("-")):
                loc("#trade-" + name).select_option(value)

        try:
            page.goto(base, wait_until="networkidle")
            expect(links).to_have_count(0)
            expect(loc("#provider")).to_have_value("local")
            date("2026-11-30")
            risk = preview()
            data["版本"] = page.request.get(base + "/openapi.json").json()["info"]["version"]
            count = len(requests)
            capture("01_入口")
            expect(loc("#feature-head .metric-info")).to_have_count(1)
            links.nth(1).press("Enter")
            expect(dialog).to_be_visible()
            expect(selector).to_have_value("rr25_change")
            assert 420 <= dialog.bounding_box()["width"] <= 460
            expect(loc("#metric-context")).to_contain_text("2026-11-30")
            capture("02_RR25")
            keys = ["iv_deviation", "rr25_change", "term_spread", "curvature", "concentration"]
            for key in keys:
                selector.select_option(key)
                s = dialog.inner_text()
                f = risk["features"][key]
                data["五项"][key] = s
                assert "公式与本次代入" in s and "undefined" not in s and "NaN" not in s
                assert f'{f["below_count"]} / {f["baseline_count"]}' in s or "非倒挂，按规则记" in s, s
                assert f'{f["level"]} 级' in loc(".metric-scale [aria-current]").inner_text()
                if key == "term_spread":
                    assert "日变化强度" in s and "倒挂水平" in s
                    capture("03_期限结构")
                if key == "curvature":
                    assert "对应 IV" in s and "右侧权重" in s
            page.keyboard.press("Escape")
            expect(links.nth(1)).to_be_focused()
            loc("#trade-year").select_option("2025")
            links.first.click()
            expect(loc("#metric-context")).to_contain_text("2026-11-30")
            expect(loc("#metric-stale")).to_contain_text("上次运行")
            data["参数修改后"] = dialog.inner_text()
            capture("04_上次结果")
            page.mouse.click(120, 100)
            expect(dialog).not_to_be_visible()
            assert len(requests) == count, requests[count:]
            data["查看及切换额外请求"] = len(requests) - count
            date("2025-11-28")
            preview()
            expect(loc("#source-badge")).to_contain_text("【4/5 项参评】")
            links.nth(1).click()
            expect(loc(".metric-gap")).to_contain_text("0.375")
            expect(loc(".metric-gap")).to_contain_text("0.369")
            expect(loc(".metric-scale [aria-current]")).to_have_count(0)
            data["缺项"] = dialog.inner_text()
            capture("05_缺项")
            loc("#metric-basis").click()
            expect(dialog).not_to_be_visible()
            expect(loc("#calibration-panel[open] summary")).to_be_focused()
            data["分级依据联动"] = loc("#calibration").inner_text()
            loc("#source-simulated").check()
            loc("#sim-scenario").select_option("S02")
            loc("#sim-strength").select_option("strong")
            preview()
            assert "限额" not in loc("#position-panel").text_content()
            loc("#feature-head .metric-info").click()
            expect(loc("#metric-context")).to_contain_text("【模拟市场】")
            data["模拟市场"] = dialog.inner_text()
            for width in [1024, 768, 390, 320]:
                page.set_viewport_size({"width": width, "height": 844})
                for key in keys:
                    selector.select_option(key)
                    assert loc(".metric-scroll").evaluate("el => el.scrollWidth <= el.clientWidth"), (key, width)
                data["宽度"][width] = dialog.bounding_box()["width"]
                if width == 390:
                    capture("06_模拟窄屏")
            loc("#metric-close").click()
            expect(dialog).not_to_be_visible()
            expect(loc("#feature-head .metric-info")).to_be_hidden()
            links.first.press("Enter")
            expect(dialog).to_be_visible()
            page.keyboard.press("Escape")
            expect(links.first).to_be_focused()
            data["320像素键盘开关与返回焦点"] = True
            # 删去新版证据字段构造旧版任务夹具，沿生产回放入口取同一真实快照。
            page.set_viewport_size({"width": 1440, "height": 900})
            for feature in risk["features"].values():
                for field in ("below_count", "inversion_below_count", "change_below_count"):
                    feature.pop(field, None)
            curve = risk["features"]["curvature"]["location"]
            del curve["ivs"], curve["right_weight"]
            risk["features"]["rr25_change"]["current_rr25"] = None
            del risk["features"]["rr25_change"]["previous_rr25"]
            del risk["features"]["iv_deviation"]["location"]["mad"]
            del risk["features"]["concentration"]["location"]["peaks"]["gamma"]["count"]
            del risk["baseline"]["count"]
            legacy = {"version": "reading-v1", "summary": "旧版核心研判", "generation": "local", "sections": [
                {"id": "market", "title": "市场风险分析", "text": "旧版市场分析"},
                {"id": "cases", "title": "历史案例对照", "text": "旧版存档的历史对照文字"},
                {"id": "watch", "title": "重点核查事项", "text": "旧版存档中的整段核查文字，应当原样保留，不做截断。"}]}
            task = {"trace_id": "m23-archive", "status": "completed", "report_path": "m23-archive.json",
                    "result": {"risk": risk, "report": {"reading": legacy}},
                    "inputs": {"data_id": posts[0]["data_id"], "as_of": "2026-11-30", "source": "real"}}
            archive.update({"/api/tasks": [task], "/api/tasks/m23-archive": task, "/api/tasks/m23-archive/timeline": []})
            loc("#archive summary").first.click()
            loc("#refresh-history").click()
            loc("#history button[data-trace=m23-archive]").click()
            expect(loc("#desk-state")).to_contain_text("历史回放")
            expect(loc("#narrative")).to_have_text(legacy["summary"])
            expect(loc("#watch-reading p")).to_have_text(legacy["sections"][-1]["text"])
            assert loc("#highlights p").all_text_contents() == [s["text"] for s in legacy["sections"][:2]]
            data["旧版报告保留原案例和整段核查"] = True
            links.nth(3).click()
            expect(dialog).to_contain_text("未记录分子")
            expect(dialog).to_contain_text("原结果未保存三点")
            expect(dialog).to_contain_text("2026-11-30")
            data["旧版回放夹具"] = dialog.inner_text()
            capture("07_旧记录")
            for key in keys:
                selector.select_option(key)
                assert not any(bad in dialog.inner_text() for bad in ("NaN", "undefined", "null"))
            selector.select_option("iv_deviation")
            expect(dialog).to_contain_text("原结果未保存完整的节点")
            selector.select_option("rr25_change")
            expect(dialog).to_contain_text("原结果未保存完整的两日")
            assert "日变化　" not in dialog.inner_text()
            data["旧版缺RR25水平"] = dialog.inner_text()
            page.keyboard.press("Escape")
            risk["rule_version"] = "历史测试版本"
            risk["calibration"] = {"window": 400, "min_observations": 180, "percentiles": [.8, .92, .99]}
            risk.pop("baseline")
            loc("#history button[data-trace=m23-archive]").click()
            expect(loc("#calibration")).to_contain_text("历史测试版本")
            links.nth(1).click()
            expect(dialog).to_contain_text("历史测试版本")
            expect(dialog).to_contain_text("80%")
            assert "500 个交易日" not in dialog.inner_text()
            data["未知规则夹具"] = dialog.inner_text()
            assert not errors and len(posts) == 3, data
            data["状态"] = "通过"
        except Exception:
            capture("失败定位")
            data["末次弹窗"] = dialog.inner_text() if dialog.is_visible() else ""
            raise
        finally:
            (out / "网页.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            edge.close()


def run():
    import uvicorn
    from riskapp.integrations.models import client as models
    from tools.browser.check_m17_ui import presets
    from tools.browser.check_m18_ui import save
    from tools.regression.check_t03 import free_ports

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
    out = next(p for i in range(1, 1000) if not (p := ROOT / f"var/checks/m23-ui-v{i}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    gateway, = free_ports(1)
    env = {k: v for k, v in os.environ.items()
           if not k.endswith(("_KEY", "_TOKEN", "_PROXY")) and not k.startswith(("RISK", "OPENAI_", "GATEWAY_"))}
    with TemporaryDirectory() as temp:
        work = Path(temp)
        save(work / "models.yaml", presets())
        (work / "market/index").mkdir(parents=True)
        for index in (ROOT / "var/market/index").glob("mkt-real-*.json"):
            shutil.copyfile(index, work / "market/index" / index.name)
            shutil.copyfile(index.parent.parent / index.name, work / "market" / index.name)
        shutil.copytree(ROOT / "var/study_v5", work / "study_v5")
        env.update(RISKAPP_DATA_DIR=temp, RISK_DB_PATH=str(work / "tasks.sqlite3"), PYTHONDONTWRITEBYTECODE="1",
                   OPENAI_AGENTS_DISABLE_TRACING="1", GATEWAY_API_KEY=secrets.token_urlsafe(32),
                   RISK_SERVICE_KEY=secrets.token_urlsafe(32), GATEWAY_URL=f"http://127.0.0.1:{gateway}/mcp")
        with (patch.dict(os.environ, env, clear=True),
              patch.object(models, "ACCESS_FILE", work / "model_access.json"),
              patch.object(models, "CONFIG_FILE", work / "models.yaml"),
              patch.object(models, "dotenv_values", return_value={})):
            from riskapp.integrations.models import storage as model_store
            from riskapp.app import app
            assert model_store.directory() == work / "local"
            model_store.migrate()
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(.1)
                assert server.started
                port = server.servers[0].sockets[0].getsockname()[1]
                subprocess.run([str(qa), "-B", "-X", "utf8", str(Path(__file__).resolve()), "--browser",
                                f"http://127.0.0.1:{port}", str(out)], check=True)
            finally:
                server.should_exit = True
                thread.join(10)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--browser":
        browser(sys.argv[2], Path(sys.argv[3]))
    else:
        run()
