"""Q05、Q06 补证。仅在受控工作台中核验同一任务的结束态与历史回看。"""

from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from playwright.sync_api import expect

from tools.validation.check_report_qa import log, save
from tools.browser.qa_browser_steps import fault


def history(page, work: Path, out: Path, trace: str, token: str):
    loc = page.locator
    path = "/api/report-qa/" + trace
    inp, quote, send = loc("#qa-input"), loc("#qa-quote"), loc("#qa-send")
    draft = "待发草稿：" + uuid4().hex[:8] + "，请复核当前持仓。"
    evidence = {"任务": trace, "模型环境": "原模型可用，使用受控响应"}
    requests = []

    def count():
        entries = log(work)
        return {k: sum(row["kind"] == k for row in entries) for k in ("model", "gateway")}

    def snap(name):
        page.wait_for_timeout(180)
        page.screenshot(path=out / (name + ".png"), animations="disabled")

    def select():
        picked = loc("#narrative").evaluate("""el => {
          el.scrollIntoView({block:"center",behavior:"instant"});
          const r=document.createRange(), s=getSelection(), t=el.firstChild;
          r.setStart(t,0);r.setEnd(t,Math.min(43,t.length));
          s.removeAllRanges();s.addRange(r);
          return s.toString().trim();
        }""")
        assert picked
        page.wait_for_timeout(160)
        assert page.evaluate("getSelection().toString().trim()") == picked
        return picked

    def ask(text, status):
        inp.fill(text)
        expect(send).to_be_enabled()
        with page.expect_response(lambda r: urlsplit(r.url).path == path + "/ask") as result:
            send.click()
        response = result.value
        assert response.status == status, response.status
        data = response.json()
        expect(loc(".qa-pending")).to_have_count(0)
        return data

    def rendered():
        return loc("#qa-turns .qa-turn").evaluate_all("""items=>items.map(item=>{
          const read=sel=>item.querySelector(sel)?.textContent||"";
          return {question:read(".qa-question"),quote:read(".qa-citation"),answer:read(".qa-answer")};
        })""")

    def fields():
        return {"草稿": inp.input_value(), "待发引用": quote.text_content(),
                "输入框可见": inp.is_visible(), "引用区可见": loc("#qa-excerpt").is_visible(),
                "引用提问可见": loc("#qa-quote-action").is_visible(), "发送可见": send.is_visible(),
                "重试数": loc(".qa-retry").count(), "补存可见": loc("#qa-recover").is_visible()}

    def cleared():
        state = fields()
        assert not any(state.values()), state
        return state

    def read_only(label):
        assert not (work / "fail-model").exists()
        expect(loc("#qa-label")).to_have_text("查看问答")
        expect(loc("#qa-panel")).to_be_hidden()
        closed = cleared()
        with page.expect_response(lambda r: urlsplit(r.url).path == path and r.request.method == "GET") as event:
            loc("#qa-toggle").click()
        response = event.value
        assert response.ok
        data = response.json()
        assert data["active"] is False and data["rows"] == rows
        expect(loc("#qa-panel")).to_be_visible()
        expect(loc(".qa-answer")).to_have_count(6)
        expect(loc("#qa-model")).to_have_text(model)
        assert rendered() == displayed
        assert select() == excerpt
        opened = cleared()
        assert draft not in loc("#qa-panel").text_content()
        assert count() == baseline
        snap(label)
        evidence[label] = {"入口": loc("#qa-label").inner_text(), "展开前": closed,
                           "展开并重新划词后": opened, "实际选区": excerpt, "原模型": model,
                           "停用开关": False, "接口active": data["active"], "六轮逐字逐序相同": True,
                           "模型网关累计": count()}
        page.evaluate("getSelection().removeAllRanges()")

    assert token and not (work / "fail-model").exists()
    if not loc("#qa-panel").is_visible():
        loc("#qa-toggle").click()
    expect(inp).to_be_visible()
    expect(loc(".qa-answer")).to_have_count(1)
    model = loc("#qa-model").inner_text()
    assert model
    initial = count()
    for i, question in enumerate(("报告的市场来源是什么？", "请解释预警等级。", "偏斜是什么意思？",
                                  "核查持仓时看哪些指标？", "这份报告有什么局限？"), 2):
        data = ask(question, 200)
        rows = data["rows"]
        assert data["active"] and len(rows) == i
        assert rows[-1]["status"] == "answered" and rows[-1]["question"] == question
        expect(loc(".qa-answer")).to_have_count(i)
    displayed = [{k: row[k] or "" for k in ("question", "quote", "answer")} for row in rows]
    assert rendered() == displayed
    baseline = count()
    assert baseline["model"] > initial["model"] and baseline["gateway"] == initial["gateway"]
    evidence.update({"六轮原记录": displayed, "补五轮前": initial, "六轮完成后": baseline,
                     "原模型": model, "来源": loc("#qa-source").inner_text()})
    excerpt = select()
    expect(loc("#qa-quote-action")).to_be_visible()
    loc("#qa-quote-action").click()
    inp.fill(draft)
    expect(quote).to_have_text(excerpt)
    expect(send).to_be_enabled()
    evidence["未提交前"] = fields()
    assert evidence["未提交前"]["草稿"] == draft and evidence["未提交前"]["待发引用"] == excerpt
    with fault(work, "begin"):
        error = ask(draft, 503)
        expect(loc("#qa-status")).to_contain_text("尚未发送")
        expect(send).to_be_disabled()
        expect(inp).to_have_value(draft)
        expect(quote).to_have_text(excerpt)
        assert rendered() == displayed and count() == baseline
        snap("回看_写入失败")
    retained = fields()
    assert retained["草稿"] == draft and retained["待发引用"] == excerpt
    assert retained["输入框可见"] and retained["引用区可见"] and count() == baseline
    evidence["故障后结束前"] = {**retained, "HTTP": 503, "提示": error["detail"],
                             "发送禁用": send.is_disabled(), "模型网关累计": count()}

    def observe(request):
        url = urlsplit(request.url)
        body = request.post_data or ""
        text = unquote(request.url + body)
        requests.append({"方法": request.method, "路径": url.path, "请求体长度": len(body),
                         "含残余草稿": draft in text, "含待发引用": excerpt in text,
                         "含问答字段": any(key in text for key in ('"question"', '"quote"'))})

    page.on("request", observe)
    try:
        if not loc("#archive").evaluate("e=>e.open"):
            loc("#archive > summary").click()
        assert fields() == retained
        with page.expect_response(lambda r: urlsplit(r.url).path == path + "/end") as event:
            loc('#history button[data-trace="' + trace + '"]').click()
        ended = event.value
        assert ended.ok and ended.json()["active"] is False
        assert ended.request.post_data_json == {}
        evidence["结束会话"] = {"HTTP": ended.status, "请求体": {}, "结束后": cleared()}
        read_only("回看_历史任务")
        loc("#qa-close").click()
        loc("#back-desk").click()
        expect(loc("#replay")).to_be_hidden()
        read_only("回看_返回原画面")
    finally:
        page.remove_listener("request", observe)

    assert all(not (r["含残余草稿"] or r["含待发引用"] or r["含问答字段"]) for r in requests)
    qa_requests = [(r["方法"], r["路径"]) for r in requests if r["路径"].startswith("/api/report-qa/")]
    assert qa_requests == [("POST", path + "/end"), ("GET", path), ("GET", path)], qa_requests
    evidence["浏览器结束与回看请求"] = requests

    # 只保留 HTTP 状态码，不记录请求头、令牌或凭据摘要。
    base = urlsplit(page.url)
    endpoint = f"{base.scheme}://{base.netloc}{path}"
    refused = {}
    for mode, session in (("无会话", ""), ("已结束会话", token)):
        headers = {"X-Report-QA": "local"}
        if session:
            headers["X-QA-Session"] = session
        for action in ("ask", "recover"):
            body = {"request_id": str(uuid4()), "question": "历史任务核验", "quote": ""} if action == "ask" else {}
            result = page.request.post(endpoint + "/" + action, headers=headers, data=body)
            assert result.status == 403 and "会话已结束" in result.json()["detail"], result.status
            refused[mode + "/" + action] = result.status
    assert count() == baseline and not (work / "fail-model").exists()
    evidence.update({"历史直调拒绝": refused, "结束后核验完成累计": count(),
                     "故障及回看新增调用": {k: count()[k] - baseline[k] for k in baseline}})
    save(out / "回看.json", evidence)
    return evidence
