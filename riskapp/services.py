"""四个独立 MCP 业务进程的共同入口。"""
import argparse
import os

import anyio
import uvicorn
from mcp import types
from mcp.server import Server
from pydantic import ValidationError
from starlette.responses import JSONResponse
from starlette.routing import Route

from riskapp.gateway_transport import ServiceAuth, mcp_app
from riskapp.gateway_types import GatewayError, GatewayResult, RequestArguments
from riskapp.service_plugins import BUSINESS_TOOLS


def build_service(service):
    handlers = BUSINESS_TOOLS[service]
    server = Server(f"risk-{service}")

    async def health(request):
        """只用于本机联调。与 MCP 共用服务鉴权，网关不会转发此路径。"""
        return JSONResponse({"status": "ok", "service": service, "pid": os.getpid()},
                            headers={"Cache-Control": "no-store"})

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

    routes = [Route("/internal/health", health, methods=["GET"])]
    return ServiceAuth(mcp_app(server, routes=routes), os.environ.get("RISK_SERVICE_KEY"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动单个 MCP 业务服务")
    parser.add_argument("service", choices=BUSINESS_TOOLS)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    uvicorn.run(build_service(args.service), host="127.0.0.1", port=args.port, access_log=False)
