"""通过 OpenAI Agents SDK 使用官方模型接口，返回可校验的计划与报告说明。"""

import json
import os
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

import httpx
import yaml
from agents import Agent, ModelSettings, OpenAIChatCompletionsModel, RunConfig, Runner
from dotenv import dotenv_values
from jsonschema import Draft202012Validator, FormatChecker
from openai import APIConnectionError, APIStatusError, AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator


ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = ROOT / "config" / "models.yaml"
PROVIDERS = {
    "deepseek": ("https://api.deepseek.com", ("DEEPSEEK_API_KEY",)),
    "kimi": ("https://api.moonshot.cn/v1", ("KIMI_API_KEY", "MOONSHOT_API_KEY")),
    "gpt": ("https://api.openai.com/v1", ("OPENAI_API_KEY",)),
}


class ModelAccessError(RuntimeError):
    """可显示给用户的配置或厂商请求错误，排除原始请求与凭证。"""


class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-z0-9][a-zA-Z0-9._-]{0,99}$")
    name: str = Field(min_length=1)
    efforts: list[Literal["default", "none", "low", "high", "max"]]
    default_effort: str
    enabled: bool = True

    @model_validator(mode="after")
    def check_efforts(self):
        if self.default_effort not in self.efforts or len(set(self.efforts)) != len(self.efforts):
            raise ValueError("模型默认档位或可选档位无效")
        return self


class ProviderSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1)
    default: str
    models: list[ModelSpec]
    enabled: bool = True

    @model_validator(mode="after")
    def check_models(self):
        if len({m.id for m in self.models}) != len(self.models):
            raise ValueError("模型标识重复")
        if self.enabled and self.default not in {m.id for m in self.models if m.enabled}:
            raise ValueError("默认模型不可用")
        return self


def _specs() -> dict[str, ProviderSpec]:
    try:
        config = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict) or not config.keys() <= PROVIDERS.keys():
            raise ValueError("模型厂商列表无效")
        result = {k: ProviderSpec.model_validate(v) for k,v in config.items()}
        for provider, spec in result.items():
            for item in spec.models:
                if provider == "kimi" and "none" in item.efforts:
                    raise ValueError("Kimi K3 系列不支持关闭思考")
                if provider != "gpt" and "default" in item.efforts:
                    raise ValueError("请声明原生推理档位")
        return result
    except (OSError, ValueError, yaml.YAMLError):
        raise ModelAccessError("请核对 config/models.yaml 中的模型及档位配置。") from None


def resolve_selection(provider: str, model: str | None = None,
                      reasoning_effort: str | None = None) -> dict[str, str]:
    """仅在未指定模型或档位时使用默认设置。已指定但无效的组合必须拒绝。"""
    spec = _specs().get(provider)
    if not spec or not spec.enabled:
        raise ModelAccessError("模型厂商不存在或未启用。")
    selected = spec.default if model is None else model
    item = next((m for m in spec.models if m.id == selected and m.enabled), None)
    if item is None:
        raise ModelAccessError("所选厂商没有启用该模型，请重选。")
    effort = item.default_effort if reasoning_effort is None else reasoning_effort
    if effort not in item.efforts:
        raise ModelAccessError("模型不支持所选推理档位，请重选。")
    return {"provider": provider, "model": item.id, "reasoning_effort": effort}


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
    actual_model: str | None = None
    reasoning_effort: str | None = None
    reasoning_tokens: int | None = None
    latency_ms: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    text: str


class PlanRun(ModelReply):
    steps: list[PlanStep]


def _key(provider: str) -> str | None:
    if provider not in PROVIDERS:
        raise ModelAccessError("未知模型厂商。")
    key_names = PROVIDERS[provider][1]
    local = dotenv_values(ROOT / ".env", encoding="utf-8-sig", interpolate=False)

    for source in (os.environ, local):
        for name in key_names:
            if value := (source.get(name) or "").strip():
                return value
    return None


def provider_status(provider: str) -> dict[str, Any]:
    spec = _specs().get(provider)
    if provider not in PROVIDERS:
        raise ModelAccessError("未知模型厂商。")
    return {"provider": provider, "configured": bool(spec and spec.enabled and _key(provider)),
            "model": spec.default if spec else None, "endpoint": PROVIDERS[provider][0]}


def provider_catalog() -> list[dict]:
    """向网页只返回已配置的厂商及其启用的模型，不请求云端服务。"""
    return [{"provider": name, "name": spec.name, "configured": True, "model": spec.default,
             "models": [m.model_dump(exclude={"enabled"}) for m in spec.models if m.enabled]}
            for name, spec in _specs().items() if spec.enabled and _key(name)]


