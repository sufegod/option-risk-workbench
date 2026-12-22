"""通过 OpenAI Agents SDK 使用官方与兼容模型接口，返回可校验的计划与报告说明。"""

from riskapp import paths
import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

import httpx
import yaml
from agents import Agent, ModelSettings, OpenAIChatCompletionsModel, RunConfig, Runner
from dotenv import dotenv_values
from jsonschema import Draft202012Validator, FormatChecker
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

from riskapp.integrations.models import providers as catalog_rules
from riskapp.integrations.models.providers import Effort

ROOT = paths.ROOT
CONFIG_FILE = ROOT / "config" / "models.yaml"
ACCESS_FILE = ROOT / "var" / "model_access.json"
PROVIDERS = {k: (v.endpoint, v.env) for k, v in catalog_rules.REGISTRY.items() if v.endpoint}
LOCAL_PROVIDER = re.compile(r"local_[0-9a-f]{16}")
MODEL_ID = r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,199}$"


class ModelAccessError(RuntimeError):
    """可显示给用户的配置或厂商请求错误，排除原始请求与凭证。"""

    def __init__(self, message, *, status_code=None, effort_rejected=False):
        super().__init__(message)
        self.status_code = status_code
        self.effort_rejected = effort_rejected


class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=MODEL_ID)
    name: str = Field(min_length=1)
    efforts: list[Effort]
    default_effort: str
    enabled: bool = True
    capabilities: dict[str, dict[str, str]] = Field(default_factory=dict)
    context_length: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    source: str = ""
    tested_at: str = ""
    checks: dict[str, str] = Field(default_factory=dict)
    effort_status: str = ""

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


def _base_specs() -> dict[str, ProviderSpec]:
    try:
        config = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict) or not config.keys() <= PROVIDERS.keys():
            raise ValueError("模型厂商列表无效")
        result = {k: ProviderSpec.model_validate(v) for k,v in config.items()}
        for provider, spec in result.items():
            for item in spec.models:
                if provider == "kimi" and "none" in item.efforts:
                    raise ValueError("Kimi K3 系列不支持关闭思考")
                if provider in {"deepseek", "kimi"} and "default" in item.efforts:
                    raise ValueError("请声明原生推理档位")
        return result
    except (OSError, ValueError, yaml.YAMLError):
        raise ModelAccessError("请核对 config/models.yaml 中的模型及档位配置。") from None


