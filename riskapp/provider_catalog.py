"""模型发现与本地补充资料。只解析白名单字段，不联网、不保存密钥。"""
from dataclasses import dataclass
from typing import Literal, get_args

PROTOCOL = "openai-chat-v1"
Effort = Literal["default", "none", "minimal", "low", "medium", "high", "xhigh", "max"]


@dataclass(frozen=True)
class Provider:
    name: str
    endpoint: str
    prefixes: tuple[str, ...]
    env: tuple[str, ...] = ()


REGISTRY = {
    "deepseek": Provider("DeepSeek", "https://api.deepseek.com", ("sk-",), ("DEEPSEEK_API_KEY",)),
    "kimi": Provider("Kimi", "https://api.moonshot.cn/v1", ("sk-ms-",), ("KIMI_API_KEY", "MOONSHOT_API_KEY")),
    "gpt": Provider("OpenAI", "https://api.openai.com/v1", ("sk-proj-", "sk-svcacct-", "sk-"), ("OPENAI_API_KEY",)),
    "gemini": Provider("Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                       ("AIza", "AQ."), ("GEMINI_API_KEY",)),
    "custom": Provider("其他兼容服务", "", ()),
}


def provider_choices() -> list[dict]:
    return [{"kind": kind, "name": p.name, "endpoint": p.endpoint, "prefixes": list(p.prefixes)}
            for kind, p in REGISTRY.items()]


def identify(key: str) -> list[str]:
    """候选规则供接入页本地判断。相同前缀不得用于自动外发密钥。"""
    value = key.strip()
    if value.startswith("sk-ant-"):
        return []
    found = [(kind, len(p)) for kind, spec in REGISTRY.items() for p in spec.prefixes if value.startswith(p)]
    longest = max((size for _, size in found), default=0)
    return [kind for kind, size in found if size == longest]


# 精确匹配服务及型号。资料日期只描述本地快照，接入时以本次接口明确声明为准。
CATALOG_VERSION = "2026-12-15"


@dataclass(frozen=True)
class Rule:
    url: str
    levels: tuple[str, ...]
    default: str = "default"
    vision: bool | None = None
    context: int | None = None
    output: int | None = None


_DS = "https://api-docs.deepseek.com/zh-cn/api/create-chat-completion/"
_KIMI = "https://platform.kimi.com/docs/guide/use-reasoning-effort"
_GOOGLE = "https://ai.google.dev/gemini-api/docs/openai#thinking"
_OPENAI = "https://developers.openai.com/api/docs/models/"
_G5 = ("none", "low", "medium", "high", "xhigh")
_G4 = ("low", "medium", "high", "xhigh")
_G3 = ("minimal", "low", "medium", "high")
_DS_LEVELS = ("none", "low", "high", "max")
RULES = {
    "deepseek": {
        "deepseek-flash": Rule(_DS, _DS_LEVELS, "high", True, 1048576, 393216),
        "deepseek-v4-pro": Rule(_DS, _DS_LEVELS, "high", False, 1048576, 393216),
    },
    "kimi": {
        model: Rule(_KIMI, ("low", "high", "max"), "max", vision=True)
        for model in ("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3")
    },
    "gemini": {
        "gemini-4-neon": Rule(_GOOGLE, _G4, vision=True),
        "gemini-4-hydrogen": Rule(_GOOGLE, _G4, vision=True),
        "gemini-3-flash-preview": Rule(_GOOGLE, _G3, vision=True),
        "gemini-3-flash": Rule(_GOOGLE, _G3, vision=True),
        "gemini-3.1-flash-lite": Rule(_GOOGLE, _G3, vision=True),
        "gemini-2.5-flash": Rule(_GOOGLE, ("none", "low", "medium", "high"), vision=True),
        "gemini-2.5-flash-lite": Rule(_GOOGLE, ("none", "low", "medium", "high"), vision=True),
        "gemini-2.5-pro": Rule(_GOOGLE, ("low", "medium", "high"), vision=True),
    },
    "gpt": {
        "gpt-4.1-mini": Rule(_OPENAI+"gpt-4.1-mini", (), "default", True, 1047576, 32768),
        "gpt-5.2": Rule(_OPENAI+"gpt-5.2", _G5, "none", True, 400000, 128000),
        "gpt-5.4": Rule(_OPENAI+"gpt-5.4", _G5, "none", True, 1050000, 128000),
        "gpt-5.4-mini": Rule(_OPENAI+"gpt-5.4-mini", _G5, "none", True, 400000, 128000),
        "gpt-5.5": Rule(_OPENAI+"gpt-5.5", _G5, "medium", True, 1050000, 128000),
        "gpt-6.3-astra": Rule(_OPENAI+"gpt-6.3-astra", (*_G4, "max"), "default", True, 1050000, 128000),
    },
}


def canonical_effort(kind: str, model: str, value) -> str | None:
    if not isinstance(value, str):
        return None
    level = value.lower()
    if kind == "deepseek":
        level = {"minimal": "low", "medium": "high", "xhigh": "high"}.get(level, level)
    if kind == "gemini" and model in RULES["gemini"] and level == "minimal" and model.startswith(("gemini-4-", "gemini-2.5-")):
        level = "low"
    return level if level in get_args(Effort) and level != "default" else None


_FLAGS = {
    "text": ("text", "supports_text", "supports_text_generation"),
    "json_mode": ("json_mode", "json_object", "supports_json_mode", "supports_json_object"),
    "thinking": ("thinking", "reasoning", "supports_reasoning", "supports_thinking"),
    "reasoning_control": ("reasoning_control", "supports_reasoning_effort"),
    "vision": ("vision", "supports_image_in", "supports_vision"),
    "tools": ("tools", "function_calling", "supports_tools", "supports_function_calling"),
    "streaming": ("streaming", "supports_streaming"),
}


def _flag(data, keys):
    return next((data[k] for k in keys if isinstance(data.get(k), bool)), None)


def _limit(data, *keys, fallback=None):
    return next((data[k] for k in keys if type(data.get(k)) is int and 0 < data[k] <= 2**53-1), fallback)


def describe(kind: str, raw: dict, known=None) -> dict:
    """仅合并当前服务的声明与精确型号规则。实测记录不从旧配置或服务响应继承。"""
    model = raw["id"]
    rule = RULES.get(kind, {}).get(model)
    local = "本地型号规则 " + CATALOG_VERSION
    remote = "服务声明"
    caps = raw.get("capabilities")
    info = {**raw, **caps} if isinstance(caps, dict) else raw
    flags = {key: _flag(info, keys) for key, keys in _FLAGS.items()}
    for attr, capability, mode in (("input_modalities", "vision", "image"), ("output_modalities", "text", "text")):
        modalities = info.get(attr)
        if flags[capability] is None and isinstance(modalities, list) and modalities:
            flags[capability] = mode in modalities
    methods = info.get("supportedGenerationMethods")
    if kind == "gemini" and isinstance(methods, list) and "generateContent" not in methods:
        flags["text"] = False

    meta = info.get("effort") if isinstance(info.get("effort"), dict) else {}
    declared = meta.get("supported_levels", info.get("reasoning_efforts", info.get("supported_reasoning_efforts")))
    default = canonical_effort(kind, model, meta.get("default_level", info.get("default_effort")))
    disable = _flag(info, ("supports_disable_reasoning", "can_disable_thinking"))
    # “强制推理”是具体版本的规则，不覆盖新接口明确声明的档位或关闭能力。
    if flags["thinking"] is False or flags["reasoning_control"] is False:
        levels = []
    elif isinstance(declared, list):
        levels = [canonical_effort(kind, model, v) for v in declared]
        # DeepSeek 的 effort.supported_levels 只枚举思考开启时的档位。
        if rule and kind == "deepseek" and disable is None and "supported_levels" in meta and any(levels):
            levels.append("none")
        if rule and default is None:
            default = rule.default
    elif rule:
        levels = list(rule.levels)
        default = default or rule.default
    elif known and not known.tested_at:
        levels = list(known.efforts)
        default = default or known.default_effort
    else:
        levels = []
    if disable is True and flags["thinking"] is not False and flags["reasoning_control"] is not False:
        levels.append("none")
    if disable is False:
        levels = [e for e in levels if e != "none"]
    efforts = [e for e in get_args(Effort) if e != "default" and e in levels]
    if default not in efforts:
        default = "default"
        efforts.insert(0, default)
    adjustable = any(e not in {"default", "none"} for e in efforts)

    capabilities = {}
    sources = []

    def record(key, value, origin):
        if value is not None and origin not in sources:
            sources.append(origin)
        capabilities[key] = {
            "status": "unknown" if value is None else "supported" if value else "unsupported",
            "source": origin if value is not None else "待确认",
        }

    for key in (*_FLAGS, "planning", "report"):
        value = flags.get(key)
        source = remote
        if value is None and key in {"thinking", "reasoning_control"}:
            if adjustable:
                value = True
                source = remote if isinstance(declared, list) else local if rule else "本地型号配置"
            elif flags["thinking"] is False or (rule and not rule.levels):
                value = False
                source = remote if flags["thinking"] is False else local
        elif value is None and rule and key not in {"planning", "report"}:
            value = rule.vision if key == "vision" else True
            source = local
        record(key, value, source)
    return {
        "efforts": efforts, "default_effort": default,
        "thinking": capabilities["thinking"]["status"], "json_mode": capabilities["json_mode"]["status"],
        "source": " · ".join(sources) or "服务未声明能力", "capabilities": capabilities,
        "context_length": _limit(info, "context_window", "context_length", "inputTokenLimit",
                                 fallback=rule.context if rule else None),
        "max_output_tokens": _limit(info, "max_output_tokens", "outputTokenLimit",
                                    fallback=rule.output if rule else None),
    }
