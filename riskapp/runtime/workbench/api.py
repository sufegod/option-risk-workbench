"""工作台快速预览及主动历史浏览，均不发起模型调用。"""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field

from riskapp.analysis.cases.index import DIRECTIONS, browse
from riskapp.market.coverage import FIRST
from riskapp.runtime.workbench.inputs import Selection, preview
from riskapp.market.live_data import live_end
from riskapp.market.snapshots import load_snapshot
from riskapp.analysis.market_risk.assessment import FEATURES
from riskapp.runtime.workbench.tasks import require_local_action

router = APIRouter(prefix="/api/desk")


class PreviewInput(Selection):
    data_id: str | None = Field(default=None, min_length=1, max_length=200)


@router.get("/catalog")
def options():
    from riskapp.simulation.workspace import catalog
    return catalog()


@router.post("/preview", dependencies=[Depends(require_local_action)])
def preview_day(body: PreviewInput):
    try:
        if body.market == "simulated":
            from riskapp.simulation.workspace import preview_simulation
            if body.data_id is not None:
                raise ValueError("独立模拟市场不得指定交易日快照。")
            return preview_simulation(body)
        if body.data_id is None:
            raise ValueError("请选择真实交易日。")
        return preview(load_snapshot(body.data_id), body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except (OSError, KeyError):
        raise HTTPException(503, "行情、模拟模板或历史基线不完整，请核对本地数据。") from None


@router.get("/cases")
def cases(start: date = date.fromisoformat(FIRST), end: date | None = None,
          indicator: str | None = None, direction: str | None = None,
          level: int | None = Query(None, ge=1, le=3),
          offset: int = Query(0, ge=0), limit: int = Query(10, ge=1, le=100)):
    if end is None:
        end = date.fromisoformat(live_end())
    if start > end:
        raise HTTPException(422, "起始日不能晚于结束日。")
    if (indicator and indicator not in FEATURES) or (direction and direction not in DIRECTIONS):
        raise HTTPException(422, "指标或方向不在历史案例筛选项内。")
    try:
        return browse(start=start.isoformat(), end=end.isoformat(), indicator=indicator, level=level,
                      direction=direction, offset=offset, limit=limit)
    except (OSError, ValueError, KeyError):
        raise HTTPException(503, "历史案例资料暂不可用，请核对本地真实行情。") from None
