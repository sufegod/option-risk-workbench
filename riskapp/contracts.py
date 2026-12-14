"""Market、Gateway 与 Agent 共用的工具调用约定。"""

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints


Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Source = Literal["real", "simulated"]
AlertLevel = Annotated[int, Field(strict=True, ge=0, le=3)]


class ToolContext(BaseModel):
    """时间和来源均描述本次分析使用的数据。"""

    model_config = ConfigDict(extra="forbid")

    trace_id: Identifier
    tool: Identifier
    as_of: date
    source: Source


class ToolRequest(ToolContext):
    """第一次按日期取数时可以省略 data_id，后续步骤可传入已有快照引用。"""

    data_id: Identifier | None = None
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class ToolResult(ToolContext):
    """用引用和摘要交接证据。只有得到有效分级时才填入 0 至 3。"""

    data_id: Identifier
    summary: Identifier
    alert_level: AlertLevel | None = None
    quality_flags: list[Identifier] = Field(default_factory=list)