async def _complete(provider: str, instructions: str, payload: dict, *, planning: bool,
                    model: str | None = None, reasoning_effort: str | None = None) -> ModelReply:
    selection = resolve_selection(provider, model, reasoning_effort)
    model = selection["model"]
    effort = selection["reasoning_effort"]
    endpoint, key = PROVIDERS[provider][0], _key(provider)
    if not key:
        raise ModelAccessError(f"{provider} 缺少 API Key。")
    extra = {}
    # 两家均使用顶层原生档位。DeepSeek 显式 thinking 会覆盖选档，K3 不支持该字段。
    if effort != "default":
        extra["reasoning_effort"] = effort
    if planning:
        extra["response_format"] = {"type": "json_object"}
    settings = ModelSettings(preserve_raw_usage=True, extra_body=extra)
    actual_model = None

    async def observe_model(response: httpx.Response):
        # SDK 的 ModelResponse 只保留用量。仅取本次非流式响应中可核对的模型标识。
        nonlocal actual_model
        if response.is_success:
            await response.aread()
            try:
                data = response.json()
            except ValueError:
                return
            if isinstance(data, dict) and isinstance(data.get("model"), str):
                actual_model = data["model"] or None

    timeout = 180.0 if effort in {"high", "max"} else 90.0
    try:
        http = httpx.AsyncClient(event_hooks={"response": [observe_model]}, timeout=timeout)
        async with AsyncOpenAI(base_url=endpoint, api_key=key, timeout=timeout,
                               max_retries=0, http_client=http) as client:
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
    return ModelReply(**selection, actual_model=actual_model, latency_ms=elapsed, text=result.final_output,
                      reasoning_tokens=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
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
                        required_tools=(), model=None, reasoning_effort=None) -> PlanRun:
    instructions = (
        '你为本地期权分析应用制定有序工具计划。只输出一个 JSON 对象，形如 '
        '{"steps":[{"tool":"目录中的名字","arguments":{},"run_if":"always"}]}。'
        '仅使用给定目录及其业务参数，根据已加载技能安排执行顺序，覆盖必要工具。'
        '只在参数定义要求时填写标的或日期。任务编号、结果引用和上一步产物由本地执行器提供。'
        '引入案例检索时排在风险计算之后，并设 run_if 为 on_alert，其他工具统一用 always。'
    )
    payload = {"目标": goal, "技能说明": skills, "目录": catalog, "必要工具": list(required_tools)}
    reply = await _complete(provider, instructions, payload, planning=True,
                            model=model, reasoning_effort=reasoning_effort)
    plan = validate_plan(reply.text, catalog, required_tools)
    return PlanRun(**reply.model_dump(), steps=plan.steps)


async def generate_report_text(provider: str, *, evidence: dict, model=None, reasoning_effort=None) -> ModelReply:
    """evidence 由调用方从本地归档中选取可提交的结果摘要。"""
    instructions = (
        "为期权研究员写一句简短中文业务解读，直接解释触发指标及方向的市场含义，"
        "或在证据不足时说明解释局限。完整量化事实由本地程序另行生成。"
        "只写这一句定性解读。省略数字、分位、日期、等级、来源、持仓、推理过程及写作要求。"
        "不推断交易意图、外部原因或未来走势。指标专名 RR25 可以原样保留。"
    )
    return await _complete(provider, instructions, {"证据摘要": evidence}, planning=False,
                           model=model, reasoning_effort=reasoning_effort)


async def select_mode(provider: str, *, goal: str, descriptions: dict[str, str],
                      model=None, reasoning_effort=None) -> ModelReply:
    """自由文本入口只传技能索引；正文在选择后由执行器按需加载。"""
    if "case_review" in descriptions and "report" not in descriptions:
        instructions = (
            '为综合分析识别用户明确关心的一个或多个业务方向。只输出 JSON 对象 {"skills":["索引中的名称"]}。'
            '从技能索引中选择，多个方向一并列出。标准合约的市场分布用 greeks，模拟组合与头寸用 portfolio。'
            '询问类似历史事件用 case_review。综合分析或仅要报告时只选 comprehensive。'
        )
    else:
        instructions = (
            '选择最符合任务的一项。只输出 JSON 对象 {"mode":"索引中的名称"}。'
            '仅选给定索引中的一个键，多个问题或综合风险评估选 comprehensive。'
        )
    return await _complete(
        provider, instructions,
        {"目标": goal, "技能索引": descriptions}, planning=True,
        model=model, reasoning_effort=reasoning_effort,
    )
