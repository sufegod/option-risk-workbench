"""M30 目录前端隔离验证。用 Edge 的页面接口核查 DOM 与布局，不模拟鼠标键盘。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.support.assets import static_file
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import gettempdir
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "riskapp/static"
BASE = "http://127.0.0.1:19999"
SKILLS = "/api/skills"
TOOLS = "/api/gateway/tools"
REFRESH = "/api/gateway/refresh"
PAIRS = {"historical_statistics": "case__history_stats", "scenario_analysis": "risk__scenario_compare"}


def save(path, data):
    with path.open("x", encoding="utf8") as output:
        json.dump(data, output, ensure_ascii=False, indent=2)


def browser(out, fixtures):
    from playwright.sync_api import expect, sync_playwright

    requests, errors, held = [], [], []
    facts = {
        "范围": "加载项目静态文件。目录为后端读取的公开元数据，网关可用集合、异常与网络时序为夹具。",
        "方式": "通过 DOM 属性和应用函数直接检查，不模拟输入，不访问正式服务，不调用金融工具或模型。",
        "错误": errors,
    }
    endpoints = {
        SKILLS: fixtures["skills"], TOOLS: fixtures["tools"],
        "/api/desk/catalog": {
            "portfolios": [{"id": "P02", "name": "虚值认沽空头集中", "quantities": [-600],
                            "legs": [{"days": 60, "side": "P", "ratio": 0.92}]}],
            "scenarios": [{"id": "S01", "name": "常态"}, {"id": "S02", "name": "左翼异常抬升", "strengths": ["medium", "strong"]}],
        },
        "/api/models": [], "/api/model-admin/overview": {"managed": False, "accounts": []},
        "/api/samples": [{"as_of": "2026-11-30", "source": "real", "data_id": "fixture"}],
        "/api/tasks": [],
        "/api/health": {"status": "ok", "service": "option-risk-web"},
        "/api/gateway/status": {"services": [{"tools": fixtures["tools"]["items"]}]},
    }
    reject = pause = None

    def route_request(route):
        r = route.request
        if not r.url.startswith(BASE + "/"):
            errors.append("阻止非隔离请求")
            return route.abort()
        url = urlsplit(r.url)
        path = url.path
        if path == "/":
            return route.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/"):
            return route.fulfill(path=static_file(STATIC, path))
        requests.append(r.method + " " + path + ("?" + url.query if url.query else ""))
        if path in {SKILLS, TOOLS} and url.query != "scope=all":
            errors.append("目录请求作用域异常 " + path)
        if path == reject:
            return route.fulfill(status=503, json={"detail": "隔离测试故障"})
        if path == pause:
            held.append(route)
            return None
        if path == REFRESH and r.method == "POST":
            return route.fulfill(json={"services": {}, "tools": []})
        if path in endpoints and r.method == "GET":
            return route.fulfill(json=endpoints[path])
        errors.append("意外接口 " + path)
        return route.abort()

    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        facts["Edge"] = edge.version
        page = edge.new_page(viewport={"width": 1366, "height": 900}, service_workers="block", reduced_motion="reduce")
        page.set_default_timeout(10000)
        page.route("**/*", route_request)
        page.on("pageerror", lambda error: errors.append(str(error)))
        loc = page.locator
        page.goto(BASE)
        page.evaluate("document.getElementById('directory').open=true")
        expect(loc("#skill-list details")).to_have_count(9)
        expect(loc("#tools details")).to_have_count(6)
        expect(loc("#start-task")).to_be_enabled()

        def read_counts(name, counts=(6, 3, 4, 2)):
            actual = []
            labels = []
            empty = []
            for listing in ("#skill-list", "#tools"):
                for scope, label in (("analysis", "风险分析"), ("qa", "报告问答")):
                    group = loc(f'{listing} .directory-group[data-scope="{scope}"]')
                    failed = reject == (SKILLS if listing == "#skill-list" else TOOLS)
                    assert group.count() == (0 if failed else 1), (name, listing, scope)
                    count = group.locator("details").count()
                    actual.append(count)
                    if failed:
                        continue
                    heading = group.locator("h3").inner_text()
                    assert heading == f"{label}（{count}）", heading
                    labels.append(heading)
                    if not count:
                        hint = group.locator(".empty").inner_text()
                        assert hint == ("暂无技能" if listing == "#skill-list" else "暂无可用工具")
                        empty.append([listing, heading, hint])
            assert tuple(actual) == counts, (name, actual, counts)
            totals = [loc(k).inner_text() for k in ("#skill-message", "#gateway-message")]
            for total, text, unit in zip((sum(counts[:2]), sum(counts[2:])), totals, ("项专业技能", "项可用工具")):
                if total:
                    assert f"{total} {unit}" in text, text
            assert not errors, errors
            facts[name] = {"总计": totals, "分组": labels,
                           "目录请求": [r for r in requests if r.split()[-1].split("?")[0] in {SKILLS, TOOLS, REFRESH}]}
            if empty:
                facts[name]["空分组提示"] = empty
            requests.clear()

        def update(column="skills", manual=True):
            page.evaluate("([type, manual]) => loadDirectory(type, manual)", [column, manual])
            assert all(requests.count(f"GET {p}?scope=all") == 1 for p in (SKILLS, TOOLS)), requests
            assert requests.count("POST " + REFRESH) == int(manual and column == "tools"), requests

        def jump(kind, item):
            result = page.evaluate("([kind, id]) => openDirectoryItem(kind, id)", [kind, item])
            target = loc(f"#{kind}-{item}")
            assert result and target.evaluate("e => e.open"), (item, result)
            expect(target.locator("summary")).to_be_focused()

        def layout(name):
            overflow = {}
            for width in (1366, 768, 390, 320):
                page.set_viewport_size({"width": width, "height": 900})
                delta = page.evaluate("""() => Math.max(
                    ...Array.from(document.querySelectorAll('#directory, .directory, .directory-group, .directory summary, .directory .details'),
                        e => e.scrollWidth - e.clientWidth), document.documentElement.scrollWidth - innerWidth
                )""")
                overflow[width] = delta
                assert delta <= 1, (name, width, delta)
                if width in (1366, 390):
                    page.screenshot(path=str(out / f"{name}_{width}.png"), full_page=True)
            page.set_viewport_size({"width": 1366, "height": 900})
            facts[name + "横向溢出像素"] = overflow

        assert not any(r.startswith("POST ") for r in requests)
        read_counts("初次加载")
        for item in fixtures["skills"]["items"]:
            code = loc(f"#skills-{item['id']} summary code").inner_text()
            assert item["id"] in code and item["version"] in code
            for tool in item["tools"]:
                expect(loc(f'#skills-{item["id"]} .references button[title="{tool}"]')).to_be_enabled()
                expect(loc(f'#tools-{tool} .references button[title="{item["id"]}"]')).to_be_enabled()
        facts["初次加载"]["双向关联核对数"] = sum(len(item["tools"]) for item in fixtures["skills"]["items"])
        layout("目录")
        report = loc("#skills-report_qa")
        report.evaluate("e => e.open=true")
        assert "关联 MCP 工具" not in report.inner_text()
        expect(report.locator(".references button")).to_have_count(0)
        facts["报告问答"] = "无直接工具，不显示关联工具栏"
        report.evaluate("e => e.open=false")
        for skill, tool in PAIRS.items():
            forward = loc(f'#skills-{skill} .references button[title="{tool}"]')
            backward = loc(f'#tools-{tool} .references button[title="{skill}"]')
            expect(forward).to_be_enabled()
            expect(backward).to_be_enabled()
            jump("tools", tool)
            jump("skills", skill)
            facts[skill] = {"双向展开并定位": True, "关联工具": forward.inner_text(), "关联技能": backward.inner_text()}
        layout("详情")
        update()
        read_counts("刷新技能后")
        for skill, tool in PAIRS.items():
            assert loc(f"#skills-{skill}[open], #tools-{tool}[open]").count() == 2
        facts["刷新技能后"]["保留已展开项目"] = 4
        endpoints[TOOLS] = fixtures["revoked"]
        update("tools")
        read_counts("历史统计工具撤权", (6, 3, 4, 1))
        lost = loc('#skills-historical_statistics .references button[title="case__history_stats"]')
        expect(lost).to_be_disabled()
        expect(lost).to_contain_text("暂不可用")
        assert not page.evaluate("openDirectoryItem('tools','case__history_stats')")
        endpoints[TOOLS] = fixtures["analysis"]
        update("tools", manual=False)
        read_counts("问答工具均不可用", (6, 3, 4, 0))
        expect(loc('#tools [data-scope="qa"]')).to_contain_text("暂无可用工具")
        expect(loc('#skill-list [data-scope="qa"] .references button:enabled')).to_have_count(0)
        endpoints[TOOLS] = fixtures["tools"]
        update("tools", manual=False)
        read_counts("恢复授权后")
        expect(lost).to_be_enabled()
        jump("tools", "case__history_stats")
        endpoints[SKILLS], endpoints[TOOLS] = fixtures["missing_skills"], fixtures["missing_tools"]
        update()
        read_counts("单项问答规则缺失", (6, 2, 4, 2))
        assert fixtures["missing_skills"]["warnings"]
        expect(loc("#skill-message")).to_contain_text(fixtures["missing_skills"]["warnings"][0])
        expect(loc('#tools-risk__scenario_compare .references button:enabled')).to_have_count(0)
        endpoints[SKILLS], endpoints[TOOLS] = fixtures["skills"], fixtures["tools"]
        for reject, counts, message in ((TOOLS, (6, 3, 0, 0), "#gateway-message"),
                                        (SKILLS, (0, 0, 4, 2), "#skill-message")):
            update()
            read_counts(reject + "故障", counts)
            expect(loc(message)).to_contain_text("暂不可用")
        reject = None
        update()
        read_counts("故障恢复")
        # 先悬置一份旧目录响应，再刷新并回送旧的缺项数据，确认不会覆盖新状态。
        pause = SKILLS
        page.evaluate("() => { window.pendingCatalog = loadDirectory('skills', true); }")
        with_limit = 0
        while not held and with_limit < 100:
            page.wait_for_timeout(20)
            with_limit += 1
        assert len(held) == 1, requests
        pause = None
        page.evaluate("() => loadDirectory('skills', true)")
        held.pop().fulfill(json={"items": [], "warnings": ["过期目录"]})
        page.evaluate("window.pendingCatalog")
        read_counts("过期应答不覆盖")
        expect(loc("#skill-message")).not_to_contain_text("过期目录")
        edge.close()
    save(out / "界面.json", facts)
    print("M30 隔离 Edge 目录验证通过", out)


def main():
    sys.path.insert(0, str(ROOT))
    from riskapp.qa import orchestrator as report_qa
    from riskapp.integrations.mcp.client import BUILTIN_TITLES
    from riskapp.integrations.mcp.qa_tools import QA_TOOL_DETAILS
    from riskapp.agent.catalog import public_skills, public_tools

    aliases = set(BUILTIN_TITLES)
    fixtures = {"skills": public_skills(), "tools": public_tools(aliases),
                "analysis": public_tools(aliases - set(QA_TOOL_DETAILS)),
                "revoked": public_tools(aliases - {"case__history_stats"})}
    read_skill = report_qa._skill

    def missing(name):
        if name == "scenario_analysis":
            raise FileNotFoundError("模拟丢失")
        return read_skill(name)

    with patch.object(report_qa, "_skill", side_effect=missing):
        fixtures.update(missing_skills=public_skills(), missing_tools=public_tools(aliases))
    out = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/m30-ui-v{n}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    save(out / "版本.json", {
        f.relative_to(ROOT).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in [Path(__file__).resolve(), ROOT / "riskapp/agent/catalog.py", *STATIC.rglob("*.*")] if f.is_file()
    })
    qa = os.environ.get("QA_PYTHON") or Path(gettempdir()) / "option-risk-qa/Scripts/python.exe"
    subprocess.run([str(qa), "-B", "-X", "utf8", str(Path(__file__).resolve()), "--browser", str(out)],
                   input=json.dumps(fixtures).encode("utf8"), check=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--browser"]:
        browser(Path(sys.argv[2]), json.load(sys.stdin))
    else:
        main()
