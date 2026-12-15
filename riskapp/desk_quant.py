"""真实交易日上的模拟持仓映射与局部压力测试。历史基线、市场截面和持仓独立计算。"""
from collections import defaultdict
from copy import deepcopy
from datetime import date
from decimal import Decimal
from hashlib import sha256

from riskapp import quant
from riskapp.quant import _expiry_days, _number, _positive, _region
from riskapp.risk_archive import canonical
from riskapp.sim_positions import _PRESETS, _complete_sum, _validate_quantities


VERSION = "desk-v1"
# 保留 M08 的腿顺序、张数及相对价位。实际期限按挂牌月排序，不能将两个月都就近指向同一个月。
TERMS = (14, 30, 60, 90)
TEMPLATE_SPOT = 3.0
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
FEATURE_NAMES = {"iv_deviation": "IV 偏离", "rr25_change": "RR25 变化", "term_spread": "期限结构",
                 "curvature": "局部曲率", "concentration": "截面集中度"}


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


def _months(snapshot):
    today = date.fromisoformat(snapshot["as_of"])
    result = defaultdict(list)
    for row in snapshot["rows"]:
        days = _expiry_days(row.get("expiry"), today)
        if (row.get("version") == "M" and days and days > 0 and _positive(row.get("strike"))
                and row.get("side") in ("P", "C")):
            result[days].append(row)
    return dict(sorted(result.items()))


def _allocate(targets, quotes, spot):
    """同月同类合约按行权价顺序分配。优先保留最多腿，再最小化相对价差，平局取低档。"""
    if not targets or not _positive(spot):
        return {}
    # 目标有序，已分配的目标与备选行权价均不得回退或复用。
    options = {0: (0., ())}
    for strike in sorted(quotes):
        for mask, (cost, pairs) in list(options.items()):
            for i, target in enumerate(targets):
                if mask >> i:
                    continue
                candidate = cost + abs(strike / spot - target), pairs + ((target, strike),)
                key = mask | (1 << i)
                if key not in options or candidate < options[key]:
                    options[key] = candidate
    _, (_, pairs) = min(options.items(), key=lambda x: (-x[0].bit_count(), x[1]))
    return {target: quotes[strike] for target, strike in pairs}


def _map_rows(legs, months, spot):
    mapped = {}
    for target, days in zip(TERMS, months):
        rows = months[days]
        sides = {s: {} for s in ("C", "P")}
        for row in rows:
            strikes = sides[row["side"]]
            strike = row["strike"]
            if strike in strikes:
                raise ValueError("同一标准期限、方向和行权价存在重复合约")
            strikes[strike] = row
        if not _positive(spot):
            continue
        atms = {side for term, side, k, _ in legs if term == target and k == TEMPLATE_SPOT}
        if atms:
            common = set.intersection(*(set(sides[s]) for s in atms))
            valid = [k for k in common if .97 <= k / spot <= 1.03]
            if valid:
                strike = min(valid, key=lambda k: (abs(k - spot), k))
                for s in atms:
                    mapped[target, s, TEMPLATE_SPOT] = days, sides[s][strike]
        for side in ("C", "P"):
            strikes = sorted(k for term, s, k, _ in legs if term == target and s == side and k != TEMPLATE_SPOT)
            candidates = {k: v for k, v in sides[side].items()
                          if (k < spot if side == "P" else k > spot)}
            selected = _allocate([k / TEMPLATE_SPOT for k in strikes], candidates, spot)
            for strike in strikes:
                if row := selected.get(strike / TEMPLATE_SPOT):
                    mapped[target, side, strike] = days, row
    return mapped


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


