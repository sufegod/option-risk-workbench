"""核对持仓参数，复用市场历史基线，组织真实交易日上的组合分析与局部压力对照。"""
from copy import deepcopy
from datetime import date
from hashlib import sha256

from riskapp.analysis.market_risk import assessment as quant
from riskapp.analysis.market_risk.indicators import _expiry_days, _number, _positive
from riskapp.reports.storage import canonical
from riskapp.simulation.portfolios import _PRESETS, _validate_quantities

from .exposure import (
    FEATURE_NAMES, TEMPLATE_SPOT, _direction, _exposure, _line, _map_rows,
    _months, _overlaps, _peak_reason,
)
from .impact import analyze


VERSION = "desk-v1"
STRENGTH = {"light": "轻度", "medium": "中度", "strong": "重度"}
# 下表冲击单位为 IV 百分点，转换为小数后叠加。S06 单独扰动 Greeks。
SCENARIOS = {
    "S02": ("左翼异常抬升", "前两个到期月的虚值认沽 IV 抬升", (1, 4, 12)),
    "S03": ("右翼异常抬升", "前两个到期月的虚值认购 IV 抬升", (1, 4, 12)),
    "S04": ("期限结构异常", "剩余 45 天以内的 IV 抬升", (2, 8, 16)),
    "S05": ("局部曲率异常", "最接近 60 天到期月的平值认购 IV 抬升", (2, 8, 18)),
    "S06": ("Greeks 截面集中", "最接近 30 天到期月的平值标准合约 Gamma 和 Vega 放大 100 倍", ()),
    "S07": ("全曲面抬升", "全部未到期合约的 IV 同幅抬升", (1, 3, 6)),
    "S08": ("复合异常", "近端 IV 抬升并叠加左翼冲击，重合处累加", (2, 8, 16)),
}


def _strengths(sid):
    points = SCENARIOS[sid][2]
    if not points:
        return {"standard": "标准 · 敏感度 ×100"}
    if sid == "S08":
        return {s: f"{STRENGTH[s]} · 近端 +{n}、左翼另 +{m} 个百分点"
                for s, n, m in zip(STRENGTH, points, SCENARIOS["S02"][2], strict=True)}
    return {s: f"{STRENGTH[s]} · +{n} 个百分点" for s, n in zip(STRENGTH, points, strict=True)}


def catalog():
    portfolios = [{"id": pid, "name": name, "description": desc.replace("30 天", "次月")
                   .replace("60 天及 90 天", "第三及第四个到期月").replace("各腿损益", "各腿敞口"),
                   "quantities": [leg[3] for leg in legs]}
                  for pid, (name, desc, legs) in _PRESETS.items()]
    scenarios = [{"id": sid, "name": name, "description": desc, "strengths": list(_strengths(sid)),
                  "strength_labels": _strengths(sid)} for sid, (name, desc, _) in SCENARIOS.items()]
    return {"portfolios": portfolios, "scenarios": scenarios}


def _validate_base(snapshot):
    if (snapshot.get("source") != "real" or snapshot.get("underlying") != "510050"
            or not snapshot.get("data_id") or "simulation" in snapshot or "workbench" in snapshot
            or not snapshot.get("rows")):
        raise ValueError("工作台需要 50ETF 原始真实市场快照")
    ids = [x.get("contract_id") for x in snapshot["rows"]]
    if not all(isinstance(x, str) and x for x in ids) or len(set(ids)) != len(ids):
        raise ValueError("真实市场合约编号缺失或重复")


