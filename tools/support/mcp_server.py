"""在本机随机端口临时托管隔离 MCP 服务，退出时等待其完整关闭。"""
import asyncio
import socket
from contextlib import asynccontextmanager

import uvicorn


@asynccontextmanager
async def serve(app):
    """预先绑定随机端口，避免使用正式网关或工作台。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config = uvicorn.Config(app, host="127.0.0.1", log_config=None, access_log=False, ws="none")
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(12):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("临时服务没有启动")
                    await asyncio.sleep(.02)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        finally:
            server.should_exit = True
            await task
