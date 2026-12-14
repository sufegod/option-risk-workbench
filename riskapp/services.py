"""四个独立 MCP 业务进程的共同入口。"""
import argparse
import os
from functools import partial

import anyio
import uvicorn
from mcp import types
from mcp.server import Server
from pydantic import ValidationError

from riskapp.contracts import ToolRequest
from riskapp.gateway_transport import ServiceAuth, mcp_app
from riskapp.gateway_types import GatewayError, GatewayResult, RequestArguments
from riskapp.service_plugins import BUSINESS_TOOLS


def inspect_service(service: str, request: ToolRequest):
    if request.source != "simulated" or request.arguments:
        raise GatewayError("联调工具仅接收无业务参数的模拟请求")
    return GatewayResult(**request.model_dump(exclude={"arguments", "data_id"}),
                         data_id=f"t03-{service}-process-{os.getpid()}",
                         summary=f"已到达 {service} 独立进程。模拟联调样例。",
                         payload={"service": service, "pid": os.getpid(), "local_tool": "inspect_service"})


def build_service(service):
    handlers = {"inspect_service": ("进程联调样例，仅支持模拟来源。", partial(inspect_service, service)),
                **BUSINESS_TOOLS[service]}
    server = Server(f"risk-{service}")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, description=description, inputSchema=RequestArguments.model_json_schema())
                for name, (description, _) in handlers.items()]

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        if name not in handlers:
            raise GatewayError("业务服务未注册此工具")
        try:
            request = RequestArguments.model_validate(arguments).request
            if request.tool != f"{service}__{name}":
                raise GatewayError("工具名与请求不一致")
            data = await anyio.to_thread.run_sync(handlers[name][1], request)
            return GatewayResult.model_validate(data).model_dump(mode="json")
        except ValidationError:
            raise GatewayError("服务输入或输出未通过契约校验") from None
        except GatewayError:
            raise
        except Exception as exc:
            raise GatewayError(f"业务处理失败（{type(exc).__name__}）") from None

    return ServiceAuth(mcp_app(server), os.environ.get("RISK_SERVICE_KEY"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动单个 MCP 业务服务")
    parser.add_argument("service", choices=BUSINESS_TOOLS)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    uvicorn.run(build_service(args.service), host="127.0.0.1", port=args.port, access_log=False)