def _validate(snapshot, choice):
    fields = {"base_data_id", "portfolio", "scenario", "strength", "quantities", "version"}
    if (not isinstance(choice, dict) or set(choice) != fields or choice["version"] != VERSION
            or choice["base_data_id"] != snapshot.get("data_id")):
        raise ValueError("工作台配置与行情快照或版本不一致")
    pid, sid, qty = choice["portfolio"], choice["scenario"], choice["quantities"]
    if pid is not None and (not isinstance(pid, str) or pid not in _PRESETS):
        raise ValueError("未知持仓模板")
    if qty is not None:
        if pid is None:
            raise ValueError("须先选择持仓模板")
        _validate_quantities(qty, len(_PRESETS[pid][2]))
    if sid is not None and (not isinstance(sid, str) or sid not in SCENARIOS):
        raise ValueError("未知市场压力场景")
    # 真实日无强度。standard 仅为旧版冻结记录保留。
    if sid is None and choice["strength"] in (None, "standard"):
        return
    if sid is None or type(choice["strength"]) is not str or choice["strength"] not in _strengths(sid):
        raise ValueError("场景与强度不匹配")


def _bump(base, months, sid, strength):
    """不修改行情。原日历用于估算当日条件分位，仅构建一次临时截面。"""
    spot = base.get("spot")
    if not _positive(spot) or not months:
        return {}, {}, [], "缺少有效标的收盘价或标准合约到期月"
    today = date.fromisoformat(base["as_of"])
    i = list(STRENGTH).index(strength) if sid != "S06" else None
    primary = SCENARIOS[sid][2][i] if i is not None else 0
    wing = SCENARIOS["S02"][2][i] if i is not None else 0
    near = set(list(months)[:2])
    target_days = min(months, key=lambda d: (abs(d - (60 if sid == "S05" else 30)), d))
    atm = [r["strike"] for r in months[target_days] if .97 <= r["strike"] / spot <= 1.03
           and (sid != "S05" or r["side"] == "C")]
    nearest = min(atm, key=lambda k: (abs(k - spot), k)) if atm else None
    shocks, factors, skipped = {}, {}, []
    for r in base["rows"]:
        d = _expiry_days(r.get("expiry"), today)
        if not d or d <= 0 or not _positive(r.get("strike")) or r.get("side") not in ("C", "P"):
            continue
        cid = r["contract_id"]
        center = d == target_days and r["strike"] == nearest and r.get("version") == "M"
        left = d in near and r["side"] == "P" and r["strike"] < spot
        right = d in near and r["side"] == "C" and r["strike"] > spot
        points = 0
        if sid == "S06" and center:
            if any(_number(r.get(k)) for k in ("gamma", "vega")):
                factors[cid] = 100
            else:
                skipped.append(cid)
        elif sid in ("S02", "S03"):
            points = primary if (left if sid == "S02" else right) else 0
        elif sid in ("S04", "S08"):
            points = primary if d <= 45 else 0
            if sid == "S08" and left:
                points += wing
        elif sid == "S05" and center and r["side"] == "C":
            points = primary
        elif sid == "S07":
            points = primary
        if points:
            if _positive(r.get("iv")):
                shocks[cid] = points / 100
            else:
                skipped.append(cid)
    issue = None if shocks or factors else "所选冲击区域无可用合约"
    return shocks, factors, sorted(skipped), issue


