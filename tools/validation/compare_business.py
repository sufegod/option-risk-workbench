"""以归档行情和受控模型复演七个场景，不启动服务、不写入业务库。"""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

from riskapp.integrations.mcp.client import GatewayClient
from riskapp.integrations.mcp.qa_tools import HISTORY, SCENARIO, QAError
from riskapp.integrations.models import client as models
from riskapp.market import snapshots
from riskapp.qa import orchestrator
from riskapp.qa.calculations import history, scenario
from riskapp.qa.records import timeline
from riskapp.reports import archive
from riskapp.runtime.workbench import inputs as desk
from riskapp.simulation import workspace


SAMPLES = (
    ("2024-08-06", "P02"), ("2024-10-10", "P05"), ("2025-11-28", None),
    ("2026-11-30", "P01"), ("2026-12-17", "P01"), ("2026-12-18", "P05"), ("S06", "P05"),
)


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf8")).hexdigest()


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def business_samples(*, verbose=False):
    """按工作台原有只读预览路径计算。完整结果另作摘要，覆盖未逐列展开的字段。"""
    root = archive.data_root()
    _require((root / "scenarios_v4.json").is_file(), "请使用含完整基线和模拟情景的本地数据目录。")
    refs = desk.real_refs()
    samples = {}
    for day, portfolio in SAMPLES:
        name = f"{day}/{portfolio or '无持仓'}"
        if day == "S06":
            selection = desk.Selection(market="simulated", scenario=day, strength="standard", portfolio=portfolio)
            preview = workspace.preview_simulation(selection)
            refs_used = workspace.sim_market._history_ids(*workspace._refs_key())
        else:
            base = snapshots.load_snapshot(refs[day])
            refs_used = desk.base_and_history(base)
            preview = desk.preview(base, desk.Selection(portfolio=portfolio))
        risk = preview["risk"]
        book, case = risk["portfolio"], preview["case"]
        _require(len(risk["features"]) == 5 and book.get("id") == portfolio, name)
        samples[name] = {
            "来源": risk["source"], "规则": risk["rule_version"],
            "当期输入摘要": _digest(preview["snapshot"]), "历史引用摘要": _digest(refs_used),
            "等级": risk["alert_level"], "触发": risk["triggers"],
            "指标": {k: {f: v[f] for f in ("value", "level", "percentile", "direction")}
                    for k, v in risk["features"].items()},
            "参评数": risk["valid_indicator_count"],
            "缺项": [x["name"] for x in risk["missing_indicators"]],
            "持仓": {k: book.get(k) for k in ("id", "active_count", "delta", "gamma", "vega",
                                              "gross_gamma", "gross_vega", "scenario_pnl")},
            "关联": {row["key"]: row["count"] for row in (book.get("impact") or {}).get("by_feature", [])},
            "案例": {"状态": case["status"], "匹配": [{k: r.get(k) for k in ("as_of", "level", "indicator")}
                                                   for r in case["matches"]]},
            "完整风险摘要": _digest(risk), "完整持仓摘要": _digest(book), "完整案例摘要": _digest(case),
        }
        if verbose:
            print(name, risk["alert_level"], risk["triggers"], len(case["matches"]), flush=True)
    return samples


# 固定原归档，禁止改用最新任务、改动报告或查询当前模型凭据。
_ARCHIVES = {
    "P05": "05042739b87d2e992ece73d8b3dc2551b6e09203931196b0ddc8af3d3307fd51",
    "P01": "24404906429b3556a926f7ffa7487e3adb2a36891d5c5a82d85e24758a6db274",
}
QUESTIONS = {
    "关联后查历史": "今天和我的持仓关联更明显的是哪项预警？此前20个交易日它有几天预警？",
    "全仓排序试算": "先找出全仓绝对 Gamma 贡献最大的两笔，再把这两笔持仓减半，试算调整后的净 Gamma。",
    "空区域": "只看预警区域内绝对 Gamma 贡献前两笔，试算减半后的全仓净 Gamma。",
    "直接回答": "这份报告的综合预警是几级？只告诉我等级。",
    "点名统计": "此前20个交易日截面集中度有多少天预警？",
    "全仓对照": "全仓绝对Gamma贡献前两笔各减半，试算剩余持仓净Gamma。",
    "工具拒绝": "今天和我的持仓关联更明显的是哪项预警？此前20个交易日它有几天预警？",
}


def _task(name):
    """从原归档重建任务的最小字段，原程序仍会核验快照、报告和量化证据。"""
    rel = f"reports/{_ARCHIVES[name]}/report.json"
    root = archive.data_root()
    doc = json.loads((root / rel).read_bytes())
    _require(doc["workbench"]["portfolio"] == name, "原归档持仓不符")
    saved = json.loads((root / "assessments" / (doc["evidence_ref"] + ".json")).read_bytes())
    risk = {k: v for k, v in saved.items() if k not in ("history_days", "history_events", "history_ids")}
    risk["evidence_ref"] = doc["evidence_ref"]
    analysis = doc["analysis"]
    selector = {k: analysis[k] for k in ("provider", "reasoning_effort")}
    selector["model"] = analysis["requested_model"]
    inputs = {k: doc[k] for k in ("data_id", "source", "workbench", "as_of")}
    result = dict(selector, data_id=doc["data_id"], report=doc, risk=risk, case=doc["case"],
                  model_calls=analysis["model_calls"])
    return dict(trace_id=doc["trace_id"], inputs=inputs | selector, model=selector["provider"],
                status="completed", result=result, report_path=rel, _qa_request_id="controlled-parity")


