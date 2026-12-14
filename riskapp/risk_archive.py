"""Risk、Case 和 Report 通过本地引用交换证据。"""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from riskapp.gateway_types import GatewayError


def data_root() -> Path:
    return Path(os.environ.get("RISKAPP_DATA_DIR", Path(__file__).resolve().parents[1] / "var"))


def canonical(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def store_assessment(record: dict) -> str:
    raw = canonical(record)
    key = hashlib.sha256(raw).hexdigest()
    directory = data_root() / "assessments"
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as file:
        file.write(raw)
        tmp = Path(file.name)
    try:
        try:
            os.link(tmp, directory / (key + ".json"))
        except FileExistsError:
            pass
    finally:
        tmp.unlink(missing_ok=True)
    return key


def assessment_for(request, risk: dict) -> dict:
    key = risk.get("evidence_ref", "")
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise GatewayError("缺少量化结果的本地证据引用")
    raw = (data_root() / "assessments" / (key + ".json")).read_bytes()
    if hashlib.sha256(raw).hexdigest() != key:
        raise GatewayError("量化证据校验失败")
    doc = json.loads(raw)
    if (doc["trace_id"], doc["data_id"], doc["as_of"], doc["source"]) != (
        request.trace_id, request.data_id, request.as_of.isoformat(), request.source
    ):
        raise GatewayError("量化结果与本次任务、数据来源或快照不一致")
    return doc


def similar_cases(risk: dict, history: list[dict], trading_days: list[str]) -> list[dict]:
    """合并同指标同方向的连续交易日，按分位距离、最近日期、指标名选三个不同事件。"""
    if risk["alert_level"] is None or risk["alert_level"] == 0:
        return []
    positions = {day: i for i, day in enumerate(sorted(set(trading_days)))}
    groups = {}
    for item in sorted(history, key=lambda r: r["as_of"]):
        if item["as_of"] >= risk["as_of"] or not item.get("alert_level"):
            continue
        for name in sorted(set(item["triggers"]) & set(risk["triggers"])):
            previous = item["features"][name]
            current = risk["features"][name]
            if previous["direction"] != current["direction"] or None in (previous["percentile"], current["percentile"]):
                continue
            bucket = groups.setdefault((name, current["direction"]), [])
            entry = {"as_of": item["as_of"], "data_id": item["data_id"], "indicator": name,
                     "direction": previous["direction"], "level": item["alert_level"], "value": previous["value"],
                     "location": previous.get("location"), "percentile": previous["percentile"],
                     # 经验分位相减的二进制尾差不应打破同距；本项目分位精度远低于 12 位。
                     "distance": round(abs(previous["percentile"] - current["percentile"]), 12)}
            pos = positions.get(entry["as_of"])
            if bucket and pos is not None and positions.get(bucket[-1][-1]["as_of"]) == pos-1:
                bucket[-1].append(entry)
            else:
                bucket.append([entry])
    def rank(entry):
        return (entry["distance"], -int(entry["as_of"].replace("-", "")), entry["indicator"])

    candidates = []
    for intervals in groups.values():
        for interval in intervals:
            best = min(interval, key=rank)
            candidates.append({**best, "start": interval[0]["as_of"], "end": interval[-1]["as_of"]})
    # 多个指标可指向同一段市场异常；选取证据最接近的代表项。
    chosen = []
    for entry in sorted(candidates, key=rank):
        if not any(entry["start"] <= old["end"] and old["start"] <= entry["end"] for old in chosen):
            chosen.append(entry)
        if len(chosen) == 3:
            break
    return chosen


def report_directory(trace_id: str) -> Path:
    return data_root() / "reports" / hashlib.sha256(trace_id.encode()).hexdigest()


FEATURE_NAMES = {"iv_deviation":"IV 历史偏离", "rr25_change":"RR25 偏斜变化", "term_spread":"期限结构",
                 "curvature":"局部曲率", "concentration":"Gamma／Vega 截面集中度"}
CASE_NAMES = {"matched":"已匹配", "no_match":"无相似案例", "no_alert":"无预警，跳过检索",
              "unavailable":"案例服务不可用", "unevaluable":"缺少正式等级", "not_requested":"未请求"}


def display(v):
    if v is None:
        return "缺失"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, allow_nan=False)
    if isinstance(v, float):
        return format(v, ".6g")
    return str(v)


