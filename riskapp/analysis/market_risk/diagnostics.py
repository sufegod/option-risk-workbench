"""补充分析的只读计算。只接受程序绑定的 Risk 证据，不接收模型传入的数据路径或参数。"""

from math import fsum, isclose

from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.integrations.mcp.types import GatewayError
from riskapp.market.snapshots import load_snapshot
from riskapp.analysis.market_risk.indicators import _number, _positive
from riskapp.reports.archive import assessment_for

GAMMA = "regional_gamma_top2"
CURVE = "curvature_daily_split"
_INVALID = "本次量化证据缺失或与任务不符，未进行补充分析。"
_INPUT_ERRORS = (GatewayError, OSError, KeyError, IndexError, ValueError, TypeError, AttributeError, ArithmeticError)


class DiagnosticError(ValueError):
    """仅返回固定的业务提示，不把文件路径或原始异常写入记录。"""


def _record(risk):
    request = ToolRequest(tool="risk__assess_market", **{k: risk[k] for k in ("trace_id", "data_id", "as_of", "source")})
    record = assessment_for(request, risk)
    if record.get("scenario") or any(record.get(k) != risk.get(k) for k in (
        "rule_version", "alert_level", "features", "portfolio", "simulation", "workbench", "scenario"
    )):
        raise DiagnosticError(_INVALID)
    return record


def _gamma_inputs(record):
    """先核对完整性与适用范围，入选后才进行排序及占比计算。"""
    book = record.get("portfolio") or {}
    if not book.get("positions"):
        raise DiagnosticError("未导入模拟持仓，无法核对区域内的 Gamma 贡献。")
    if book.get("source") != "simulated" or book.get("market_source") != record["source"]:
        raise DiagnosticError("持仓与市场来源不一致。")
    feature = record["features"]["concentration"]
    location = feature.get("location") or {}
    region = location.get("peaks", {}).get("gamma", {}).get("region")
    driven = location.get("greek") == "gamma"
    if not region or (driven and location.get("region") != region):
        raise DiagnosticError("市场截面的 Gamma 峰值区域无法核实。")
    active, regional = [], []
    seen = set()
    for row in book["positions"]:
        qty = row.get("quantity")
        if type(qty) is not int:
            raise DiagnosticError("模拟持仓张数缺失。")
        if not qty:
            continue
        cid = row.get("contract_id")
        bucket = row.get("bucket")
        if (not cid or cid in seen or not row.get("matched", True) or not bucket or bucket in {"未匹配", "区域不可用"}
                or row.get("region", bucket) != bucket or not _positive(row.get("multiplier"))
                or not _number(row.get("gamma"))):
            raise DiagnosticError("非零持仓的合约、区域、乘数或 Gamma 不完整，无法计算全仓占比。")
        if driven and (bucket == region) != (cid in location["contracts"]):
            raise DiagnosticError("持仓归属区域与本次标准合约截面不一致。")
        seen.add(cid)
        active.append(row)
        if bucket == region:
            regional.append(row)
    if book.get("active_count", len(active)) != len(active):
        raise DiagnosticError("本次非零持仓明细不完整。")
    contributors = sum(row["gamma"] != 0 for row in regional)
    if contributors < 2:
        raise DiagnosticError("Gamma 峰值区域内贡献非零的模拟持仓不足两笔，无法列出前两位。")
    activated = driven and (feature.get("level") or 0) > 0
    return (activated and contributors >= 3), (active, regional, region, activated)


def _gamma_facts(record, active, regional, region, activated):
    top = sorted(regional, key=lambda r: (-abs(r["gamma"]), r["contract_id"]))[:2]
    total = fsum(abs(r["gamma"]) for r in active)
    regional_total = fsum(abs(r["gamma"]) for r in regional)
    pair = fsum(abs(r["gamma"]) for r in top)
    if not isclose(record["portfolio"].get("gross_gamma", total), total):
        raise DiagnosticError("逐笔绝对 Gamma 之和与本次组合敞口不一致。")
    return dict(as_of=record["as_of"], region=region, activated=activated, position_count=len(active),
                regional_count=len(regional), top_abs_gamma=pair, regional_abs_gamma=regional_total,
                portfolio_abs_gamma=total, regional_share=pair/regional_total, portfolio_share=pair/total,
                top=[dict(contract_id=r["contract_id"], quantity=r["quantity"], gamma=r["gamma"],
                          abs_gamma=abs(r["gamma"])) for r in top])


