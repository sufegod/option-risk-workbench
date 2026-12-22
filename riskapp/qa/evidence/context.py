"""解析问题指代，从原报告提取与当前任务相关的证据和事实。"""
import re

from riskapp.qa.calculations.portfolio import build_portfolio_facts, position_cards
from riskapp.qa.evidence.metrics import (
    _FEATURES,
    _number,
    coverage_card,
    coverage_fact,
    metric_blocks,
    metric_cards,
)
from riskapp.qa.evidence.rules import _rules
from riskapp.qa.planning import agent_loop as qa_loop

_PORTFOLIO = r"持仓|组合|敞口|张数|承压|受益|亏|盈|损益|损失|减仓|空头|多头|直接命中|Vega|Gamma|Delta|\d+\s*月(?!\s*\d)"
_COVERAGE = r"报警|参评|参加.{0,3}评级|没评|未评|过线|越线|预警线|未达标|缺项|无预警|没(?:有)?预警"
_RANK = r"分位|分[子母]|样本|级|预警|阈值|门槛|%|％|窗口|" + _COVERAGE
_FOLLOW = r"这个|该指标|那个|这里|那里|上面|前面|上述|刚才|继续|再说|分[子母]|两[者组份个]|同时|怎么算|为什么|为何|^(?:那|它|还|再|请展开|具体|怎么|如果|有没|能否|现在)"
_OVERVIEW = r"主因|主要.{0,10}(来自|风险|触发)|由.{0,18}触发|触发的|触发了|主导|综合(预警|风险|等级)|风险.{0,6}(来自|在哪|来源)|为什么是这个预警等级"
_CONCEPT = r"区别|对比一下|有何不同|有什么不同|差别|区分|不同之处|定义|含义|什么意思|怎么理解这两"
_SOURCE = r"模型|回退|解读来源|谁写|切换|设置|生效|生成方式|谁生成"


def _position_ids(report, text):
    codes = set(re.findall(r"(?<!\d)\d{6,8}(?!\d)", text))
    return codes.intersection(str(leg.get("contract_id")) for leg in (report.get("portfolio") or {}).get("positions", []))


def _context(report, question, quote, history):
    """只解析缺失的对象。没有可用指代时不把上轮任务、算式或相关段落带入本轮。"""
    direct = _targets(report, question)
    source = bool(re.search(_SOURCE, question))
    portfolio = not source and bool(re.search(_PORTFOLIO, question, re.IGNORECASE) or _position_ids(report, question))
    overview = bool(re.search(_OVERVIEW, question)) and not source and (
        not portfolio or bool(direct) or bool(re.search("市场.{0,10}(主因|主要|来自)|预警.{0,6}主因", question)))
    names = direct or ([] if portfolio or source else _targets(report, quote))
    if not direct and not source and not portfolio and not overview:
        portfolio = bool(re.search(_PORTFOLIO, quote, re.IGNORECASE) or _position_ids(report, quote))
    # 明确追问整份报告的参评范围时，不沿用上句偶然提到的某个缺项。
    if not (names or source or portfolio) and re.search(_COVERAGE, question) and not re.search("它|该指标|这项", question):
        overview = True
    previous, last = [], ""
    clarify = False
    follow = (re.search(_FOLLOW, question) and not re.search(r"本次|这次|本报告|当前报告", question))
    if (history and not quote and not (names or source or overview or portfolio)
            and (follow or re.search("这次(?:回升|回落|变动|收窄|扩大)", question))):
        row = history[-1]
        failed = row.get("status", "answered") != "answered"
        prev = {key: (row.get(key) or "")[:600] for key in ("question", "quote", "answer")}
        if failed:
            # 失败轮只有用户提问能用于定位。错误提示和此前成功回复均不发送。
            prev["answer"] = ""
        last = "\n".join(prev.values())
        names = (_targets(report, prev["question"]) or _targets(report, prev["quote"])
                 or _targets(report, prev["answer"]))
        prior = prev["question"] + "\n" + prev["quote"]
        portfolio = bool(re.search(_PORTFOLIO, prior, re.IGNORECASE) or _position_ids(report, prior)) and not names
        if len(names) > 1 and not re.search(r"两者|各自|分别|都|它们|这两个", question):
            level = re.search(r"([0-3])\s*级", question)
            matches = [n for n in names if level and
                       (report.get("features", {}).get(n) or {}).get("level") == int(level[1])]
            if len(matches) == 1:
                names = matches
            else:
                clarify = True
        if failed and not names and not portfolio:
            clarify = True
        if not failed and (names or portfolio):
            previous = [prev]
    concept = bool(names and re.search(_CONCEPT, question))
    rank = (not concept and not source and (bool(names) or not portfolio)
            and bool(overview or re.search(_RANK, question) or (names and
                     re.search("算|怎么来|得出|多少|求出", question) and re.search(_RANK, quote + last))))
    triggers = [n for n in report.get("triggers", []) if n in _FEATURES]
    if not names and not (portfolio or source or clarify):
        names = triggers
        if rank and len(names) > 1 and re.search("这个指标|它的|这个数|该指标", question):
            clarify = True
    if overview:
        names = list(dict.fromkeys(names + triggers))
    return names, source, portfolio, overview, concept, rank, previous, last, clarify


