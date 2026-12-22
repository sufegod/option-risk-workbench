"""M08 确定性模拟行情。所有冲击均相对同一时点的常态曲面，IV 采用小数。"""
import json
from datetime import date, timedelta
from functools import lru_cache

from riskapp.market.snapshots import load_snapshot, save_snapshot
from riskapp.analysis.market_risk.baseline import HISTORY_DAYS
from riskapp.reports.storage import data_root
from riskapp.simulation.scenarios import simulated_day


AS_OF = date(2026, 11, 13)
# 窄幅扰动用于检验轻微偏斜变化，尾部扰动沿用既有左翼压力样本。
# 固定的是输入幅度，运行时不读取预期等级，也不按结果反调。
LEFT_SHOCK = {"light": .00265, "medium": .00278, "strong": .12}
_SCENARIOS = {
    "S01": ("正常市场", "使用常态对照曲面，不施加额外冲击。"),
    "S02": ("左翼异常抬升", "30 天虚值认沽 IV 抬升，观察认沽翼偏斜与局部曲率。"),
    "S03": ("右翼异常抬升", "30 天虚值认购 IV 抬升 12 个百分点。"),
    "S04": ("期限结构异常", "14 天与 30 天 IV 抬升 16 个百分点，形成近端倒挂。"),
    "S05": ("局部曲率异常", "60 天平值认购 IV 抬升 18 个百分点，形成局部凸起。"),
    "S06": ("Greeks 截面集中", "保留 30 天平值合约敏感度，降低其他合约敏感度，IV 不变。"),
    "S07": ("全曲面抬升", "全期限、全行权价的认购与认沽 IV 同时抬升 6 个百分点。"),
    "S08": ("复合异常", "近端 IV 抬升 16 个百分点，30 天虚值认沽再抬升 12 个百分点。"),
    "S09": ("数据缺失", "【降级数据】左翼异常且 14 天、行权价 2.55 元的认沽合约缺少 Gamma。"),
}


def catalog():
    return [{"id": key, "name": name, "description": description,
             "strengths": list(LEFT_SHOCK) if key == "S02" else ["standard"]}
            for key, (name, description) in _SCENARIOS.items()]


@lru_cache(maxsize=4)
def _history_ids(root, manifest_mtime):
    """优先复用 v4 常态样本的不可变历史引用，独立部署时只生成模拟历史。"""
    if manifest_mtime is not None:
        manifest = json.loads((root / "scenarios_v4.json").read_bytes())
        normal = load_snapshot(manifest["normal"])
        refs = normal["history_ids"]
        if (normal["source"] != "simulated" or normal["as_of"] != AS_OF.isoformat()
                or len(refs) != HISTORY_DAYS or len(set(refs)) != HISTORY_DAYS
                or any(not ref.startswith("mkt-simulated-") for ref in refs)):
            raise ValueError("模拟基线引用异常，请核对 v4 常态样本")
        return tuple(refs)
    return tuple(save_snapshot(s, index=False) for s in generated_history())


def generated_history():
    """与原 scenarios.prepare_scenarios 的模拟工作日和相位保持一致，不写旧清单。"""
    days = []
    day = AS_OF
    while len(days) < HISTORY_DAYS:
        day -= timedelta(days=1)
        if day.weekday() < 5:
            days.append(day)
    events = {41: "left", 42: "left", 52: "term", 56: "left"}
    for phase, d in enumerate(reversed(days), start=70 - HISTORY_DAYS):
        yield simulated_day(d, .61 * phase, events.get(phase, "baseline"))


def market_snapshot(scenario: str, strength: str = "standard") -> dict:
    """每次构造独立行情，不带持仓。模型与持仓配置均不能更改市场输入。"""
    if not isinstance(scenario, str) or scenario not in _SCENARIOS:
        raise ValueError("未知模拟市场场景")
    allowed = LEFT_SHOCK if scenario == "S02" else ("standard",)
    if not isinstance(strength, str) or strength not in allowed:
        raise ValueError("模拟强度与场景不匹配")
    root = data_root().resolve()
    manifest = root / "scenarios_v4.json"
    refs = _history_ids(root, manifest.stat().st_mtime_ns if manifest.is_file() else None)
    base = simulated_day(AS_OF, .61 * 70, "normal")
    original = {"S03": "right", "S04": "term", "S05": "kink", "S06": "concentrated",
                "S08": "term", "S09": "missing"}.get(scenario, "normal")
    doc = simulated_day(AS_OF, .61 * 70, original)
    doc.update(scenario=scenario, label="【模拟】" + _SCENARIOS[scenario][0],
               provider="【模拟数据】50ETF 确定性教学行情", history_ids=list(refs))
    doc["units"].update(base_iv="模拟常态 IV 小数", iv_shock="模拟 IV 变化量（小数）")
    normal = {r["contract_id"]: r["iv"] for r in base["rows"]}
    for row in doc["rows"]:
        dte = (date.fromisoformat(row["expiry"]) - AS_OF).days
        if (scenario in ("S02", "S08") and dte == 30
                and row["side"] == "P" and row["strike"] < doc["spot"]):
            row["iv"] += LEFT_SHOCK[strength] if scenario == "S02" else LEFT_SHOCK["strong"]
        if scenario == "S07":
            row["iv"] += .06
        row["iv_raw"] = row["iv"]
        row["base_iv"] = normal[row["contract_id"]]
        row["iv_shock"] = row["iv"] - row["base_iv"]
    return doc
