"""MCP 工具使用的输入及结构化响应。"""
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from riskapp.integrations.mcp.contracts import ToolRequest, ToolResult


class RequestArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: ToolRequest


class GatewayResult(ToolResult):
    payload: dict[str, JsonValue] = Field(default_factory=dict)


class GatewayError(RuntimeError):
    """供调用者记录、展示的网关错误。"""
