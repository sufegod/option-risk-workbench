"""独立模拟市场。仅依赖固定模拟曲面和模拟历史，不接收日期或真实行情。"""
from copy import deepcopy
from datetime import date
from functools import lru_cache
from threading import Lock

from riskapp.analysis.market_risk import assessment as quant
from riskapp.simulation import market as sim_market
from riskapp.simulation import positions as sim_positions
from riskapp.market.snapshots import load_snapshot, save_snapshot
from riskapp.reports.storage import data_root
from riskapp.simulation.scenarios import simulated_day

VERSION = "SIM-DESK-V2"
_preparing = Lock()
_LEVELS = {"light": "轻度", "medium": "中度", "strong": "重度"}
# 每组为 IV 百分点。两翼使用与原确定性左翼回归相同的幅度，其他场景保留原重度输入。
_WING = tuple(100 * x for x in sim_market.LEFT_SHOCK.values())
_NEAR = (2, 8, 16)
_SCENES = {
    "S01": ("正常市场", "使用固定常态曲面", ()),
    "S02": ("左翼异常抬升", "30 天虚值认沽 IV 抬升", _WING),
    "S03": ("右翼异常抬升", "30 天虚值认购 IV 抬升", _WING),
    "S04": ("期限结构异常", "14 天和 30 天 IV 抬升", _NEAR),
    "S05": ("局部曲率异常", "60 天平值认购 IV 抬升", (2, 8, 18)),
    "S06": ("Greeks 截面集中", "仅保留 30 天平值合约的原始敏感度，其他合约 Gamma 缩至 12%、Vega 缩至 45%，IV 不变", ()),
    "S07": ("全曲面抬升", "所有期限和行权价的 IV 抬升", (1, 3, 6)),
    "S08": ("复合异常", "近端与 30 天左翼冲击在重合区域累加", _NEAR),
}


def strengths(sid):
    points = _SCENES[sid][2]
    if not points:
        return {"standard": "常态" if sid == "S01" else "固定敏感度情景"}
    if sid == "S08":
        return {s: f"{label} · 近端 +{near}、左翼另 +{wing:g} 个百分点"
                for (s, label), near, wing in zip(_LEVELS.items(), points, _WING, strict=True)}
    return {s: f"{label} · +{iv:g} 个百分点" for (s, label), iv in zip(_LEVELS.items(), points, strict=True)}


def catalog():
    from riskapp.analysis.portfolio_risk.assessment import TEMPLATE_SPOT
    # 仅返回静态模板，编辑张数不需要加载行情、匹配合约或触发试算。
    books = []
    for p in sim_positions.catalog():
        legs = sim_positions._PRESETS[p["id"]][2]
        books.append({**p, "quantities": [leg[3] for leg in legs],
                      "legs": [{"days": days, "side": side, "strike": strike, "ratio": strike / TEMPLATE_SPOT}
                               for days, side, strike, _ in legs]})
    scenarios = [{"id": sid, "name": name, "description": description,
                  "strengths": list(strengths(sid)), "strength_labels": strengths(sid)}
                 for sid, (name, description, _) in _SCENES.items()]
    return {"portfolios": books, "scenarios": scenarios}


def _make(selection):
    sid, strength, pid = selection.scenario, selection.strength, selection.portfolio
    if selection.market != "simulated" or sid not in _SCENES or strength not in strengths(sid):
        raise ValueError("模拟输入与场景配置不符。")
    name, description, points = _SCENES[sid]
    index = list(_LEVELS).index(strength) if points else None
    bump = points[index] / 100 if points else 0.
    doc = simulated_day(sim_market.AS_OF, .61 * 70, "concentrated" if sid == "S06" else "normal")
    affected = 0
    for r in doc["rows"]:
        days = (date.fromisoformat(r["expiry"]) - sim_market.AS_OF).days
        atm = r["strike"] == doc["spot"]
        left = days == 30 and r["side"] == "P" and r["strike"] < doc["spot"]
        right = days == 30 and r["side"] == "C" and r["strike"] > doc["spot"]
        r["base_iv"] = r["iv"]
        if ((sid == "S02" and left) or (sid == "S03" and right)
                or (sid in {"S04", "S08"} and days <= 30)
                or (sid == "S05" and days == 60 and atm and r["side"] == "C") or sid == "S07"):
            r["iv"] += bump
        if sid == "S08" and left:
            r["iv"] += _WING[index] / 100
        r["iv_raw"] = r["iv"]
        r["iv_shock"] = r["iv"] - r["base_iv"]
        if r["iv_shock"] or (sid == "S06" and not (days == 30 and atm)):
            affected += 1
    doc["units"].update(base_iv="模拟常态 IV 小数", iv_shock="相对常态的模拟 IV 变化量（小数）")
    doc["positions"] = sim_positions.build_positions(doc, pid, selection.quantities) if pid else []
    portfolio_name = sim_positions._PRESETS[pid][0] if pid else "未导入持仓"
    label = f"【模拟市场】{sid} {name}" + (" · " + _LEVELS[strength] if points else "")
    if pid:
        label += f" · 【模拟持仓】{pid} {portfolio_name}" + ("（已调整）" if selection.quantities else "")
    sim = {"source": "simulated", "scenario": sid, "scenario_name": name, "description": description,
           "strength": strength, "strength_label": strengths(sid)[strength], "affected_count": affected,
           "portfolio": pid, "portfolio_name": portfolio_name, "quantities": selection.quantities,
           "custom": selection.quantities is not None, "label": label, "version": VERSION, "degraded": False}
    doc.update(label=label, scenario=sid, provider="【模拟市场】50ETF 预设情景行情", simulation=sim)
    return doc


def _refs_key():
    root = data_root().resolve()
    manifest = root / "scenarios_v4.json"
    return root, manifest.stat().st_mtime_ns if manifest.is_file() else None


def freeze_simulation(selection):
    doc = _make(selection)
    doc["history_ids"] = list(sim_market._history_ids(*_refs_key()))
    return save_snapshot(doc), doc


def check_history(history):
    if (len(history) != quant.HISTORY_DAYS or len({s["as_of"] for s in history}) != len(history)
            or any(s["source"] != "simulated" or s["underlying"] != "510050"
                   or s["as_of"] >= sim_market.AS_OF.isoformat() or "simulation" in s for s in history)):
        raise ValueError("独立模拟市场必须使用完整的同源模拟历史数据。")
    dates = [s["as_of"] for s in history]
    if dates != quant.history_slots({"as_of": sim_market.AS_OF.isoformat(), "source": "simulated"}, dates):
        raise ValueError("模拟历史日期不连续。")


@lru_cache(maxsize=1)
def _history(root, mtime):
    # 无固定清单时直接在内存生成确定性教学历史，试算不落盘。
    history = (list(sim_market.generated_history()) if mtime is None else
               [load_snapshot(ref) for ref in sim_market._history_ids(root, mtime)])
    check_history(history)
    return quant._prepare_baseline({"as_of": sim_market.AS_OF.isoformat(), "source": "simulated",
                                    "underlying": "510050"}, history)


def preview_simulation(selection):
    doc = _make(selection)
    with _preparing:
        days, events = _history(*_refs_key())
    risk = quant._assess_current(doc, days, events, "comprehensive", False)
    risk.pop("_history_events")
    # RR25 的前一日插值列表属于缓存，不应暴露为可变引用。
    return {"snapshot": doc, "risk": deepcopy(risk), "case": {
        "status": "not_requested", "matches": [], "preview": True,
        "reason": "独立模拟市场不自动检索历史事件。主动浏览的真实案例仅供参考。"}}
