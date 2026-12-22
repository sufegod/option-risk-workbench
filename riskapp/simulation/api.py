"""模拟工作台只接收预设编号与临时张数。行情、冲击和预算均由本机生成。"""
from threading import Lock

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from riskapp.simulation import market as sim_market
from riskapp.simulation import positions as sim_positions
from riskapp.market.snapshots import save_snapshot
from riskapp.simulation.snapshot import SimulationInput, make_snapshot
from riskapp.runtime.workbench.tasks import require_local_action

router = APIRouter(prefix="/api/simulation")
batch_lock = Lock()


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
    from riskapp.simulation.regression import run_suite

    if not batch_lock.acquire(blocking=False):
        raise HTTPException(409, "已有标准回归正在执行，请稍后再试。")
    try:
        return run_suite()
    except (ValueError, KeyError, OSError):
        raise HTTPException(503, "回归未完成，请检查模拟基线、标准用例及合约数据。") from None
    finally:
        batch_lock.release()
