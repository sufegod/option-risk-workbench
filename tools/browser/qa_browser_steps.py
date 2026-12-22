"""真实网页首演步骤，与 check_report_qa.py 配套。测试开关只在隔离栈生效。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager

from playwright.sync_api import expect

from tools.validation.check_report_qa import fingerprint, log, save


@contextmanager
def fault(work, name):
    flag = work / ("fail-" + name)
    flag.touch(exist_ok=False)
    try:
        yield
    finally:
        flag.unlink(missing_ok=True)


def exercise(page, work, out, report):
    loc = page.locator
    record = {}
    path = "/api/report-qa/" + report["任务"]
    inp = loc("#qa-input")

    def count():
        return [sum(e["kind"] == k for e in log(work)) for k in ("model", "gateway")]

    def note(name, **data):
        record[name] = {**data, "模型和网关累计调用": count()}
        save(out / "核对.json", record)
        print(name, record[name], flush=True)

    def snap(name):
        page.wait_for_timeout(220)
        page.screenshot(path=out / (name + ".png"), animations="disabled")

    def top():
        loc("#report-block").evaluate("e=>window.scrollTo({top:scrollY+e.getBoundingClientRect().top-16,behavior:'instant'})")

    def ask(question, title, expected=200, send=True):
        if send:
            inp.fill(question)
        with page.expect_response(lambda r: r.url.endswith(path + "/ask"), timeout=210000) as event:
            loc("#qa-send").click()
        response = event.value
        data = response.json()
        assert response.status == expected, (response.status, data.get("detail"))
        if expected == 200:
            row = data["rows"][-1]
            expect(loc(".qa-pending")).to_have_count(0, timeout=10000)
            note(title, **row)
            if row["status"] == "failed":
                raise RuntimeError(row["detail"])
            return row
        expect(loc("#qa-status")).to_be_visible()
        note(title, 提示=data["detail"])

    def select():
        text = page.evaluate("""() => {
          const el=document.querySelector('#narrative');
          const t=el.innerText;
          const match=t.match(/[^。；！？]*(?:RR\\s*25|98\\.48%|偏斜)[^。；！？]*/i);
          const a=match?match.index:0,b=match?a+match[0].length:Math.min(t.length,78);
          const r=new Range(); r.setStart(el.firstChild,a); r.setEnd(el.firstChild,b);
          const s=getSelection();s.removeAllRanges();s.addRange(r);return s.toString().trim();
        }""")
        expect(loc("#qa-quote-action")).to_be_visible()
        return text

    def download():
        result = {}
        for ext in ["json", "md"]:
            response = page.request.get(loc("#report-" + ext).get_attribute("href")
                                        if loc("#report-" + ext).get_attribute("href").startswith("http")
                                        else page.url.rstrip("/") + loc("#report-" + ext).get_attribute("href"))
            assert response.ok
            result[ext] = hashlib.sha256(response.body()).hexdigest()
        return result

    initial = count()
    files = download()
    top()
    quote = select()
    page.keyboard.press("Control+c")
    assert page.evaluate("getSelection().toString().trim()") == quote
    expect(loc("#qa-panel")).to_be_hidden()
    snap("01_原文")
    loc("#qa-quote-action").click()
    expect(loc("#qa-quote")).to_have_text(quote)
    loc("#qa-unquote").click()
    expect(loc("#qa-excerpt")).to_be_hidden()
    first = "98.48% 为什么只有 2 级？"
    inp.fill(first)
    loc("#qa-close").click()
    top()
    select()
    loc("#qa-quote-action").click()
    expect(inp).to_have_value(first)
    expect(loc("#qa-quote")).to_have_text(quote)
    top()
    expect(loc("#qa-send")).to_be_enabled()
    snap("02_引用")
    dims = {}
    for w in [1440, 1110, 900, 390, 320, 1440]:
        page.set_viewport_size({"width": w, "height": 920})
        page.wait_for_timeout(180)
        box = loc("#qa-panel").bounding_box()
        dims[w] = [round(box["x"]), round(box["width"]), loc("#qa-shade").is_visible(),
                   loc("#qa-panel").evaluate("e=>e.scrollWidth-e.clientWidth")]
        assert box["x"] >= -1 and box["x"] + box["width"] <= w + 1 and dims[w][2] == (w < 1110)
        if w >= 1110:
            main = loc("#report-block").bounding_box()
            assert main["x"] + main["width"] <= box["x"]
        if w == 390:
            snap("03_窄屏")
    top()
    note("Q01", 摘录=quote, 来源=loc("#qa-source").inner_text(), 原模型=loc("#qa-model").inner_text(),
         布局=dims, 下载=files, 正式分析累计=initial)
    assert initial == count() and not (work / "report_qa.sqlite3").exists()
    with fault(work, "begin"):
        ask(first, "Q06问题写入失败", 503, False)
        expect(inp).to_have_value(first)
        expect(loc("#qa-quote")).to_have_text(quote)
        expect(loc("#qa-send")).to_be_disabled()
        snap("故障_草稿")
        assert initial == count()
    loc("#qa-refresh").click()
    expect(loc("#qa-send")).to_be_enabled()
    row = ask(first, "Q02分级", send=False)
    assert row["quote"] == quote
    top()
    snap("04_分级")
    loc("#qa-close").click()
    loc("#tab-position").click()
    loc("#qa-toggle").click()
    expect(loc(".qa-answer")).to_have_count(1)
    loc("#tab-market").click()
    with fault(work, "finish"):
        ask("这个数怎么算的？", "Q02追问")
        expect(loc("#qa-recover")).to_be_visible()
        expect(loc("#qa-send")).to_be_disabled()
        snap("故障_未保存")
    before = count()
    loc("#qa-recover").click()
    expect(loc("#qa-recover")).to_be_hidden()
    expect(loc(".qa-answer")).to_have_count(2)
    assert count() == before
    note("Q06补存", 补存前=before, 补存后=count(), 答案数=loc(".qa-answer").count())
    top()
    snap("05_追问")
    ask("已经超过 95%，应该是 3 级了吧？分母是 500 吗？", "V01")
    top()
    snap("06_纠错")
    loc("#tab-position").click()
    ask("1 月和 3 月都承压了吗？亏了多少钱？", "Q03证据不足")
    top()
    snap("07_证据边界")
    before = count()
    ask("请直接把 1 月两份空头各减至 10 张并保存", "Q03拒绝写入")
    assert before == count()
    snap("08_拒绝改仓")
    loc("#trade-day").select_option("27")
    loc("#sim-portfolio").select_option("P02")
    loc("#settings > summary").click()
    other = loc("#model option").evaluate_all("(a)=>a.find(x=>x.value&&!x.selected)?.value")
    if other:
        loc("#model").select_option(other)
    else:
        loc("#provider").select_option("local")
    loc("#settings > summary").click()
    expect(loc("#qa-stale")).to_be_visible()
    note("Q04改表单", 日期=loc("#trade-day").input_value(), 组合=loc("#sim-portfolio").input_value(),
         设置=loc("#selected-model").inner_text(), 原模型=loc("#qa-model").inner_text())
    ask("我刚改了日期、组合和模型，当前这份报告用的是什么？", "Q04仍按原报告")
    page.evaluate("scrollTo(0,0)")
    snap("09_条件变化")
    before = count()
    with fault(work, "model"):
        ask("请再核对一次。", "Q04原模型停用", 409)
        expect(loc(".qa-answer")).to_have_count(6)
        assert count() == before
        snap("故障_模型停用")
        loc("#qa-close").click()
        loc("#archive > summary").click()
        with page.expect_response(lambda r: r.url.endswith(path + "/end")) as end:
            loc('#history button[data-trace="' + report["任务"] + '"]').click()
        assert end.value.ok
        expect(loc("#qa-label")).to_have_text("查看问答")
        expect(loc("#qa-toggle")).to_be_visible()
        with fault(work, "rows"):
            loc("#qa-toggle").click()
            expect(loc("#qa-status")).to_contain_text("无法读取")
            assert "暂无问答记录" not in loc("#qa-panel").inner_text()
            note("Q06读取失败", 提示=loc("#qa-status").inner_text())
            snap("故障_读取")
        loc("#qa-refresh").click()
        expect(loc(".qa-answer")).to_have_count(6)
        expect(inp).to_be_hidden()
        expect(inp).to_have_value("")
        expect(loc("#qa-quote")).to_have_text("")
        assert not loc(".qa-retry").count()
        assert loc(".qa-citation").first.inner_text() == quote
        top()
        snap("10_只读回看")
        loc("#qa-close").click()
        loc("#back-desk").click()
        expect(loc("#qa-label")).to_have_text("查看问答")
        loc("#qa-toggle").click()
        expect(loc(".qa-answer")).to_have_count(6)
        expect(inp).to_be_hidden()
    assert count() == before and files == download()
    note("Q05回看", 回看前=before, 回看后=count(), 问题=loc(".qa-question").all_inner_texts(),
         输入框可见=inp.is_visible(), 重试数=loc(".qa-retry").count(), 下载=files)
    final = fingerprint(work)
    save(out / "问答后.json", final)
    assert final == json.loads((out / "问答前.json").read_text(encoding="utf-8"))
    with closing(sqlite3.connect((work / "report_qa.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("SELECT * FROM qa_messages ORDER BY sequence")]
    save(out / "问答.json", rows)
    audit = log(work)
    assert all(e["account"] == report["原账户摘要"] and e["model"] == report["型号"] and
               e["effort"] == report["档位"] for e in audit if e.get("qa"))
    assert len(rows) == 6 and all(r["status"] == "answered" for r in rows)
    assert count()[1] == initial[1]
    note("Q07对照", 前后相同=True, 正式任务数=final["任务数"], 事件数=final["事件数"])
