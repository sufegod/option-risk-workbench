"""工作台模型管理。管理员视图与实际可调用的模型目录相互独立。"""
import json
import re
import secrets
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import Field, model_validator

from riskapp.integrations.models import storage as store
from riskapp.integrations.models import client as models
from riskapp.integrations.models import providers as pc

router = APIRouter()


def _check_revision(snap, rev):
    if snap.state.revision != rev:
        raise HTTPException(409, "账户或模型已变更，请刷新管理窗口后重试。")


def _view(snap):
    selection, warning = store.startup(snap)
    return {"managed": True, "revision": snap.state.revision,
            "accounts": store.catalog(snap, management=True),
            "preferences": snap.state.preferences.model_dump(), "selection": selection, "warning": warning}


@router.get("/overview")
async def overview():
    if not store.active():
        return {"managed": False, "revision": "", "accounts": [], "preferences": store.Preferences().model_dump(),
                "selection": None, "warning": ""}
    return _view(store.read())


class Change(store.Strict):
    revision: str
    action: Literal["rename", "enable_account", "delete_account", "enable_model", "remove_model",
                    "set_effort", "set_default", "set_mode"]
    provider: str = ""
    model: str = ""
    name: str = Field(default="", max_length=48)
    enabled: bool | None = None
    effort: pc.Effort | None = None
    mode: Literal["last", "fixed"] | None = None


def _validate_name(value, snap):
    name = value.strip()
    if not name or not name.isprintable() or any(c in name for c in "<>") or _contains_key(name, snap):
        raise HTTPException(422, "请填写有效的显示名称，名称不可包含凭据。")
    return name


def _contains_key(text, snap):
    return any(key and key.casefold() in text.casefold()
               for key in (snap.credential(p, include_revoked=True) for p in snap.state.accounts))


def _reset_removed(prefs, provider, model=None):
    for field in ("fixed", "last"):
        entry = getattr(prefs, field)
        if entry and entry.provider == provider and (model is None or model == entry.model):
            setattr(prefs, field, None)


def _change(snap, body):
    prefs = snap.state.preferences
    action, p = body.action, body.provider
    if action == "set_mode":
        if not body.mode:
            raise HTTPException(422, "请指定启动偏好。")
        prefs.mode = body.mode
        return
    a = snap.state.accounts.get(p)
    if not a:
        raise HTTPException(404, "账户不存在。")
    if action in {"enable_model", "enable_account"} and body.enabled is None:
        raise HTTPException(422, "请指定启用状态。")
    if action == "rename":
        name = _validate_name(body.name, snap)
        if any(other.name.casefold() == name.casefold() for k, other in snap.state.accounts.items() if k != p):
            raise HTTPException(422, "该账户名称已存在。")
        a.name = name
    elif action == "enable_account":
        a.enabled = body.enabled
    elif action == "delete_account":
        _reset_removed(prefs, p)
        del snap.state.accounts[p]
        snap.keys.pop(p, None)
    else:
        m = a.model(body.model)
        if not m:
            raise HTTPException(404, "该账户中没有此型号。")
        if action == "enable_model":
            m.enabled = body.enabled
        elif action == "remove_model":
            _reset_removed(prefs, p, m.id)
            a.models.remove(m)
            a.preferred.pop(m.id, None)
            if m.id in a.legacy_ids:
                a.legacy_ids.remove(m.id)
        else:
            if body.effort not in m.efforts:
                raise HTTPException(422, "该型号不支持所选档位。")
            if action == "set_default":
                if store.model_state(p, a, m, bool(snap.credential(p))) not in ("ready", "legacy"):
                    raise HTTPException(422, "仅可将已启用且可用的型号设为默认。")
                prefs.fixed = store.Choice(provider=p, model=m.id, reasoning_effort=body.effort)
                prefs.mode = "fixed"
            elif prefs.fixed and prefs.fixed.provider == p and prefs.fixed.model == m.id:
                prefs.fixed.reasoning_effort = body.effort
            a.preferred[m.id] = body.effort


@router.post("/manage")
async def manage(body: Change):
    with models.model_update():
        snap = store.read()
        _check_revision(snap, body.revision)
        _change(snap, body)
        store.save(snap)
        return _view(snap)


class PortableModel(store.Strict):
    id: str = Field(pattern=models.MODEL_ID)
    name: str = Field(min_length=1, max_length=100)
    enabled: bool
    efforts: list[pc.Effort] = Field(min_length=1, max_length=8)
    default_effort: pc.Effort
    preferred_effort: pc.Effort
    capabilities: dict[str, Literal["unknown", "supported", "unsupported"]] = Field(default_factory=dict)
    context_length: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_model(self):
        if (not self.name.isprintable() or any(c in self.name for c in "<>") or
                self.default_effort not in self.efforts or self.preferred_effort not in self.efforts
                or len(set(self.efforts)) != len(self.efforts)
                or any(not re.fullmatch("[a-z_]{1,36}", k) for k in self.capabilities)):
            raise ValueError
        return self


