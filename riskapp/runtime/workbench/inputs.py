"""统一工作台的输入冻结和本地预览。真实行情、情景假设和用户持仓分开保存。"""
from functools import lru_cache
from hashlib import sha256
from threading import Lock
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from riskapp.analysis.cases.index import real_refs
from riskapp.market.live_data import is_public_day
from riskapp.market.snapshots import load_snapshot, save_snapshot
from riskapp.analysis.market_risk.assessment import history_slots, RULE_VERSION
from riskapp.reports.storage import canonical, data_root
from riskapp.analysis.cases.matching import similar_cases

VERSION = "desk-v1"
_preparing = Lock()


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    market: Literal["real", "simulated"] = "real"
    portfolio: str | None = Field(default=None, pattern=r"^P0[1-8]$")
    scenario: str | None = Field(default=None, pattern=r"^S0[1-8]$")
    strength: Literal["standard", "light", "medium", "strong"] | None = None
    quantities: list[Annotated[int, Field(ge=-10000, le=10000)]] | None = Field(
        default=None, min_length=1, max_length=12)

    @model_validator(mode="after")
    def validate_selection(self):
        from riskapp.simulation.workspace import strengths
        from riskapp.simulation.portfolios import _PRESETS, _validate_quantities
        if self.market == "real":
            if self.scenario is not None or self.strength is not None:
                raise ValueError("真实交易日不能同时选择模拟场景或强度。")
        elif self.scenario is None or self.strength not in strengths(self.scenario):
            raise ValueError("请指定独立模拟场景与对应强度。")
        if self.quantities is not None:
            if not self.portfolio:
                raise ValueError("调整张数前须选择模拟组合。")
            legs = _PRESETS[self.portfolio][2]
            _validate_quantities(self.quantities, len(legs))
            if self.quantities == [leg[3] for leg in legs]:
                self.quantities = None
        return self

    def normalize(self, base_data_id):
        if self.market != "real" or self.scenario is not None:
            raise ValueError("请选择真实交易日或独立模拟市场。")
        return {**self.model_dump(include={"portfolio", "scenario", "strength", "quantities"}),
                "base_data_id": base_data_id, "version": VERSION}


def base_and_history(base):
    if (base["source"] != "real" or "workbench" in base or "simulation" in base
            or not is_public_day(base["as_of"], base["data_id"])):
        raise ValueError("请使用工作台已发布的原始真实交易日。")
    refs = real_refs()
    if refs.get(base["as_of"]) != base["data_id"]:
        raise ValueError("当日行情已更新，请刷新后重选交易日。")
    slots = history_slots(base, {d for d in refs if d < base["as_of"]})
    return tuple(refs[d] for d in slots if d in refs)


def freeze(base, selection: Selection):
    """先锁定行情与此前输入，再生成独立引用。该引用不写入行情索引。"""
    refs = base_and_history(base)
    choice = selection.normalize(base["data_id"])
    frozen = {k: v for k, v in base.items() if k != "data_id"}
    frozen.update(workbench=choice, history_ids=list(refs))
    return save_snapshot(frozen), choice


def verify_frozen(frozen):
    choice = frozen["workbench"]
    original = load_snapshot(choice["base_data_id"])
    payload = {k: v for k, v in frozen.items() if k not in {"workbench", "history_ids", "data_id"}}
    if (choice.get("version") != VERSION or original["source"] != "real" or "workbench" in original
            or {**payload, "data_id": choice["base_data_id"]} != original):
        raise ValueError("工作台输入与真实市场原始快照不一致。")
    return original


def evaluate(base, choice, history, prepared=None):
    from riskapp.analysis.portfolio_risk.assessment import evaluate as calculate
    risk = calculate(base, history, choice, prepared=prepared)
    if scene := risk.get("scenario"):
        # 冲击分支只依赖当日行情和情景参数，调整模拟张数不改变市场输入。
        key = [VERSION, RULE_VERSION, choice["base_data_id"], choice["scenario"], choice["strength"],
               scene.get("shocks"), scene.get("greek_factors")]
        scene["branch_id"] = "scenario-" + sha256(canonical(key)).hexdigest()
    return risk


@lru_cache(maxsize=3)
def _history(root, base_id, refs):
    from riskapp.analysis.portfolio_risk.assessment import prepare
    return prepare(load_snapshot(base_id), [load_snapshot(ref) for ref in refs])


def preview(base, selection):
    """不创建模型任务、档案或新行情，只缓存最近三次不可变历史计算。"""
    refs = base_and_history(base)
    choice = selection.normalize(base["data_id"])
    with _preparing:
        prepared = _history(data_root(), base["data_id"], refs)
    risk = evaluate(base, choice, [], prepared)
    events = risk.pop("_history_events")
    grade = risk["alert_level"]
    matches = similar_cases(risk, events, [e["as_of"] for e in events]) if grade else []
    status = "matched" if matches else "no_match" if grade else "no_alert" if grade == 0 else "unevaluable"
    reason = {"matched": "已按真实市场主因和方向匹配。", "no_match": "此前未找到同向相似事件。",
              "no_alert": "当日真实市场无正式预警，跳过自动检索。", "unevaluable": "真实市场证据不足，跳过自动检索。"}
    return {"snapshot": base, "risk": risk,
            "case": {"status": status, "matches": matches, "reason": reason[status], "preview": True}}
