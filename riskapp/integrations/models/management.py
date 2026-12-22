"""模型发现、双项实测及确认同步。档位和测试结论由服务端生成。"""

import asyncio
import json
import re
import secrets
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from riskapp.integrations.models import settings as model_settings
from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.integrations.models import providers as pc

router = APIRouter(prefix="/api/model-admin")
router.include_router(model_settings.router)
SESSION_SECONDS = 900
MAX_LIST_BYTES = 4 * 1024 * 1024
TOOL = "market__get_iv_surface"
RISK = "risk__assess_market"
CATALOG = [
    {"name": TOOL, "inputSchema": {"type": "object", "additionalProperties": False}},
    {"name": RISK, "inputSchema": {"type": "object", "additionalProperties": False,
      "properties": {"mode": {"type": "string", "enum": ["comprehensive"]}}, "required": ["mode"]}},
]


class Discover(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: str = Field(min_length=1, max_length=40)
    api_key: SecretStr | None = None
    replace_key: bool = False
    model_id: str | None = Field(default=None, pattern=models.MODEL_ID)
    name: str = Field(default="", max_length=48)
    endpoint: str = Field(default="", max_length=512)


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session_id: str = Field(min_length=1, max_length=100)


class Probe(Ticket):
    model: str = Field(pattern=models.MODEL_ID)
    use_default: bool = False


class Sync(Ticket):
    models: list[str] = Field(min_length=1)
    confirm_updates: bool = False


@dataclass
class Session:
    provider: str
    name: str
    target: models.ModelTarget
    new: bool
    rows: dict[str, dict]
    expires: float
    installed: dict[str, models.ModelSpec]
    revision: str = ""
    replace_key: bool = False
    testing: set[str] = field(default_factory=set)
    passed: dict[str, dict] = field(default_factory=dict)
    retry_default: set[str] = field(default_factory=set)


_sessions: dict[str, Session] = {}


def _session(session_id: str) -> Session:
    session = _sessions.get(session_id)
    if not session or session.expires <= monotonic():
        _sessions.pop(session_id, None)
        raise HTTPException(410, "本次接入已结束或过期，请重新获取模型。")
    return session


def _unique_name(name: str, specs: dict) -> str:
    used = {spec.name.casefold() for spec in specs.values()}
    suffix, result = 1, name
    while result.casefold() in used:
        suffix += 1
        result = f"{name} ({suffix})"
    return result


def _match_account(target, specs):
    for provider, spec in specs.items():
        if not spec.enabled:
            continue
        try:
            existing = models.model_target(provider)
        except models.ModelAccessError:
            continue
        if secrets.compare_digest(existing.key.encode(), target.key.encode()):
            if target != existing:
                raise HTTPException(422, "此凭据已有绑定服务，请选择原有连接。")
            return provider
    return None


def _account(body: Discover, specs: dict):
    kind = body.provider
    if body.api_key is None:
        if body.endpoint or body.name:
            raise HTTPException(422, "使用已有凭据时不能指定名称或地址。")
        if kind not in specs or not specs[kind].enabled:
            raise HTTPException(422, "请选择已接入的厂商或填写新的 API Key。")
        return kind, specs[kind].name, models.model_target(kind)

    key = body.api_key.get_secret_value().strip()
    if not re.fullmatch(r"[!-~]{1,4096}", key):
        raise HTTPException(422, "请填写有效的 API Key。")
    if kind == "custom":
        endpoint = models.custom_endpoint(body.endpoint.strip())
        default_name = httpx.URL(endpoint).host
    elif kind in models.PROVIDERS and not body.endpoint:
        endpoint = models.PROVIDERS[kind][0]
        default_name = next(c["name"] for c in pc.provider_choices() if c["kind"] == kind)
    else:
        raise HTTPException(422, "官方服务地址固定，自定义接入请使用兼容服务选项。")
    name = body.name.strip() or default_name
    if (not name.isprintable() or any(c in name for c in "<>&")
            or key.casefold() in (name + endpoint).casefold()):
        raise HTTPException(422, "名称和地址不能包含密钥或特殊字符。")
    target = models.ModelTarget(kind, endpoint, key)
    account = _match_account(target, specs)
    if account:
        return account, specs[account].name, target
    return "local_" + secrets.token_hex(8), _unique_name(name, specs), target


def _managed_account(body, snap):
    p = body.provider
    if body.api_key is None:
        if body.replace_key or body.endpoint or body.name:
            raise HTTPException(422, "复用原有凭据时不能更改服务或名称。")
        if p not in snap.state.accounts:
            raise HTTPException(422, "请选择已接入账户或填写新凭据。")
        return p, snap.state.accounts[p].name, snap.target(p)
    key = body.api_key.get_secret_value().strip()
    if not re.fullmatch(r"[!-~]{1,4096}", key):
        raise HTTPException(422, "请填写有效的 API Key。")
    if body.replace_key:
        a = snap.state.accounts.get(p)
        if not a or body.endpoint or body.name or not a.enabled:
            raise HTTPException(422, "请先启用原账户，更换密钥不能改变原服务。")
        if key.casefold() in (a.name + a.url).casefold():
            raise HTTPException(422, "请检查名称或服务地址。")
        target = models.ModelTarget(a.kind, a.url, key, use_openai_scope=p == "gpt")
        if _managed_match(snap, target) is not None:
            raise HTTPException(422, "凭据已绑定，请使用原连接选择型号或复测。")
        return p, a.name, target
    if p == "custom":
        endpoint = models.custom_endpoint(body.endpoint.strip())
        default_name = httpx.URL(endpoint).host
    elif p in models.PROVIDERS and not body.endpoint:
        endpoint = models.PROVIDERS[p][0]
        default_name = pc.REGISTRY[p].name
    else:
        raise HTTPException(422, "官方服务地址固定，请确认服务来源。")
    name = body.name.strip() or default_name
    if (not name.isprintable() or any(c in name for c in "<>") or key.casefold() in (name + endpoint).casefold()
            or model_settings._contains_key(name + endpoint, snap)):
        raise HTTPException(422, "名称或地址无效，不能包含凭据。")
    target = models.ModelTarget(p, endpoint, key)
    existing = _managed_match(snap, target)
    if existing:
        if not snap.state.accounts[existing].enabled:
            raise HTTPException(422, "此账户已停用，请先在管理列表中启用。")
        return existing, snap.state.accounts[existing].name, snap.target(existing)
    return "local_" + secrets.token_hex(8), _unique_name(name, snap.state.accounts), target


def _managed_match(snap, target):
    for p, a in snap.state.accounts.items():
        key = snap.credential(p, include_revoked=True)
        if key and secrets.compare_digest(key.encode(), target.key.encode()):
            if (a.kind, a.url) != (target.kind, target.endpoint):
                raise HTTPException(422, "此凭据已有绑定服务，请选择原有连接。")
            return p
    return None


def _managed_sync(session, additions, confirm):
    snap = model_store.read()
    model_settings._check_revision(snap, session.revision)
    p = session.provider
    target = session.target
    if session.new:
        if p in snap.state.accounts or _managed_match(snap, target):
            raise HTTPException(409, "连接已存在，请重新选择账户。")
        name = _unique_name(session.name, snap.state.accounts)
        a = snap.state.accounts[p] = model_store.Account(
            kind=target.kind, name=name, models=[], endpoint=target.endpoint if target.kind == "custom" else "")
        snap.bind(p, target)
    else:
        a = snap.state.accounts.get(p)
        if not a or not a.enabled:
            raise HTTPException(409, "原账户已变更，请重新接入。")
        if session.replace_key:
            if not confirm or _managed_match(snap, target):
                raise HTTPException(422, "请先确认替换本账户凭据，未验证的型号需重测。")
            snap.bind(p, target)
            a.source = "managed"
            for m in a.models:
                m.checks = {"state": "stale"}
                m.tested_at = ""
                m.effort_status = "untested"
                m.capabilities = {}
                m.source = "已换密钥，待复测"
        elif target != snap.target(p):
            raise HTTPException(409, "凭据已变化，需重新测试。")
    merged = {m.id: m for m in a.models}
    for m in additions:
        m.checks["key_version"] = a.key_version
        if m.id in merged:
            m.enabled = merged[m.id].enabled
        if m.id in a.legacy_ids:
            a.legacy_ids.remove(m.id)
        if a.preferred.get(m.id) not in m.efforts:
            a.preferred.pop(m.id, None)
        merged[m.id] = m
    a.models = list(merged.values())
    model_store.save(snap)
    return a.name


def _http_message(code: int) -> str:
    if code in (401, 403):
        return f"鉴权或模型权限校验失败（HTTP {code}）。"
    if 300 <= code < 400:
        return "已拒绝服务重定向，请检查服务基地址。"
    if code == 429:
        return "服务限流或可用额度不足（HTTP 429）。"
    return f"服务返回 HTTP {code}，请核对接口及模型支持情况。"


@router.get("/providers")
async def providers():
    """只向本机页面发送公开的识别规则。输入密钥期间无需发起网络请求。"""
    return pc.provider_choices()


async def _list_models(target: models.ModelTarget) -> list:
    # Google 原生目录提供上下文和生成方法。翻页只使用游标，绝不跟随响应提供的 URL。
    native = target.kind == "gemini"
    url = (target.endpoint.removesuffix("/openai") if native else target.endpoint) + "/models"
    params = {"pageSize": "100"} if native else {}
    entries, seen = [], set()
    remaining = MAX_LIST_BYTES
    try:
        async with asyncio.timeout(30), models.model_http(target, 15) as client:
            for _ in range(32):
                async with client.stream("GET", url, params=params) as response:
                    if not response.is_success:
                        message = _http_message(response.status_code)
                        if response.status_code in (403, 404, 405, 501):
                            message += " 可手动填写模型 ID 后测试。"
                        raise HTTPException(502, message)
                    raw = bytearray()
                    async for part in response.aiter_bytes():
                        remaining -= len(part)
                        if remaining < 0:
                            raise HTTPException(502, "模型目录超出可处理的大小。")
                        raw.extend(part)
                    obj = json.loads(raw)
                if not isinstance(obj, dict):
                    raise TypeError
                page = obj.get("models" if native else "data")
                if not isinstance(page, list):
                    raise TypeError
                for entry in page:
                    if not isinstance(entry, dict):
                        continue
                    if native:
                        name = entry.get("name")
                        if not isinstance(name, str) or not name.startswith("models/"):
                            continue
                        entry = {**entry, "id": name[7:], "name": entry.get("displayName")}
                    entries.append(entry)
                cursor = obj.get("nextPageToken") if native else obj.get("next_cursor")
                param = "pageToken" if native else "cursor"
                if not native and not cursor and obj.get("has_more"):
                    param = "after"
                    cursor = obj.get("last_id") or (entries[-1].get("id") if entries else None)
                    if not cursor:
                        raise ValueError
                if not cursor:
                    return entries
                if (not isinstance(cursor, str) or len(cursor) > 2048 or cursor in seen
                        or target.key.casefold() in cursor.casefold()):
                    raise ValueError
                seen.add(cursor)
                params[param] = cursor
            raise HTTPException(502, "模型目录超过分页上限，请直接指定模型 ID。")
    except (httpx.TimeoutException, TimeoutError):
        raise HTTPException(504, "获取模型目录超时。") from None
    except (TypeError, ValueError, RecursionError):
        raise HTTPException(502, "目录结构不兼容，可手动填写模型 ID 后测试。") from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise HTTPException(502, "模型服务连接失败，请检查地址与网络。") from None


def _candidate(raw: dict, known, installed: bool, target) -> dict:
    label = raw.get("name")
    if (not isinstance(label, str) or not re.fullmatch(r"[\w.()（） +:/·-]{1,100}", label)
            or not label.strip() or target.key.casefold() in label.casefold()):
        label = raw["id"]
    return {
        "id": raw["id"], "name": known.name if known else label.strip(), "installed": installed,
        **pc.describe(target.kind, raw, known),
        "status": "untested", "latency_ms": None, "message": "尚未实测",
    }


@router.post("/discover")
async def discover(body: Discover):
    try:
        snap = model_store.read() if model_store.active() else None
        if snap:
            specs = model_store.as_specs(snap)
            provider, name, target = _managed_account(body, snap)
        else:
            if body.replace_key:
                raise HTTPException(409, "请先完成本机配置迁移。")
            specs = models._specs()
            provider, name, target = _account(body, specs)
        start = monotonic()
        entries = [{"id": body.model_id}] if body.model_id else await _list_models(target)
        elapsed = round((monotonic() - start) * 1000)
        built_in = models._base_specs().get(target.kind)
        known = {m.id: m for m in built_in.models} if built_in else {}
        installed = {m.id: m for m in specs[provider].models} if provider in specs else {}
        rows = {}
        for raw in entries:
            model = raw.get("id") if isinstance(raw, dict) else None
            if (not isinstance(model, str) or not re.fullmatch(models.MODEL_ID, model)
                    or model in rows or target.key.casefold() in model.casefold()):
                continue
            # 仅以出厂配置为基础，不能将上次实测当作本次声明。
            spec = known.get(model)
            if spec and (not spec.enabled or target.key.casefold() in spec.name.casefold()):
                continue
            candidate = _candidate(raw, spec, model in installed, target)
            if target.key.casefold() in json.dumps(candidate, ensure_ascii=False).casefold():
                continue
            rows[model] = candidate
    except models.ModelAccessError as exc:
        raise HTTPException(422, str(exc)) from None
    if not rows:
        raise HTTPException(502, "未找到可识别的型号，请核对权限或手动填写模型 ID。")
    session_id = secrets.token_urlsafe(32)
    if len(_sessions) >= 16:
        _sessions.pop(next(iter(_sessions)))
    _sessions[session_id] = Session(provider, name, target, provider not in specs, rows,
                                    monotonic() + SESSION_SECONDS, installed,
                                    snap.state.revision if snap else "", body.replace_key)
    asyncio.get_running_loop().call_later(SESSION_SECONDS, _sessions.pop, session_id, None)
    return {"session_id": session_id, "expires_in": SESSION_SECONDS, "name": name,
            "kind": target.kind, "domain": httpx.URL(target.endpoint).host, "protocol": "openai-chat-v1",
            "models": list(rows.values()), "auth": "pending" if body.model_id else "accepted",
            "latency_ms": elapsed}


def _check_reading(text):
    # 只对模拟用例验证输出协议与关键事实。正式任务另有完整逐段证据校验。
    doc = json.loads(text)
    if not isinstance(doc, dict) or set(doc) != {"summary", "market", "portfolio"}:
        raise ValueError
    values = list(doc.values())
    if (any(not isinstance(v, str) or len(re.findall(r"[\u4e00-\u9fff]", v)) < 6
            or len(v) > 400 for v in values) or len({v.strip() for v in values}) != 3
            or "模拟" not in doc["summary"] or "2级" not in doc["summary"].replace(" ", "")
            or "认沽" not in doc["market"] or "空头" not in doc["portfolio"]
            or re.search(r"(?:[013一三零]|无)\s*级|无预警|无风险", " ".join(values))):
        raise ValueError


def _verify(row, names, source):
    for name in names:
        row["capabilities"][name] = {"status": "verified", "source": source}


@router.post("/probe")
async def probe(body: Probe):
    session = _session(body.session_id)
    if session.revision:
        model_settings._check_revision(model_store.read(), session.revision)
    if body.model not in session.rows:
        raise HTTPException(422, "型号不在本次接入清单内。")
    if body.model in session.testing:
        raise HTTPException(409, "该型号正在实测，请稍候。")
    if body.use_default and body.model not in session.retry_default:
        raise HTTPException(422, "当前型号无需改用服务端默认参数。")
    session.retry_default.discard(body.model)
    row = deepcopy(session.rows[body.model])
    session.passed.pop(body.model, None)
    session.testing.add(body.model)
    row.update(status="failed", checks={"planning": "pending", "report": "pending"},
               effort_status="untested", retry_default=False)
    if body.use_default:
        row.update(efforts=["default"], default_effort="default")
        row["capabilities"]["reasoning_control"] = {"status": "unknown", "source": "原推理参数不兼容"}
    checks = row["checks"]
    effort = row["default_effort"]
    selection = {"provider": session.provider, "model": body.model, "reasoning_effort": effort}
    checks.update(effort=effort, protocol=pc.PROTOCOL, revision=secrets.token_hex(12),
                  binding=models.check_binding(session.target, body.model))
    start = monotonic()
    stage = "planning"
    try:
        instructions, payload = models._plan_prompt(
            "模拟测试。先取得市场曲面，再基于该曲面评估市场风险，仅按此顺序执行这两个步骤。",
            CATALOG, "两个工具都必须无条件执行，行情参数为空对象，风险评估的 mode 必须是 comprehensive。", [TOOL, RISK])
        async with asyncio.timeout(120):
            first = await models._run_model(session.target, selection, instructions, payload,
                                            planning=True, probe=True)
        plan = models.validate_plan(first.text, CATALOG, [TOOL, RISK])
        if [s.tool for s in plan.steps] != [TOOL, RISK]:
            raise ValueError
        checks["planning"] = "passed"
        row["json_mode"] = "supported"
        _verify(row, ["text", "json_mode", "planning"], "模拟工具规划实测")
        stage = "report"
        async with asyncio.timeout(120):
            second = await models._run_model(
                session.target, selection,
                "根据模拟证据只输出一个 JSON 对象。summary 必须含“模拟”和“2级”，"
                "market 解释认沽翼变化并包含“认沽”，portfolio 说明认沽空头承压并包含“空头”。"
                "每项用不同的完整中文句子，至少六个汉字。",
                {"格式": "reading-v1", "需要字段": ["summary", "market", "portfolio"],
                 "模拟结果": "模拟市场综合预警2级，认沽翼隐含波动率上升，模拟持仓中的近月认沽空头承压。"},
                planning=False, probe=True)
        _check_reading(second.text)
        checks["report"] = "passed"
        _verify(row, ["report"], "模拟解读实测")
        replies = (first, second)
        actual = {r.actual_model for r in replies if r.actual_model}
        if any(not re.fullmatch(models.MODEL_ID, name) for name in actual) or len(actual) > 1:
            raise ValueError
        checks["actual_model"] = next(iter(actual), "")
        if any((r.reasoning_tokens or 0) > 0 for r in replies):
            row["thinking"] = "supported"
            _verify(row, ["thinking"], "服务返回推理用量")
        if effort == "default":
            row["effort_status"] = "default"
        elif any(r.actual_effort and r.actual_effort != effort for r in replies):
            stage = "effort"
            session.retry_default.add(body.model)
            row.update(effort_status="mismatch", retry_default=True,
                       message="服务回执中的实际推理档位与请求不同，可改用默认参数重新测试。")
            raise models.ModelAccessError(row["message"])
        elif all(r.actual_effort == effort for r in replies):
            row["effort_status"] = "verified"
            _verify(row, ["reasoning_control"], "两次请求均有实际档位回执")
        else:
            row["effort_status"] = "accepted"
        row.update(status="passed", message="工具规划和模拟报告均已通过。",
                   tested_at=datetime.now(UTC).isoformat(timespec="seconds"))
        row["source"] += " · 双项实测"
        session.passed[body.model] = row
    except models.ModelAccessError as exc:
        row["message"] = _http_message(exc.status_code) if exc.status_code else str(exc)
        if exc.effort_rejected and effort != "default":
            session.retry_default.add(body.model)
            row.update(effort_status="unsupported", retry_default=True,
                       message="服务未接受指定的推理档位，可改用默认参数重新测试。")
    except TimeoutError:
        row["message"] = "请求超时，请稍后重试。"
    except (ValueError, TypeError, AttributeError, RecursionError):
        row["message"] = "输出缺少必要内容、参数或执行顺序不符合要求，或两次回执型号不一致。"
    finally:
        session.testing.discard(body.model)
    _session(body.session_id)
    if row["status"] != "passed" and stage != "effort":
        checks[stage] = "failed"
        row["message"] = ("工具规划" if stage == "planning" else "报告解读") + "未通过。" + row["message"]
    row["latency_ms"] = round((monotonic() - start) * 1000)
    return row


@router.post("/sync")
async def sync(body: Sync):
    session = _session(body.session_id)
    ids = body.models
    if len(set(ids)) != len(ids) or any(
        m not in session.passed or m in session.testing for m in ids
    ):
        raise HTTPException(422, "仅可同步本次已通过工具规划和报告解读测试的型号，每项限选一次。")
    updates = [m for m in ids if m in session.installed]
    if updates and not body.confirm_updates:
        raise HTTPException(422, "请先确认更新已接入型号的能力和测试记录。")
    provider = session.provider
    fields = ("id", "name", "efforts", "default_effort", "capabilities", "context_length",
              "max_output_tokens", "source", "tested_at", "checks", "effort_status")
    additions = [models.ModelSpec(**{k: session.passed[m][k] for k in fields}) for m in ids]
    try:
        with models.model_update():
            if model_store.active():
                name = _managed_sync(session, additions, body.confirm_updates)
                _sessions.pop(body.session_id, None)
                return {"provider": provider, "name": name, "added": [m for m in ids if m not in updates],
                        "updated": updates, "catalog": models.provider_catalog()}
            if session.revision:
                raise HTTPException(409, "本机配置发生变化，请重新载入。")
            records = models.saved_models()
            specs = models._specs()
            if session.new:
                if provider in records or _match_account(session.target, specs):
                    raise HTTPException(409, "连接已存在，请从已接入模型重新解析。")
                name = _unique_name(session.name, specs)
                target = session.target
                records[provider] = models.SavedModels(
                    kind=target.kind, name=name, models=additions, secret=models.protect_key(provider, target),
                    endpoint=target.endpoint if target.kind == "custom" else "",
                )
            else:
                if (provider not in specs or not specs[provider].enabled
                        or session.target != models.model_target(provider)
                        or {m.id: m for m in specs[provider].models} != session.installed):
                    raise HTTPException(409, "原有配置已变更，请重新获取模型。")
                name = specs[provider].name
                if provider in records:
                    merged = {m.id: m for m in records[provider].models}
                    merged.update({m.id: m for m in additions})
                    records[provider].models = list(merged.values())
                else:
                    records[provider] = models.SavedModels(kind=session.target.kind, models=additions)
            models.save_models(records)
        _sessions.pop(body.session_id, None)
        return {"provider": provider, "name": name, "added": [m for m in ids if m not in updates],
                "updated": updates, "catalog": models.provider_catalog()}
    except models.ModelAccessError as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/discard")
async def discard(body: Ticket):
    _sessions.pop(body.session_id, None)
    return {"ok": True}
