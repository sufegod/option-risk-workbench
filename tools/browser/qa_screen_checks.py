"""在问答页面检查布局，留存真实浏览器截图和相对坐标。"""

if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import argparse
import json
import re
import tempfile
from itertools import pairwise
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from tools.validation.check_report_qa import log, save


def dimensions(page):
    return page.evaluate("""()=>{
      const q=s=>document.querySelector(s), r=s=>q(s).getBoundingClientRect();
      return {view:[innerWidth,innerHeight],dpr:devicePixelRatio,modal:q('#qa-main').inert,
        shade:!q('#qa-shade').hidden, width:r('#qa-panel').width,
        gap:r('#qa-panel').left-r('#qa-main').right,top:r('#qa-panel').top,bottom:r('#qa-panel').bottom,
        send:q('#qa-send').offsetHeight?r('#qa-send').bottom:null,
        turns:q('#qa-turns').clientHeight, overflow:q('#qa-turns').scrollWidth-q('#qa-turns').clientWidth};
    }""")


def scroll_to(locator):
    locator.evaluate("""e=>{let t=document.querySelector('#qa-turns');
        t.scrollTop+=e.getBoundingClientRect().top-t.getBoundingClientRect().top-8}""")


def check(box, compose):
    w, h = box["view"]
    assert box["modal"] == box["shade"] == (w < 1110)
    assert box["overflow"] <= 1 and box["turns"] > 60
    assert box["top"] >= -1 and box["bottom"] <= h + 1
    assert w < 1110 or box["gap"] >= 0
    assert (0 < box["send"] <= h + 1) if compose else (box["send"] is None)


def align(page):
    page.locator("#report-block").evaluate("""e=>window.scrollTo({
       top:scrollY+e.getBoundingClientRect().top-16,behavior:'instant'})""")
    page.wait_for_timeout(200)


def table(page):
    return page.evaluate("""()=>{
        let g=[...document.querySelectorAll('.qa-grid')].sort(
          (a,b)=>(b.scrollWidth-b.clientWidth)-(a.scrollWidth-a.clientWidth))[0];
        const rect=e=>e.getBoundingClientRect(), first=g.querySelector("th"),last=g.querySelector("th:last-child");
        let t=document.querySelector('#qa-turns'); t.scrollTop+=rect(g).top-rect(t).top-8;
        g.scrollLeft=g.scrollWidth;
        return {scroll:g.scrollLeft,width:g.clientWidth,table:g.scrollWidth,sticky:rect(first).left-rect(g).left,
            gap:rect(last).left-rect(first).right,tail:rect(g).right-rect(last).right}
    }""")


def screens(page, work, out):
    loc = page.locator
    before = len(log(work))
    proof = []
    draft = "未发送的跨屏测试草稿"
    loc("#qa-input").fill(draft)
    page.evaluate("document.querySelectorAll('.qa-data').forEach(x=>x.open=true)")
    for w, h in (
        (1536, 960),
        (1280, 720),
        (1110, 360),
        (1024, 768),
        (390, 844),
        (320, 568),
        (640, 320),
        (1536, 960),
    ):
        page.set_viewport_size({"width": w, "height": h})
        align(page)
        box = dimensions(page)
        proof.append(box)
        scroll_to(loc(".qa-answer").nth(-2))
        page.screenshot(path=out / f"长答_{w}.png")
        box["grid"] = grid = table(page)
        page.screenshot(path=out / f"宽表_{w}.png")
        scroll_to(loc(".qa-turn svg").last)
        page.screenshot(path=out / f"图形_{w}.png")
        if w < 1110:
            page.keyboard.press("Escape")
            expect(loc("#qa-panel")).to_be_hidden()
            assert not loc("#qa-main").evaluate("e=>e.inert")
            loc("#qa-toggle").click()
            expect(loc("#qa-input")).to_have_value(draft)
            box["关闭重开保留草稿"] = True
        save(out / "屏幕.json", proof)
        check(box, True)
        assert (
            grid["scroll"] > 0
            and abs(grid["sticky"]) <= 1
            and min(grid["gap"], grid["tail"]) >= -1
        )
    loc("#qa-input").fill("")
    assert before == len(log(work))


def zoom(work, out, base):
    proof = json.loads((out / "实测.json").read_bytes())["2026-11-30"]
    trace = proof["任务"]
    before = len(log(work))
    checks = []
    with (
        sync_playwright() as pw,
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp,
    ):
        # 只在本次测试的临时配置目录加载无权限扩展，用浏览器原生缩放核对断点。
        ext = Path(tmp) / "zoom"
        ext.mkdir()
        (ext / "manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 3,
                    "name": "Local zoom check",
                    "version": "1.0",
                    "background": {"service_worker": "zoom.js"},
                }
            ),
            encoding="utf8",
        )
        (ext / "zoom.js").write_text(
            "chrome.runtime.onInstalled.addListener(()=>{})", encoding="utf8"
        )
        ctx = pw.chromium.launch_persistent_context(
            Path(tmp) / "profile",
            headless=True,
            channel="msedge",
            no_viewport=True,
            args=[
                "--window-size=1536,960",
                "--force-device-scale-factor=1",
                "--disable-background-networking",
                f"--disable-extensions-except={ext}",
                f"--load-extension={ext}",
            ],
        )
        try:
            tab = ctx.pages[0]
            tab.goto(base, wait_until="networkidle", timeout=75000)
            sw = next(w for w in ctx.service_workers if w.url.endswith("zoom.js"))
            loc = tab.locator
            if not loc("#records").evaluate("e => e.open"):
                loc("#open-records").click()
            loc(f'.record-item[data-trace="{trace}"]:not([data-request]) .record-title').click()
            loc(f'#record-actions button[data-replay="{trace}"]').click()
            expect(loc("#qa-label")).to_have_text("查看问答", timeout=20000)
            loc("#qa-toggle").click()
            expect(loc(".qa-answer")).to_have_count(len(proof["回答"]))
            expected = loc(".qa-answer").all_text_contents()
            for idx, factor in enumerate((1, 1.25, 1.5, 2, 1)):
                level = sw.evaluate(
                    """async z=>{
                    let t=(await chrome.tabs.query({active:true}))[0];
                    await chrome.tabs.setZoom(t.id,z);return chrome.tabs.getZoom(t.id)
                }""",
                    factor,
                )
                tab.wait_for_timeout(300)
                align(tab)
                scroll_to(loc(".qa-turn svg").last)
                box = dimensions(tab)
                box.update(zoom=level, browser=ctx.browser.version)
                checks.append(box)
                tab.screenshot(path=out / f"缩放_{idx}_{round(level * 100)}.png")
                save(out / "缩放.json", checks)
                check(box, False)
                assert abs(level - factor) < 0.01 and abs(box["dpr"] - factor) < 0.01
                assert expected == loc(".qa-answer").all_text_contents()
            assert all(a["view"][0] > b["view"][0] for a, b in pairwise(checks[:4]))
            assert checks[0]["view"] == checks[-1]["view"]
            assert before == len(log(work))
        finally:
            ctx.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("base")
    args = parser.parse_args()
    out = args.out.resolve()
    assert out.parent.parent == Path("var/checks").resolve()
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+", args.base)
    zoom(out.parent, out, args.base)
