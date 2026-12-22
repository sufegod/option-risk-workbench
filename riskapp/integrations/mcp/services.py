"""四个独立 MCP 业务进程的共同入口。"""
import argparse
import os
from threading import BoundedSemaphore

import anyio
import uvicorn
from mcp import types
from mcp.server import Server
from pydantic import ValidationError
from starlette.responses import JSONResponse
from starlette.routing import Route

from riskapp.integrations.mcp.qa_tools import QA_TOOL_DETAILS, QAArguments, QAError, run_qa_service
from riskapp.integrations.mcp.transport import ServiceAuth, mcp_app
from riskapp.integrations.mcp.types import GatewayError, GatewayResult, RequestArguments
from riskapp.integrations.mcp.plugins import BUSINESS_TOOLS


def build_service(service):
    handlers = BUSINESS_TOOLS[service]
    server = Server(f"risk-{service}")
    qa_tools = {key.split("__", 1)[1]: title for key, title in QA_TOOL_DETAILS.items()
                if key.startswith(service + "__")}
    qa_slot = BoundedSemaphore()

    def calculate(alias, arguments, ticket):
        # 不能让超时后仍在收尾的计算与下一轮重叠，正式工具不占用此名额。
        if not qa_slot.acquire(blocking=False):
            return QAError("busy").response()
        try:
            return run_qa_service(alias, arguments, ticket)
        except QAError as exc:
            return exc.response()
        except Exception:  # noqa: BLE001 不向网关回显计算模块内部异常
            return QAError("failed").response()
        finally:
            qa_slot.release()

    async def health(request):
        """只用于本机联调。与 MCP 共用服务鉴权，网关不会转发此路径。"""
        return JSONResponse({"status": "ok", "service": service, "pid": os.getpid()},
                            headers={"Cache-Control": "no-store"})

    @server.list_tools()
    async def list_tools():
        tools = [types.Tool(name=name, description=description, inputSchema=RequestArguments.model_json_schema())
                 for name, (description, _) in handlers.items()]
        tools.extend(types.Tool(name=name, description=title, inputSchema=QAArguments.model_json_schema())
                     for name, title in qa_tools.items())
        return tools

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        if name in qa_tools:
            ticket = getattr(server.request_context.meta, "qa_ticket", None)
            return await anyio.to_thread.run_sync(calculate, f"{service}__{name}", arguments, ticket)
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
        except Exception as exc:  # noqa: BLE001 仅返回业务异常类型
            raise GatewayError(f"业务处理失败（{type(exc).__name__}）") from None

    routes = [Route("/internal/health", health, methods=["GET"])]
    return ServiceAuth(mcp_app(server, routes=routes), os.environ.get("RISK_SERVICE_KEY"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动单个 MCP 业务服务")
    parser.add_argument("service", choices=BUSINESS_TOOLS)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    uvicorn.run(build_service(args.service), host="127.0.0.1", port=args.port, access_log=False)