def _line(term, side, strike, qty, link, spot, scenario):
    ratio = strike / TEMPLATE_SPOT
    dte, row = link or (None, {})
    cid = row.get("contract_id")
    multiplier = row.get("multiplier")
    count = multiplier * qty if _positive(multiplier) else None
    missing = []
    if not row:
        missing.append("目标到期月或行权价没有可用标准合约")
    elif count is None:
        missing.append("缺有效乘数")
    region = _region(dte, row["strike"], spot) if row else "未匹配"
    shock = None
    base_iv = row.get("iv") if _positive(row.get("iv")) else None
    factor = 1
    if scenario and row:
        factor = scenario["greek_factors"].get(cid, 1)
        if base_iv is not None:
            shock = scenario["shocks"].get(cid, 0.)
        if cid in scenario["skipped_contracts"] and scenario["id"] != "S06":
            missing.append("缺 IV，无法施加冲击")
    leg = {"contract_id": cid, "target_days": term, "target_ratio": ratio,
           "target_strike": ratio * spot if _positive(spot) else None, "days": dte,
           "expiry": row.get("expiry"), "side": side, "strike": row.get("strike"),
           "quantity": qty, "multiplier": multiplier, "region": region, "bucket": region,
           "base_iv": base_iv, "iv": base_iv + shock if shock is not None else base_iv,
           "iv_shock": shock, "greek_factor": factor, "matched": bool(row), "scenario_pnl": None,
           "vega_raw": row.get("vega")}
    for greek in ("delta", "gamma", "vega"):
        if row and not _number(row.get(greek)):
            missing.append("缺 " + greek.capitalize())
        leg[greek] = row[greek] * count if count is not None and _number(row.get(greek)) else None
        if greek != "delta":
            leg["scenario_" + greek] = (leg[greek] * factor if scenario and leg[greek] is not None else None)
    leg["note"] = "、".join(missing) or f"目标 {term} 天 → {dte} 天，实际 K/S {row['strike']/spot:.3f}"
    leg["degraded"] = bool(missing) and qty != 0
    return leg


def _exposure(active):
    grouped = defaultdict(list)
    for leg in active:
        grouped[leg["region"]].append(leg)
    totals = {k: _complete_sum(active, k) for k in ("gamma", "vega", "delta", "scenario_gamma", "scenario_vega")}
    gross = {k: _complete_sum(active, k, absolute=True) for k in ("gamma", "vega")}
    buckets = []
    for bucket, legs in sorted(grouped.items()):
        item = {"bucket": bucket, "count": len(legs), "scenario_pnl": None}
        item.update({key: _complete_sum(legs, key) for key in totals})
        for field, denominator in gross.items():
            item[field + "_share"] = _complete_sum(legs, field, absolute=True) / denominator if denominator else None
        buckets.append(item)
    return {**totals, "gross_gamma": gross["gamma"], "gross_vega": gross["vega"], "buckets": buckets}


def _overlaps(market, active, label):
    """仅认定参与异常特征的当前合约。RR25 两翼相对变化不等于具体合约 IV 上行。"""
    messages = []
    for key, feature in market["features"].items():
        if not feature.get("level"):
            continue
        loc = feature.get("location") or {}
        match = set(loc.get("contracts", []))
        if key == "rr25_change":
            match = set(loc["call_contracts"] + loc["put_contracts"])
        if key == "curvature":
            match = set(loc["contracts"][1:2])
        if key == "concentration":
            regions = {peak["region"] for peak in loc["peaks"].values() if peak["share"] == feature["value"]}
            hits = [leg for leg in active if leg["region"] in regions]
        else:
            hits = [leg for leg in active if leg["contract_id"] in match]
        if hits:
            names = "、".join(leg["contract_id"] for leg in hits)
            message = f"{label}{FEATURE_NAMES[key]} {feature['level']} 级涉及 {names}。"
            if key == "rr25_change":
                message += "两翼相对变化不代表上述合约的 IV 同向变化。"
            messages.append(message)
    return messages


