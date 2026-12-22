"""按隔离网页实测保存的可见数据生成离线演示，复用网页的安全绘图和表格组件。"""
import argparse
import base64
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "riskapp/static"
TITLES = {
    "基础": "指标含义", "Q08": "绝对 Vega 占比", "Q08差值": "两笔报价的 IV 差",
    "Q09": "类似下跌与缺失日", "Q09联合": "两项同时预警", "Q12": "20 日走势",
    "Q10": "1 月空头减半", "Q10追问": "3 月也减半", "Q10限制": "追加自定义冲击",
    "只读": "拒绝保存持仓", "Q11": "三档预设冲击", "Q11张数": "仅调整张数",
    "Q11联合": "张数与冲击同时变化", "Q11无仓": "不导入持仓",
}
GROUPS = {"real": "真实市场  ·  2026-11-30  ·  P01 模拟持仓", "sim": "独立模拟  ·  S02 中度  ·  P02 模拟持仓"}


def check_numbers(rows):
    """对照固定验收题核实原网页数据，不生成或填充答案。"""
    by_tag = {r["tag"]: r for r in rows}

    def block(tag):
        return by_tag[tag]["display"][0]

    def values(tag):
        return block(tag)["charts"][0]["values"]

    assert "96.87%" in by_tag["Q08"]["answer"] and sum(values("Q08")) == 219500
    assert "226,600" in block("Q08")["formulas"][0]
    assert "+2.90 个百分点" in block("Q08差值")["formulas"][0]
    similar = block("Q09")["tables"]
    assert ["RR25 日变化", 141, 100] in similar[0]["rows"]
    assert len(similar[1]["rows"]) == 1 and similar[1]["rows"][0][0] == "2026-07-14"
    assert similar[1]["rows"][0][-1] is None
    alerts = block("Q09联合")["tables"]
    assert ["各项共同分级", 138, 103] in alerts[0]["rows"]
    assert alerts[1]["rows"] == [["2026-02-02", 2, 2], ["2026-03-09", 1, 2], ["2026-11-27", 3, 1]]
    assert len(values("Q12")) == 20 and values("Q12").count(None) == 2
    assert values("Q10") == [31400, 80200] and values("Q10追问") == [31400, 19250, -29550]
    assert not by_tag["Q10限制"]["tools"] and "无法叠加" in by_tag["Q10限制"]["answer"]
    assert "只读" in by_tag["只读"]["answer"] and not by_tag["只读"]["tools"]
    assert values("Q11") == values("Q11无仓") == [1, 2, 3]
    assert block("Q11")["tables"][2]["rows"][2][2] == -285583.50
    assert block("Q11无仓")["tables"] == block("Q11")["tables"][:2]
    assert values("Q11张数") == [2] and values("Q11联合") == [2, 3]
    assert block("Q11张数")["tables"][1]["rows"][0] == block("Q11")["tables"][1]["rows"][1]
    assert [r[2] for r in block("Q11联合")["tables"][2]["rows"]] == [
        -6616.02, -3308.01, -285583.50, -142791.75]


def load(run):
    rows = []
    for kind, label in GROUPS.items():
        folder = run / ("第二阶段_" + kind)
        doc = json.loads((folder / "网页实测.json").read_bytes())
        assert all(doc["只读回看"].values()) and doc["问答前"] == doc["问答后"]
        assert json.loads((folder / "网页错误.json").read_bytes()) == []
        for tag, item in doc["实测"].items():
            assert item["status"] == "answered" and item["answer"]
            usage = doc["调用"][item["request_id"]]
            events = [e for e in doc["审计"] if e[0] == item["request_id"]]
            assert all(e[2] == "ok" for e in events)
            assert [e[1] for e in events] == [e["operation"] for e in usage.get("events", []) if e["operation"] != "local"]
            assert set(item["进度响应"]) <= {s["label"] for s in item["steps"]}
            for block in item.get("display", []):
                for chart in block["charts"]:
                    assert any([r[0] for r in table["rows"]] == chart["labels"] and
                               any([r[i] for r in table["rows"]] == chart["values"] for i in range(1, len(table["columns"])))
                               for table in block["tables"])
            snap = folder / (tag + ".png")
            row = {k: item.get(k) for k in ("question", "answer", "display", "steps")}
            row.update(name=TITLES[tag], tag=tag, group=label, kind=kind,
                       model=doc["来源"]["model"], effort=doc["来源"]["reasoning_effort"],
                       tools=[e[1] for e in events], screenshot=base64.b64encode(snap.read_bytes()).decode() if snap.exists() else "")
            rows.append(row)
    assert {x["tag"] for x in rows} == TITLES.keys()
    check_numbers(rows)
    return rows


PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>报告问答 · 第二阶段实测</title>
<style>
__STYLE__
:root{--muted:#526660;--teal:#126552}
*{box-sizing:border-box}
body{margin:0;color:#162e29;background:#f4f6f3;font:15px/1.7 "Microsoft YaHei",sans-serif}
header{background:#123f38;color:white}header>div,main,footer{width:min(1170px,94%);margin:auto}
header>div{padding:26px 0 28px}h1,h2,p{margin:0}h1{font-size:26px;font-weight:600}
header p{color:#d3e8df;margin:5px 0 0;font-size:14px}
main{display:grid;grid-template-columns:230px minmax(0,1fr);gap:20px;margin-top:22px;align-items:start}
nav{display:grid;gap:3px;position:sticky;top:5px}nav b{font-size:13px;margin:12px 0 4px 10px;color:#44665b}
button{font:inherit;color:inherit;cursor:pointer;text-align:left;background:none;border:0;border-radius:6px;padding:5px 10px}
button:hover{background:#e0eee7}button[aria-current=true]{color:white;background:var(--teal)}
main>section{background:white;min-width:0;padding:25px 30px 30px;border-radius:10px;border:1px solid #dde8e2}
h2{font-size:21px;margin:10px 0 15px}#answer{white-space:pre-wrap}
#answer::first-line{font-weight:600}#meta,#info,footer{font-size:13px;color:#536e65}
#qa-turns{padding:0;max-width:100%;margin-top:14px;overflow:visible}
.qa-chart{padding:15px 20px}.qa-chart svg{max-height:250px}
.qa-grid{max-height:360px}.qa-limit{margin-top:6px}
#qa-turns table{font-size:13px}.qa-bar-row{font-size:13px}
#info{border-top:1px solid #dde8e2;padding-top:12px;margin-top:18px}
#original summary{color:var(--teal);cursor:pointer;font-size:14px;margin-top:10px}
img{display:block;max-width:100%;margin:16px auto;border:1px solid #dae6df}
footer{margin:22px auto;padding:0 0 20px}
@media(max-width:760px){main{display:block}nav{position:static;display:flex;overflow:auto;margin-bottom:12px}
nav b{display:none}button{white-space:nowrap}main>section{padding:16px}h1{font-size:22px}h2{font-size:18px}}
</style></head><body>
<header><div><h1>报告问答　第二阶段实测</h1><p>从两个新报告发起 14 轮提问。选择问题查看当时的答复、计算明细和执行记录。</p></div></header>
<main><nav aria-label="实测问题"></nav><section><div id="meta"></div><h2 id="question"></h2>
<div id="answer"></div><div id="qa-turns"></div><div id="info"></div>
<details id="original"><summary>查看实测网页截图</summary><img alt="问答面板原始截图"></details></section></main>
<footer>此页只读，使用实测时保存的回答与表图数据。切换问题不会发起请求。两份报告均已核对问答前后的正式任务、事件、快照、评估和报告。</footer>
<script>
function node(tag,text,cls){const e=document.createElement(tag);if(text!=null)e.textContent=text;if(cls)e.className=cls;return e}
__COMPONENT__
const rows=__ROWS__;
const get=id=>document.getElementById(id);
const nav=document.querySelector("nav");
const buttons=[];
function choose(i){
  const row=rows[i];
  buttons.forEach((b,k)=>b.setAttribute("aria-current",String(i===k)));
  get("meta").textContent=row.group;
  get("question").textContent=row.question;
  get("answer").textContent=row.answer;
  const data=get("qa-turns");
  data.replaceChildren();
  qaDisplay.append(data,row);
  const local=row.display?.length ? "本地补算" : "查阅当前报告";
  get("info").textContent="报告模型　"+row.model+" · "+row.effort+"　　"+(row.tools.join(" / ")||local);
  get("original").open=false;
  get("original").hidden=!row.screenshot;
  const img=get("original").querySelector("img");
  if(row.screenshot)img.src="data:image/png;base64,"+row.screenshot;
  else img.removeAttribute("src");
}
rows.forEach((row,i)=>{
  if(!i||row.kind!==rows[i-1].kind)nav.append(node("b",row.kind==="real"?"真实市场 · P01":"独立模拟 · P02"));
  const button=node("button",String(i+1).padStart(2,"0")+"　"+row.name);
  button.onclick=()=>{choose(i);window.scrollTo(0,0)};
  nav.append(button);buttons.push(button);
});
choose(1);
</script></body></html>"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    rows = load(args.run)
    page = PAGE.replace("__COMPONENT__", (STATIC / "qa/display.js").read_text(encoding="utf8"))
    page = page.replace("__STYLE__", (STATIC / "qa/report_qa.css").read_text(encoding="utf8"))
    with args.out.open("x", encoding="utf8") as file:
        file.write(page.replace("__ROWS__", json.dumps(rows, ensure_ascii=False).replace("<", "\\u003c")))


if __name__ == "__main__":
    main()