def _scenario(snapshot, months, sid, strength, days, events, real):
    if sid is None:
        return None
    shocks, factors, skipped, issue = _bump(snapshot, months, sid, strength)
    rows = []
    for original in snapshot["rows"]:
        row = dict(original)
        cid = row["contract_id"]
        if cid in shocks:
            row["iv"] += shocks[cid]
        if cid in factors:
            for field in ("gamma", "vega"):
                if _number(row.get(field)):
                    row[field] *= factors[cid]
        rows.append(row)
    # 用相同真实日历、昨日截面和历史分布对照，仅将当天截面替换为反事实副本。
    result = quant._score(quant._day({**snapshot, "rows": rows}), days, events)
    flags = list(result["quality_flags"])
    if issue:
        flags.append("scenario_unavailable")
        result.update(alert_level=None, triggers=[])
        result["features"] = {k: {**quant._feature(), "unit": quant.UNIT[k]} for k in FEATURE_NAMES}
    if skipped:
        flags.append("scenario_partial_greeks" if sid == "S06" else "scenario_partial_iv")
    changes = []
    for key, title in FEATURE_NAMES.items():
        a, b = real["features"][key]["level"], result["features"][key]["level"]
        if a != b:
            def label(level):
                return "未定级" if level is None else str(level) + " 级"
            changes.append(f"{title} {label(a)} → {label(b)}")
    if not changes and not issue:
        changes.append("与原日相比，各指标分级保持不变。")
    if issue:
        changes.insert(0, issue)
    if skipped:
        field = "Gamma 和 Vega" if sid == "S06" else "IV"
        changes.append(f"{len(skipped)} 份目标合约 {field} 缺失，未施加冲击，保留原有缺口。")
    strength_label = _strengths(sid)[strength]
    return {
        "id": sid, "strength": strength, "source": "simulated", "base_data_id": snapshot["data_id"],
        "name": SCENARIOS[sid][0], "description": SCENARIOS[sid][1] + "，" + strength_label,
        "strength_label": strength_label, "quality_flags": flags, "degraded": bool(flags),
        # RR25 的前日插值合约来自缓存网格，整个特征树必须属于当前调用。
        "changes": changes, "features": deepcopy(result["features"]), "triggers": result["triggers"],
        "alert_level": result["alert_level"], "shocks": shocks, "greek_factors": factors,
        "affected_count": len(shocks) + len(factors), "skipped_contracts": skipped,
        "assumption": "【模拟情景】使用原日之前的真实历史与原日历。"
                      + ("仅调整指定合约的 Gamma、Vega，保持 IV 与 Delta 不变。"
                         if sid == "S06" else "仅调整有效 IV，固定 Delta、Gamma 和 Vega。")
                      + "仅作压力对照，不回写真实市场或案例库。",
    }


def _portfolio(snapshot, choice, months, real, scenario, previous):
    pid = choice["portfolio"]
    positions = []
    notes = []
    if pid:
        legs = _PRESETS[pid][2]
        spot = snapshot.get("spot")
        mapping = _map_rows(legs, months, spot)
        for i, (days, side, strike, qty) in enumerate(legs):
            if choice["quantities"] is not None:
                qty = choice["quantities"][i]
            leg = _line(days, side, strike, qty, mapping.get((days, side, strike)), spot, scenario)
            key = (leg["contract_id"], leg["side"], leg["expiry"], leg["strike"])
            leg["previous_day"], leg["previous_iv"] = previous.get(key, (None, None))
            positions.append(leg)
            if leg["degraded"]:
                notes.append(f"第 {i+1} 腿" + leg["note"])
    active = [leg for leg in positions if leg["quantity"]]
    mapped_count = sum(leg["matched"] for leg in active)
    impact = analyze(real, positions) if active else None
    overlaps = _overlaps(real, active, "真实日", impact) if active else []
    base_overlaps = len(overlaps)
    if active and scenario:
        overlaps += _overlaps(scenario, active, "【模拟情景】")
    exposure = _exposure(active)
    reasons = []
    direction, effects, details = _direction(active, scenario) if active else (None, [], [])
    if not pid:
        status = "未导入持仓"
    elif notes:
        status = "持仓证据不全"
    elif direction:
        status = direction
    elif base_overlaps:
        status = impact["label"]
    elif real["alert_level"] is None:
        status = "市场分级不完整"
    else:
        status = "持仓未与预警位置直接重合"
    if active:
        for g, negative, positive in (
            ("delta", "标的小幅上行时一阶影响不利", "标的小幅下行时一阶影响不利"),
            ("gamma", "标的变动的二阶影响不利", "标的变动的二阶影响有利"),
            ("vega", "全曲面同幅抬升时一阶影响不利", "全曲面同幅回落时一阶影响不利"),
        ):
            value = exposure[g]
            nature = ("不完整" if value is None else "为负，" + negative if value < 0
                      else "为正，" + positive if value > 0 else "为零")
            reasons.append(f"组合净 {g.capitalize()} {nature}。")
        for g in ("gamma", "vega"):
            if text := _peak_reason(active, exposure, g):
                reasons.append(text)
        reasons.extend(notes)
        if not base_overlaps and impact["status"] == "unlinked":
            reasons.append("已核对的持仓合约与本次预警位置无直接重合。")
        reasons.extend(effects)
        if scenario and scenario["id"] == "S06":
            reasons.append("【模拟情景】平值目标合约敏感度放大 100 倍，冻结原日 IV、Delta 和张数。")
            for g in ("gamma", "vega"):
                a, b = exposure[g], exposure["scenario_" + g]
                change = f"{a:+,.2f} → {b:+,.2f}" if a is not None and b is not None else "数据不足"
                reasons.append(f"组合净 {g.capitalize()}（原日 → 压力）{change}。")
    return {
        "source": "simulated", "market_source": "real", "id": pid, "name": _PRESETS[pid][0] if pid else "未导入持仓",
        "positions": positions, "active_count": len(active), "mapped_count": mapped_count, **exposure,
        **({"impact": impact} if impact else {}),
        "status": status, "reasons": reasons, "mapping_notes": notes, "overlaps": overlaps,
        "scenario_direction": direction, "local_effects": details, "scenario_pnl": None,
        "vega_iv_step": None, "degraded": bool(notes) or direction == "方向待核实",
        "assumption": ("【模拟持仓】模板 14/30/60/90 天按当日未到期的前四个标准合约月顺次匹配。"
                       "按相对行权价重建，保留虚值方向及保护顺序。Vega 以行情原值乘张数及乘数。"
                       + ("情景仅比较局部 IV 变化乘带符号 Vega 的一阶净方向。" if scenario else "")) if pid else "未选择模拟组合。",
        "limitation": ("行情中的 Vega 对应的波动率变动单位尚未核准，持仓影响按敞口方向和相对规模说明。"
                       + ("、".join(notes) if notes else "")) if pid else None,
    }


