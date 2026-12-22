"""内置服务延续原 YAML。外部注册、授权与独立凭据仅保存在本机。"""
import os
import re
import tempfile
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from riskapp.integrations.mcp.client import (
    BUILTIN_TITLES,
    EXTERNAL_PREFIX,
    SERVICE_NAMES,
    TOOL_NAME,
    DirectoryUpdate,
    Timeout,
    external_url,
    local_url,
)


class Service(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    enabled: bool = True
    timeout: Timeout = 10

    @field_validator("url")
    @classmethod
    def check_local_url(cls, value):
        return local_url(value)


class Registry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    services: dict[str, Service]
    allowlist: set[str]

    @field_validator("services")
    @classmethod
    def check_names(cls, values):
        if any(not re.fullmatch(r"[a-z][a-z0-9]*", name) for name in values):
            raise ValueError("服务名仅允许小写字母和数字")
        return values


class ExternalService(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label: str = Field(min_length=1, max_length=48)
    url: str
    enabled: bool
    timeout: Timeout
    auth: Literal["none", "bearer"]
    secret: str | None = Field(default=None, repr=False)
    allowed: list[str] = Field(max_length=256)

    @model_validator(mode="after")
    def check(self):
        if external_url(self.url) != self.url or not self.label.strip() or not self.label.isprintable():
            raise ValueError("本机外部服务配置无效")
        if (self.auth == "bearer") != bool(self.secret):
            raise ValueError("外部服务认证配置不完整")
        return self

    def token(self, name):
        if self.secret is None:
            return None
        from riskapp.integrations.models.client import ModelAccessError, ModelTarget, _unprotect_key
        try:
            return _unprotect_key("gateway:" + name, ModelTarget("mcp", self.url, ""), secret=self.secret)
        except ModelAccessError:
            raise DiscoveryFailed("credential") from None


EXT = TypeAdapter(dict[str, ExternalService])


class ConfigConflict(Exception):
    """用户打开设置之后，运行目录或磁盘配置已变化。"""


class DiscoveryFailed(Exception):
    """只传递有限的错误代号，不包含请求头、磁盘路径或原始服务响应。"""


def external_service(name, item, current):
    """沿用凭据要求前缀和目标地址都不变，不能借地址编辑转发旧凭据。"""
    secret = None
    if item.auth == "bearer":
        if item.token is not None:
            from riskapp.integrations.models.client import ModelAccessError, ModelTarget, protect_key
            try:
                secret = protect_key("gateway:" + name, ModelTarget("mcp", item.url, item.token))
            except ModelAccessError:
                raise DiscoveryFailed("credential") from None
        elif current and current.url == item.url and current.auth == "bearer":
            secret = current.secret
        else:
            raise DiscoveryFailed("credential")
    return ExternalService(
        label=item.label.strip(), url=item.url, enabled=getattr(item, "enabled", True), timeout=item.timeout,
        auth=item.auth, secret=secret, allowed=sorted(getattr(item, "allowed", ())),
    )


def _load_yaml(raw):
    # YAML 的重复键默认会被覆盖，此处明确拒绝以免同一服务意外重定向。
    class UniqueKeys(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            keys = [self.construct_object(key) for key, _ in node.value]
            if len(set(keys)) != len(keys):
                raise ValueError("配置存在重复键")
            return super().construct_mapping(node, deep)

    return yaml.load(raw.decode("utf-8-sig"), Loader=UniqueKeys)


def read_config(path):
    return Registry.model_validate(_load_yaml(Path(path).read_bytes()))


def _edit_yaml(raw, current, candidate):
    """按 YAML 节点位置更新单值，保留注释、换行和只读地址。"""
    if current == candidate:
        return raw
    text = raw.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    nodes = {k.value: v for k, v in yaml.compose(text, Loader=yaml.SafeLoader).value}
    edits = []
    for key, service in nodes["services"].value:
        name = key.value
        patch = []
        for field in ("timeout", "enabled"):
            value = getattr(candidate.services[name], field)
            if value == getattr(current.services[name], field):
                continue
            scalar = (str(int(value)) if value.is_integer() else str(value)) if field == "timeout" else str(value).lower()
            node = next((v for k, v in service.value if k.value == field), None)
            if node is not None:
                edits.append((node.start_mark.index, node.end_mark.index, scalar))
            else:
                patch.append(field + ": " + scalar)
        if patch:
            mark = service.value[0][0].start_mark
            separator = ", " if service.flow_style else newline + " " * mark.column
            edits.append((mark.index, mark.index, separator.join(patch) + separator))

    if candidate.allowlist != current.allowlist:
        node = nodes["allowlist"]
        kept = [n.value for n in node.value if n.value in candidate.allowlist]
        aliases = list(dict.fromkeys(kept + sorted(candidate.allowlist.difference(kept))))
        # 序列中的注释按原顺序保留。不能在 YAML 流式集合中直接写块序列。
        start = node.start_mark.index
        end = node.end_mark.index if node.flow_style else node.value[-1].end_mark.index
        comments = []  # 仅截取节点之间的注释，不改动后续内容
        for line in text[start:end].splitlines():
            if "#" in line:
                comments.append(line[line.index("#"):])
        if node.flow_style or not aliases:
            content = yaml.safe_dump(aliases, default_flow_style=True, width=10000).strip()
            if not node.flow_style and not node.start_mark.column:
                content = "  " + content
        else:
            separator = newline + " " * node.start_mark.column
            content = separator.join("- " + item for item in aliases)
        if comments:
            separator = newline + " " * node.start_mark.column
            content = separator.join(comments + [content])
        edits.append((start, end, content))
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    changed = text.encode("utf-8")
    if Registry.model_validate(_load_yaml(changed)) != candidate:
        raise ValueError("更新包含非预期字段")
    return changed


def _revision(raw, extra):
    # 老版网页和只含内置项的安装继续使用原 YAML 的 SHA-256。
    return sha256(raw if not extra else raw + b"\0" + extra).hexdigest()


@contextmanager
def _stage(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".gateway-", delete=False) as f:
            tmp = Path(f.name)
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        yield tmp
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


class GatewayFiles:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.external = self.path.parent / "local" / (self.path.name + ".external.json")

    def _read(self):
        raw = self.path.read_bytes()
        try:
            extra = self.external.read_bytes()
        except FileNotFoundError:
            extra = None
        return raw, extra

    def read(self):
        raw, extra = self._read()
        cfg = Registry.model_validate(_load_yaml(raw))
        exts = EXT.validate_json(extra) if extra is not None else {}
        for name, service in exts.items():
            if not re.fullmatch(EXTERNAL_PREFIX, name) or any(
                not re.fullmatch(name + "__" + TOOL_NAME, t) for t in service.allowed
            ):
                raise ValueError("外部服务或工具名格式错误")
        return cfg, exts, _revision(raw, extra)

    def unchanged(self, revision):
        if _revision(*self._read()) != revision:
            raise ConfigConflict

    def candidate(self, cfg, existing, update):
        new = cfg.model_copy(deep=True)
        if not isinstance(update, DirectoryUpdate):
            if not update.timeouts.keys() <= cfg.services.keys():
                raise ConfigConflict
            for name, seconds in update.timeouts.items():
                new.services[name].timeout = seconds
            return new, existing
        if not set(SERVICE_NAMES) <= cfg.services.keys():
            raise ConfigConflict
        new.allowlist.difference_update(BUILTIN_TITLES)
        exts = {}
        for name, item in update.services.items():
            if name in SERVICE_NAMES:
                new.services[name].enabled = item.enabled
                new.services[name].timeout = item.timeout
                new.allowlist.update(item.allowed)
            else:
                exts[name] = external_service(name, item, existing.get(name))
        return new, exts

    def commit(self, revision, cfg, candidate, existing, exts):
        raw, extra = self._read()
        if revision != _revision(raw, extra):
            raise ConfigConflict
        changed = _edit_yaml(raw, cfg, candidate)
        ext_data = extra if existing == exts else EXT.dump_json(exts, exclude_none=True, indent=2)
        if changed == raw and extra == ext_data:
            return revision
        # 先准备两个候选文件及回滚副本，提交期间不让出事件循环。第二次替换若失败，
        # 首次替换恢复原样，运行中的目录始终在文件提交成功后才整体切换。
        with ExitStack() as pending:
            yaml_new = pending.enter_context(_stage(self.path, changed)) if changed != raw else None
            external_new = pending.enter_context(_stage(self.external, ext_data)) if ext_data != extra else None
            backup = pending.enter_context(_stage(self.path, raw)) if yaml_new and external_new else None
            self.unchanged(revision)
            if yaml_new:
                os.replace(yaml_new, self.path)
            if external_new:
                try:
                    os.replace(external_new, self.external)
                except OSError:
                    if backup:
                        os.replace(backup, self.path)
                    raise
        return _revision(changed, ext_data)
