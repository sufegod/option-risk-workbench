"""只读模拟试算的损失限额。只从当前问题、同一会话已核实的条件与原报告取值。"""
import re
from decimal import Decimal
from unicodedata import normalize

from riskapp.qa.calculations.scenario import scenario_demand, validate_scenario_params

_REQUEST = re.compile(r"超限|限额|损失上限|亏损上限|剩余(?:多少)?额度|超(?:出|过)[\d,.]+(?:万元?|元)")
_MONEY = re.compile(r"(?<![\d.+\-−])(?<!\d,)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(万元?|元)")
_INVALID = "请给出一个明确的正数损失限额，注明元或万元，金额精确到分。本轮未按其他限额试算。"


def _previous(history, report):
    if not history:
        return {}
    row = history[-1]
    if row.get("status") != "answered" or any(
            row.get(k) and row[k] != report.get(k) for k in ("trace_id", "data_id", "report_id")):
        return {}
    usage = row.get("usage") or {}
    if any(e.get("status") != "ok" for e in usage.get("events", [])):
        return {}
    try:
        return validate_scenario_params(usage["analysis"]["scenario"])
    except (ValueError, KeyError, TypeError):
        return {}


def _amount(text, prior, budget):
    matches = list(_MONEY.finditer(text))
    if matches:
        if len(matches) != 1 or re.search(r"美元|港元|欧元|日元|亿元|[零一二三四五六七八九十百千万两]万|[万亿]至", text):
            raise ValueError(_INVALID)
        m = matches[0]
        # 限额和损失额是两个量。不能把“亏损 12 万元是否超限”中的数当作新限额。
        if not (re.search(r"(?:限额|上限|阈值|按|超过|超出)(?:如果|假设|是|改为|改成|调至|变为|换成|设为|为|用|[:=])*?$",
                          text[:m.start()]) or re.match(r"的?(?:模拟|净|损失|亏损|风险|情景)*(?:限额|上限)", text[m.end():])):
            raise ValueError(_INVALID)
        amount = Decimal(m[1].replace(",", "") + "." + (m[2] or "0"))
        if m[3].startswith("万"):
            amount *= 10000
        if not 0 < amount < 2**46 or amount != amount.quantize(Decimal(".01")):
            raise ValueError(_INVALID)
        return float(amount), "user"
    # 不能把没读懂的金额按默认限额处理。先排除预设编号、合约、仓位与档位数字。
    stripped = re.sub(r"SIM\d{6}[CP]\d{4}|S0\d|P0\d|\d+(?:\.\d+)?(?:%|张|档|月|个情景)", "", text)
    if re.search(r"[\d万亿%]|(?:限额|上限)(?:减半|翻倍|上调|下降|提高|降低|改为|改成|设为|调整为|调至)", stripped):
        raise ValueError(_INVALID)
    if prior.get("limit_source") == "user" and not re.search("报告|默认|原限额|原有|原始|恢复", text):
        return prior["loss_limit"], "user"
    if type(budget) not in (float, int) or not 0 < budget < 2**46:
        raise ValueError("本报告缺少可用的模拟损失限额，请明确指定本次试算的限额金额。")
    return budget, "report"


def with_loss_limit(question, quote, history, report, trial):
    """未问限额时完全保留原试算。单独追问限额时，限定在上一轮已确认的市场和持仓。"""
    text = re.sub(r"\s+", "", normalize("NFKC", question)).upper()
    if not _REQUEST.search(text) or not report.get("simulation") or trial and "clarify" in trial:
        return trial, None
    if re.search("什么是|什么意思|含义|定义|如何理解", text) and not trial:
        return trial, None
    if not (report["simulation"].get("portfolio") and (report.get("portfolio") or {}).get("positions")):
        return {"clarify": "未导入持仓，无法计算组合模拟损失或核对超限金额。"}, None
    if trial and (trial.get("without_portfolio") or trial.get("unsupported_shock")):
        return {"clarify": "核对损失限额需要带持仓的预设模拟情景，本轮未计算超限金额。"}, None

    previous = _previous(history, report)
    demand = scenario_demand(question, quote, history, report)
    if "clarify" in demand:
        return {"clarify": demand["clarify"]}, None
    try:
        limit, source = _amount(text, previous, (report.get("portfolio") or {}).get("budget"))
        if not trial:
            if re.search(r"减仓|加仓|减半|调仓|增持|减持|减少|减至|改仓|冲击|不导入|%|半仓", text):
                raise ValueError("未能确认本轮持仓或冲击条件，请明确试算情景和张数。本轮未核对限额。")
            trial = {}
        else:
            trial = trial.copy()
        if not trial.get("quantities") and demand["portfolio_mode"] == "unspecified" and previous:
            if previous.get("without_portfolio"):
                raise ValueError("上一轮未带入持仓，请先明确需要核对限额的组合。")
            if not re.search("回到原|重新开始|原报告持仓", text):
                trial["quantities"] = previous["quantities"]
                if previous.get("compare_original") and trial["quantities"]:
                    trial["compare_original"] = True
        if not trial.get("scenarios"):
            codes, levels = demand["resolved_scenarios"], demand["resolved_levels"]
            sim = report["simulation"]
            if codes:
                trial["scenarios"] = [{"scenario": c, "strength": level} for c in codes for level in levels]
            elif previous and previous["scenarios"] and not re.search(r"原情景|回到原报告", text):
                trial["scenarios"] = previous["scenarios"]
            else:
                trial["scenarios"] = [{"scenario": sim["scenario"], "strength": sim["strength"]}]
            demand["resolved_scenarios"] = list(dict.fromkeys(x["scenario"] for x in trial["scenarios"]))
            demand["resolved_levels"] = list(dict.fromkeys(x["strength"] for x in trial["scenarios"]))
        if trial.get("quantities") and re.search(r"原(?:持)?仓(?:与|和|及|、|跟|对比)|(?:相比|对比|比较|和|与)原(?:持)?仓", text):
            trial["compare_original"] = True
        trial.update(loss_limit=limit, limit_source=source)
        return validate_scenario_params(trial), demand
    except ValueError as exc:
        return {"clarify": str(exc)}, None
