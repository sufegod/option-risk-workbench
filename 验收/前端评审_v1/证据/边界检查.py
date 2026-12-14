"""用 Edge 拦截本地页面请求构造任务状态，所有 POST 在浏览器内返回。只读实测的快照行数另行保存。"""
from pathlib import Path
from playwright.sync_api import sync_playwright
import json
root=Path(__file__).resolve().parent
base='http://127.0.0.1:8765'
with sync_playwright() as api:
    b=api.chromium.launch(channel='msedge',headless=True)
    p=b.new_page(viewport={'width':1280,'height':720},service_workers='block')
    def get(path):
        r=p.request.get(base+'/api/'+path)
        assert r.ok
        return r.json()
    tasks=get('tasks')
    ref=next(t for t in tasks if t['trace_id'].startswith('web-4901fd'))
    details=get('tasks/'+ref['trace_id'])
    timeline=get('tasks/'+ref['trace_id']+'/timeline')
    samples=get('samples')
    out={'实测快照行数':{},'浏览器模拟':{},'请求数量':0}
    for s,expiry in [(next(s for s in samples if s.get('scenario')=='left'),'2026-12-13'),(next(s for s in samples if s['as_of']=='2022-06-06'),'2022-06-22')]:
        d=get('snapshots/'+s['data_id'])
        rows=[r for r in d['rows'] if r['expiry']==expiry and r['side'] in ('C','P') and r['strike']>0]
        by={}
        for r in sorted(rows,key=lambda r:(r.get('version')!='M',str(r['contract_id']))):
            by.setdefault((r['side'],r['strike']),r['iv'])
        pts=[x for x,v in by.items() if v and v>0]
        out['实测快照行数'][s['label']]=dict(到期日=expiry,总数=len(d['rows']),当期=len(rows),有效且去重后=len(pts),认购=sum(x[0]=='C' for x in pts),认沽=sum(x[0]=='P' for x in pts),与历史引用一致=any(t['inputs']['data_id']==s['data_id'] for t in tasks))
    statuses=['running','surface','failed']
    def dispatch(route):
        req=route.request
        if not req.url.startswith(base+'/'):return route.abort()
        path=req.url[len(base):]
        if req.method=='POST' and path=='/api/tasks':
            out['请求数量']+=1
            return route.fulfill(status=202,json={'trace_id':'review-'+state})
        if req.method!='GET':return route.abort()
        if path.startswith('/api/tasks/review-'):
            if path.endswith('/timeline'):return route.fulfill(json=timeline[:(5 if state=='running' else 11)])
            if path.endswith('/events'):return route.fulfill(status=200,body=': open\n\n',content_type='text/event-stream')
            item={'status':'completed' if state=='surface' else state,'trace_id':'review-'+state,
                  'inputs':dict(ref['inputs'],mode='surface' if state=='surface' else 'comprehensive'),
                  'plan':details['plan'][:2] if state=='surface' else details['plan'],'model':ref['model']}
            if state!='running':
                item['result']=dict(risk=details['result']['risk'],case={'status':'not_requested'},data_id=ref['inputs']['data_id'],mode=item['inputs']['mode'])
                if state=='failed': item['result']['error']='测试：报告归档失败'
            return route.fulfill(json=item)
        return route.continue_()
    state='running'
    p.route('**/*',dispatch)
    p.goto(base,wait_until='networkidle')
    p.select_option('#trade-date','2022-06-06')
    p.wait_for_function("document.querySelector('#chart-caption').textContent.includes('136 条')")
    for state,expect in zip(statuses,['运行中','已完成','失败']):
        p.select_option('#mode','surface' if state=='surface' else 'comprehensive')
        p.click('#start-task')
        p.wait_for_function("([s,t])=>document.querySelector('#task-status').textContent===t&&document.querySelector('#trace-id').textContent===s&&document.querySelector('#plan strong')!==null",arg=['review-'+state,expect])
        p.wait_for_timeout(700)
        out['浏览器模拟'][state]={**{k:p.locator('#'+k).inner_text() for k in ['form-message','task-status','result-meta','risk-level']},'运行按钮可用':p.locator('#start-task').is_enabled(),'结果内快照可见':p.locator('#result-snapshot').is_visible(),'下载可见':p.locator('#report-json').is_visible()}
    out['历史原样']=[t['trace_id'] for t in tasks]==[t['trace_id'] for t in get('tasks')]
    (root/'边界实测.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf8')
    print(out)
    b.close()