class PortableAccount(store.Strict):
    kind: Literal["deepseek", "kimi", "gpt", "gemini", "custom"]
    name: str = Field(min_length=1, max_length=64)
    endpoint: str = Field(default="", max_length=512)
    enabled: bool
    models: list[PortableModel] = Field(max_length=300)

    @model_validator(mode="after")
    def validate_account(self):
        if self.kind == "custom":
            self.endpoint = models.custom_endpoint(self.endpoint)
        elif self.endpoint:
            raise ValueError
        if len({m.id for m in self.models}) != len(self.models):
            raise ValueError
        return self


class Portable(store.Strict):
    format: Literal["riskapp-models-v1"]
    accounts: list[PortableAccount] = Field(min_length=1, max_length=64)
    preferences: store.Preferences


class ImportRequest(store.Strict):
    revision: str
    config: Portable
    confirm: bool = False


@router.get("/export")
async def export_config():
    snap = store.read()
    accounts = []
    all_rows = store.catalog(snap, management=True)
    if not all_rows:
        raise HTTPException(422, "尚无可导出的配置。")
    aliases = {}
    for index, row in enumerate(all_rows):
        p = row["provider"]
        aliases[p] = str(index)
        a = snap.state.accounts[p]
        items = []
        for m in row["models"]:
            flags = {k: v["status"] if v.get("status") in ("supported", "unsupported") else "unknown"
                     for k, v in m["capabilities"].items()}
            items.append({**{k: m[k] for k in PortableModel.model_fields if k != "capabilities"},
                          "capabilities": flags})
        accounts.append({"name": a.name, "kind": a.kind, "endpoint": a.endpoint,
                         "enabled": a.enabled, "models": items})
    prefs = snap.state.preferences.model_copy(deep=True)
    for field in ("fixed", "last"):
        entry = getattr(prefs, field)
        if entry:
            if entry.provider in aliases:
                entry.provider = aliases[entry.provider]
            else:
                setattr(prefs, field, None)
    try:
        doc = Portable(format="riskapp-models-v1", accounts=accounts, preferences=prefs).model_dump()
    except ValueError:
        raise HTTPException(422, "当前配置存在无法导出的字段，请检查型号与显示名称。") from None
    if _contains_key(json.dumps(doc, ensure_ascii=False), snap):
        raise HTTPException(422, "导出内容含敏感值，请先修改显示名称或自定义地址。")
    return doc


@router.post("/import")
async def import_config(body: ImportRequest):
    with models.model_update():
        snap = store.read()
        _check_revision(snap, body.revision)
        if _contains_key(body.config.model_dump_json(), snap):
            raise HTTPException(422, "导入内容不能包含已有凭据。")
        original = bool(snap.state.accounts)
        aliases, preview = {}, []
        names = {a.name.casefold() for a in snap.state.accounts.values()}
        for index, account in enumerate(body.config.accounts):
            p = "local_" + secrets.token_hex(8)
            aliases[str(index)] = p
            alias = _validate_name(account.name, snap)
            name, suffix = alias, 1
            while name.casefold() in names:
                suffix += 1
                name = f"{alias[:54]} ({suffix})"
            names.add(name.casefold())
            a = store.Account(name=name, kind=account.kind, source="import", models=[],
                              endpoint=account.endpoint, enabled=account.enabled)
            for m in account.models:
                a.preferred[m.id] = m.preferred_effort
                flags = {k: {"status": v, "source": "导入待核验"} for k, v in m.capabilities.items()}
                a.models.append(models.ModelSpec(**m.model_dump(exclude={"preferred_effort", "capabilities"}),
                                                 capabilities=flags, source="导入待核验", checks={"state": "stale"}))
            snap.state.accounts[p] = a
            preview.append({"name": a.name, "kind": a.kind, "domain": httpx.URL(a.url).host,
                            "models": [m.id for m in a.models]})
        prefs = body.config.preferences.model_copy(deep=True)
        for entry in (prefs.fixed, prefs.last):
            if entry:
                if entry.provider not in aliases:
                    raise HTTPException(422, "配置中含未知的默认账户。")
                entry.provider = aliases[entry.provider]
                model = snap.state.accounts[entry.provider].model(entry.model)
                if not model or entry.reasoning_effort not in model.efforts:
                    raise HTTPException(422, "配置的启动型号或档位已失效。")
        if not body.confirm:
            return {"accounts": preview}
        if not original:
            snap.state.preferences = prefs
        store.save(snap)
        return _view(snap)
