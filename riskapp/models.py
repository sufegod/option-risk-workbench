"""通过 OpenAI Agents SDK 使用官方模型接口，返回可校验的计划与报告说明。"""

import json
import os
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

from agents import Agent, ModelSettings, OpenAIChatCompletionsModel, RunConfig, Runner
from dotenv import dotenv_values
from jsonschema import Draft202012Validator, FormatChecker
from openai import APIConnectionError, APIStatusError, AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError


ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = {
    "deepseek": ("https://api.deepseek.com", ("DEEPSEEK_API_KEY",), ("DEEPSEEK_MODEL",), "deepseek-flash"),
    "kimi": ("https://api.moonshot.cn/v1", ("KIMI_API_KEY", "MOONSHOT_API_KEY"), ("KIMI_MODEL", "MOONSHOT_MODEL"), "kimi-k3.1-pro"),
    "gpt": ("https://api.openai.com/v1", ("OPENAI_API_KEY",), ("OPENAI_MODEL",), "gpt-4.1-mini"),
}


class ModelAccessError(RuntimeError):
    """可显示给用户的配置或厂商请求错误，排除原始请求与凭证。"""


class PlanStep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    tool: str
    arguments: dict[str, JsonValue]
    run_if: Literal["always", "on_alert"]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    steps: list[PlanStep] = Field(min_length=1)


class ModelReply(BaseModel):
    provider: str
    model: str
    latency_ms: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    text: str


class PlanRun(ModelReply):
    steps: list[PlanStep]


def _settings(provider: str) -> tuple[str, str | None, str]:
    if provider not in PROVIDERS:
        raise ModelAccessError("未知模型厂商。")
    endpoint, key_names, model_names, default = PROVIDERS[provider]
    local = dotenv_values(ROOT / ".env", encoding="utf-8-sig", interpolate=False)

    def first(names: tuple[str, ...]) -> str | None:
        for source in (os.environ, local):
            for name in names:
                if value := source.get(name):
                    return value.strip()
        return None

    return endpoint, first(key_names), first(model_names) or default


def provider_status(provider: str) -> dict[str, Any]:
    endpoint, key, model = _settings(provider)
    return {"provider": provider, "configured": bool(key), "model": model, "endpoint": endpoint}


async def _complete(provider: str, instructions: str, payload: dict, *, planning: bool) -> ModelReply:
    endpoint, key, model = _settings(provider)
    if not key:
        raise ModelAccessError(f"{provider} 缺少 API Key。")
    extra = {}
    if provider in ("kimi", "deepseek"):
        extra["thinking"] = {"type": "disabled"}
    if planning:
        extra["response_format"] = {"type": "json_object"}
    settings = ModelSettings(preserve_raw_usage=True, extra_body=extra)
    try:
        async with AsyncOpenAI(base_url=endpoint, api_key=key, timeout=60.0, max_retries=0) as client:
            agent = Agent(name="Planner" if planning else "Report", instructions=instructions,
                          model=OpenAIChatCompletionsModel(model, client), model_settings=settings)
            start = perf_counter()
            result = await Runner.run(agent, json.dumps(payload, ensure_ascii=False), max_turns=1,
                                      run_config=RunConfig(tracing_disabled=True, trace_include_sensitive_data=False))
            elapsed = round((perf_counter() - start) * 1000)
    except APIStatusError as exc:
        raise ModelAccessError(f"{provider} API 返回 HTTP {exc.status_code}。") from None
    except APIConnectionError:
        raise ModelAccessError(f"{provider} API 未能连接或请求超时。") from None
    if not isinstance(result.final_output, str) or not result.final_output.strip():
        raise ModelAccessError(f"{provider} 返回了空内容。")
    usage = result.raw_responses[-1].raw_usage or {}
    return ModelReply(provider=provider, model=model, latency_ms=elapsed, text=result.final_output,
                      input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                      total_tokens=usage.get("total_tokens"))


def validate_plan(raw: str, catalog: list[dict], required_tools=()) -> Plan:
    """核对完整 JSON、目录和业务参数。执行过程中的上下文校验交给执行器。"""
    try:
        plan = Plan.model_validate_json(raw)
    except ValidationError:
        raise ValueError("模型计划不符合有序步骤 JSON 格式。") from None
    by_name = {item["name"]: item for item in catalog}
    invoked = []
    for step in plan.steps:
        definition = by_name.get(step.tool)
        if definition is None:
            raise ValueError(f"模型计划引用了目录外工具：{step.tool}")
        validator = Draft202012Validator(definition["inputSchema"], format_checker=FormatChecker())
        if not validator.is_valid(step.arguments):
            raise ValueError(f"工具业务参数不符合定义：{step.tool}")
        if step.tool.startswith("case__"):
            if step.run_if != "on_alert" or not any(tool.startswith("risk__") for tool in invoked):
                raise ValueError("案例检索需要有前序风险计算，且执行条件为 on_alert。")
        elif step.run_if != "always":
            raise ValueError("仅案例步骤支持 on_alert 条件。")
        invoked.append(step.tool)
    missing = [name for name in required_tools if name not in invoked]
    if missing:
        raise ValueError("模型计划遗漏必要工具：" + "、".join(missing))
    return plan


async def generate_plan(provider: str, *, goal: str, catalog: list[dict], skills: str = "",
                        required_tools=()) -> PlanRun:
    instructions = (
        '你为本地期权分析应用制定有序工具计划。只输出一个 JSON 对象，形如 '
        '{"steps":[{"tool":"目录中的名字","arguments":{},"run_if":"always"}]}。'
        '仅使用给定目录及其业务参数，根据已加载技能安排执行顺序，覆盖必要工具。'
        '只在参数定义要求时填写标的或日期。任务编号、结果引用和上一步产物由本地执行器提供。'
        '引入案例检索时排在风险计算之后，并设 run_if 为 on_alert，其他工具统一用 always。'
    )
    payload = {"目标": goal, "技能说明": skills, "目录": catalog, "必要工具": list(required_tools)}
    reply = await _complete(provider, instructions, payload, planning=True)
    plan = validate_plan(reply.text, catalog, required_tools)
    return PlanRun(**reply.model_dump(), steps=plan.steps)


async def generate_report_text(provider: str, *, evidence: dict) -> ModelReply:
    """evidence 由调用方从本地归档中选取可提交的结果摘要。"""
    instructions = (
        "为期权研究员写一句简短中文业务解读，直接解释触发指标及方向的市场含义，"
        "或在证据不足时说明解释局限。完整量化事实由本地程序另行生成。"
        "只写这一句定性解读。省略数字、分位、日期、等级、来源、持仓、推理过程及写作要求。"
        "不推断交易意图、外部原因或未来走势。指标专名 RR25 可以原样保留。"
    )
    return await _complete(provider, instructions, {"证据摘要": evidence}, planning=False)


async def select_mode(provider: str, *, goal: str, descriptions: dict[str, str]) -> ModelReply:
    """自由文本入口只传技能索引；正文在选择后由执行器按需加载。"""
    return await _complete(
        provider, '从技能索引中选择最符合目标的一项。输出 JSON 对象 {"mode":"索引中的名称"}。'
        '需要综合市场分级、多个分析维度和报告时选 comprehensive。',
        {"目标": goal, "技能索引": descriptions}, planning=True,
    )