def _direction(active, scenario):
    """同到期、同类、同区域且同冲击的腿先抵销。只判断方向，不把原值解释为人民币。"""
    if scenario is None:
        return None, [], []
    if not scenario["affected_count"] or any(not x["matched"] for x in active):
        return "方向待核实", ["冲击范围或持仓合约不完整。"], []
    if scenario["id"] == "S06":
        count = sum(x["greek_factor"] != 1 for x in active)
        return "仅敏感度压力", [f"{count} 腿的 Gamma 与 Vega 受影响。未设置 IV 冲击。"], []
    groups = defaultdict(list)
    incomplete = False
    for leg in active:
        if leg["contract_id"] in scenario["skipped_contracts"]:
            incomplete = True
        elif leg["iv_shock"]:
            key = leg["expiry"], leg["side"], leg["region"], leg["iv_shock"]
            groups[key].append(leg)
    details, changes, scores = [], [], []
    for (expiry, side, region, shock), legs in sorted(groups.items()):
        # 逐腿用原始十进制值抵销，防止 0.12 + 0.16 - 0.28 的浮点残差误报。
        net = (sum(Decimal(str(x["vega_raw"])) * Decimal(str(x["multiplier"])) * x["quantity"] for x in legs)
               if all(x["vega"] is not None for x in legs) else None)
        effect = None if net is None else net * Decimal(str(shock))
        if effect is None:
            incomplete = True
        else:
            scores.append(effect)
        state = "待核实" if effect is None else "不利" if effect < 0 else "有利" if effect > 0 else "抵销"
        side_label = "认沽" if side == "P" else "认购"
        changes.append(f"{expiry} {side_label} {region}，IV {shock*100:+g} 个百分点，{len(legs)} 腿合计{state}。")
        details.append({"expiry": expiry, "side": side, "bucket": region, "iv_shock": shock,
                        "net_vega": float(net) if net is not None else None,
                        "direction": state, "contracts": [x["contract_id"] for x in legs]})
    if incomplete:
        return "方向待核实", ["受冲击持仓缺少 IV、乘数或 Vega，不能判定整个组合方向。", *changes], details
    if not groups:
        return "未直接受冲击", ["持仓未命中本次有效 IV 冲击，仍需单独查看原有敞口。"], []
    total = sum(scores)
    state = "净方向不利" if total < 0 else "净方向有利" if total > 0 else "净影响抵销"
    return state, changes, details


def _peak_reason(active, exposure, greek):
    """按绝对贡献定位。另列同区净额与多空抵销，不能从总净额反推区域集中度。"""
    share_key = greek + "_share"
    if not exposure["gross_" + greek]:
        return None
    peak = max(exposure["buckets"], key=lambda b: b[share_key])
    legs = [leg for leg in active if leg["region"] == peak["bucket"]]
    major = max(legs, key=lambda leg: abs(leg[greek]))
    gross = _complete_sum(legs, greek, absolute=True)
    net = peak[greek]
    side = "认沽" if major["side"] == "P" else "认购"
    offset = (f"区域内正负敞口抵销 {1-abs(net)/gross:.1%}，"
              if any(p[greek] > 0 for p in legs) and any(p[greek] < 0 for p in legs)
              else "区域内无反向抵销，")
    return (f"{greek.capitalize()} 绝对贡献最高区域 {peak['bucket']}，占全组合 {peak[share_key]:.1%}。"
            f"主要腿 {major['contract_id']}（{side} {major['quantity']:+d} 张）贡献 {major[greek]:+,.2f}，"
            f"{offset}该区净额 {net:+,.2f}。")


def _portfolio(snapshot, choice, months, real, scenario):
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
            positions.append(leg)
            if leg["degraded"]:
                notes.append(f"第 {i+1} 腿" + leg["note"])
    active = [leg for leg in positions if leg["quantity"]]
    mapped_count = sum(leg["matched"] for leg in active)
    overlaps = _overlaps(real, active, "真实日") if active else []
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
        status = "持仓涉及异常区域"
    elif real["alert_level"] is None:
        status = "市场分级不完整"
    else:
        status = "未命中已识别异常"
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
        if not base_overlaps:
            reasons.append("可核对持仓与当日已识别异常未直接重合，不代表无风险。")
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
        "status": status, "reasons": reasons, "mapping_notes": notes, "overlaps": overlaps,
        "scenario_direction": direction, "local_effects": details, "scenario_pnl": None,
        "vega_iv_step": None, "degraded": bool(notes) or direction == "方向待核实",
        "assumption": ("【模拟持仓】模板 14/30/60/90 天按当日未到期的前四个标准合约月顺次匹配。"
                       "按相对行权价重建，保留虚值方向及保护顺序。Vega 以行情原值乘张数及乘数。"
                       + ("情景仅比较局部 IV 变化乘带符号 Vega 的一阶净方向。" if scenario else "")) if pid else "未选择模拟组合。",
        "limitation": ("真实 Vega 冲击单位未核准，不估算货币损益或预算等级。"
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
                  portfolio=_portfolio(snapshot, choice, months, market, scenario))
    for leg in market["portfolio"]["positions"]:
        key = (leg["contract_id"], leg["side"], leg["expiry"], leg["strike"])
        leg["previous_day"], leg["previous_iv"] = prepared["previous"].get(key, (None, None))
    return market
