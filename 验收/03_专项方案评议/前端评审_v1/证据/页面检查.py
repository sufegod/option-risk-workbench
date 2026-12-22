"""在项目根目录运行，依赖 Playwright 和 Edge。只向本地工作台发送 GET，模拟的失败在浏览器内截断。"""
from pathlib import Path
import json,hashlib
from playwright.sync_api import sync_playwright

root=Path(__file__).resolve().parent
base='http://127.0.0.1:8765'
out={'视口':{},'回放':{},'受控测试':{},'浏览器脚本错误':[]}
def save():
    (root/'页面实测.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf8')
def txt(i):return p.locator('#'+i).inner_text()
def val(i):return p.locator('#'+i).input_value()
def grab(items):return {i:txt(i) for i in items.split()}
def loc(selector):return p.locator(selector)
def wait_chart():p.wait_for_function("document.querySelector('#chart-caption').textContent.includes('条合约')",timeout=50000)
def shot(name,selector=None):
    target=loc(selector) if selector else p
    target.screenshot(path=str(root/(name+'.png')),animations='disabled')
def layout():
    return p.evaluate('''() => Object.fromEntries(["body",".setup","#start-task","#iv-chart","#execution","#events","#result","#features",".table-wrap","#archived","#archive"].map(k=>{
        const node=document.querySelector(k), b=node.getBoundingClientRect()
        return [k,[b.left,b.top,b.width,b.height,node.scrollWidth,node.scrollHeight].map(Math.round)]
    }))''')
def choose(d):
    p.select_option('#trade-date',d)
    wait_chart()
def recall(prefix):
    task=next(t for t in tasks if t['trace_id'].startswith('web-'+prefix))
    tid=task['trace_id']
    loc('#history button').filter(has_text=tid).click()
    p.wait_for_function("id => document.querySelector('#trace-id').textContent===id && !document.querySelector('#archived').hidden && document.querySelectorAll('#events li:not(.empty)').length>0",arg=tid)
    p.wait_for_timeout(850)
    data=grab('chart-caption source-badge task-status risk-level result-meta triggers quality features portfolio case-status cases narrative')
    data['当前选中快照与任务快照相同']=val('sample')==task['inputs']['data_id']
    data['任务快照链接与任务输入相同']=loc('#result-snapshot').get_attribute('href').endswith(task['inputs']['data_id'])
    data['事件总数']=loc('#events li').count()
    data['可见范围']=layout()
    data['最后一条事件']=loc('#events li').last.inner_text()
    data['解读事件']=[s for s in loc('#events li').all_inner_texts() if 'narrative' in s]
    return data
def guard(route):
    if route.request.url.startswith(base+'/') and route.request.method=='GET': route.continue_()
    else: route.abort()
with sync_playwright() as api:
    browser=api.chromium.launch(channel='msedge',headless=True)
    out['Edge']=browser.version
    p=browser.new_page(viewport={'width':1366,'height':768},device_scale_factor=1)
    p.on('pageerror',lambda e:out['浏览器脚本错误'].append(str(e)))
    p.route('**/*',guard)
    def get(path):
        res=p.request.get(base+path,timeout=50000)
        assert res.ok
        return res
    tasks=get('/api/tasks').json()
    out['前端SHA256']={}
    for path,file in [('/','index.html'),('/static/app.js','app.js'),('/static/style.css','style.css')]:
        data=get(path).body()
        assert data==Path('riskapp/static',file).read_bytes()
        out['前端SHA256'][file]=hashlib.sha256(data).hexdigest()
    p.goto(base,wait_until='domcontentloaded')
    wait_chart()
    loc('#tools .list-row').first.wait_for()
    loc('#history button').first.wait_for()
    out['初始']=dict(grab('chart-caption source-badge gateway-message task-status risk-level'),交易日数=loc('#trade-date option').count(),同日快照=loc('#sample option').all_text_contents(),厂商=loc('#provider option').all_text_contents(),模式=loc('#mode option').all_text_contents(),到期日=val('expiry'),历史数=loc('#history button').count(),历史首条=loc('#history button').first.inner_text(),默认目标=val('goal'))
    out['视口']['1366初始']=layout()
    shot('01_默认首屏')
    for prefix,name in [('4901fd','期限结构'),('a6d926','双触发'),('fc3530','案例不可用'),('3318cc','不可评估'),('0f3832','零级'),('ff4921','无匹配'),('e2eade','早期归档')]:
        d=recall(prefix)
        out['回放'][name]=d
        if name=='期限结构':
            shot('02_打开历史后')
            shot('03_期限结构','#result')
            shot('04_历史列表','#archive')
            for key in ['report-json','report-md','result-snapshot']:
                res=get(loc('#'+key).get_attribute('href'))
                d[key]=res.status
                if key=='report-json':
                    j=res.json()
                    d['JSON归档对应']=j['trace_id']==txt('trace-id') and j['narrative']==txt('narrative')
                if key=='report-md':d['Markdown含相同正文']=txt('narrative') in res.body().decode('utf8').replace('\r\n','\n')
            p.evaluate("document.querySelector('.brand').click()")
            p.wait_for_timeout(900)
            shot('05_回到工作台')
        if name=='双触发':shot('06_双触发','#result')
        if name=='不可评估':shot('07_不可评估','#result')
        if name=='案例不可用':shot('08_案例不可用','#result')
        save()
    p.reload(wait_until='domcontentloaded')
    wait_chart()
    out['重载']=grab('chart-caption task-status risk-level')
    choose('2022-06-06')
    out['真实交易日']=dict(grab('chart-caption source-badge'),到期日=val('expiry'),到期日列表=loc('#expiry option').all_text_contents())
    p.evaluate('window.scrollTo({top:0,behavior:"instant"})')
    shot('09_真实首屏')
    p.select_option('#mode','surface')
    out['切到曲面后目标']=val('goal')
    p.select_option('#mode','comprehensive')
    for w,h in [(1280,720),(390,844),(320,640)]:
        p.set_viewport_size({'width':w,'height':h})
        p.wait_for_timeout(250)
        p.evaluate('window.scrollTo({top:0,behavior:"instant"})')
        out['视口'][str(w)+'首屏']=layout()
        if w==390:shot('10_窄屏设置及曲线')
        d=recall('4901fd')
        out['视口'][str(w)+'回放']=d['可见范围']
        if w==390:shot('11_窄屏结果','#result')
        save()
    p.set_viewport_size({'width':1366,'height':768})
    p.route('**/api/snapshots/*',lambda route:route.fulfill(status=404,json={'detail':'找不到对应的数据快照'}))
    p.select_option('#trade-date','2022-05-06')
    p.wait_for_function("document.querySelector('#chart-message').textContent.includes('找不到')")
    out['受控测试']['快照404']=dict(grab('chart-message chart-caption'),运行按钮可用=loc('#start-task').is_enabled(),图表读屏标签=loc('#iv-chart').get_attribute('aria-label'))
    p.unroute('**/api/snapshots/*')
    p.route('**/api/models',lambda route:route.fulfill(json=[{'provider':s,'model':'demo','configured':False} for s in ['deepseek','kimi','gpt']]))
    p.reload(wait_until='networkidle')
    wait_chart()
    out['受控测试']['无可用模型']=dict(运行按钮可用=loc('#start-task').is_enabled(),模型当前文本=loc('#provider').evaluate('n=>n.selectedOptions[0]?.textContent||""'),表单提示可见=loc('#form-message').is_visible())
    save()
    browser.close()
