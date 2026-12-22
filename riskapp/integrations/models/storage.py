"""本机模型配置。预设仅在首次迁移时读取，已托管账户不回读环境密钥。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import tempfile
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from riskapp.integrations.models import client as models
from riskapp.integrations.models import providers as pc

STATE = "models_state.json"
VAULT = "credentials.dpapi.json"
UNDO = ".pending.json"
MARKER = ".initialized"


def directory() -> Path:
    if models.ACCESS_FILE == models.ROOT / "var" / "model_access.json":
        return models.ROOT / "config" / "local"
    return models.ACCESS_FILE.parent / "local"


def active() -> bool:
    root = directory()
    return any((root / name).exists() for name in (MARKER, STATE, VAULT, UNDO))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Choice(Strict):
    provider: str
    model: str
    reasoning_effort: pc.Effort


class Preferences(Strict):
    mode: Literal["fixed", "last"] = "fixed"
    fixed: Choice | None = None
    last: Choice | None = None


class Account(Strict):
    name: str = Field(min_length=1, max_length=64)
    kind: Literal["deepseek", "kimi", "gpt", "gemini", "custom"]
    endpoint: str = ""
    enabled: bool = True
    source: Literal["managed", "legacy", "import"] = "managed"
    key_version: str = ""
    auth_failed: bool = False
    models: list[models.ModelSpec]
    preferred: dict[str, pc.Effort] = Field(default_factory=dict)
    legacy_ids: list[str] = Field(default_factory=list)

    @property
    def url(self):
        return self.endpoint if self.kind == "custom" else models.PROVIDERS[self.kind][0]

    def model(self, name):
        return next((m for m in self.models if m.id == name), None)


class State(Strict):
    schema_version: Literal[1] = 1
    revision: str = ""
    accounts: dict[str, Account] = Field(default_factory=dict)
    preferences: Preferences = Field(default_factory=Preferences)


class Snapshot:
    def __init__(self, state: State, keys: dict[str, str]):
        self.state = state
        self.keys = keys

    def credential(self, provider: str, *, include_revoked=False) -> str | None:
        a = self.state.accounts.get(provider)
        if not a or not a.key_version or provider not in self.keys or (a.auth_failed and not include_revoked):
            return None
        try:
            return models._unprotect_key(provider, a, secret=self.keys[provider], version=a.key_version)
        except models.ModelAccessError:
            return None

    def bind(self, provider: str, target: models.ModelTarget):
        a = self.state.accounts[provider]
        if (a.kind, a.url) != (target.kind, target.endpoint):
            raise models.ModelAccessError("服务绑定与原账户不一致。")
        a.legacy_ids.clear()
        a.auth_failed = False
        a.key_version = secrets.token_hex(16)
        self.keys[provider] = models.protect_key(provider, target, version=a.key_version)
        if self.credential(provider) != target.key:
            raise models.ModelAccessError("新凭据本机回读失败，原配置未更改。")

    def target(self, provider: str, *, allow_disabled=False):
        a = self.state.accounts.get(provider)
        if not a or (not a.enabled and not allow_disabled):
            raise models.ModelAccessError("账户不存在或已停用。")
        key = self.credential(provider)
        if not key:
            raise models.ModelAccessError("请先在模型管理中绑定本机凭据。")
        return models.ModelTarget(a.kind, a.url, key, use_openai_scope=provider == "gpt")

    def check(self):
        state = self.state
        if set(self.keys) != {p for p, a in state.accounts.items() if a.key_version}:
            raise ValueError
        for p, a in state.accounts.items():
            if p in models.PROVIDERS:
                if p != a.kind:
                    raise ValueError
            elif not models.LOCAL_PROVIDER.fullmatch(p):
                raise ValueError
            if (a.kind == "custom" and models.custom_endpoint(a.endpoint) != a.endpoint
                    or a.kind != "custom" and a.endpoint):
                raise ValueError
            if len({m.id for m in a.models}) != len(a.models):
                raise ValueError
            if p in self.keys and not self.keys[p].startswith("dpapi:"):
                raise ValueError


def _atomic(path: Path, value):
    raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix=".write-") as f:
            tmp = Path(f.name)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def _digest(state, keys):
    return hashlib.sha256(json.dumps([state, keys], sort_keys=True, separators=(",", ":")).encode()).digest()


def _seal(doc, keys):
    # 状态及凭据对应关系由本机校验。手改回执或替换其中一个文件不得生效。
    import win32crypt
    sealed = win32crypt.CryptProtectData(_digest(doc, keys), None, b"riskapp-state-v1", None, None, 1)
    return base64.b64encode(sealed).decode("ascii")


def _parse(doc, vault):
    import win32crypt
    keys = vault["credentials"]
    digest = win32crypt.CryptUnprotectData(base64.b64decode(vault["seal"], validate=True),
                                         b"riskapp-state-v1", None, None, 1)[1]
    if doc["revision"] != vault["revision"] or digest != _digest(doc, keys):
        raise ValueError
    snapshot = Snapshot(State.model_validate(doc), keys)
    snapshot.check()
    return snapshot


def _recover(root: Path):
    # 持锁调用。正常事务以删除日志为提交点。首次初始化无旧版本，允许完整重放。
    undo = root / UNDO
    if not undo.exists():
        return
    pair = json.loads(undo.read_bytes())
    _parse(pair[STATE], pair[VAULT])
    for name in (VAULT, STATE):
        _atomic(root / name, pair[name])
    (root / MARKER).touch()
    undo.unlink()


def _load() -> Snapshot:
    root = directory()
    try:
        _recover(root)
        return _parse(json.loads((root / STATE).read_bytes()), json.loads((root / VAULT).read_bytes()))
    except Exception:  # noqa: BLE001  统一隐藏损坏文件、校验和系统加解密异常中的私人内容
        raise models.ModelAccessError("本机模型配置不完整、用户不匹配或内容被改动。请恢复本机配套文件，换机请使用脱敏导入。") from None


def read() -> Snapshot:
    with models.model_update():
        return _load()


def save(snap: Snapshot):
    """在 model_update 锁内提交。失败时旧状态与旧密文组成完整的回退点。"""
    root = directory()
    try:
        root.mkdir(parents=True, exist_ok=True)
        _recover(root)
        before = None
        if active():
            before = {n: json.loads((root / n).read_bytes()) for n in (STATE, VAULT)}
            if _parse(before[STATE], before[VAULT]).state.revision != snap.state.revision:
                raise models.ModelAccessError("配置已更新，请重新打开模型管理。")
        snap.check()
        snap.state.revision = secrets.token_hex(16)
        doc = snap.state.model_dump(mode="json")
        vault = {"revision": snap.state.revision, "credentials": snap.keys, "seal": _seal(doc, snap.keys)}
        _parse(doc, vault)
        _atomic(root / UNDO, before or {STATE: doc, VAULT: vault})
        _atomic(root / VAULT, vault)
        _atomic(root / STATE, doc)
        if not (root / MARKER).exists():
            (root / MARKER).touch()
        (root / UNDO).unlink()
    except models.ModelAccessError:
        raise
    except Exception:  # noqa: BLE001  不回传底层序列化异常中的账户字段
        raise models.ModelAccessError("本机模型配置写入中断，请检查目录权限并重新载入。") from None


def migrate():
    """只读迁移旧文件，不调用厂商，不重置已停用或已移除的账户。"""
    with models.model_update():
        if active():
            return _load()
        if os.name != "nt":
            raise models.ModelAccessError("本机加密配置需要 Windows DPAPI。")
        snap = Snapshot(State(), {})
        # 旧逻辑在此刻依然是唯一来源，先读完再创建新的存储。
        for p, spec in models._specs().items():
            if not spec.enabled or not models._key(p):
                if p not in models.PROVIDERS:
                    raise models.ModelAccessError("有旧网页账户无法解密，请先核对 Windows 用户。")
                continue
            target = models.model_target(p)
            a = Account(name=spec.name, kind=target.kind, models=spec.models,
                        endpoint=target.endpoint if target.kind == "custom" else "",
                        source="legacy" if p in models.PROVIDERS else "managed")
            snap.state.accounts[p] = a
            snap.bind(p, target)
            for item in a.models:
                if item.tested_at:
                    item.checks["key_version"] = a.key_version
                elif not item.checks:
                    a.legacy_ids.append(item.id)
            if p == "deepseek" or not snap.state.preferences.fixed:
                m = a.model(spec.default)
                if m:
                    snap.state.preferences.fixed = Choice(provider=p, model=m.id, reasoning_effort=m.default_effort)
        save(snap)
        return _load()


def valid_receipt(p, a, m):
    if not m.checks and not m.tested_at:
        return m.id in a.legacy_ids
    return (m.checks.get("key_version") == a.key_version and bool(a.key_version)
            and bool(models._checked_spec(p, a, m).tested_at))


def model_state(p, a, m, bound):
    if not a.enabled or not m.enabled:
        return "disabled"
    if not bound:
        return "unbound"
    if not valid_receipt(p, a, m):
        return "stale"
    return "legacy" if not m.tested_at else "ready"


def _effort(a, m):
    choice = a.preferred.get(m.id, m.default_effort)
    return choice if choice in m.efforts else m.default_effort


def selection(snap, p, model, effort):
    a = snap.state.accounts.get(p)
    if not a or not a.enabled:
        raise models.ModelAccessError("账户未启用，请重新选择。")
    pref = snap.state.preferences.fixed
    selected = model or (pref.model if pref and pref.provider == p else None)
    if not selected:
        selected = next((m.id for m in a.models if m.enabled), None)
    item = a.model(selected)
    if not item or not item.enabled:
        raise models.ModelAccessError("该账户未启用所选型号，请重新选择。")
    if not valid_receipt(p, a, item):
        raise models.ModelAccessError("凭据、服务或型号已更改，请重新测试后再使用。")
    level = _effort(a, item) if effort is None else effort
    if level not in item.efforts:
        raise models.ModelAccessError("模型不支持所选推理档位，请重选。")
    if not snap.credential(p):
        raise models.ModelAccessError("本机凭据不可用，请重新绑定。")
    return item, {"provider": p, "model": item.id, "reasoning_effort": level}


def startup(snap):
    prefs = snap.state.preferences
    choice = prefs.last if prefs.mode == "last" else prefs.fixed
    if choice:
        a = snap.state.accounts.get(choice.provider)
        if a and a.auth_failed:
            return None, "启动账户的密钥鉴权失败，请重新绑定。"
        try:
            return selection(snap, choice.provider, choice.model, choice.reasoning_effort)[1], ""
        except models.ModelAccessError:
            return None, "启动偏好已不可用，请手动选择可用的账户、型号和档位。"
    return None, "请手动选择模型或设置默认模型。" if snap.state.accounts else ""


def remember(choice):
    if not active():
        return
    with models.model_update():
        snap = _load()
        prefs = snap.state.preferences
        if prefs.mode == "last":
            last = Choice.model_validate(choice)
            if last != prefs.last:
                prefs.last = last
                save(snap)


def as_specs(snap):
    result = {}
    for p, a in snap.state.accounts.items():
        result[p] = models.ProviderSpec.model_construct(
            name=a.name, enabled=a.enabled, models=a.models, default=a.models[0].id if a.models else "")
    return result


def catalog(snap, *, management):
    result = []
    for p, a in snap.state.accounts.items():
        bound = bool(snap.credential(p))
        choices = []
        for item in a.models:
            status = model_state(p, a, item, bound)
            if not management and status not in ("legacy", "ready"):
                continue
            view = item.model_dump()
            if not item.capabilities:
                info = pc.describe(a.kind, {"id": item.id}, item)
                for attr in ("capabilities", "context_length", "max_output_tokens", "source"):
                    view[attr] = info[attr]
            if management:
                view.update(state=status, preferred_effort=_effort(a, item))
            else:
                view.pop("enabled")
                view["default_effort"] = _effort(a, item)
            choices.append(view)
        if not management and not choices:
            continue
        default = snap.state.preferences.fixed
        preferred = next((m["id"] for m in choices if default and default.provider == p
                          and default.model == m["id"]), choices[0]["id"] if choices else None)
        row = {"provider": p, "name": a.name, "kind": a.kind, "domain": httpx.URL(a.url).host,
               "protocol": pc.PROTOCOL, "model": preferred, "models": choices, "configured": bound and a.enabled}
        if management:
            row.update(enabled=a.enabled, bound=bound, source=a.source)
        result.append(row)
    return result


def invalidate(p, item):
    with models.model_update():
        snap = _load()
        a = snap.state.accounts.get(p)
        m = a.model(item.id) if a else None
        if m and m.checks == item.checks and m.tested_at == item.tested_at:
            a.models[a.models.index(m)] = models._stale_spec(m)
            save(snap)


def reject_key(p, version):
    """仅撤销收到明确鉴权失败的凭据版本，晚到的响应不能影响新密钥。"""
    with models.model_update():
        snap = _load()
        a = snap.state.accounts.get(p)
        if a and a.key_version == version and not a.auth_failed:
            a.auth_failed = True
            save(snap)
