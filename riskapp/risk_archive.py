"""Risk、Case 和 Report 通过本地引用交换证据。"""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from riskapp.gateway_types import GatewayError
from riskapp.desk_report import desk_detail, label as desk_label, place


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
    source = risk.get("source")
    if source not in ("real", "simulated") or risk["alert_level"] is None or risk["alert_level"] == 0:
        return []
    positions = {day: i for i, day in enumerate(sorted(set(trading_days)))}
    groups = {}
    for item in sorted(history, key=lambda r: r["as_of"]):
        if item.get("source") != source or item["as_of"] >= risk["as_of"] or not item.get("alert_level"):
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
V1_TITLES = {"market": "市场风险分析", "portfolio": "持仓风险分析",
             "cases": "历史案例对照", "watch": "重点核查事项"}
POSITION_STATUS = {"normal": "正常", "notice": "提示", "breach": "超限", "unavailable": "无法评估"}
STRENGTH_NAMES = {"standard": "标准", "light": "轻度", "medium": "中度", "strong": "重度"}


def display(v):
    if v is None:
        return "缺失"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, allow_nan=False)
    if isinstance(v, float):
        return format(v, ".6g")
    return str(v)


def model_identity(analysis):
    """仅使用归档时的显示名称和原始编号，旧报告保留原格式。"""
    def label(name, identifier):
        if not name or name == identifier:
            return identifier
        # 用户可自定义账户名，避免将展示文字渲染成链接或图片。
        text = re.sub(r"([\\`*_\[\]<>|])", r"\\\1", " ".join(name.splitlines()))
        return f"{text}（{identifier}）"

    provider = label(analysis.get("provider_name"), analysis["provider"])
    model = label(analysis.get("model_name"), analysis["requested_model"])
    title = "账户" if analysis.get("provider_name") else "厂商"
    return f"{title} {provider}，请求模型 {model}"


def skill_records(analysis):
    """沿用归档的加载顺序和版本。旧报告不从当前目录推断历史版本。"""
    versions = analysis.get("skill_versions", {})
    for name in analysis["skills"]:
        version = f" v{versions[name]}" if name in versions else ""
        yield f"- {name}{version} · {analysis['skill_reasons'][name]}"


