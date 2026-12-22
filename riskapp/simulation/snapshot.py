"""根据模拟场景与持仓生成快照。回归和 HTTP 接口共用同一构造过程。"""
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from riskapp.simulation import market as sim_market
from riskapp.simulation import positions as sim_positions


class SimulationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scenario: str = Field(pattern=r"^S0[1-9]$")
    strength: str = Field(default="standard", max_length=10)
    portfolio: str = Field(pattern=r"^P0[1-8]$")
    quantities: list[Annotated[int, Field(ge=-10000, le=10000)]] | None = Field(
        default=None, min_length=4, max_length=12)


def make_snapshot(body: SimulationInput) -> dict:
    doc = sim_market.market_snapshot(body.scenario, body.strength)
    doc["positions"] = sim_positions.build_positions(doc, body.portfolio, body.quantities)
    names = {r["id"]: r["name"] for r in sim_positions.catalog()}
    sim = {
        "source": "simulated", "scenario": body.scenario, "strength": body.strength,
        "scenario_name": next(v["name"] for v in sim_market.catalog() if v["id"] == body.scenario),
        "portfolio": body.portfolio, "portfolio_name": names[body.portfolio],
        "custom": body.quantities is not None, "version": "SIM-INPUT-V1",
        "degraded": any(doc["quality"]["missing_counts"].get(k, 0)
                        for k in ("iv", "delta", "gamma", "vega", "multiplier", "strike", "expiry")),
    }
    sim["label"] = ("【模拟测试】" + ("【降级数据】" if sim["degraded"] else "")
                    + sim["scenario_name"] + " · 【模拟持仓】" + sim["portfolio_name"]
                    + ("（临时试算）" if sim["custom"] else ""))
    doc["simulation"] = sim
    doc["label"] = sim["label"]
    return doc
