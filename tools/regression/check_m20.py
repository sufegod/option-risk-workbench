"""在临时目录及独立端口复演 M20。真实网页、网关与四个业务服务，厂商 HTTP 使用受控响应。

用项目解释器运行 python -m tools.regression.check_m20。QA_PYTHON 指向装有 Playwright 的解释器。
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from hashlib import sha256
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.browser.check_m18_ui import PREVIEW, TASKS, save, verify_report_intro, verify_report_screen


def verify_impact(risk, name):
    """独立按已知合约名单复算，不依赖业务代码的关联函数或去重结果。"""
    p = risk["portfolio"]
    legs = {x["contract_id"]: x for x in p["positions"] if x["quantity"]}
    impact = p["impact"]
    rows = {r["key"]: r for r in impact["by_feature"]}
    assert impact["complete"] and risk["alert_level"] == (2 if name == "P01" else 3)
    assert set(rows) == {k for k, f in risk["features"].items() if f["level"]}
    for key, row in rows.items():
        assert row["level"] == risk["features"][key]["level"]
        assert set(row["contracts"]) == {cid for cid, leg in legs.items() if key in {x["key"] for x in leg["links"]}}

    def verify(row, ids):
        assert set(row["contracts"]) == ids and row["count"] == len(ids) == len(row["contracts"])
        assert row["quantity"] == sum(abs(legs[i]["quantity"]) for i in ids)
        if not ids:
            return
        for key in ("gamma", "vega"):
            values = [legs[i][key] for i in ids]
            total = sum(abs(leg[key]) for leg in legs.values())
            gross = sum(map(abs, values))
            assert isclose(row[key], sum(values), abs_tol=1e-6)
            assert isclose(row["gross_" + key], gross)
            assert isclose(row[key + "_share"], gross / total) and 0 <= row[key + "_share"] <= 1
            winner = row["top_" + key]
            assert winner in ids and isclose(abs(legs[winner][key]), max(map(abs, values)))

    union = set().union(*(x["contracts"] for x in rows.values()))
    verify(impact["overall"], union)
    memberships = {kind: set().union(*(x["contracts"] for x in rows.values() if x["kind"] == kind))
                   for kind in ("direct", "regional")}
    for kind, ids in memberships.items():
        verify(impact[kind], ids)
    for row in impact["terms"]:
        verify(row, {i for i, x in legs.items() if x["expiry"] == row["expiry"]})
    if name.startswith("A"):
        qty = int(name[1:])
        assert risk["as_of"] == "2024-08-06" and p["id"] == "P02" and p["scenario_pnl"] is None
        assert set(rows) == {"iv_deviation"}
        node = risk["features"]["iv_deviation"]["location"]
        assert node["tenor_days"] == 60 and node["node"] == "put25"
        verify(rows["iv_deviation"], {"10006743"} if qty else set())
        leg = next(x for x in p["positions"] if x["contract_id"] == "10006743")
        assert leg["quantity"] == qty and leg["vega"] == qty * 3200
        if qty:
            assert impact["status"] == "linked" and impact["primary"] == "vega"
            assert leg["previous_iv"] == .165 and leg["base_iv"] == .162 and isclose(leg["iv_change"], -.003)
            assert isclose(leg["vega_share"], abs(qty) * 3200 / (3782000 + abs(qty) * 3200))
            assert impact["overall"]["vega_share"] == leg["vega_share"]
        else:
            assert impact["status"] == "unlinked" and not union and not leg.get("links")
    elif name == "P01":
        assert risk["as_of"] == "2026-11-30" and p["id"] == "P01" and p["scenario_pnl"] is None
        assert set(rows) == {"rr25_change"} and not union and impact["status"] == "unlinked"
        assert len(legs) == 6 and impact["show_terms"]
        months = {t["expiry"][:7]: t["vega"] for t in impact["terms"]}
        assert months["2027-01"] == -97600 and months["2027-03"] == 121900
    elif name == "B":
        assert risk["as_of"] == "2024-10-10" and p["id"] == "P05" and p["scenario_pnl"] is None
        assert set(rows) == {"iv_deviation", "rr25_change", "term_spread"}
        assert all(row["level"] == 3 for row in rows.values())
        iv = {"10007981", "10007983", "10007985", "10007987"}
        term = iv | {"10007989", "10007991"}
        verify(rows["iv_deviation"], iv)
        verify(rows["term_spread"], term)
        verify(rows["rr25_change"], set())
        assert len(union) == 6 and round(impact["overall"]["vega_share"], 4) == .7046
        assert round(rows["iv_deviation"]["vega_share"], 4) == .4033
        assert impact["show_terms"] and impact["overall"]["vega"] == -524000 and p["vega"] == 994000
        assert {r["days"]: r["vega"] for r in impact["terms"]} == {
            13: -428000, 48: -1644000, 76: 1548000, 167: 1518000}
    elif name == "S06":
        assert risk["simulation"]["scenario"] == name and p["id"] == "P06"
        assert impact["primary"] == "gamma" and set(rows) == {"concentration"}
        assert rows["concentration"]["kind"] == "regional"
        verify(impact["direct"], set())
        verify(impact["regional"], {f"SIM{d}{side}3000" for d in ("261127", "261213") for side in "CP"})
        assert p["scenario_pnl"] == 0 and p["status"] == "normal"
    elif name == "S02":
        assert risk["simulation"]["scenario"] == name and p["id"] == "P02"
        assert p["scenario_pnl"] < -p["budget"] and p["status"] == "breach"
        for key in ("iv_deviation", "rr25_change"):
            verify(rows[key], {"SIM261213P2760"})
        verify(rows["curvature"], {"SIM261213P2910"})
        assert len(union) == 2
    return {
        "状态": impact["status"], "汇总": impact["summary"], "方向说明": impact["details"],
        "分项": {k: {f: row[f] for f in ("level", "kind", "contracts", "vega_share", "gamma_share")}
                  for k, row in rows.items()},
        "合计": impact["overall"], "全仓净Vega": p["vega"],
        "各期限净Vega": {r["days"]: r["vega"] for r in impact["terms"]}, "模拟损益": p["scenario_pnl"],
        "主要合约": [{k: l.get(k) for k in ("contract_id", "quantity", "previous_iv", "base_iv", "iv_change",
                                      "vega", "vega_share", "gamma", "gamma_share", "links")}
                   for cid, l in legs.items() if cid in union],
    }


def verify_archive(name, request, task, doc, md, book):
    """从下载的 Markdown 解析逐腿表和调用记录，分别与任务、JSON 对照。"""
    risk = task["result"]["risk"]
    assert doc["rule_version"] == risk["rule_version"] and f"规则版本　{doc['rule_version']}" in md
    assert doc["data_id"] == risk["data_id"] == task["inputs"]["data_id"] == task["result"]["data_id"]
    assert f"任务快照　{doc['data_id']}" in md and f"任务编号　{doc['trace_id']}" in md
    assert task["trace_id"] == doc["trace_id"]
    sim = doc["source"] == "simulated"
    field = "simulation" if sim else "workbench"
    legs = doc["portfolio"]["positions"]
    edited = name in {"A-1", "A600", "A0"}
    amounts = [leg["quantity"] for leg in legs] if edited else None
    assert request["workbench"]["quantities"] == risk[field]["quantities"] == doc[field]["quantities"] == amounts
    source = "自定义张数" if edited else "预设张数"
    assert f"（{source}）" in doc["reading"]["heading"]
    assert all(label not in book for label in ("【模拟持仓】", doc["portfolio"]["id"], doc["portfolio"]["name"], source))
    if not sim:
        base_id = doc[field]["base_data_id"]
        assert base_id != doc["data_id"] and f"原始行情　{base_id}" in md

    calls = doc["analysis"]["model_calls"]
    assert calls == task["result"]["model_calls"] and [c["stage"] for c in calls] == ["规划", "报告解读"]
    lines = md.splitlines()
    for c in calls:
        tokens = "缺失" if c["total_tokens"] is None else c["total_tokens"]
        assert c["actual_model"] == request["model"] and c["latency_ms"] is not None
        expected = f"- {c['stage']}，接口返回 {c['actual_model']}，{tokens} tokens，{c['latency_ms']} ms。"
        assert lines.count(expected) == 1, expected

    def share(v):
        if v is None:
            return "—"
        if 0 < v < .00001:
            return "<0.001%"
        return f"{v:.3%}" if 0 < v < .01 else f"{v:.2%}"

    start = next(i for i, x in enumerate(lines) if x.startswith("| 合约 | 到期日 | 类型 |"))
    rows = [list(map(str.strip, line.split("|")[1:-1])) for line in lines[start+2:start+2+len(legs)]]
    assert not lines[start+2+len(legs)].startswith("|")
    for row, leg in zip(rows, legs, strict=True):
        assert len(row) == 14 and row[:3] == [leg["contract_id"], leg["expiry"], "认沽" if leg["side"] == "P" else "认购"]
        assert [float(v) for v in row[3:6]] == [leg[k] for k in ("strike", "quantity", "multiplier")]
        assert row[6:9] == [f"{leg[g]:,.2f}" for g in ("delta", "gamma", "vega")]
        assert row[9] == (f"{leg['scenario_pnl']:,.2f}" if sim else f"{leg['base_iv']:.2%}")
        if not leg["quantity"]:
            assert row[10:] == ["已移除", "—", "—", "—"]
            continue
        assert all(item["name"] in row[10] and item["basis"] in row[10] for item in leg["links"])
        diff = leg["iv_change"]
        assert row[11] == ("—" if diff is None else f"{diff * 100:+.4f}")
        assert row[12:] == [share(leg["vega_share"]), share(leg["gamma_share"])]
    return {"张数来源": source, "逐腿核对数": len(rows), "规则版本": doc["rule_version"],
            "任务快照一致": True, "模型调用记录一致": True,
            "模拟模型调用": [{k: c[k] for k in ("stage", "actual_model", "total_tokens", "latency_ms")} for c in calls]}


def browser(base, out):
    from playwright.sync_api import expect, sync_playwright

    posts, errors = [], []
    facts = {"样本": {}, "宽度": {}, "错误": errors}

    def restrict(route):
        req = route.request
        if not req.url.startswith(base + "/"):
            errors.append("拦截非本轮网页请求")
            return route.abort()
        if req.method == "POST":
            path = req.url[len(base):]
            assert path in {TASKS, PREVIEW}
            posts.append(path)
        return route.continue_()

    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        facts["Edge"] = edge.version
        page = edge.new_page(viewport={"width": 1366, "height": 912}, service_workers="block", reduced_motion="reduce")
        page.set_default_timeout(30000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", restrict)
        loc = page.locator

        def get(path):
            response = page.request.get(base + path)
            assert response.ok, (path, response.status)
            return response

        def capture(name):
            for w in (1366, 768, 390, 320):
                page.set_viewport_size({"width": w, "height": 912})
                width = page.evaluate("document.documentElement.scrollWidth")
                assert width <= w, (name, w, width)
                facts["宽度"].setdefault(name, {})[w] = width
                if w in (1366, 390):
                    loc("#position-panel").screenshot(path=out / f"{name}_{w}.png", animations="disabled")
            page.set_viewport_size({"width": 1366, "height": 912})

        def run_case(name, *, local=False):
            path = PREVIEW if local else TASKS
            assert len(posts) == len(facts["样本"])
            with page.expect_response(lambda r: r.url == base + path and r.request.method == "POST") as event:
                loc("#start-task").click()
            response = event.value
            assert response.ok and posts[-1] == path, response.status
            if local:
                expect(loc("#start-task")).to_be_enabled()
                expect(loc("#report-block")).to_be_hidden()
                facts["样本"][name] = {"卡片": loc("#tab-position").inner_text()}
                return response.json()["risk"]
            trace = response.json()["trace_id"]
            expect(loc("#trace-id")).to_have_text(trace)
            page.wait_for_function("""() => ['completed','failed','partial'].includes(
                document.querySelector('#task-status').dataset.status)""", timeout=90000)
            expect(loc("#task-status")).to_have_attribute("data-status", "completed")
            expect(loc("#start-task")).to_be_enabled()
            url = TASKS + "/" + trace
            expect(loc("#report-json")).to_have_attribute("href", url + "/report.json")
            expect(loc("#report-md")).to_have_attribute("href", url + "/report.md")
            task = get(url).json()
            risk = task["result"]["risk"]
            report = get(url + "/report.json").json()
            md = get(url + "/report.md").body().decode("utf8").replace("\r\n", "\n")
            assert report["portfolio"] == risk["portfolio"] and report["alert_level"] == risk["alert_level"]
            reading = report["reading"]
            book = next(s["text"] for s in reading["sections"] if s["id"] == "portfolio")
            assert book in loc("#highlights p").all_text_contents()
            heading, summary = verify_report_intro(report, md)
            assert loc("#result-meta").text_content().startswith(heading)
            assert summary == loc("#narrative").text_content()
            assert book.replace("\n", "\n\n") in md
            assert "抵销率" not in md and "完全对冲" not in book
            loc("#tab-position").click()
            expect(loc("#position-panel")).to_be_visible()
            state = verify_impact(risk, name)
            state.update(verify_report_screen(loc, task, report))
            state.update(verify_archive(name, response.request.post_data_json, task, report, md, book))
            panel = loc("#position-panel").inner_text()
            card = loc("#tab-position").inner_text()
            assert "【模拟持仓】" in panel
            assert state["汇总"] in loc("#sim-preview").text_content()
            if name in ("A-600", "A-1", "A600"):
                # 仅一份关联合约时，摘要直接定位头寸、参与节点及条件性影响。
                quantity = int(name[1:])
                direction = "上升" if quantity < 0 else "下降"
                side = "空头" if quantity < 0 else "多头"
                assert all(x in summary for x in (f"{abs(quantity)} 张", "2024-09-25", "2.35 元", "认沽",
                                                  "参与", "绝对 Vega", "隐含波动率" + direction, side))
                assert all(x in book for x in ("60 个交易日", "10006743", "16.50%", "降至 16.20%"))
                assert "上一交易日" in book or "前一交易日" in book
            elif name == "P01":
                assert "本次预警对持仓的直接影响较小" in summary and "跨期" in summary
                assert all(x in summary for x in ("2027-01", "2027-03", "两组持仓可能同时承压"))
                assert "-97,600" in panel and "121,900" in panel
            else:
                assert state["汇总"] in summary or state["汇总"] in book
                assert state["汇总"] in md
            assert all(l["contract_id"] in panel for l in risk["portfolio"]["positions"] if l["quantity"])
            assert all(l["contract_id"] in md for l in risk["portfolio"]["positions"] if l["quantity"])
            if name == "B":
                assert all(x in panel and x in md for x in ("70.46%", "40.33%", "-524,000", "994,000",
                           "-428,000", "-1,644,000", "1,548,000", "1,518,000"))
                assert "70.46%" in card
                assert "portfolio" in reading["model_sections"], reading["fallback_details"]
                assert "关联持仓净 Vega 为负，全仓净 Vega 为正" in book
            if name in ("A-600", "A600"):
                assert "33.67%" in card and "33.67%" in panel and "33.67%" in md
            if name == "A-1":
                assert "0.085%" in card and "0.085%" in panel and "0.085%" in md
            if name == "A0":
                assert "未发现关联" in card
            if name == "S02":
                assert "已超过限额" in card and "模拟情景净损失限额" in panel and "情景损益估算" in md
            if name in ("S02", "S06"):
                display = risk["portfolio"]["limit_display"]
                assert all(x in panel and x in md for x in ("限额占用率", display["usage"], display["status"]))
                assert not any(x in panel + card + md for x in ("教学预算", "教学风险预算", "模拟预算"))
            else:
                decision = risk["portfolio"]["impact"]["judgment"]
                assert decision and loc("#sim-preview .impact-text strong").text_content() == decision
                assert decision in summary and decision in md, (decision, summary)
                assert "限额" not in panel + card and "情景损益估算（元）" not in panel
            if name == "S06":
                assert "Gamma" in card and "99.28%" in panel and "99.28%" in md
                assert "落在预警区域" in card
            for skill in ("portfolio", "report"):
                assert report["analysis"]["skill_versions"][skill] == versions[skill]
                assert f"- {skill} v{versions[skill]} · " in md
            state.update(卡片=card, 逐项展示=loc("#sim-preview").inner_text(), 报告持仓段=book,
                         报告题头=heading, 核心研判=summary, 网页与双格式题头及正文一致=True,
                         持仓段与网页及Markdown一致=True, JSON持仓与任务一致=True,
                         技能版本=report["analysis"]["skill_versions"], 工具=[i["tool"] for i in task["plan"]],
                         市场等级=risk["alert_level"], 快照=report["data_id"],
                         样本日=risk["as_of"], 模型采纳段=reading["model_sections"])
            facts["样本"][name] = state
            if name in ("A-600", "B", "P01", "S06", "S02"):
                capture(name)
            print(name, state["汇总"], flush=True)
            return risk

        try:
            page.goto(base, wait_until="networkidle")
            assert not get(TASKS).json()
            versions = {s["id"]: s["version"] for s in get("/api/skills").json()}
            loc("#trade-year").select_option("2024")
            loc("#trade-month").select_option("08")
            loc("#trade-day").select_option("06")
            loc("#sim-portfolio").select_option("P02")
            a = run_case("A-600")
            for qty in (-1, 600, 0):
                old = loc("#position-panel").inner_text(), loc("#report-json").get_attribute("href")
                loc("#position-edit").click()
                loc("#draft-legs input").nth(2).fill(str(qty))
                loc("#sim-apply").click()
                expect(loc("#draft-message")).to_be_visible()
                assert old == (loc("#position-panel").inner_text(), loc("#report-json").get_attribute("href"))
                changed = run_case("A" + str(qty))
                assert changed["features"] == a["features"] and changed["triggers"] == a["triggers"]
            facts["编辑"] = "三次应用均零额外提交，旧结果及下载链接保留。运行后五项市场特征与主触发项均不变。"
            loc("#sim-edit").click()
            loc("#sim-reset").click()
            expect(loc("#sim-custom")).to_be_hidden()
            loc("#trade-month").select_option("10")
            loc("#trade-day").select_option("10")
            loc("#sim-portfolio").select_option("P05")
            run_case("B")
            loc("#trade-year").select_option("2026")
            loc("#trade-month").select_option("11")
            loc("#trade-day").select_option("30")
            loc("#sim-portfolio").select_option("P01")
            run_case("P01")
            loc("#source-simulated").check()
            for scenario, pid in (("S06", "P06"), ("S02", "P02")):
                loc("#sim-scenario").select_option(scenario)
                loc("#sim-portfolio").select_option(pid)
                run_case(scenario)
            loc("#settings summary").click()
            loc("#provider").select_option("local")
            loc("#sim-scenario").select_option("S01")
            loc("#sim-portfolio").select_option("P01")
            quiet = run_case("常态", local=True)
            assert quiet["alert_level"] == 0 and quiet["portfolio"]["impact"]["status"] == "no_alert"
            loc("#sim-portfolio").select_option("")
            blank = run_case("未导入", local=True)
            assert not blank["portfolio"]["positions"] and "未导入" in loc("#position-answer").inner_text()
            assert not errors and posts == [TASKS] * 8 + [PREVIEW] * 2 and len(get(TASKS).json()) == 8
            facts["提交"] = {"隔离任务": 8, "本地试算": 2}
            save(out / "实测.json", facts)
        except Exception:
            page.screenshot(path=out / "定位.png", full_page=True)
            save(out / "定位.json", facts)
            raise
        finally:
            edge.close()


def run():
    import httpx
    import uvicorn
    import yaml

    from riskapp.integrations.models import client as models
    from run_stack import LocalStack
    from tools.browser.check_m17_ui import presets
    from tools.regression.check_t03 import free_ports

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
    out = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/m20-ui-v{n}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)

    def hashes():
        files = [Path(__file__), ROOT / "tools/browser/check_m18_ui.py", ROOT / "pyproject.toml", *ROOT.glob("riskapp/**/*.py"),
                 *ROOT.glob("riskapp/static/**/*.*"), *ROOT.glob("skills/*/*/SKILL.md")]
        return {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest() for p in files}

    version = hashes()
    ports = free_ports(6)
    assert not set(ports).intersection({8765, 8770, 8771, 8772, 8773, 8774})
    key = secrets.token_hex(20)
    calls = []
    original = httpx.AsyncHTTPTransport.handle_async_request

    async def transport(this, request):
        if request.url.host == "127.0.0.1" and request.url.port == ports[4]:
            return await original(this, request)
        assert request.url.host == "api.deepseek.com" and request.method == "POST"
        assert request.headers.get("authorization") == "Bearer " + key
        raw = json.loads(request.content)
        payload = json.loads(raw["messages"][-1]["content"])
        if "必要工具" in payload:
            calls.append("规划")
            answer = {"steps": [{"tool": t, "run_if": "on_alert" if t.startswith("case__") else "always",
                                 "arguments": {"mode": "comprehensive"} if t.startswith("risk__") else {}}
                                for t in payload["必要工具"]]}
        else:
            assert payload["格式"] == "reading-v1"
            info = payload["组合"]
            assert "异常关联" in info and "10006743" not in str(payload)
            item = info.get("关联持仓去重", {})
            calls.append({"来源": payload["来源"], "关联去重": item, "全仓净Vega": info["净Vega"],
                          "各期限": info.get("全仓按实际期限分组")})
            assert payload["需要字段"] == ["summary", "market", "portfolio"]
            answer = {"watch": "夹具越界核查事项", "cases": "夹具越界历史解读"}
            if item.get("合约数") == 6:
                assert item["净Vega"] == "负" and info["净Vega"] == "正"
                assert len(info["全仓按实际期限分组"]) == 4
                answer["portfolio"] = "关联持仓净 Vega 为负，全仓净 Vega 为正。近期与远期的波动未必同向，需要拆开核对。"
        return httpx.Response(200, json={"id": "fixture", "model": raw["model"], "created": 1,
                              "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
                              "message": {"role": "assistant", "content": json.dumps(answer)}}]})

    env = {k: v for k, v in os.environ.items() if not k.endswith(("_KEY", "_TOKEN", "_PROXY"))
           and not k.startswith(("RISK", "OPENAI_", "GATEWAY_"))}
    with TemporaryDirectory() as temp:
        work = Path(temp)
        config = yaml.safe_load((ROOT / "config/gateway.yaml").read_bytes())
        for port, service in zip(ports, config["services"].values()):
            service.update(url=f"http://127.0.0.1:{port}/mcp", enabled=True, timeout=40)
        path = work / "gateway.yaml"
        path.write_text(yaml.safe_dump(config), encoding="utf-8")
        save(work / "models.yaml", presets())
        # 仅复制公开的基础行情和研究索引，排除工作台快照、正式任务和本地账户。
        (work / "market/index").mkdir(parents=True)
        for index in (ROOT / "var/market/index").glob("mkt-real-*.json"):
            shutil.copyfile(index, work / "market/index" / index.name)
            shutil.copyfile(index.parent.parent / index.name, work / "market" / index.name)
        shutil.copytree(ROOT / "var/study_v5", work / "study_v5")
        env.update(RISKAPP_DATA_DIR=temp, RISK_DB_PATH=str(work / "tasks.sqlite3"), PYTHONDONTWRITEBYTECODE="1",
                   OPENAI_AGENTS_DISABLE_TRACING="1", GATEWAY_API_KEY=secrets.token_urlsafe(32),
                   RISK_SERVICE_KEY=secrets.token_urlsafe(32), GATEWAY_URL=f"http://127.0.0.1:{ports[4]}/mcp")
        with (patch.dict(os.environ, env, clear=True),
              patch.object(models, "ACCESS_FILE", work / "model_access.json"),
              patch.object(models, "CONFIG_FILE", work / "models.yaml"),
              patch.object(models, "dotenv_values", return_value={"DEEPSEEK_API_KEY": key}),
              patch.object(httpx.AsyncHTTPTransport, "handle_async_request", transport),
              LocalStack(path, ports[4], None, log=subprocess.DEVNULL)):
            from riskapp.integrations.models import storage as model_store
            from riskapp.app import app

            assert model_store.directory() == work / "local"
            model_store.migrate()
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=ports[5], log_level="error"))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(.1)
                assert server.started
                subprocess.run([str(qa), "-B", "-X", "utf8", str(Path(__file__).resolve()), "--browser",
                                f"http://127.0.0.1:{ports[5]}", str(out)], check=True)
                assert calls[::2] == ["规划"] * 8 and len(calls) == 16
                end = hashes()
                changed = [p for p in set(end) | set(version) if end.get(p) != version.get(p)]
                assert not changed, f"测试期间源码变化，请用最后版本重跑。{changed}"
                save(out / "版本.json", version)
                print("M20 隔离网页验证通过，未访问外部模型。", flush=True)
            finally:
                save(out / "模拟请求.json", calls)
                server.should_exit = True
                thread.join(timeout=15)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("本工具需要启用断言")
    if sys.argv[1:2] == ["--browser"]:
        browser(sys.argv[2], Path(sys.argv[3]))
    else:
        run()