def _trio(snapshot, point):
    """沿用 quant._curvature 同行权价优先 M、再按合约编号的规则。无效 IV 不能跨过。"""
    ids, strikes = point["contracts"], point["strikes"]
    side, expiry = point["side"], point["expiry"]
    if not (side in {"P", "C"} and expiry > snapshot["as_of"] and len(ids) == len(set(ids)) == 3
            and len(strikes) == 3 and all(_positive(k) for k in strikes) and strikes[0] < strikes[1] < strikes[2]):
        raise DiagnosticError("本次曲率未记录完整的同到期日、同方向相邻三合约。")
    candidates = [r for r in snapshot["rows"] if r.get("expiry") == expiry and r.get("side") == side
                  and _positive(r.get("strike")) and strikes[0] <= r["strike"] <= strikes[2]]
    chosen = {}
    for row in sorted(candidates, key=lambda r: (r.get("version") != "M", str(r["contract_id"]))):
        chosen.setdefault(row["strike"], row)
    if (sorted(chosen) != strikes or [chosen[k]["contract_id"] for k in strikes] != ids
            or sum(r.get("contract_id") in ids for r in snapshot["rows"]) != 3):
        raise DiagnosticError("两日的到期日、购沽方向、合约或相邻行权价不一致，未换用其他合约。")
    ivs = [chosen[k].get("iv") for k in strikes]
    if not all(_positive(v) for v in ivs):
        raise DiagnosticError("同组三份合约在两日的 IV 不全，无法拆解局部曲率。")
    return ivs


def _locked_previous(record):
    if record["source"] != "real" or "simulation" in record:
        raise DiagnosticError("模拟市场不读取真实行情进行跨日曲率拆解。")
    ids, days = record["history_ids"], record["history_days"]
    # 只接受本次评估记录的最后一个交易日槽位，不扫描行情目录，不跳过缺失日。
    if (not days or len(ids) != len(days) or not ids[-1] or days[-1] >= record["as_of"]
            or days[-1] != record["baseline"]["end"]):
        raise DiagnosticError("本次锁定的上一交易日快照缺失，未换用其他日期。")
    previous = load_snapshot(ids[-1])
    if (previous["as_of"] != days[-1] or previous["source"] != "real" or previous["underlying"] != "510050"
            or previous["provider"] != record["provider"] or "simulation" in previous or "workbench" in previous):
        raise DiagnosticError("锁定的上一交易日快照与本次行情来源不一致。")
    return previous


def _curve_inputs(record):
    feature = record["features"]["curvature"]
    point = feature.get("location")
    if not point:
        raise DiagnosticError("本次评估缺少局部曲率定位。")
    previous = _locked_previous(record)
    today = load_snapshot(record["data_id"])
    if today.get("workbench") != record.get("workbench") or (
            "workbench" in today and today.get("history_ids") != [ref for ref in record["history_ids"] if ref]):
        raise DiagnosticError("本次评估与任务锁定的行情引用不一致。")
    if (today["as_of"] != record["as_of"] or today["source"] != "real" or today["underlying"] != "510050"
            or "simulation" in today
            or today["provider"] != previous["provider"]
            or any(today["units"][k] != previous["units"][k] for k in ("iv", "strike"))):
        raise DiagnosticError("前后两日的日期、市场来源、标的或报价单位不一致。")
    ivs = _trio(today, point)
    if ivs != point.get("ivs") or point["strike"] != point["strikes"][1]:
        raise DiagnosticError("本次曲率位置与锁定行情不一致。")
    return (feature.get("level") or 0) > 0, (point, previous, _trio(previous, point), ivs)


def _curve_facts(record, point, previous, before, after):
    left, center, right = point["strikes"]
    weight = (center - left) / (right - left)
    center_pp = (after[1] - before[1]) * 100
    neighbor_pp = ((after[0] - before[0]) * (1 - weight) + (after[2] - before[2]) * weight) * 100
    return dict(as_of=record["as_of"], previous_day=previous["as_of"], previous_data_id=previous["data_id"],
                contracts=point["contracts"], expiry=point["expiry"], side=point["side"], strikes=point["strikes"],
                previous_ivs=before, ivs=after, right_weight=weight, center_change_pp=center_pp,
                neighbor_change_pp=neighbor_pp, residual_change_pp=center_pp-neighbor_pp)


