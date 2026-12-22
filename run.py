"""启动本地 Web 应用，按 Ctrl+C 退出。"""
import argparse
import os

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="启动 50ETF 期权风险分析应用")
    parser.add_argument("--port", type=int, default=os.environ.get("APP_PORT", "8765"))
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("端口需在 0 到 65535 之间，0 表示由系统分配")
    from riskapp.integrations.models import storage as model_store
    model_store.migrate()
    uvicorn.run("riskapp.app:app", host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
