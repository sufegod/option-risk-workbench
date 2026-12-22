"""运行 python -m tools.demo.qa_demo_stack 开启独立演示，在输出目录创建 stop 文件即可结束。"""

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import time
from itertools import count
from pathlib import Path
from unittest.mock import patch

import yaml

from riskapp.agent.skill_loader import CASE, MARKET, REPORT, RISK
from run_stack import ROOT, LocalStack
from tools.regression.check_t03 import free_ports


def prepare(source: Path) -> Path:
    for version in count(1):
        work = source / "checks" / f"qa_run_v{version}"
        try:
            work.mkdir(parents=True)
            break
        except FileExistsError:
            continue

    market = work / "market"
    (market / "index").mkdir(parents=True)
    indexes = list((source / "market/index").glob("mkt-real-*.json"))
    if not indexes:
        raise RuntimeError("找不到真实行情索引，未启动演示。")
    for index in indexes:
        shutil.copyfile(source / "market" / index.name, market / index.name)
        shutil.copyfile(index, market / "index" / index.name)
    shutil.copytree(source / "study_v5", work / "study_v5")
    return work


def serve_web(port: int) -> None:
    """仅网页进程使用本机模型，跳过启动迁移，禁止写入偏好及账户信息。"""
    import uvicorn

    from riskapp.integrations.models import storage as model_store
    from riskapp.integrations.models import client as models
    from riskapp.integrations.mcp.client import GatewayClient
    from riskapp.integrations.mcp.qa_tools import QAError
    from riskapp.qa.records.storage import QAStore, StoreError
    from riskapp.runtime.records.tracing import TraceStore

    work = Path(os.environ["RISKAPP_DATA_DIR"])
    complete, tool_call, qa_call = models._complete, GatewayClient.call, GatewayClient.call_qa
    status = models.provider_status

    def available(provider):
        if (work / "fail-model").exists():
            return {"configured": False}
        return status(provider)

    def log(**entry):
        with (work / "调用.jsonl").open("a", encoding="utf8") as output:
            print(json.dumps(entry, ensure_ascii=False), file=output)

    async def counted(provider, instructions, payload, **kwargs):
        log(kind="model", account=hashlib.sha256(provider.encode()).hexdigest()[:12],
            model=kwargs.get("model"), effort=kwargs.get("reasoning_effort"),
            qa="本轮证据" in payload or "候选" in payload, planning=kwargs.get("planning"),
            prior_count=len(payload.get("相关前文") or payload.get("相关前文（从旧到新）") or []))
        return await complete(provider, instructions, payload, **kwargs)

    async def gateway(client, request):
        log(kind="gateway")
        return await tool_call(client, request)

    async def qa_gateway(client, tool, **kwargs):
        if (work / "fail-qa-tools").exists():
            log(kind="blocked", operation=tool)
            raise QAError("unavailable")
        return await qa_call(client, tool, **kwargs)

    def traced(op):
        method = getattr(TraceStore, op)

        def wrapped(*args, **kwargs):
            with (work / "正式写入.jsonl").open("a", encoding="utf8") as output:
                print(json.dumps({"operation": op}), file=output)
            return method(*args, **kwargs)
        return wrapped

    def controlled(op):
        method = getattr(QAStore, op)

        def wrapped(*args, **kwargs):
            if (work / ("fail-" + op)).exists():
                log(kind="fault", operation=op)
                raise StoreError("问答记录暂时无法" + ("读取。" if op == "rows" else "写入。"))
            return method(*args, **kwargs)
        return wrapped

    def read_only(*args, **kwargs):
        raise models.ModelAccessError("演示环境仅支持读取本机模型配置。")

    def check_transaction(root):
        # 常规读取会自动恢复上次中断的提交，演示进程不应代为写回。
        if (root / model_store.UNDO).exists():
            raise models.ModelAccessError("本机模型配置有待恢复的提交。")

    with (
        patch.object(model_store, "remember", lambda choice: None),
        patch.object(model_store, "reject_key", read_only),
        patch.object(models, "_invalidate_model", read_only),
        patch.object(models, "provider_status", available),
        patch.object(model_store, "save", read_only),
        patch.object(model_store, "_recover", check_transaction),
        patch.object(models, "save_models", read_only),
        patch.object(models, "_complete", counted),
        patch.object(GatewayClient, "call", gateway),
        patch.object(GatewayClient, "call_qa", qa_gateway),
        patch.object(TraceStore, "start_task", traced("start_task")),
        patch.object(TraceStore, "queue_task", traced("queue_task")),
        patch.object(TraceStore, "save_plan", traced("save_plan")),
        patch.object(TraceStore, "event", traced("event")),
        patch.object(TraceStore, "finish_task", traced("finish_task")),
        patch.object(QAStore, "begin", controlled("begin")),
        patch.object(QAStore, "finish", controlled("finish")),
        patch.object(QAStore, "rows", controlled("rows")),
    ):
        uvicorn.run("riskapp.app:app", host="127.0.0.1", port=port)


class DemoStack(LocalStack):
    def spawn(self, name, args, env):
        if name == "web":
            args = ("-m", "tools.demo.qa_demo_stack", "--web", str(self.web_port))
        return super().spawn(name, args, env)


def make_stack(work: Path, *, calculations=False) -> DemoStack:
    tools = [MARKET, RISK, CASE, REPORT]
    *ports, gateway, web = free_ports(len(tools) + 2)
    services = {
        alias.split("__", 1)[0]: {"url": f"http://127.0.0.1:{port}/mcp", "timeout": 30}
        for alias, port in zip(tools, ports, strict=True)
    }
    config = work / "gateway.yaml"
    if calculations:
        from riskapp.integrations.mcp.qa_tools import HISTORY, SCENARIO
        tools.extend([HISTORY, SCENARIO])
    config.write_text(yaml.safe_dump({"services": services, "allowlist": tools}), encoding="utf-8")
    stack = DemoStack(
        config, gateway, web, db_path=work / "tasks.sqlite3",
        key=secrets.token_urlsafe(32), log=subprocess.DEVNULL,
    )
    stack.env.update(
        RISKAPP_DATA_DIR=str(work),
        RISK_SERVICE_KEY=secrets.token_urlsafe(32),
        OPENAI_AGENTS_DISABLE_TRACING="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
    )
    return stack


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--calculations", action="store_true", help="启用第二阶段问答专用计算工具")
    args = parser.parse_args()
    if args.web is not None:
        serve_web(args.web)
        return
    work = prepare(ROOT / "var")
    print(f"QA_DIR={work}", flush=True)
    with make_stack(work, calculations=args.calculations) as stack:
        print(f"QA_URL=http://127.0.0.1:{stack.web_port}", flush=True)
        while not (work / "stop").is_file():
            for name, child in stack.children.items():
                if child.poll() is not None:
                    raise RuntimeError(f"{name} 已退出，正在关闭演示。")
            time.sleep(0.5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