def _simulation_detail(doc):
    sim, p = doc["simulation"], doc["portfolio"]
    lines = [
        "## 【模拟测试】局部波动率冲击与持仓影响", "",
        f'【模拟数据】{sim["scenario"]} {sim["scenario_name"]}（{STRENGTH_NAMES[sim["strength"]]}） · '
        f'【模拟持仓】{sim["portfolio"]} {sim["portfolio_name"]} · '
        + ("临时试算，未计入标准回归。" if sim["custom"] else "标准预设。"),
        f'模拟持仓状态为 **{POSITION_STATUS[p["status"]]}**。' + " ".join(p["reasons"]),
        f'教学本金 {p["capital"]:,.0f} 元，单次损失预算 {p["budget_rate"]:.0%}（{p["budget"]:,.0f} 元）。'
        f'使用率达到 {p["notice_at"]:.0%} 提示，达到 100% 超限。'
        '预算只比较模拟净损失，独立于市场分级。Gamma 单列，不计入一阶波动率损益。',
        f'测试输入版本 {sim["version"]}，教学规则 {p["policy_id"]}。案例只在同源模拟历史中检索。'
    ]
    if sim["degraded"]:
        legacy_gap = "valid_indicator_count" not in doc and "missing_concentration" in doc["quality_flags"]
        lines += ["【降级数据】部分数据不足，不以零替代缺失值。"
                  + ("标准合约 Gamma 缺失，截面集中度及正式市场等级留空。" if legacy_gap else "详见质量标记。")]
    if check := sim.get("check"):
        def grade(value):
            return "留空" if value is None else f"{value} 级"
        expected = check["expected"]
        lines += [f'标准用例 {check["suite"]} / {check["id"]}，比对{"通过" if check["passed"] else "失败"}。'
                  f'预期市场等级 {grade(expected["level"])}，持仓状态{POSITION_STATUS[expected["status"]]}，'
                  f'模拟损益 {expected["scenario_pnl"]:,.2f} 元。' + " ".join(check["errors"])]
    lines.extend(["", "### 分区域持仓归因", "",
                  "占比按持仓腿的绝对贡献计算，与标准合约截面占比分列。"])
    for row in p["buckets"]:
        shares = [("缺失" if x is None else f"{x:.2%}") for x in (row["gamma_share"], row["vega_share"])]
        lines.append(f'- {row["bucket"]}，{row["count"]} 笔，Gamma 占比 {shares[0]}，Vega 占比 {shares[1]}，'
                     f'模拟损益 {display(row["scenario_pnl"])} 元。')
    lines.extend(["", "### 逐腿局部冲击", "",
                  "按绝对损益排序的主要贡献合约为 " + ("、".join(p["main_contributors"]) or "无") + "。", "",
                  "| 模拟合约 | 剩余天数 | 行权价 | 张数 | 乘数 | 正常 IV | 场景 IV | 变化（百分点） | Gamma | Vega | 损益（元） |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
    for leg in p["positions"]:
        def value(key, fmt):
            return format(leg[key], fmt) if leg.get(key) is not None else "缺失"
        shock = leg.get("iv_shock")
        delta = f"{shock*100:+.5f}" if shock is not None else "缺失"
        lines.append(f'| {leg["contract_id"]} | {leg["days"]} | {leg["strike"]} | {leg["quantity"]} | '
                     f'{display(leg["multiplier"])} | {value("base_iv",".5%")} | {value("iv",".5%")} | {delta} | '
                     f'{value("gamma",".4f")} | {value("vega",".4f")} | {value("scenario_pnl",".2f")} |')
    return lines


def as_markdown(doc: dict) -> str:
    if (doc.get("reading") or {}).get("version") in ("reading-v1", "reading-v2"):
        from riskapp.reading_markdown import markdown
        return markdown(doc)
    grade = "不可评估" if doc["alert_level"] is None else f'{doc["alert_level"]} 级'
    kind = "真实市场" if doc["source"] == "real" else "模拟场景"
    parts = ["# 50ETF 期权风险分析", "", f'{doc["as_of"]} · {kind} · {grade}', "",
             doc["summary"], "", "## 触发依据", "",
             "触发项：" + ("、".join(FEATURE_NAMES.get(s,s) for s in doc["triggers"]) or "无"), ""]
    if sim := doc.get("simulation"):
        parts[0] = "# 【模拟测试】" + ("【降级数据】" if sim["degraded"] else "") + "50ETF 期权风险分析"
    if doc.get("workbench"):
        parts[0] = "# " + desk_label(doc) + "50ETF 期权风险分析"
        if doc["alert_level"] is None:
            parts[-2] = "正式等级与综合触发项留空，单项有效结果见下表。"
    has_rule = doc.get("rule_version") in ("50etf-daily-v4", "50etf-daily-v5")
    if has_rule:
        base = doc["baseline"]
        rule = ("取可定级指标中的最高等级，全部无效时留空。"
                if "valid_indicator_count" in doc else "五项均有等级才取最高值，")
        parts.extend(["## 分级口径", "",
                      "IV 节点取此前 60 个交易日，至少 40 个有效观测且 MAD 非零。"
                      "五项分位取此前完整 500 个交易日，每条序列至少 250 个有效观测。"
                      "缺失不补零，不从窗外递补。历史分位只计严格小于当日比较值的观测。",
                      f"90%、95%、99% 为单项分级下限。{rule}保留并列非零触发项。"
                      "单项 99% 阈值不代表综合 3 级预警率为 1%。",
                      f'本次分位窗口 {base["start"] or "缺失"} 至 {base["end"] or "缺失"}，'
                      f'共 {base["count"]} 个交易日。', "", "## 指标明细", ""])
    for key, ft in doc["features"].items():
        location = ft.get("location")
        if key == "concentration" and ft.get("coverage"):
            location = location["region"] if location else None
        if doc.get("workbench"):
            location = place(key, ft)
        parts.append(f'- {FEATURE_NAMES.get(key,key)}：{display(ft.get("value"))}，等级 {display(ft.get("level"))}，'
                     f'位置 {display(location)}。')
        if has_rule:
            basis = {"change": "利差日变化幅度", "spread": "利差倒挂水平"}.get(ft.get("ranking_basis"), "指标强度")
            pct = "缺失" if ft["percentile"] is None else f'{ft["percentile"]:.2%}'
            parts.append(f'  {basis}分位 {pct}，历史有效观测 {ft["baseline_count"]} 个。')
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
        if doc.get("workbench"):
            from riskapp.case_index import DIRECTIONS
            parts.append(f'- {item["as_of"]}，{FEATURE_NAMES[item["indicator"]]}，'
                         f'{DIRECTIONS.get(item["direction"], item["direction"])}，'
                         f'{item["level"]} 级，分位 {item["percentile"]:.2%}，相差 {item["distance"]*100:.2f} 个百分点。')
            continue
        parts.append(f'- {item["as_of"]}，{FEATURE_NAMES.get(item["indicator"],item["indicator"])}，'
                     f'方向 {item["direction"]}，分位距离 {display(item["distance"])}。')
    portfolio = doc["portfolio"]
    pnl = portfolio.get("scenario_pnl")
    rendered_pnl = f"{pnl:,.2f}" if doc.get("simulation") and pnl is not None else display(pnl)
    if doc.get("workbench"):
        parts.extend(["", *desk_detail(doc, FEATURE_NAMES, STRENGTH_NAMES)])
    else:
        parts.extend(["", "## 模拟持仓及情景损益", "", portfolio.get("assumption","带符号模拟持仓"),
                  f'组合 Gamma：{display(portfolio.get("gamma"))}。组合 Vega：{display(portfolio.get("vega"))}。',
                  f'一阶情景损益（元）：{rendered_pnl}。'])
    if not doc.get("workbench") and portfolio.get("limitation"):
        parts.append(portfolio["limitation"])
    if doc.get("simulation"):
        parts.extend(["", *_simulation_detail(doc)])
    for position in ([] if doc.get("simulation") or doc.get("workbench") else portfolio.get("positions", [])):
        parts.append(f'- 合约 {position["contract_id"]}，模拟持仓 {position["quantity"]} 张，'
                     f'IV 冲击 {display(position.get("iv_shock"))}，情景损益 {display(position.get("scenario_pnl"))} 元。')
    if analysis := doc.get("analysis"):
        parts.extend(["", "## 分析重点", "", analysis["intent"], ""])
        for section in analysis["highlights"]:
            parts.extend(["### " + section["title"], "", section["text"], ""])
        parts.extend(["## 模型与调用", "",
                      f'{model_identity(analysis)}，'
                      f'推理档位 {analysis.get("reasoning_effort") or "未记录"}。',
                      f'共 {display(analysis["tokens"])} tokens，模型调用共 {display(analysis["latency_ms"])} ms。'])
        for call in analysis["model_calls"]:
            parts.append(f'- {call["stage"]}，接口返回模型 {call.get("actual_model") or "未提供"}，'
                         f'{display(call["total_tokens"])} tokens，{display(call["latency_ms"])} ms。')
        parts.extend(skill_records(analysis))
    parts.extend(["","## 模型解释","",doc["narrative"],"","## 数据与追溯","",
                  "质量标记：" + ("、".join(doc["quality_flags"]) or "无"),
                  f'数据来源：{doc["provider"]}', f'规则版本：{doc.get("rule_version","未记录")}',
                  f'模型：{doc["model"]}', f'任务编号：{doc["trace_id"]}',f'输入快照：{doc["data_id"]}',
                  f'计算证据：{doc["evidence_ref"]}',""])
    if note := doc.get("limitations"):
        parts.extend(["## " + note["title"], "", note["text"].replace("\n", "\n\n"), ""])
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