async def _answer(task, name):
    requests, stages, events = [], [], []
    report = task["result"]["report"]
    original = _digest(report)
    linked = name in ("关联后查历史", "工具拒绝")
    metrics = {"period": "sessions", "count": 20, "operation": "alerts", "metrics": ["concentration"]}

    async def transport(client, tool, *, trace_id, data_id, request_id, params):
        _require((trace_id, data_id, request_id) == (report["trace_id"], report["data_id"], task["_qa_request_id"]),
                 "问答请求未绑定原任务")
        _require(tool in (HISTORY, SCENARIO), "出现额外问答工具")
        row = {"工具": tool, "参数": params}
        requests.append(row)
        if name == "工具拒绝":
            raise QAError("denied")
        if tool == HISTORY:
            result = history.history_stats(report, params)
            row["预警天数及事件数"] = [result["facts"][k] for k in ("命中日数", "合并事件数")]
        else:
            result = scenario.scenario_compare(report, params)
            table = result["tables"][0]
            row["全仓净Gamma"] = [line[table["columns"].index("净 Gamma")] for line in table["rows"]]
        row["完整结果摘要"] = _digest(result)
        return result

    async def model_reply(provider, instructions, payload, *, planning, model, reasoning_effort):
        stages.append("规划" if planning else "解读")
        if planning:
            if linked and len(stages) == 1:
                response = {"evidence": ["positions"]}
            elif linked or name == "点名统计":
                response = {"operations": ["history"], "metric": "Conc",
                            "history": {"relation": "single", "outputs": ["count"]}}
            else:
                response = {"operations": ["rank", "scenario"],
                            "scenario": {"dimension": "unspecified", "requested_count": None, "explicit_levels": [],
                                         "explicit_scenarios": [], "portfolio_mode": "adjust"}}
        elif name == "直接回答":
            response = [{"id": "Rating", "t": f"综合预警为 {report['alert_level']} 级。"}]
        else:
            response = [{"id": key, "t": card["values"].get("核算结论") or card["values"]["关联结论"]}
                        for key, card in payload["证据卡"].items()]
        return models.ModelReply(provider=provider, model=model, actual_model=model, reasoning_effort=reasoning_effort,
                                 latency_ms=1, input_tokens=None, output_tokens=None, total_tokens=None,
                                 text=json.dumps(response, ensure_ascii=False))

    token = timeline.begin(monotonic(), events)
    try:
        with (patch.object(models, "_selection", side_effect=lambda **kw: (SimpleNamespace(checks={}), kw)),
              patch.object(models, "provider_status", return_value={"configured": True}),
              patch.object(models, "_complete", side_effect=model_reply),
              patch.object(GatewayClient, "call_qa", transport)):
            output = await orchestrator.answer(task, QUESTIONS[name], "", [])
    finally:
        timeline.end(token)
    _require(_digest(report) == original == _digest(json.loads((archive.data_root() / task["report_path"]).read_bytes())),
             "问答前后报告内容不一致")
    usage = output["usage"]
    expected = {"关联后查历史": 3, "空区域": 1, "直接回答": 1}.get(name, 2)
    _require(len(stages) == len(usage["calls"]) == expected, name + " 调用数不符")
    _require(len(requests) == (0 if name in ("空区域", "直接回答") else 1), name + " 工具次数不符")
    if linked or name == "点名统计":
        _require(requests[0]["参数"] == metrics, name + " 历史核查范围不符")
    record = {"问题": QUESTIONS[name], "原归档摘要": original, "模型阶段": [c["stage"] for c in usage["calls"]],
              "执行": usage.get("actions", []), "停止": usage.get("stop_reason"), "结果": usage.get("outcome"),
              "调用": requests, "回答": output["answer"], "报告未改": True}
    if name == "关联后查历史":
        control = history.history_stats(report, metrics | {"metrics": ["alert_level"]})
        record["综合预警独立对照"] = [control["facts"][k] for k in ("命中日数", "合并事件数")]
    return record


async def qa_samples(*, verbose=False):
    """只替换模型与传输。业务规划、范围校验、核算及回答校验均调用原程序。"""
    p05, p01 = _task("P05"), _task("P01")
    results = {}
    for name in QUESTIONS:
        result = await _answer(p01 if name in ("空区域", "全仓对照") else p05, name)
        results[name] = result
        if verbose:
            print(name, result["执行"], result["停止"], flush=True)
    return results


def compare(before, after):
    """严格比较原始数值与完整摘要。排序、缺项、调用参数、字段类型改变均算差异。"""
    changes = []
    for group in sorted(before.keys() | after.keys()):
        old, new = before.get(group, {}), after.get(group, {})
        for name in sorted(old.keys() | new.keys()):
            left, right = old.get(name, {}), new.get(name, {})
            if _digest(left) != _digest(right):
                changed = [k for k in sorted(left.keys() | right.keys())
                           if k not in left or k not in right or _digest(left[k]) != _digest(right[k])]
                changes.append(f"{group} {name} 差异字段 " + "、".join(changed))
    return changes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, help="与同一数据副本的先前输出逐项比较")
    parser.add_argument("--output", type=Path, required=True, help="新建 JSON 证据，不覆盖已有文件")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("输出文件已存在，请指定新路径。")
    baseline = json.loads(args.baseline.read_bytes()) if args.baseline else None
    result = {"风险样本": business_samples(verbose=True), "报告问答": asyncio.run(qa_samples(verbose=True))}
    with args.output.open("x", encoding="utf8") as file:
        json.dump(result, file, ensure_ascii=False, allow_nan=False, indent=2)
    print("本次业务结果 SHA256", _digest(result))
    if baseline is not None:
        changes = compare(baseline, result)
        if changes or _digest(result) != _digest(baseline):
            raise SystemExit("\n".join(changes) or "结果结构不一致")
        print(f"风险样本 {len(result['风险样本'])} 组、受控问答 {len(result['报告问答'])} 组全部一致。")


if __name__ == "__main__":
    main()