def _months(text):
    return {int(x) for x in re.findall(r"(?<!\d)(1[012]|0?[1-9])\s*月(?!\s*\d)", text)}


def _pick(row, *keys):
    return {k: row[k] for k in keys if k in row}


def _targets(report, text):
    features = report.get("features") or {}
    matches = [(match.start(), name) for name, (_, pattern) in _FEATURES.items()
               if (match := re.search(pattern, text, re.IGNORECASE))]
    names = [name for _, name in sorted(matches)]
    if not names:
        percentages = re.findall(r"(\d+(?:\.\d+)?)\s*[%％]", text)
        names = [name for name, row in features.items() if name in _FEATURES and _number(row.get("percentile"))
                 and any(abs(100*row["percentile"] - float(num)) < 0.005 for num in percentages)]
    return names


def _evidence(report, question, quote, history, versions=None, *, topic=None, captured=None):
    """从归档的白名单字段组装本轮材料。上下文只用于指代，不替代本轮取证。"""
    names, source_question, portfolio, overview, concept, rank, previous, last, clarify = _context(
        report, question, quote, history)
    if topic:
        source_question, portfolio, clarify = topic == "source", topic == "positions", False
        names, overview, rank = [], False, False
    blocked = qa_loop.exclusions(question)
    if "positions" in blocked:
        portfolio = False
    if blocked:
        previous, last = [], ""
    if clarify:
        titles = "，还是".join(_FEATURES[n][0] for n in names)
        clarification = f"你指的是 {titles}？" if titles else "你指的是哪个指标或哪组持仓？"
        return {"问题": question, "引用": quote, "相关前文": [], "本轮证据": {}, "需澄清": True}, [clarification]
    text = question + "\n" + quote
    focus = text + "\n" + last
    reading = report.get("reading") or {}
    data = {"交易日": report["as_of"], "来源": "独立模拟市场" if report["source"] == "simulated" else "真实行情",
            "市场等级": report.get("alert_level"), "主因": report.get("triggers", [])}
    if sim := report.get("simulation"):
        data["模拟情景"] = _pick(sim, "scenario", "scenario_name", "strength_label", "portfolio", "portfolio_name")
    elif scene := report.get("scenario"):
        data["模拟叠加"] = _pick(scene, "name", "strength", "alert_level", "triggers")
    # 旧的事实段落仅用于格式异常时的本地回退，不发给模型，也不强制拼进回答。
    facts, skills = [], []
    if rank and not names:
        explain_gap = re.search("哪|原因|为何|为什么|怎么", question) and re.search("参评|缺项|未评|缺失|未能|没能", question)
        cards = {"A": coverage_card(report, reasons=bool(explain_gap))}
        facts.append(coverage_fact(cards["A"]["values"]))
    else:
        cards = metric_cards(report, names, include_contracts=bool(re.search("合约|代码|报价", text)))
        facts.extend(metric_blocks(report, names, question, quote, concept=concept, overview=overview, rank=rank))
    metrics = list(names)
    if rank:
        metrics.append("alert_level")
        if names and report.get("missing_indicators"):
            data["缺项"] = report["missing_indicators"]
    if portfolio:
        skills.append("portfolio")
        p = report.get("portfolio") or {}
        data["模拟持仓"] = _pick(p, "id", "name", "status", "limitation", "active_count", "mapped_count",
                             "scenario_direction")
        months, codes = _months(text), _position_ids(report, question) or _position_ids(report, quote)
        if not months and not codes and last:
            months = _months(last)
            codes = _position_ids(report, last.splitlines()[0])
        rows = [leg for leg in p.get("positions", []) if leg.get("quantity") != 0
                and (not codes or str(leg.get("contract_id")) in codes)
                and (not months or int((leg.get("expiry") or "0000-00")[5:7]) in months)]
        cards.update(position_cards(report, rows))
        if report["source"] == "real":
            if not p.get("vega_iv_step"):
                data["金额口径"] = "Vega 冲击单位未核准，只讨论 IV 影响方向，不能估算人民币损益"
            if re.search("承压|发生|是否|受益|亏|损|盈|IV|隐含波动率|影响|关注|风险|命中|重合|今天|表现|怎么样|如何|涨|跌", focus, re.IGNORECASE):
                prior = quote or (previous[-1]["answer"] if previous else "")
                facts.extend(build_portfolio_facts(report, question, rows, prior))
            if not p.get("vega_iv_step") and re.search("钱|亏|损益|盈|金额|损失|人民币", focus):
                facts.append("真实行情的 Vega 冲击单位尚未核准，无法据此给出人民币损益。")
        else:
            data["模拟持仓"].update(_pick(p, "vega_iv_step", "budget", "usage"))
            pnl = cards.get("P", {}).get("values", {}).get("模拟情景损益")
            if re.search("损益|亏|盈|损失|钱", focus) and pnl:
                facts.append(f"独立模拟市场的情景损益为 {pnl}，仅为模拟结果。")
    if "cases" not in blocked and (topic == "cases" or (not topic and re.search("案例|相似|回溯", focus))):
        skills.append("case_review")
        case = report.get("case") or {}
        data["案例状态"] = case.get("status")
        for i, match in enumerate(case.get("matches", [])[:3], 1):
            fields = _pick(match, "indicator", "as_of", "start", "end", "level", "percentile", "direction")
            if type(fields.get("level")) is int:
                fields["level"] = f"{fields['level']} 级"
            if _number(fields.get("percentile")):
                fields["percentile"] = f"{fields['percentile']:.2%}"
            cards[f"K{i}"] = {"subject": "原报告历史案例", "values": fields, "dir": "未知"}
    if source_question:
        data["报告来源"] = _pick(reading, "generation", "model_sections", "fallback_sections")
        data["原模型"] = report.get("model", "未记录")
        data["本次组合"] = (report.get("workbench") or report.get("simulation") or {}).get("portfolio")
        combination = data["本次组合"] or "未导入持仓"
        facts.append(f"本报告使用 {data['交易日']} 的{data['来源']}，组合为 {combination}，原模型为 {data['原模型']}。"
                     "下一次分析的设置没有在这份报告上生效。")
    if not facts and not rank and not quote and not source_question and not blocked:
        data["原文"] = (reading.get("summary") or report.get("narrative") or "")[:800]
        for section in reading.get("sections", []):
            if section.get("id") == ("portfolio" if portfolio else "market"):
                data["相关段落"] = section["text"][:800]
                break
    if "positions" in blocked:
        data.pop("本次组合", None)
        data.get("模拟情景", {}).pop("portfolio", None)
        data.get("模拟情景", {}).pop("portfolio_name", None)
    kind = ("持仓" if portfolio else "概念比较" if concept else "预警归因" if overview
            else "分位计算" if rank and any("÷" in f for f in facts) else "分级" if rank else "解释")
    if source_question or not cards:
        cards["R"] = {"subject": "本次报告", "values": _pick(
            data, "交易日", "来源", "市场等级", "原模型", "本次组合", "案例状态"), "dir": "未知"}
    hints = [hint for pattern, hint in (
        ("前后两天|两日|前后两个交易日|昨天和今天", "给出两天各自的数据和比较结论"),
        ("倒挂|利差", "区分当前利差水平和定级依据"),
        ("并列|单个指标", "并列时逐项给出等级和分位"),
        ("命中|哪份|哪笔", "先指出相关合约，将代码、多空、变动和影响放在一起"),
        ("有效样本|分母|怎么算", "分清窗口和有效数，按需列算式"),
    ) if re.search(pattern, question)]
    return ({"问题": question, "引用": quote, "相关前文": previous, "本轮证据": data, "答题类型": kind,
             "问题提示": hints, "证据卡": cards,
             "同版专业规则": _rules(report, skills, versions, metrics=metrics, captured=captured)}, facts)
