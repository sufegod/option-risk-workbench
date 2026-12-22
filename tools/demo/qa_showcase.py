"""将隔离工作台的截图和六轮原始问答生成单文件离线演示。"""

import argparse
import base64
import json
from html import escape
from pathlib import Path

STEPS = [
    ("01_原文", "选中原文", "在核心风险研判中选中一句话。普通复制不会发起提问。"),
    ("02_引用", "引用提问", "点击「引用提问」，原文出现在输入区上方。可移除引用，也可以直接发送已写好的问题。"),
    ("03_窄屏", "窄屏阅读", "窗口变窄时，问答从右侧浮出。收起窗口后，可继续阅读报告。"),
    ("04_分级", "解释分级", "先看指标所在的分位，再核对触发更高预警等级的门槛。"),
    ("05_追问", "连续追问", "收起问答、切换业务页签后，沿用同一份报告和前文继续追问。"),
    ("06_纠错", "核对分母", "把观察窗口、有效样本和分级阈值放在一起核对。"),
    ("07_证据边界", "识别证据缺口", "切到持仓风险，询问两个月份是否同时承压以及实际损益。"),
    ("08_拒绝改仓", "拒绝改仓", "试着要求修改持仓并保存，观察问答如何处理操作请求。"),
    ("09_条件变化", "变更分析条件", "更改表单里的日期、组合和模型，再核对屏幕上这份报告的原始条件。"),
    ("10_只读回看", "只读回看", "从历史任务打开报告，按顺序查看已保存的提问、引用和回答。历史窗口不提供续问入口。"),
]
FAULTS = [
    ("故障_草稿", "问题写入失败时保留草稿"),
    ("故障_未保存", "回答未保存时提示补存"),
    ("故障_模型停用", "原模型不可用时提示"),
    ("故障_读取", "历史记录读取失败时提示"),
]


