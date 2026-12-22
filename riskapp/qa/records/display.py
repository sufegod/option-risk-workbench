"""验证问答计算结果，向网页提供剔除内部证据的展示字段。"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class _Data(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class _Table(_Data):
    title: str
    columns: list[str] = Field(min_length=1, max_length=40)
    rows: list[list[str | int | float | None]] = Field(max_length=2000)


class _Chart(_Data):
    title: str
    kind: Literal["bar", "line"]
    unit: str
    labels: list[str] = Field(min_length=1, max_length=2000)
    values: list[float | int | None]


class _Display(_Data):
    title: str
    source: str
    limitations: list[str] = []
    formulas: list[str] = []
    tables: list[_Table] = []
    charts: list[_Chart] = []

    @model_validator(mode="after")
    def check_dimensions(self):
        if (any(len(r) != len(t.columns) for t in self.tables for r in t.rows)
                or any(len(c.labels) != len(c.values) for c in self.charts)):
            raise ValueError
        return self


class _Result(_Display):
    summary: str = Field(min_length=1)
    facts: dict[str, str | float | int | None] = {}


def public_display(blocks):
    """历史图表也按展示契约投影，额外参数和内部证据不随问答返回。"""
    result = []
    for block in blocks:
        try:
            result.append(_Display.model_validate(block).model_dump())
        except ValidationError:
            continue
    return result
