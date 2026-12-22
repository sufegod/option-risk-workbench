"""运行 python -m tools.support.qa_review_stack。使用真实本地网关和受控模型回复复核问答。"""

import asyncio
import json
import os
import time
from pathlib import Path
from unittest.mock import patch

from run_stack import LocalStack
from tools.demo import qa_demo_stack as demo
from tools.demo.qa_demo_stack import DemoStack, serve_web


class ReviewStack(DemoStack):
    def spawn(self, name, args, env):
        if name == "web":
            args = ("-m", "tools.support.qa_review_stack", "--web", str(self.web_port))
            return LocalStack.spawn(self, name, args, env)
        return super().spawn(name, args, env)


def response(payload):
    if "目录" in payload:
        steps = []
        for item in payload["目录"]:
            tool = item["name"]
            args = {}
            if tool == demo.RISK:
                args["mode"] = item["inputSchema"]["properties"]["mode"]["enum"][0]
            steps.append({"tool": tool, "arguments": args, "run_if": "on_alert" if tool == demo.CASE else "always"})
        return {"steps": steps}
    if "技能索引" in payload:
        return {"mode": "comprehensive", "skills": ["comprehensive"]}
    notes = {
        "summary": "市场预警的范围取决于触发指标及其对应的期权报价。",
        "market": "日变化衡量相邻交易日之间的差异，历史分位衡量该差异在样本中的位置。",
        "portfolio": "对不同到期日的持仓，隐含波动率变化方向不一致时，分期限敞口的影响可能叠加。",
    }
    return {key: notes[key] for key in payload.get("需要字段", ()) if key in notes}


def serve_review(port):
    from riskapp.agent import executor
    from riskapp.integrations.models import client as models

    work = Path(os.environ["RISKAPP_DATA_DIR"])
    execute = executor.execute_task

    async def task(*args, **kwargs):
        if not (work / "fail-task").exists():
            return await execute(*args, **kwargs)
        store, trace_id = kwargs["store"], kwargs["trace_id"]
        reason = "受控测试中断了正式任务。"
        store.event(trace_id, "task", "failed", data_id=kwargs["data_id"], summary=reason)
        store.finish_task(trace_id, "failed", result={"error": reason, "data_id": kwargs["data_id"]})

    async def complete(provider, instructions, payload, *, model, reasoning_effort, **kwargs):
        start = time.monotonic()
        if "本轮证据" in payload:
            with (work / "载荷.jsonl").open("a", encoding="utf8") as output:
                print(json.dumps(payload, ensure_ascii=False), file=output)
            if (work / "fail-qa").exists():
                raise models.ModelAccessError("受控问答失败。")
            if "慢答" in payload["问题"]:
                while not (work / "release").exists() and time.monotonic() - start < 180:
                    await asyncio.sleep(0.1)
            text = "请按本次报告的历史样本理解。"
        else:
            text = json.dumps(response(payload), ensure_ascii=False)
        return models.ModelReply(
            provider=provider, model=model, reasoning_effort=reasoning_effort,
            text=text, latency_ms=round((time.monotonic() - start) * 1000),
            input_tokens=0, output_tokens=0, total_tokens=0,
        )

    # 先替换底层推理，再由原演示脚本安装计数、只读和故障开关。
    with patch.object(models, "_complete", complete), patch.object(executor, "execute_task", task):
        serve_web(port)


if __name__ == "__main__":
    try:
        with patch.object(demo, "DemoStack", ReviewStack), patch.object(demo, "serve_web", serve_review):
            demo.main()
    except KeyboardInterrupt:
        pass