def prepare(snapshot, history):
    """只缓存原日与此前历史。预览切换组合或情景时，不重复计算 650 天。"""
    _validate_base(snapshot)
    days, events = quant._prepare_baseline(snapshot, history)
    market = quant._assess_current({**snapshot, "positions": []}, days, events, "comprehensive", False)
    # 仅用紧邻交易日同一份标准合约的观测，禁止沿用前日模板的另一份合约。
    prior = next((h for h in history if days and h.get("data_id") and h["data_id"] == days[-1]["data_id"]
                  and h["source"] == "real" and h["as_of"] == days[-1]["as_of"]
                  and quant._consecutive(days[-1], {"previous_trading_day": snapshot.get("previous_trading_day"),
                                                    "source": "real", "as_of": snapshot["as_of"]})), None)
    previous = {(r["contract_id"], r["side"], r["expiry"], r["strike"]): (prior["as_of"], r["iv"])
                for r in (prior["rows"] if prior else []) if r.get("version") == "M" and _positive(r.get("iv"))}
    return {"digest": sha256(canonical(snapshot)).hexdigest(), "market": market, "previous": previous,
            "days": days[-quant.WINDOW:], "events": events[-quant.WINDOW:]}


def evaluate(snapshot, history, choice, *, prepared=None):
    _validate(snapshot, choice)
    if prepared is None:
        prepared = prepare(snapshot, history)
    elif prepared["digest"] != sha256(canonical(snapshot)).hexdigest():
        raise ValueError("缓存与当前真实快照不符")
    market = deepcopy(prepared["market"])
    months = _months(snapshot)
    scenario = _scenario(snapshot, months, choice["scenario"], choice["strength"],
                         prepared["days"], prepared["events"], market)
    market.update(workbench=deepcopy(choice), scenario=scenario,
                  portfolio=_portfolio(snapshot, choice, months, market, scenario, prepared["previous"]))
    return market
