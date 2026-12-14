"""将 MCP Python SDK 的 Streamable HTTP 传输接入本地 ASGI 进程。"""
from contextlib import asynccontextmanager
from hmac import compare_digest

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Route


class ServiceAuth:
    """同一中间件保护 MCP 和刷新接口。下游凭证只在本地服务进程间使用。"""
    def __init__(self, app, key, on_denied=None):
        if not key:
            raise ValueError("未设置本地服务凭证")
        self.app = app
        self.expected = ("Bearer " + key).encode("utf-8")
        self.on_denied = on_denied

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            supplied = headers.get("authorization", "")
            if not compare_digest(self.expected, supplied.encode("utf-8")):
                if self.on_denied is not None:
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


def mcp_app(server, *, on_start=None, routes=()):
    manager = StreamableHTTPSessionManager(
        server, stateless=True, json_response=True,
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*"],
        ),
    )

    @asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            if on_start is not None:
                await on_start()
            yield

    endpoint = Route("/mcp", Endpoint(manager), methods=["POST", "GET", "DELETE"])
    return Starlette(routes=[endpoint, *routes], lifespan=lifespan)