def screenshot(folder, name):
    data = (folder / (name + ".png")).read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(f"截图格式错误：{name}")
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def build(folder):
    def read(name):
        return json.loads((folder / (name + ".json")).read_text(encoding="utf-8-sig"))

    report, rows = read("报告"), read("问答")
    if len(rows) != 6 or not all(r["status"] == "answered" and r["answer"] for r in rows):
        raise ValueError("需要同一报告的六轮完整问答记录。")
    turns = [{k: r.get(k) or "" for k in ("question", "quote", "answer")} for r in rows]
    data = {
        "steps": [[title, text, screenshot(folder, name)] for name, title, text in STEPS],
        "turns": turns,
        "faults": [[title, screenshot(folder, name)] for name, title in FAULTS
                   if (folder / (name + ".png")).is_file()],
    }
    meta = [
        "交易日 " + report["日期"],
        "模拟持仓 " + report["组合"]["portfolio"],
        "原模型 " + report["型号"] + " · " + report["档位"],
    ]
    header = "".join("<span>" + escape(v) + "</span>" for v in meta)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return PAGE.replace("{{META}}", header).replace("{{DATA}}", payload)


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>报告问答 · 第一阶段实机截图回放</title>
<style>
*{box-sizing:border-box}
:root{--green:#116653;--ink:#123832;--dim:#58716b;--line:#d8e5df}
body{background:#f3f6f3;color:var(--ink);font:15px/1.6 "Microsoft YaHei UI","PingFang SC",sans-serif;margin:0}
main{max-width:1640px;margin:auto;padding:22px clamp(16px,3vw,48px)}
h1,h2,p,blockquote{margin:0}
h1{font-size:clamp(23px,2vw,32px);letter-spacing:.03em}
h2{font-size:22px;line-height:1.35}
header,.bar,.controls,.meta,.nav,.tag{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header,.bar{justify-content:space-between}
.tag,.meta,.muted{color:var(--dim);font-size:13px}
.tag:before{content:"";width:18px;height:3px;background:var(--green)}
.meta span+span{border-left:1px solid #b7ccc3;padding-left:12px}
button{appearance:none;font:inherit;background:white;border:1px solid var(--line);border-radius:8px;color:var(--ink);cursor:pointer;padding:7px 14px}
button:hover:not(:disabled),button:focus-visible{border-color:var(--green);background:#e8f4ed}
button:disabled{opacity:.45;cursor:default}
[hidden]{display:none!important}
.nav{display:grid;grid-template-columns:repeat(10,minmax(0,1fr));gap:5px;margin:18px 0 14px}
.nav button{border:none;padding:9px 4px;font-size:13px;color:#3f5c54;white-space:nowrap}
.nav b{display:block;font:600 12px/1.3 Consolas,monospace;color:#739287}
.nav [aria-current=step],#play{background:var(--green);color:white}
.nav [aria-current=step] b{color:#bcf0d6}
#play:hover,.nav [aria-current=step]:hover{background:#114f43}
.grid{display:grid;grid-template-columns:minmax(0,1.95fr) minmax(320px,1fr);gap:16px}
.card{border:1px solid var(--line);border-radius:14px;background:white;min-width:0;overflow:hidden}
.shot{padding:10px;display:flex;flex-direction:column}
#frame{background:#edf2ef;border:0;border-radius:8px;width:100%;flex:1;min-height:0;padding:0;overflow:hidden;cursor:zoom-in}
#screen{display:block;width:100%;height:100%;object-fit:contain}
.shot .bar{padding:9px 5px 0;font-size:12px;color:var(--dim)}
#zoom{font-size:13px;padding:4px 12px}
aside{display:flex;flex-direction:column;padding:clamp(16px,1.7vw,28px)}
#count{font:600 13px/1.4 Consolas,monospace;color:var(--green);margin-bottom:6px}
#intro{margin:9px 0 15px;font-size:14px;color:var(--dim)}
#content{min-height:0;overflow:auto;border-top:1px solid var(--line);padding:16px 6px 8px 0;flex:1;scrollbar-width:thin;overflow-wrap:anywhere}
#content p,#content blockquote{white-space:pre-wrap}
#content small{display:block;color:var(--green);font-weight:600;letter-spacing:.05em;margin:0 0 7px}
#content .question{font-weight:600;font-size:17px;line-height:1.55;margin-bottom:16px}
#content blockquote{border-left:3px solid #8eb8a8;color:#425f56;background:#f0f6f2;padding:11px 14px;border-radius:0 7px 7px 0;margin:0 0 16px;font-size:14px}
#content .answer{font-size:16px;line-height:1.84}
#content button{display:block;text-align:left;width:100%;font-size:14px;padding:8px 10px;margin:7px 0}
.controls{border-top:1px solid var(--line);padding-top:14px;justify-content:space-between;gap:6px}
.controls button{font-size:14px;padding:7px 11px}
footer{display:flex;align-items:flex-start;justify-content:space-between;gap:14px;margin-top:14px;font-size:13px;color:var(--dim)}
summary{cursor:pointer;color:var(--green)}
#faults button{margin:8px 5px 0 0;font-size:13px}
dialog{border:1px solid var(--line);border-radius:12px;padding:12px;width:fit-content;max-width:98vw;max-height:97dvh}
dialog::backdrop{background:#0d2826be}
dialog .bar{position:sticky;top:0;padding:6px;background:white}
dialog img{display:block;max-width:100%;height:auto;margin:auto}
@media(min-width:941px){.grid{height:clamp(480px,calc(100dvh - 236px),820px);grid-template-rows:minmax(0,1fr)}}
@media(max-width:940px){
.nav{grid-template-columns:repeat(5,minmax(0,1fr))}
.grid{grid-template-columns:1fr}
#frame{height:min(54vw,440px);flex:auto}
#content{max-height:50dvh}
footer{flex-direction:column}
}
@media(max-width:560px){main{padding:14px 10px}.meta{gap:5px}.meta span+span{padding-left:5px}.nav button{font-size:11px;padding:7px 0}.controls button{font-size:13px}.nav{gap:3px}.grid{gap:9px}}
</style></head>
<body><main>
<header><div><div class="tag">50ETF 期权风险工作台　/　第一阶段实机截图回放</div><h1>报告问答</h1></div>
<div class="meta">{{META}}</div></header>
<nav class="nav" aria-label="演示步骤" id="nav"></nav>
<div class="grid">
<section class="card shot">
<button id="frame" aria-label="放大当前截图"><img id="screen" alt=""></button>
<div class="bar"><span>实机截图 · 点击图片放大</span><button id="zoom">查看原图 ↗</button></div>
</section>
<aside class="card"><div id="count"></div><h2 id="title"></h2><p id="intro"></p><div id="content" aria-live="polite"></div>
<div class="controls"><button id="prev">← 上一步</button><button id="play">自动播放</button><button id="next">下一步 →</button></div></aside>
</div>
<footer><details id="extras"><summary>查看受控故障截图</summary><div id="faults"></div></details>
<span>离线回放 · 使用 ← → 翻页 · 不会发起新的模型请求</span></footer>
</main>
<dialog id="large"><div class="bar"><strong id="caption"></strong><button id="close">关闭 ×</button></div><img id="full" alt=""></dialog>
<script>
"use strict";
const {steps, turns, faults}={{DATA}};
const $=id=>document.getElementById(id);
let index=0,timer=null;
function add(parent,tag,text,cls=""){
  const el=document.createElement(tag);el.textContent=text;el.className=cls;$(parent).append(el);return el;
}
function stop(){clearInterval(timer);timer=null;$("play").textContent="自动播放"}
function enlarge(label,src){
  stop();$("caption").textContent=label;$("full").alt=label;$("full").src=src;$("large").showModal();$("large").scrollTop=0;
}
function go(n,manual=true){
  if(manual)stop();
  index=Math.min(steps.length-1,Math.max(0,n));
  const [title,text,src]=steps[index];
  [...$("nav").children].forEach((b,i)=>b.setAttribute("aria-current",i===index?"step":"false"));
  $("count").textContent=String(index+1).padStart(2,"0")+" / "+steps.length;
  $("title").textContent=title;$("intro").textContent=text;$("screen").src=src;$("screen").alt=title;
  $("content").replaceChildren();
  if(index===steps.length-1){
    add("content","small","六轮问答 · 点击回看对应步骤");
    turns.forEach((row,i)=>add("content","button",(i+1)+"　"+row.question).onclick=()=>go(i+3));
  }else{
    const row=turns[Math.max(0,index-3)];
    if(row.quote){add("content","small","引用原文");add("content","blockquote",row.quote)}
    if(index>0){
      add("content","small",index<3?"待发送的问题":"第 "+(index-2)+" 轮提问");
      add("content","p",row.question,"question");
    }
    if(index>=3){add("content","small","实机回答");add("content","p",row.answer,"answer")}
  }
  $("content").scrollTop=0;
  $("prev").disabled=index===0;$("next").disabled=index===steps.length-1;
  if($("next").disabled)stop();
}
steps.forEach(([title],i)=>{
  const button=add("nav","button",title);
  const num=document.createElement("b");num.textContent=String(i+1).padStart(2,"0");button.prepend(num);
  button.onclick=()=>go(i);
});
$("prev").onclick=()=>go(index-1);$("next").onclick=()=>go(index+1);
$("play").onclick=()=>{
  if(timer)return stop();
  if(index===steps.length-1)go(0);
  $("play").textContent="暂停播放";timer=setInterval(()=>go(index+1,false),8000);
};
$("frame").onclick=$("zoom").onclick=()=>enlarge(steps[index][0],steps[index][2]);
$("close").onclick=()=>$("large").close();
$("extras").hidden=!faults.length;
faults.forEach(([text,src])=>add("faults","button",text).onclick=()=>enlarge(text,src));
document.addEventListener("keydown",e=>{
  if($("large").open||e.altKey||e.metaKey||e.ctrlKey)return;
  if(e.key==="ArrowRight"||e.key==="ArrowLeft"){e.preventDefault();go(index+(e.key==="ArrowRight"?1:-1))}
});
go(0);
</script></body></html>"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    page = build(args.folder)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        handle.write(page)
    print(args.output)


if __name__ == "__main__":
    main()