def match_previous(record, facts):
    """归档仅核对本次评估锁定的上一交易日原报价，不允许传入另一份快照。"""
    try:
        previous = _locked_previous(record)
        return (previous["as_of"] == facts["previous_day"] and previous["data_id"] == facts["previous_data_id"]
                and _trio(previous, record["features"]["curvature"]["location"]) == facts["previous_ivs"])
    except _INPUT_ERRORS:
        return False


def _movement(pp):
    if abs(pp) < 1e-10:
        return "不变"
    magnitude = f"{abs(pp):.2f}" if abs(pp) >= .005 else "不足 0.005"
    return ("上升 " if pp > 0 else "下降 ") + magnitude + " 个百分点"


def format_summary(analysis_id, facts):
    """报告与页面共用同一条核定结论。"""
    if analysis_id == GAMMA:
        a, b = facts["top"]
        area = "Gamma 预警区域" if facts["activated"] else "Gamma 峰值区域"
        return (f'{facts["as_of"]} 的 {area}（{facts["region"]}）有 {facts["regional_count"]} 笔非零模拟持仓。'
                f'按绝对 Gamma 排名前两位的是 {a["contract_id"]} 和 {b["contract_id"]}，'
                f'合计占该区域模拟持仓绝对 Gamma 的 {facts["regional_share"]:.2%}，'
                f'占全仓绝对 Gamma 的 {facts["portfolio_share"]:.2%}。')
    if analysis_id != CURVE:
        raise DiagnosticError("未登记的补充分析。")
    side = {"P": "认沽", "C": "认购"}[facts["side"]]
    center, neighbors = facts["center_change_pp"], facts["neighbor_change_pp"]
    driver = ""
    if not isclose(abs(center), abs(neighbors), abs_tol=1e-10):
        driver = "，主要由" + ("中心 IV " if abs(center) > abs(neighbors) else "两侧插值") + "变化驱动"
    return (f'{facts["previous_day"]} 至 {facts["as_of"]}，同组 {facts["expiry"]} 到期{side}期权中，'
            f'中心合约 {facts["contracts"][1]}（K={facts["strikes"][1]:g}）的 IV {_movement(center)}，'
            f'两侧插值{_movement(neighbors)}。中心与插值之差{_movement(facts["residual_change_pp"])}{driver}。')


_DIAGNOSTICS = {GAMMA: (_gamma_inputs, _gamma_facts), CURVE: (_curve_inputs, _curve_facts)}


def availability(risk, ids=None):
    """可计算项目供用户指定。主动选择还须满足对应的预警及对比条件。"""
    wanted = list(_DIAGNOSTICS) if ids is None else list(dict.fromkeys(k for k in ids if k in _DIAGNOSTICS))
    if not wanted:
        return {}
    try:
        record = _record(risk)
    except _INPUT_ERRORS:
        return {key: dict(available=False, eligible=False, reason=_INVALID) for key in wanted}
    result = {}
    for key in wanted:
        try:
            eligible, _ = _DIAGNOSTICS[key][0](record)
        except _INPUT_ERRORS as exc:
            result[key] = dict(available=False, eligible=False,
                               reason=str(exc) if isinstance(exc, DiagnosticError) else _INVALID)
        else:
            result[key] = dict(available=True, eligible=eligible, reason="" if eligible else "仅限明确指定。")
    return result


def compute(analysis_id, risk):
    """真正入选时重新核验证据。无效输入仅阻断本项。"""
    try:
        if analysis_id not in _DIAGNOSTICS:
            raise DiagnosticError("未登记的补充分析。")
        record = _record(risk)
        prepare, calculate = _DIAGNOSTICS[analysis_id]
        _, args = prepare(record)
        facts = calculate(record, *args)
        return {"summary": format_summary(analysis_id, facts), "facts": facts}
    except DiagnosticError:
        raise
    except _INPUT_ERRORS:
        raise DiagnosticError(_INVALID) from None