class SavedModels(BaseModel):
    """内置厂商允许追加型号及保存双测结果。新账户独立保存，不允许重定向内置凭据。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["kimi", "deepseek", "gpt", "gemini", "custom"]
    models: list[ModelSpec] = Field(min_length=1)
    name: str = ""
    endpoint: str = ""
    secret: str = Field(default="", repr=False)


@dataclass(frozen=True)
class ModelTarget:
    kind: str
    endpoint: str
    key: str = field(repr=False)
    use_openai_scope: bool = field(default=False, compare=False)


def _probe_signature(kind: str, endpoint: str, model: str) -> str:
    identity = (catalog_rules.PROTOCOL, kind, endpoint, model)
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def check_binding(target: ModelTarget, model: str) -> str:
    """双测回执只绑定服务与型号，不包含密钥或其摘要。"""
    return _probe_signature(target.kind, target.endpoint, model)


# 仅在无法替换配置且无法创建失效标记时，额外在当前进程内阻断。
_changed_versions: set[Path] = set()


def _stale_marker(provider: str, item: ModelSpec) -> Path:
    from riskapp.integrations.models import storage as model_store
    identity = (provider, item.id, item.tested_at, item.checks)
    sig = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    location = model_store.directory() / "models_state.json" if model_store.active() else ACCESS_FILE
    return location.with_name(f"{location.name}.{sig}.stale")


def _stale_spec(item: ModelSpec) -> ModelSpec:
    return item.model_copy(update={"tested_at": "", "checks": {"state": "stale"}, "effort_status": "untested",
                                   "capabilities": {}, "source": "", "context_length": None, "max_output_tokens": None,
                                   "efforts": ["default"], "default_effort": "default"})


def _checked_spec(provider: str, record: SavedModels, item: ModelSpec) -> ModelSpec:
    if not item.tested_at and not item.checks:
        return item  # 兼容早期未记录双测的型号。
    checks = item.checks
    marker = _stale_marker(provider, item)
    if (item.tested_at and checks.get("planning") == checks.get("report") == "passed"
            and checks.get("protocol") == catalog_rules.PROTOCOL
            and checks.get("binding") == _probe_signature(record.kind, _endpoint(record), item.id)
            and marker not in _changed_versions and not marker.exists()):
        return item
    return _stale_spec(item)


def _binding(provider: str, kind: str, endpoint: str) -> bytes:
    # 将本机账户密文与实际服务绑定。篡改兼容地址或将密文复制至另一厂商均不能解密。
    return f"{provider}\n{kind}\n{endpoint}".encode()


def protect_key(provider: str, target: ModelTarget, *, version="") -> str:
    if os.name != "nt":
        # 非 Windows 依靠 mkstemp 创建的仅限文件所有者读写的本地文件。
        return "local:" + target.key
    try:
        import win32crypt
        entropy = _binding(provider, target.kind, target.endpoint) + version.encode()
        data = win32crypt.CryptProtectData(target.key.encode(), None, entropy, None, None, 1)
        return "dpapi:" + base64.b64encode(data).decode("ascii")
    except Exception:
        raise ModelAccessError("当前 Windows 用户无法加密保存密钥。") from None


def _unprotect_key(provider: str, record, *, secret=None, version="") -> str:
    value = record.secret if secret is None else secret
    if os.name == "nt" and value.startswith("dpapi:"):
        try:
            import win32crypt
            raw = base64.b64decode(value[6:], validate=True)
            endpoint = record.endpoint or PROVIDERS[record.kind][0]
            entropy = _binding(provider, record.kind, endpoint) + version.encode()
            return win32crypt.CryptUnprotectData(raw, entropy, None, None, 1)[1].decode()
        except Exception:
            pass
    if os.name != "nt" and value.startswith("local:"):
        return value[6:]
    raise ModelAccessError("请使用原本机账户读取已添加的模型。")


def custom_endpoint(value: str) -> str:
    """仅接受 HTTPS 基地址，DNS 和实际连接地址在每次请求前一起校验。"""
    try:
        if not re.fullmatch(r"https://[a-zA-Z0-9.\[\]:-]+(?:/[a-zA-Z0-9._~/-]*)?", value):
            raise ValueError
        url = httpx.URL(value)
        if (not url.host or (url.port is not None and not 1 <= url.port <= 65535)
                or ".." in value.split("/") or "." in value.split("/")
                or url.host.rstrip(".").lower().split(".")[-1] in {"localhost", "local", "internal"}):
            raise ValueError
        try:
            literal = ipaddress.ip_address(url.host)
        except ValueError:
            literal = None
        if literal and not _public_ip(str(literal)):
            raise ValueError
        return str(url).rstrip("/")
    except (ValueError, httpx.InvalidURL):
        raise ModelAccessError("请填写公网 HTTPS 服务基地址，不含账号、查询参数或片段。") from None


def saved_models() -> dict[str, SavedModels]:
    try:
        raw = json.loads(ACCESS_FILE.read_bytes())
        if not isinstance(raw, dict):
            raise ValueError
        records = {}
        for provider, data in raw.items():
            item = SavedModels.model_validate(data)
            if (len({m.id for m in item.models}) != len(item.models)
                    or any(not m.enabled for m in item.models)):
                raise ValueError
            if provider in PROVIDERS:
                if item.kind != provider or item.secret or item.endpoint or item.name:
                    raise ValueError
            elif not (LOCAL_PROVIDER.fullmatch(provider) and item.name and item.secret):
                raise ValueError
            elif item.kind == "custom":
                custom_endpoint(item.endpoint)
            elif item.endpoint:
                raise ValueError
            records[provider] = item
        return records
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, ModelAccessError):
        raise ModelAccessError("无法读取本机新增模型配置，请检查 var/model_access.json。") from None


@contextmanager
def model_update():
    """同步和撤销共用跨进程互斥，覆盖完整的本地读改写，网络请求不持锁。"""
    with ExitStack() as stack:
        try:
            ACCESS_FILE.parent.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                import win32event
                name = hashlib.sha256(os.path.normcase(str(ACCESS_FILE.resolve())).encode()).hexdigest()
                mutex = win32event.CreateMutex(None, False, "Local\\riskapp-model-" + name)
                stack.callback(mutex.Close)
                code = win32event.WaitForSingleObject(mutex, 5000)
                if code not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
                    raise TimeoutError
                stack.callback(win32event.ReleaseMutex, mutex)
            else:
                import fcntl
                fd = os.open(ACCESS_FILE.parent, os.O_RDONLY)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX)
        except Exception:
            raise ModelAccessError("暂时无法锁定本机模型配置，请稍后重试。") from None
        yield


def save_models(records: dict[str, SavedModels]) -> None:
    """同目录写入和原子替换，失败时保留整个旧版本。"""
    raw = {k: v.model_dump(exclude_defaults=True) for k, v in records.items()}
    try:
        ACCESS_FILE.parent.mkdir(parents=True, exist_ok=True)
        out = tempfile.NamedTemporaryFile(dir=ACCESS_FILE.parent, delete=False)
        tmp = Path(out.name)
        try:
            with out:
                out.write(json.dumps(raw, ensure_ascii=False, indent=2).encode())
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, ACCESS_FILE)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        raise ModelAccessError("无法写入本机新增模型配置，请检查 var 目录权限。") from None


def _invalidate_model(provider: str, item: ModelSpec) -> None:
    """只撤销发起请求时的那份双测回执，避免晚到的旧响应覆盖其他型号或刚同步的版本。"""
    from riskapp.integrations.models import storage as model_store
    try:
        if model_store.active():
            model_store.invalidate(provider, item)
            return
        with model_update():
            records = saved_models()
            account = records.get(provider)
            if account and item in account.models:
                account.models[account.models.index(item)] = _stale_spec(item)
                save_models(records)
    except ModelAccessError:
        # 配置文件被临时占用时，另用仅绑定旧回执的空标记跨重启阻断，无需保存凭据。
        marker = _stale_marker(provider, item)
        try:
            marker.touch()
        except OSError:
            _changed_versions.add(marker)
            raise ModelAccessError("实际型号已变化，无法保存失效记录。当前进程已禁用该型号，请修复配置目录权限并重新测试。") from None
        raise ModelAccessError("实际型号已变化，已单独保存失效标记。请检查配置写入权限并重新测试。") from None


def _specs() -> dict[str, ProviderSpec]:
    from riskapp.integrations.models import storage as model_store
    if model_store.active():
        return model_store.as_specs(model_store.read())
    result = _base_specs()
    for provider, item in saved_models().items():
        current = [_checked_spec(provider, item, m) for m in item.models]
        if provider in PROVIDERS:
            if spec := result.get(provider):
                # 内置开关仍由 YAML 决定，只有用户确认更新且双测通过的记录可更新同名型号。
                updated = {m.id: m for m in current if m.checks}
                existing = {m.id for m in spec.models}
                spec.models = [updated.get(m.id, m) if m.enabled else m for m in spec.models]
                spec.models.extend(m for m in current if m.id not in existing)
        else:
            result[provider] = ProviderSpec(
                name=item.name, default=current[0].id, models=current
            )
    return result


def _selection(provider: str, model: str | None, reasoning_effort: str | None) -> tuple[ModelSpec, dict[str, str]]:
    """仅在未指定模型或档位时使用默认设置。已指定但无效的组合必须拒绝。"""
    from riskapp.integrations.models import storage as model_store
    if model_store.active():
        return model_store.selection(model_store.read(), provider, model, reasoning_effort)
    spec = _specs().get(provider)
    if not spec or not spec.enabled:
        raise ModelAccessError("模型厂商不存在或未启用。")
    selected = spec.default if model is None else model
    item = next((m for m in spec.models if m.id == selected and m.enabled), None)
    if item is None:
        raise ModelAccessError("所选厂商没有启用该模型，请重选。")
    if item.checks.get("state") == "stale":
        raise ModelAccessError("模型版本、服务地址或协议与测试记录不符，请在模型管理中重新测试并同步。")
    effort = item.default_effort if reasoning_effort is None else reasoning_effort
    if effort not in item.efforts:
        raise ModelAccessError("模型不支持所选推理档位，请重选。")
    return item, {"provider": provider, "model": item.id, "reasoning_effort": effort}


def resolve_selection(provider: str, model: str | None = None,
                      reasoning_effort: str | None = None) -> dict[str, str]:
    return _selection(provider, model, reasoning_effort)[1]


def selection_names(provider: str, model: str) -> dict[str, str]:
    """保存本次任务的名称，不随用户后续改名或移除而改变。"""
    try:
        spec = _specs().get(provider)
        if spec:
            return {"provider_name": spec.name, "model_name": next(
                (m.name for m in spec.models if m.id == model), model)}
    except ModelAccessError:
        pass
    return {"provider_name": provider, "model_name": model}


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
    actual_effort: Effort | None = None
    reasoning_effort: str | None = None
    reasoning_tokens: int | None = None
    latency_ms: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    text: str


class PlanRun(ModelReply):
    steps: list[PlanStep]


def _saved_account(provider: str) -> SavedModels:
    if not (record := saved_models().get(provider)):
        raise ModelAccessError("未知模型厂商。")
    return record


def _key(provider: str) -> str | None:
    from riskapp.integrations.models import storage as model_store
    if model_store.active():
        return model_store.read().credential(provider)
    if provider not in PROVIDERS:
        record = _saved_account(provider)
        try:
            return _unprotect_key(provider, record)
        except ModelAccessError:
            # 本地配置复制到另一台电脑时，单个不可解密账户不影响其余可用服务。
            return None
    key_names = PROVIDERS[provider][1]
    local = dotenv_values(ROOT / ".env", encoding="utf-8-sig", interpolate=False)

    for source in (os.environ, local):
        for name in key_names:
            if value := (source.get(name) or "").strip():
                return value
    return None


def _endpoint(record: SavedModels) -> str:
    return custom_endpoint(record.endpoint) if record.kind == "custom" else PROVIDERS[record.kind][0]


def model_target(provider: str) -> ModelTarget:
    from riskapp.integrations.models import storage as model_store
    if model_store.active():
        return model_store.read().target(provider)
    if provider not in PROVIDERS:
        # 请求地址和解密凭据须来自同一份记录，不能在两次读取之间切换配置。
        record = _saved_account(provider)
        return ModelTarget(record.kind, _endpoint(record), _unprotect_key(provider, record))
    key = _key(provider)
    if not key:
        raise ModelAccessError("所选厂商尚未配置 API Key。")
    return ModelTarget(provider, PROVIDERS[provider][0], key, use_openai_scope=provider == "gpt")


def provider_status(provider: str) -> dict[str, Any]:
    from riskapp.integrations.models import storage as model_store
    if model_store.active():
        snap = model_store.read()
        a = snap.state.accounts.get(provider)
        row = next((r for r in model_store.catalog(snap, management=False) if r["provider"] == provider), {})
        return {"provider": provider, "configured": bool(row), "model": row.get("model"),
                "endpoint": a.url if a else ""}
    spec = _specs().get(provider)
    endpoint = PROVIDERS[provider][0] if provider in PROVIDERS else _endpoint(_saved_account(provider))
    return {"provider": provider, "configured": bool(spec and spec.enabled and _key(provider)),
            "model": spec.default if spec else None, "endpoint": endpoint}


def provider_catalog() -> list[dict]:
    """向网页只返回已配置的厂商及其启用的模型，不请求云端服务。"""
    from riskapp.integrations.models import storage as model_store
    if model_store.active():
        return model_store.catalog(model_store.read(), management=False)
    result = []
    for name, spec in _specs().items():
        if not spec.enabled or not _key(name):
            continue
        if name in PROVIDERS:
            kind, url = name, PROVIDERS[name][0]
        else:
            account = _saved_account(name)
            kind, url = account.kind, _endpoint(account)
        choices = []
        for item in spec.models:
            if not item.enabled:
                continue
            view = item.model_dump(exclude={"enabled"})
            if not item.capabilities:
                # 内置配置和 M16 前添加的账户没有测试回执，避免伪造实测状态。
                details = catalog_rules.describe(kind, {"id": item.id}, item)
                for attr in ("capabilities", "context_length", "max_output_tokens", "source"):
                    view[attr] = details[attr]
            choices.append(view)
        result.append({"provider": name, "name": spec.name, "configured": True, "model": spec.default,
                       "kind": kind, "domain": httpx.URL(url).host, "protocol": catalog_rules.PROTOCOL,
                       "models": choices})
    return result


def _public_ip(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if address.version == 6:
        if address.ipv4_mapped:
            address = address.ipv4_mapped
        elif address.sixtofour or address.teredo or address.is_site_local:
            return False
    return address.is_global and not (address.is_multicast or address.is_reserved)


async def _pin_address(request: httpx.Request) -> None:
    """保留原 Host 与 TLS 证书校验名，实际只连接本次已核验的数字 IP。"""
    host = request.url.raw_host.decode("ascii")
    try:
        async with asyncio.timeout(8):
            records = await asyncio.get_running_loop().getaddrinfo(
                host, request.url.port or 443, type=socket.SOCK_STREAM
            )
        ips = [record[4][0] for record in records]
        if not ips or not all(_public_ip(ip) for ip in ips):
            raise ValueError
    except (OSError, ValueError, TimeoutError):
        raise ModelAccessError("自定义服务地址必须能解析为公网 IP。") from None
    request.extensions["sni_hostname"] = host
    request.url = request.url.copy_with(host=next((ip for ip in ips if ":" not in ip), ips[0]))


def _effort_error(data) -> bool:
    """只识别明确指向推理参数的错误，不把鉴权、限流或其他参数错误归因于档位。"""
    if not isinstance(data, dict):
        return False
    error = data.get("error", data)
    if isinstance(error, dict) and error.get("param") in ("reasoning_effort", "reasoning.effort"):
        return True
    message = error.get("message") if isinstance(error, dict) else error
    if not isinstance(message, str):
        return False
    message = message.lower()
    return ("reasoning_effort" in message or "reasoning.effort" in message) and any(
        word in message for word in ("not support", "unsupported", "invalid", "not allowed", "unknown parameter",
                                     "不支持", "无效", "不允许"))


class _CompatibleTransport(httpx.AsyncHTTPTransport):
    """兼容接口限制缓冲区，错误响应不转交原文或跳转地址。"""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.headers["accept-encoding"] = "identity"
        response = await super().handle_async_request(request)
        try:
            if not response.is_success:
                if response.status_code in (400, 422):
                    # 错误原文不交给 SDK，仅保留推理参数明确被拒的标记。
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > 32768:
                            break
                        raw.extend(chunk)
                    try:
                        if _effort_error(json.loads(raw)):
                            return httpx.Response(response.status_code, json={"error": {"param": "reasoning_effort"}})
                    except (ValueError, RecursionError):
                        pass
                return httpx.Response(response.status_code, json={"error": "API request failed"})
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 8 * 1024 * 1024:
                    raise ModelAccessError("兼容接口响应超出可处理的大小。")
                body.extend(chunk)
            return httpx.Response(response.status_code, content=bytes(body),
                                  headers={"Content-Type": "application/json"})
        finally:
            await response.aclose()


def model_http(target: ModelTarget, timeout: float, observe=None) -> httpx.AsyncClient:
    async def prepare(request: httpx.Request):
        if request.url.netloc != httpx.URL(target.endpoint).netloc or request.url.scheme != "https":
            raise ModelAccessError("请求地址与已确认的服务地址不符。")
        # 只有原有 OpenAI 环境账户可继承 SDK 自带的组织与项目。新账户和兼容目标均隔离。
        if not target.use_openai_scope:
            for key in list(request.headers):
                if key not in {"accept", "accept-encoding", "content-type", "content-length",
                               "user-agent", "host", "authorization", "connection"}:
                    del request.headers[key]
        if target.kind == "gemini" and request.method == "GET" and request.url.path == "/v1beta/models":
            request.headers.pop("authorization", None)
            request.headers["x-goog-api-key"] = target.key
        else:
            request.headers["authorization"] = "Bearer " + target.key
        request.headers["host"] = request.url.netloc.decode("ascii")
        if target.kind == "custom":
            await _pin_address(request)

    hooks = {"request": [prepare], "response": [observe] if observe else []}
    transport = _CompatibleTransport(trust_env=False) if target.kind == "custom" else None
    return httpx.AsyncClient(event_hooks=hooks, timeout=timeout, follow_redirects=False,
                             trust_env=target.kind != "custom", transport=transport)


async def _complete(provider: str, instructions: str, payload: dict, *, planning: bool,
                    model: str | None = None, reasoning_effort: str | None = None) -> ModelReply:
    from riskapp.integrations.models import storage as model_store
    snap = model_store.read() if model_store.active() else None
    if snap:
        item, selection = model_store.selection(snap, provider, model, reasoning_effort)
        target = snap.target(provider)
    else:
        item, selection = _selection(provider, model, reasoning_effort)
        target = model_target(provider)
    if item.tested_at and item.checks["binding"] != check_binding(target, item.id):
        raise ModelAccessError("模型服务与测试记录不符，请重新测试。")
    try:
        reply = await _run_model(target, selection, instructions, payload, planning=planning)
    except ModelAccessError as exc:
        if snap and exc.status_code == 401:
            model_store.reject_key(provider, snap.state.accounts[provider].key_version)
            raise ModelAccessError("模型账户鉴权失败，请在模型管理中重新绑定密钥。", status_code=401) from None
        raise
    expected = item.checks.get("actual_model")
    if expected and reply.actual_model and reply.actual_model != expected:
        _invalidate_model(provider, item)
        raise ModelAccessError("服务返回的实际型号已发生变化，请在模型管理中重新测试并同步。")
    return reply


async def _run_model(target: ModelTarget, selection: dict[str, str], instructions: str, payload: dict,
                     *, planning: bool, probe: bool = False) -> ModelReply:
    provider = selection["provider"]
    model = selection["model"]
    effort = selection["reasoning_effort"]
    endpoint, key = target.endpoint, target.key
    extra = {}
    if probe:
        # Kimi 思考和正文共用限额。按官方建议为 K3 系列保留足够的推理空间。
        extra["max_completion_tokens" if target.kind == "gpt" else "max_tokens"] = (
            16000 if target.kind == "kimi" and model.startswith("kimi-k3") else 2048
        )
    # default 始终省略参数，none 表示该协议允许用户显式关闭思考。
    if effort != "default":
        extra["reasoning_effort"] = effort
    if planning or probe or payload.get("格式") == "reading-v1":
        extra["response_format"] = {"type": "json_object"}
    # Kimi 的长解读在等待完整响应时可能断开。只切换传输方式，不改变用户选择的模型或档位。
    streamed = target.kind == "kimi" and payload.get("格式") == "reading-v1" and not probe
    settings = ModelSettings(preserve_raw_usage=True, extra_body=extra,include_usage=True if streamed else None)
    actual_model = None
    actual_effort = None
    finished = False

    def capture_receipt(data):
        nonlocal actual_model, actual_effort
        if isinstance(data.get("model"), str) and data["model"]:
            actual_model = data["model"]
        # 不把请求回显、推理 Token 或响应成功当成具体档位已生效的证据。
        for attr in ("effective_reasoning_effort", "actual_reasoning_effort", "actual_effort"):
            if value := catalog_rules.canonical_effort(target.kind, model, data.get(attr)):
                actual_effort = value
                break

    async def observe_model(response: httpx.Response):
        # HTTP 层持续接收数据，SDK 用缓冲的原始响应解码。只提取响应型号及完整结束标志。
        nonlocal finished
        body = await response.aread()
        if target.kind == "custom" and key.encode() in body:
            raise ModelAccessError("模型响应包含敏感内容，已阻止处理。")
        if response.is_success:
            if streamed:
                for line in response.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    data=line[5:].strip()
                    if not data or data=="[DONE]":
                        continue
                    try:
                        part=json.loads(data)
                    except ValueError:
                        continue
                    if not isinstance(part,dict):
                        continue
                    capture_receipt(part)
                    for choice in part.get("choices") or []:
                        if choice.get("finish_reason")=="stop":
                            finished=True
                return
            try:
                data = response.json()
            except ValueError:
                return
            if isinstance(data, dict):
                capture_receipt(data)
                if any(isinstance(c, dict) and c.get("finish_reason") == "length"
                       for c in data.get("choices") or []):
                    raise ModelAccessError("生成达到输出上限，响应被截断。")

    timeout = 180.0 if effort in {"high", "xhigh", "max"} else 90.0
    try:
        http = model_http(target, timeout, observe_model)
        async with AsyncOpenAI(base_url=endpoint, api_key=key, timeout=timeout,
                               max_retries=0, http_client=http) as client:
            agent = Agent(name="Planner" if planning else "Report", instructions=instructions,
                          model=OpenAIChatCompletionsModel(model, client), model_settings=settings)
            start = perf_counter()
            cfg = RunConfig(tracing_disabled=True,trace_include_sensitive_data=False)
            prompt = json.dumps(payload, ensure_ascii=False)
            if streamed:
                async with asyncio.timeout(300):
                    result=Runner.run_streamed(agent,prompt,max_turns=1,run_config=cfg)
                    async for _ in result.stream_events():
                        pass
                if not finished:
                    raise ModelAccessError("报告解读响应不完整。")
            else:
                result = await Runner.run(agent, prompt, max_turns=1, run_config=cfg)
            elapsed = round((perf_counter() - start) * 1000)
    except APIStatusError as exc:
        rejected = effort != "default" and exc.status_code in (400, 422) and _effort_error(exc.body)
        raise ModelAccessError(f"{provider} API 返回 HTTP {exc.status_code}。",status_code=exc.status_code,
                               effort_rejected=rejected) from None
    except (APITimeoutError,httpx.TimeoutException,TimeoutError):
        raise ModelAccessError(f"{provider} API 请求超时。") from None
    except (APIConnectionError,httpx.TransportError) as exc:
        if isinstance(exc.__cause__, ModelAccessError):
            raise ModelAccessError(str(exc.__cause__)) from None
        raise ModelAccessError(f"{provider} API 连接中断。") from None
    except ModelAccessError:
        raise
    except Exception:
        raise ModelAccessError("模型响应无法按对话接口解析。") from None
    if not isinstance(result.final_output, str) or not result.final_output.strip():
        raise ModelAccessError(f"{provider} 返回了空内容。")
    if key in result.final_output or key in (actual_model or ""):
        raise ModelAccessError("模型响应包含敏感内容，已阻止处理。")
    try:
        usage = result.raw_responses[-1].raw_usage or {}
        return ModelReply(**selection, actual_model=actual_model, actual_effort=actual_effort,
                          latency_ms=elapsed, text=result.final_output,
                          reasoning_tokens=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                          input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                          total_tokens=usage.get("total_tokens"))
    except (ValueError, AttributeError, TypeError, IndexError):
        raise ModelAccessError("模型返回的用量格式不兼容。") from None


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


def _plan_prompt(goal: str, catalog: list[dict], skills: str, required_tools):
    instructions = (
        '你为本地期权分析应用制定有序工具计划。只输出一个 JSON 对象，形如 '
        '{"steps":[{"tool":"目录中的名字","arguments":{},"run_if":"always"}]}。'
        '仅使用给定目录及其业务参数，根据已加载技能安排执行顺序，覆盖必要工具。'
        '只在参数定义要求时填写标的或日期。任务编号、结果引用和上一步产物由本地执行器提供。'
        '引入案例检索时排在风险计算之后，并设 run_if 为 on_alert，其他工具统一用 always。'
    )
    payload = {"目标": goal, "技能说明": skills, "目录": catalog, "必要工具": list(required_tools)}
    return instructions, payload


async def generate_plan(provider: str, *, goal: str, catalog: list[dict], skills: str = "",
                        required_tools=(), model=None, reasoning_effort=None) -> PlanRun:
    instructions, payload = _plan_prompt(goal, catalog, skills, required_tools)
    reply = await _complete(provider, instructions, payload, planning=True,
                            model=model, reasoning_effort=reasoning_effort)
    plan = validate_plan(reply.text, catalog, required_tools)
    return PlanRun(**reply.model_dump(), steps=plan.steps)


async def generate_task_plan(provider, *, goal, catalog, skills, required_tools,
                             model=None, reasoning_effort=None):
    """仅供正式任务。模型规划和意图识别共用一个响应，执行器另行严格校验主计划。"""
    instructions, payload = _plan_prompt(goal, catalog, skills, required_tools)
    instructions += (
        '当技能说明中给出专业方向与只读补充分析目录时，在同一 JSON 的 steps 旁补上两个字段。'
        'skills 是对目标拆分后需要的专业方向 ID 数组，例 ["surface","greeks"]。只选目录已有的键。'
        '综合目标可以只填 ["comprehensive"]。analyses 是从补充分析目录选择的 ID 字符串数组，'
        '优先列用户明确要求的，再列直接相关、仅在对应指标实际预警且证据可用时才需要的分析，'
        '按优先顺序最多两个。不可自行填参数、日期和执行权限，补充分析不得出现在 steps。'
        '仅问等级、已有基础计算足够、未指定重点或须等结果才能判断优先项时，analyses 填 []。'
        '未经要求不跨主题调查，不得以此省略必要工具。没有专业目录时只输出 steps。'
    )
    return await _complete(provider, instructions, payload, planning=True,
                           model=model, reasoning_effort=reasoning_effort)


async def select_analysis(provider, *, goal, candidates, model=None, reasoning_effort=None):
    """量化后只许可在程序核对后的候选中挑一项，不下发工具调用权限。"""
    instructions = (
        '已有正式量化结果，请按用户目标判断最值得补查的一项。只能选列出的 ID，不改评级或报告。'
        '若峰值区域涉及多笔模拟头寸，可优先核实主要贡献，basis 为 position_overlap。'
        '若关键问题是中心报价与相邻报价的跨日差异，basis 为 quote_change。'
        '若基础结论已足够，用 null 和 sufficient。'
        '只返回 JSON 对象 {"id":"候选ID或用null值","basis":"对应的依据代码"}，不生成工具或参数。'
    )
    return await _complete(provider, instructions, {"目标":goal, "可用分析":candidates}, planning=True,
                           model=model, reasoning_effort=reasoning_effort)


async def generate_report_text(provider: str, *, evidence: dict, model=None, reasoning_effort=None) -> ModelReply:
    """evidence 由调用方从本地归档中选取可提交的结果摘要。"""
    if evidence.get("格式") == "reading-v1":
        fields = [key for key in ("summary", "market", "portfolio") if key in evidence["需要字段"]]
        evidence = {**evidence, "需要字段": fields}
        schema = dict.fromkeys(fields, "")
        position = (
            "portfolio 补充主要合约的承压条件、跨期错配或模拟冲击下的主要贡献。"
            "区分关联持仓、全仓和具体期限，明确每个净额的主语。分期限方向相反时，净额接近零不代表完全对冲。"
            "区分节点与合约自身 IV。只谈证据中的具体头寸，未发现关联时不推断直接影响。"
            "真实日只谈敞口和条件，不报金额或限额。模拟市场不重复程序已给出的情景损益估算与限额结论。"
            if "portfolio" in fields else ""
        )
        if "portfolio" in fields and (specs := evidence.get("持仓解读依据")):
            schema["portfolio"] = {key: {"ref": item["ref"], "text": ""} for key, item in specs.items()}
            position = (
                "portfolio 是分项对象。逐项查看持仓解读依据，原样复制对应 ref，text 只写一句独立、具体的业务解释，宜在六十字内。"
                "每项只依据该项事实，写清解释对象，说明风险如何传导或为何不能只看净额。"
                "事实由程序展示，不抄数字、正负号、评级和限额，不重复列举事实或在正文书写代号。"
                "关联区域不等于直接参与计算。说明条件性影响时写清主体，不把情景估算当实际盈亏。"
                "Gamma 只谈标的小幅变动的二阶影响。跨期只使用给定的近端和远端。"
                "每句只讲一个要点，不罗列贡献排名或重复核查结论。无增量信息时仅留空该项 text，其他项正常作答。"
            )
        instructions = (
            "你是50ETF期权风控研究员。依据本次证据和专业口径，用简明中文补充研判。"
            "程序已写明题头、市场与持仓的段首判断、等级、数值和关键报价，不重复已有事实或起手语。"
            "summary 只点明市场异常的影响范围或主要联系，不涉及持仓。market 解释一处容易误读的差异，"
            "如相对与绝对变化、历史偏离与单日变动，或并列异常的联系。两段分工明确，不换词重复。"
            + position +
            "如有补充核查，核查结果已单独列出。仅结合有效证据说明含义，不改写排序、数值或正式结论。"
            "仅解释已定级项。部分缺项时不概括为全部正常、无风险或综合不可评级。缺项原因由程序在末尾生成。"
            "期限利差只涉及平值，不能归因于两翼。不同种类敏感度不可相加。"
            "不要自行评定持仓风险高低，不推断新闻、情绪、交易动机、实际盈亏、实际市场持仓或未来走势。"
            "缺少依据的猜测直接省略，不先提出再否定。不补写历史事件或核查建议，不给交易建议。"
            "每个字段只写有新增信息的一小段，保留影响判断的具体条件。无补充时返回空字符串。"
            "不要自行填写合约编号、时间、金额、比例、等级或其他数字。确需引用，只用可引用短语的完整方括号代号，由程序回填。"
            "可以说近端、远端、较前一日。专名可用 RR25、25Δ、50ETF。"
            "只返回下列 JSON 对象，保留原有层级。解读内容用纯文本，不写标题、列表、Markdown、分号或解释过程。"
            + json.dumps(schema, ensure_ascii=False)
        )
        return await _complete(provider, instructions, evidence, planning=False,
                               model=model, reasoning_effort=reasoning_effort)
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
