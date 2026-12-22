"""以同一个金融任务实测已配置的模型，输出可送审的计划、用量和核验结果。"""

import argparse
import asyncio
import json
import sys
from importlib.metadata import version
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from riskapp.integrations.models.client import ModelAccessError, generate_plan, provider_status


GOAL = "分析 2026-11-13 上交所 50ETF 期权。读取曲面后计算市场等级，有预警时检索可比历史事件，最后生成中文报告。"
CATALOG = [
    {"name": "market__get_iv_surface", "description": "按交易日读本地 50ETF 曲面",
     "inputSchema": {"type": "object", "properties": {"date": {"type": "string", "format": "date"}},
                     "required": ["date"], "additionalProperties": False}},
    *[{"name": name, "description": description,
       "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}
      for name, description in [
          ("risk__assess_market", "基于前序曲面计算市场等级；快照由执行器注入"),
          ("case__search_cases", "根据前序触发项检索案例，仅当市场有预警时运行"),
          ("report__save_report", "依据前面步骤归档同源报告，作为最后一步")]],
]


async def check(provider):
    status = provider_status(provider)
    if not status["configured"]:
        return {**status, "outcome": "unconfigured"}
    names = [t["name"] for t in CATALOG]
    try:
        result = await generate_plan(provider, goal=GOAL, catalog=CATALOG, required_tools=names)
    except (ModelAccessError, ValueError) as exc:
        return {**status, "outcome": "failed", "error": str(exc)}
    steps = result.steps
    passed = ([s.tool for s in steps] == names and steps[0].arguments == {"date": "2026-11-13"}
              and [s.run_if for s in steps] == ["always", "always", "on_alert", "always"])
    return {**status, **result.model_dump(), "outcome": "passed" if passed else "unexpected_plan"}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("providers", nargs="*", default=["deepseek", "kimi", "gpt"])
    args = parser.parse_args()
    results = await asyncio.gather(*(check(p) for p in args.providers))
    print(json.dumps({"sdk_version": version("openai-agents"), "goal": GOAL, "catalog": CATALOG,
                      "providers": results}, ensure_ascii=False, indent=2))
    return int(not any(r["outcome"] == "passed" for r in results))


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
