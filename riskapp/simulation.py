"""模拟工作台只接收预设编号与临时张数。行情、冲击和预算均由本机生成。"""
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from riskapp import sim_market, sim_positions
from riskapp.market import save_snapshot
from riskapp.web_tasks import require_local_action

router = APIRouter(prefix="/api/simulation")
batch_lock = Lock()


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


def checked_snapshot(body: SimulationInput):
    try:
        return make_snapshot(body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except (FileNotFoundError, KeyError):
        raise HTTPException(503, "模拟行情或基线不完整，请核对本地样本。") from None


@router.get("/catalog")
def simulation_catalog():
    return {"source": "simulated", "scenarios": sim_market.catalog(), "portfolios": sim_positions.catalog()}


@router.post("/preview", dependencies=[Depends(require_local_action)])
def preview(body: SimulationInput):
    doc = checked_snapshot(body)
    # 预览不产生任务，不落盘自定义持仓，不向浏览器传输 650 条历史引用。
    doc.pop("history_ids")
    return {"snapshot": doc, "portfolio": sim_positions.evaluate_positions(doc)}


@router.post("/snapshot", dependencies=[Depends(require_local_action)])
def freeze(body: SimulationInput):
    return {"data_id": save_snapshot(checked_snapshot(body))}


class StandardSuite(BaseModel):
    model_config = ConfigDict(extra="forbid")


@router.post("/regression", dependencies=[Depends(require_local_action)])
def run_regression(body: StandardSuite):
    from riskapp.sim_regression import run_suite

    if not batch_lock.acquire(blocking=False):
        raise HTTPException(409, "已有标准回归正在执行，请稍后再试。")
    try:
        return run_suite()
    except (ValueError, KeyError, OSError):
        raise HTTPException(503, "回归未完成，请检查模拟基线、标准用例及合约数据。") from None
    finally:
        batch_lock.release()