def as_markdown(doc: dict) -> str:
    grade = "不可评估" if doc["alert_level"] is None else f'{doc["alert_level"]} 级'
    kind = "真实市场" if doc["source"] == "real" else "模拟场景"
    parts = ["# 50ETF 期权风险分析", "", f'{doc["as_of"]} · {kind} · {grade}', "",
             doc["summary"], "", "## 触发依据", "",
             "触发项：" + ("、".join(FEATURE_NAMES.get(s,s) for s in doc["triggers"]) or "无"), ""]
    for key, ft in doc["features"].items():
        location = ft.get("location")
        if key == "concentration" and ft.get("coverage"):
            location = location["region"] if location else None
        parts.append(f'- {FEATURE_NAMES.get(key,key)}：{display(ft.get("value"))}，等级 {display(ft.get("level"))}，'
                     f'位置 {display(location)}。')
    concentration = doc["features"].get("concentration", {})
    if "coverage" in concentration:
        counts = concentration["coverage"]
        parts.extend(["", "标准合约敏感度分布。每个标准 M 合约计一次，分别计算各桶绝对 Gamma、Vega 在全截面中的占比。",
                      f'当日共 {counts["total"]} 个合约，标准合约 {counts["standard"]} 个，其中有效 {counts["valid_standard"]} 个；'
                      f'已剔除调整合约 {counts["adjusted_excluded"]} 个。'])
        for greek, peak in (concentration.get("location") or {}).get("peaks", {}).items():
            parts.append(f'- {greek.title()} 峰值占比 {peak["share"]:.2%}，区域为 {peak["region"]}，含 {peak["count"]} 个合约。')
    parts.extend(["", "## 案例检索", "", CASE_NAMES.get(doc["case"]["status"],doc["case"]["status"])
                  + "。" + str(doc["case"].get("reason",""))])
    for item in doc["case"].get("matches",[]):
        parts.append(f'- {item["as_of"]}，{FEATURE_NAMES.get(item["indicator"],item["indicator"])}，'
                     f'方向 {item["direction"]}，分位距离 {display(item["distance"])}。')
    portfolio = doc["portfolio"]
    parts.extend(["", "## 模拟持仓及情景损益", "", portfolio.get("assumption","带符号模拟持仓"),
                  f'组合 Gamma：{display(portfolio.get("gamma"))}。组合 Vega：{display(portfolio.get("vega"))}。',
                  f'一阶情景损益（元）：{display(portfolio.get("scenario_pnl"))}。'])
    if portfolio.get("limitation"):
        parts.append(portfolio["limitation"])
    for position in portfolio.get("positions", []):
        parts.append(f'- 合约 {position["contract_id"]}，模拟持仓 {position["quantity"]} 张，'
                     f'IV 冲击 {display(position.get("iv_shock"))}，情景损益 {display(position.get("scenario_pnl"))} 元。')
    parts.extend(["","## 模型解释","",doc["narrative"],"","## 数据与追溯","",
                  "质量标记：" + ("、".join(doc["quality_flags"]) or "无"),
                  f'数据来源：{doc["provider"]}', f'规则版本：{doc.get("rule_version","未记录")}',
                  f'模型：{doc["model"]}', f'任务编号：{doc["trace_id"]}',f'输入快照：{doc["data_id"]}',
                  f'计算证据：{doc["evidence_ref"]}',""])
    return "\n".join(parts)


def archive_report(report: dict):
    destination = report_directory(report["trace_id"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    serialized = canonical(report)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staging = Path(temp) / "report"
        staging.mkdir()
        (staging / "report.json").write_bytes(serialized)
        (staging / "report.md").write_text(as_markdown(report), encoding="utf-8")
        try:
            staging.rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
            if (destination / "report.json").read_bytes() != serialized:
                raise GatewayError("任务已归档且内容不同，请使用独立任务编号")
    return (destination / "report.json").relative_to(data_root()).as_posix()
