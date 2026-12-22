"""将 MCP Python SDK 的 Streamable HTTP 传输接入本地 ASGI 进程。"""
from contextlib import AsyncExitStack, asynccontextmanager
from hmac import compare_digest

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Route


class ServiceAuth:
    """同一中间件保护 MCP 和刷新接口。下游凭证只在本地服务进程间使用。"""
    def __init__(self, app, key, on_denied=None, *, on_qa_denied=None):
        if not key:
            raise ValueError("未设置本地服务凭证")
        self.app = app
        self.expected = ("Bearer " + key).encode("utf-8")
        self.on_denied = on_denied
        self.on_qa_denied = on_qa_denied

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            supplied = headers.get("authorization", "")
            if not compare_digest(self.expected, supplied.encode("utf-8")):
                # 初始化 MCP 会话时尚无工具参数，必须在读取正文之前按入口分流。
                if self.on_qa_denied is not None and scope["path"].startswith("/qa/"):
                    await self.on_qa_denied(headers)
                elif self.on_denied is not None:
                    self.on_denied(headers.get("X-Trace-ID"), scope["path"], bool(supplied))
                response = JSONResponse({"error": "invalid_service_key"}, status_code=401,
                                        headers={"WWW-Authenticate": "Bearer"})
                return await response(scope, receive, send)
        return await self.app(scope, receive, send)


class Endpoint:
    def __init__(self, manager):
        self.manager = manager

    async def __call__(self, scope, receive, send):
        await self.manager.handle_request(scope, receive, send)


def mcp_app(server, *, on_start=None, routes=(), qa_server=None):
    servers = {"/mcp": server}
    if qa_server is not None:
        servers["/qa/mcp"] = qa_server
    managers = {
        path: StreamableHTTPSessionManager(
            item, stateless=True, json_response=True,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=["127.0.0.1:*", "localhost:*"],
                allowed_origins=["http://127.0.0.1:*", "http://localhost:*"],
            ),
        ) for path, item in servers.items()
    }

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            for manager in managers.values():
                await stack.enter_async_context(manager.run())
            if on_start is not None:
                await on_start()
            yield

    endpoints = [Route(path, Endpoint(manager), methods=["POST", "GET", "DELETE"])
                 for path, manager in managers.items()]
    return Starlette(routes=[*endpoints, *routes], lifespan=lifespan)
