"""M08 网页验证。隔离服务与临时任务库，在 Edge 中只运行预览与本地回归，不提交分析。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def verify(base, folder):
    from playwright.sync_api import sync_playwright

    errors, requests = [], Counter()
    proof = {"浏览器错误": errors, "页面宽度": {}, "模拟试算": {}, "文件": {},
             "说明": "空任务库、独立端口的实际服务。仅允许预览和回归请求，不提交分析，不调用外部模型。"}

    def intercept(route):
        req = route.request
        if req.url.startswith(base + "/"):
            path = req.url[len(base):]
            if req.method == "GET" or (req.method == "POST" and path in {
                    "/api/simulation/preview", "/api/simulation/regression"}):
                requests["GET" if req.method == "GET" else path] += 1
                return route.continue_()
        errors.append("已拦截非预期请求")
        return route.abort()

    with sync_playwright() as api:
        browser = api.chromium.launch(channel="msedge", headless=True)
        proof["Edge"] = browser.version
        page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce",
                                device_scale_factor=1, service_workers="block")
        page.set_default_timeout(12000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", intercept)
        page.add_init_script("""(() => {
          const p = CanvasRenderingContext2D.prototype;
          let points = [];
          window.ivStrokes = [];
          for (const op of ["beginPath", "moveTo", "lineTo", "stroke"]) {
            const original = p[op];
            p[op] = function(...args) {
              const value = Reflect.apply(original, this, args);
              if (this.canvas.id === "iv-chart") {
                if (op === "beginPath") points = [];
                else if (op === "stroke") {
                  if (this.strokeStyle === "#a8e7c0") window.ivStrokes = [];
                  if (["#a8e7c0","#f2bf6c","#ffffff"].includes(this.strokeStyle))
                    window.ivStrokes.push({color:this.strokeStyle, dash:this.getLineDash(), points});
                } else points.push(args);
              }
              return value;
            };
          }
        })()""")
        loc = page.locator

        def verify_preview(payload):
            rows = payload["snapshot"]["rows"]
            expiry = loc("#expiry").input_value()
            put = sorted([r for r in rows if r["expiry"] == expiry and r["side"] == "P"], key=lambda r: r["strike"])
            call = sorted([r for r in rows if r["expiry"] == expiry and r["side"] == "C"], key=lambda r: r["strike"])
            assert len(put) == len(call) == 7 and expiry == "2026-12-13"
            legends = loc(".chart-keys .legend:visible").all_inner_texts()
            assert legends == ["认购", "认沽", "正常基准"]
            canvas = loc("#iv-chart")
            box, paths = canvas.bounding_box(), page.evaluate("window.ivStrokes")
            assert [(s["color"], s["dash"]) for s in paths] == [
                ("#a8e7c0", []), ("#f2bf6c", []), ("#ffffff", [5, 5])]
            ivs = [r[key] for r in call + put for key in ["base_iv", "iv"]]
            pad = max(.002, .12 * (max(ivs) - min(ivs)))
            low, high = max(0, min(ivs) - pad), max(ivs) + pad
            strikes = [r["strike"] for r in put]
            points = []
            for path, data, key in zip(paths, [call, put, put], ["iv", "iv", "base_iv"]):
                assert len(path["points"]) == 7
                line = []
                for (x, y), row in zip(path["points"], data):
                    strike = strikes[0] + (x - 48) / (box["width"] - 66) * (strikes[-1] - strikes[0])
                    iv = high - (y - 15) / (box["height"] - 41) * (high - low)
                    assert abs(strike - row["strike"]) < 1e-8 and abs(iv - row[key]) < 1e-8
                    line.append([round(x, 3), round(y, 3), round(strike, 5), round(iv, 8)])
                points.append({"颜色": path["color"], "虚线": path["dash"], "点位(x,y,K,IV)": line})
            diffs = [round(b[3] - a[3], 6) for a, b in zip(points[2]["点位(x,y,K,IV)"], points[1]["点位(x,y,K,IV)"])]
            assert diffs == [.12, .12, .12, 0, 0, 0, 0]
            grid = loc("#sim-grid button[aria-pressed=true]")
            assert grid.get_attribute("data-expiry") == expiry
            assert grid.locator("span").all_inner_texts() == ["12"] * 3 + ["·"] * 4
            assert loc("#sim-grid button span[style]").count() == 3
            surface = loc("#sim-surface").inner_text()
            assert "局部 IV 变化" in surface and "百分点" in surface
            legs = loc("#sim-lines > .sim-table tbody tr")
            port = payload["portfolio"]
            for idx, leg in enumerate(port["positions"]):
                cells = legs.nth(idx).locator("td").all_inner_texts()
                assert leg["contract_id"] in cells[0] and leg["expiry"] in cells[0]
                assert ("认沽" if leg["side"] == "P" else "认购") in cells[1]
                assert ("买入" if leg["quantity"] > 0 else "卖出") in cells[2]
                assert str(abs(leg["quantity"])) in cells[2] and "基准" in cells[4]
                for cell, ref in zip(cells[5:], [100 * leg["iv_shock"], leg["gamma"], leg["vega"], leg["scenario_pnl"]]):
                    assert abs(float(cell.splitlines()[0].replace(",", "")) - ref) <= .00501
                assert ("主要贡献" in cells[-1]) == (leg["contract_id"] in port["main_contributors"])
            loc("#sim-lines details summary").click()
            holdings = loc("#sim-holdings").inner_text()
            assert "Gamma 敞口" in holdings and "Vega 敞口" in holdings and "绝对 Gamma 占比" in holdings
            loc("#sim-lines details summary").click()
            proof["I1预览"] = {"图例": legends, "画布": box, "到期日": expiry, "实际绘制反算": points,
                              "认沽冲击": diffs, "矩阵选中行": grid.get_attribute("aria-label"),
                              "#sim-surface": surface, "#sim-holdings": holdings,
                              "核验": "21个实绘点位与预览接口逐点相符，六腿冲击、Gamma、Vega、损益和主要贡献均匹配。"}

        def shot(name, selector=None):
            (loc(selector) if selector else page).screenshot(path=str(folder / (name + ".png")), animations="disabled")

        def width(w, h=900):
            page.set_viewport_size({"width": w, "height": h})
            actual = page.evaluate("document.documentElement.scrollWidth")
            proof["页面宽度"][w] = actual
            assert actual <= w, (actual, w)

        def ready():
            loc("#sim-preview .sim-status").wait_for()
            assert loc("#sim-error").is_hidden()
            assert loc("#snapshot-link").is_hidden()

        def inspect(name, status=None, pnl=None):
            ready()
            values = loc("#sim-preview").inner_text()
            proof["模拟试算"][name] = values
            if status:
                assert loc("#sim-preview .sim-status").inner_text() == status, values
            if pnl:
                assert pnl in values, values

        def select(field, value):
            loc("#sim-" + field).select_option(value)
            ready()

        try:
            page.goto(base, wait_until="networkidle", timeout=45000)
            for f in ["index.html", "core/style.css", "core/app.js", "analysis/simulation.js"]:
                file = ROOT / "riskapp/static" / f
                path = "/" if f == "index.html" else "/static/" + f + "?v=0.3.0"
                payload = page.request.get(base + path, max_redirects=0).body()
                assert payload == file.read_bytes()
                proof["文件"][f] = sha256(payload).hexdigest()
            loc("#snapshot-link").wait_for()
            assert loc("#sim-controls").is_hidden() and "模拟" not in loc("#sample").inner_text()
            market = loc("#sample").input_value()
            configured = loc("#start-task").is_enabled()
            proof["真实行情"] = loc("#chart-caption").inner_text()
            shot("01_工作台")
            with page.expect_response(base + "/api/simulation/preview") as response:
                loc("#sim-link").click()
            inspect("左翼重度", "超限", "-285,583.5")
            verify_preview(response.value.json())
            assert loc("#market-controls").is_hidden()
            assert loc("#sim-scenario option").count() == 9
            assert loc("#sim-portfolio option").count() == 8
            assert loc("#sim-strength").input_value() == "strong"
            assert loc("#sim-lines > .sim-table tbody tr").count() == 6
            assert loc("#start-task").is_enabled() == configured
            page.evaluate("scrollTo(0,0)")
            shot("02_模拟预警测试")
            for w in [1366, 1024, 900, 768, 390, 320]:
                width(w)
                if w in (1024, 390):
                    shot("03_模拟预警测试_" + str(w))
            width(1440)
            shot("04_预设持仓", "#sim-holdings")
            loc("#sim-grid button").first.click()
            assert "无 IV 变化" in loc("#chart-caption").inner_text()
            loc("#sim-edit").click()
            inputs = loc("#sim-lines input")
            assert inputs.count() == 6 and loc("#start-task").is_disabled()
            for el in inputs.all():
                el.fill("0")
            loc("#sim-apply").click()
            assert "非零" in loc("#edit-error").inner_text()
            loc("#sim-cancel").click()
            loc("#sim-edit").click()
            inputs.nth(4).fill("1500")
            loc("#sim-apply").click()
            loc("#sim-custom").wait_for()
            inspect("第5腿改为1500张", "正常", "+16,033.53")
            assert "相对预设" in loc("#sim-preview").inner_text()
            shot("05_临时试算", "#sim-holdings")
            select("strength", "light")
            assert loc("#sim-custom").is_visible()
            inspect("临时组合轻度", "正常", "+354.07")
            select("strength", "medium")
            assert loc("#sim-custom").is_visible()
            inspect("临时组合中度", "正常", "+371.44")
            select("strength", "strong")
            inspect("切换强度仍保留临时组合", "正常", "+16,033.53")
            loc("#sim-reset").click()
            loc("#sim-custom").wait_for(state="hidden")
            inspect("恢复预设", "超限", "-285,583.5")
            select("strength", "light")
            inspect("左翼轻度")
            select("strength", "medium")
            inspect("左翼中度")
            for code in ("S01", "S03", "S04", "S05", "S06", "S07", "S08", "S09"):
                select("scenario", code)
                assert loc("#sim-strength").is_disabled()
                if code == "S07":
                    select("portfolio", "P04")
                    inspect("平移提示", "提示", "-87,594")
                if code == "S09":
                    select("portfolio", "P01")
                    assert "降级数据" in loc("#source-badge").inner_text()
                    assert "降级数据" in loc("#sim-preview").inner_text()
                    shot("06_降级数据", "#sim-holdings")
                inspect(code)
            loc("#sim-batch").click()
            assert loc("#sim-batch").is_disabled()
            rows = loc("#sim-batch-rows tbody tr")
            rows.first.wait_for(timeout=60000)
            assert rows.count() == 88
            proof["批量回归"] = [loc("#sim-progress").inner_text(), loc(".batch-stats").inner_text()]
            assert loc(".batch-stats strong").all_inner_texts() == ["88", "88", "0", "0", "0"]
            shot("07_批量回归", "#sim-regression")
            filters = loc(".sim-filters select")
            filters.first.select_option("S02")
            assert rows.count() == 24
            filters.last.select_option("P02")
            assert rows.count() == 3
            proof["筛选左翼"] = rows.all_inner_texts()
            assert "预期 -285,583.5 元" in proof["筛选左翼"][-1]
            filters.first.select_option("S09")
            assert rows.count() == 1 and "降级数据" in rows.first.inner_text()
            filters.first.select_option("S02")
            loc(".sim-filters input").check()
            assert rows.count() == 0
            loc(".sim-filters input").uncheck()
            width(390)
            shot("08_小屏筛选", "#sim-regression")
            width(1366, 768)
            loc("#sim-close").click()
            loc("#market-link").click()
            loc("#snapshot-link").wait_for()
            assert loc("#sim-holdings").is_hidden() and loc("#sample").input_value() == market
            assert loc("#start-task").is_enabled() == configured
            # 仅模拟目录接口一次返回旧版服务的 404，其余接口仍使用完整服务。
            page.route(base + "/api/simulation/catalog", lambda r: r.fulfill(status=404, body="{}"), times=1)
            page.goto(base + "/?legacy#simulation", wait_until="networkidle")
            loc("#sim-retry").wait_for()
            proof["兼容旧服务"] = loc("#sim-error").inner_text()
            assert loc("#start-task").is_disabled()
            loc("#market-link").click()
            loc("#snapshot-link").wait_for()
            assert loc("#start-task").is_enabled() == configured
            loc("#sim-link").click()
            ready()
            assert requests["/api/simulation/regression"] == 1
            assert not errors, errors
            proof["请求"] = dict(requests)
            (folder / "实测.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2), encoding="utf-8")
            print(proof["批量回归"], requests, flush=True)
        except Exception:
            print(errors, loc("#sim-error").inner_text(), flush=True)
            shot("排查")
            raise
        finally:
            browser.close()


def run():
    import yaml
    from run_stack import LocalStack
    from tools.regression.check_t03 import free_ports

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
    out = next(path for n in range(1, 1000) if not (path := ROOT / f"var/checks/m08-ui-v{n}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    with TemporaryDirectory() as tmp:
        ports = free_ports(6)
        assert not set(ports).intersection({8765, 8785})
        config = yaml.safe_load((ROOT / "config/gateway.yaml").read_text(encoding="utf-8"))
        for port, service in zip(ports, config["services"].values()):
            service["url"] = f"http://127.0.0.1:{port}/mcp"
        cfg = Path(tmp) / "gateway.yaml"
        cfg.write_text(yaml.safe_dump(config), encoding="utf-8")
        base = f"http://127.0.0.1:{ports[5]}"
        with (out / "进程.log").open("w", encoding="utf-8") as log, LocalStack(
                cfg, ports[4], ports[5], db_path=Path(tmp) / "tasks.sqlite3", log=log) as stack:
            assert len(stack.children) == 6
            subprocess.run([str(qa), str(Path(__file__).resolve()), "--browser", base, str(out)],
                           check=True, cwd=ROOT)
            assert all(p.poll() is None for p in stack.children.values())


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--browser":
        verify(sys.argv[2], Path(sys.argv[3]))
    else:
        run()
