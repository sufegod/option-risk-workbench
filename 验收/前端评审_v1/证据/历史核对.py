"""只读核对历史详情，记录复核样例用到的字段。仅保存任务号前缀与快照号尾缀。"""
import json
from pathlib import Path
from urllib.request import urlopen
from urllib.error import HTTPError
root=Path(__file__).resolve().parent
def get(path):
    with urlopen('http://127.0.0.1:8765/api/'+path,timeout=40) as r:
        return json.load(r)
prefixes=set('0f3832 a6d926 fc3530 3193a8 4901fd 3318cc ff4921 11aa2b 28bfb7 e2eade 9fbb9c 004e4e 121e27 ab793c 888aa3 22694c 516b97'.split())
all_tasks=[t for t in get('tasks?limit=500') if t['trace_id'][4:10] in prefixes]
assert len(all_tasks)==len(prefixes)==len(set(t['trace_id'][4:10] for t in all_tasks))
available={i['data_id'] for i in get('samples')}
checked={}
records=[]
for t in all_tasks:
    key='tasks/'+t['trace_id']
    task=get(key)
    r=task['result']
    risk=r['risk']
    did=t['inputs']['data_id']
    if did not in checked:
        try:
            d=get('snapshots/'+did)
            checked[did]={'HTTP':200,'同一快照':d['data_id']==did,'行数':len(d['rows'])}
        except HTTPError as exc:
            checked[did]={'HTTP':exc.code}
    f=risk['features']
    fields=['value','unit','level','percentile','baseline_count','change','change_percentile','inversion_percentile','ranking_basis','previous_day','change_baseline_count','coverage']
    ev=[e['status'] for e in get(key+'/timeline') if e['event_type']=='narrative']
    records.append(dict(任务前缀=t['trace_id'][:10],日期=t['inputs']['as_of'],来源=t['inputs']['source'],模式=t['inputs']['mode'],厂商=t['model'],任务状态=t['status'],快照尾缀=did[-8:],在当前下拉候选中=did in available,按原标识读取=checked[did],任务内部引用一致=did==r.get('data_id')==risk.get('data_id')==r['report']['data_id'],等级=risk['alert_level'],触发项=risk['triggers'],案例=r['case']['status'],损益限制=risk['portfolio'].get('limitation'),解读事件=ev,指标={k:{key:item[key] for key in fields if key in item} for k,item in f.items()}))
out=dict(历史条数=len(records),原引用全部可查=all(d.get('同一快照') for d in checked.values()),任务内部引用均一致=all(i['任务内部引用一致'] for i in records),未在下拉候选中的历史条数=sum(not r['在当前下拉候选中'] for r in records),缺少解读事件的条数=sum(not r['解读事件'] for r in records))
print(out)
out['历史']=records
(root/'历史核对.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf8')
