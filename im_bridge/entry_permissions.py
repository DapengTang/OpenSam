"""Responder permissions per interaction surface, shared by the desktop app and its receivers."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache
import json
import os
from pathlib import Path
import re

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .deepseek_provider import FLASH, PRO


@dataclass(frozen=True)
class Entry:
    id: str
    name: str
    group: str
    detail: str


ENTRIES = (
    Entry("desktop", "桌面聊天", "OpenSam", "在本机聊天窗口发送消息。"),
    Entry("feishu_dm", "飞书私聊", "飞书", "在已接入的飞书私聊中回复原消息。"),
    Entry("feishu_group", "飞书群聊", "飞书", "通过群准入后，答复对群成员可见。"),
    Entry("dingtalk_dm", "钉钉私聊", "钉钉", "在已接入的钉钉私聊中回复原消息。"),
    Entry("dingtalk_group", "钉钉群聊", "钉钉", "在已准入的钉钉群回复。"),
    Entry("dingtalk_personal", "钉钉个人代回复", "钉钉", "指定群和私聊的个人代回复，消息托管使用 SAM。"),
)
BY_ID = {item.id: item for item in ENTRIES}


# IDs stay stable when a local account changes its name or alias.
SLOTS = (
    ("sam-loop", "SAM", "sam", "loop"),
    ("codex", "Codex", "codex", "codex"),
    ("deepseek-harness", "DeepSeek Harness", "deepseek", "http"),
    ("trae-personal", "TRAE 个人版", "trae", "http"),
)
SERVICE_DEFAULT = "服务默认"


def slot_agents(settings):
    used = set()
    for slot, name, alias, kind in SLOTS:
        candidates = [a for a in settings.agents if a.kind == kind and a.id not in used]
        item = next((a for a in candidates if a.id == slot), None)
        if item is None:
            item = next((a for a in candidates if a.alias.casefold() == alias or
                         re.sub(r"[\\s_-]", "", a.name.casefold()) == re.sub(r"[\\s_-]", "", name.casefold())), None)
        if item is None and kind in {"loop", "codex"}:
            item = next(iter(candidates), None)
        if item:
            used.add(item.id)
        yield slot, name, alias, kind, item


def entry_for(msg):
    if msg.platform == "desktop":
        return "desktop"
    if msg.platform in {"feishu", "dingtalk"}:
        return msg.platform + ("_dm" if msg.is_direct else "_group")
    return ""


class ModelRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    allowed: list[str] = Field(min_length=1, max_length=50)
    default: str = Field(min_length=1, max_length=160)

    def admits(self, name):
        return name in self.allowed


class EntryRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    allowed: list[str] = Field(max_length=25)
    default_id: str = Field(max_length=64)
    models: dict[str, ModelRule] = Field(default_factory=dict, max_length=25)


class EntryEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)
    rule: EntryRule | None


class EntryPermissions:
    def __init__(self, store):
        self.store = store
        self._entry = ContextVar("agent_entry", default="")
        self._choice = ContextVar("entry_model_choice", default=None)
        with store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS entry_agent_permissions(
                entry TEXT PRIMARY KEY, revision INTEGER NOT NULL, rule TEXT)""")

    def get(self, entry, db=None):
        if db is None:
            with self.store.connect() as conn:
                return self.get(entry, conn)
        row = db.execute("SELECT revision,rule FROM entry_agent_permissions WHERE entry=?", (entry,)).fetchone()
        if row is None:
            return 0, None
        return row[0], EntryRule.model_validate_json(row[1]) if row[1] else None

    @contextmanager
    def using(self, entry, choice=None):
        token = self._entry.set(entry)
        selected = self._choice.set(choice)
        try:
            yield
        finally:
            self._choice.reset(selected)
            self._entry.reset(token)

    @property
    def active_entry(self):
        return self._entry.get()

    def current(self):
        entry = self.active_entry
        return self.get(entry)[1] if entry else None

    def check(self, agent_id, entry=None):
        entry = entry or self.active_entry
        if entry and (rule := self.get(entry)[1]) is not None and agent_id not in rule.allowed:
            raise HTTPException(409, f"「{BY_ID[entry].name}」未允许此 Agent，请在「入口与 Agent」中核对。")

    def model_rule(self, agent_id):
        rule = self.current()
        return rule.models.get(agent_id) if rule is not None else None

    def check_model(self, agent_id, model):
        self.check(agent_id)
        limit = self.model_rule(agent_id)
        if limit and not limit.admits(model or SERVICE_DEFAULT):
            raise HTTPException(409, f"当前入口未允许模型 {model}。可选模型为 {'、'.join(limit.allowed)}。")

    @contextmanager
    def request(self, entry, text, routes):
        with self.using(entry):
            body, choice = named_model(text, routes) if entry else (text, None)
        with self.using(entry, choice):
            rule = self.current()
            if rule is not None and not rule.allowed:
                raise HTTPException(409, "此入口已关闭所有 Agent。")
            yield body

    @property
    def choice(self):
        return self._choice.get()

    def selected_model(self, agent_id):
        choice = self._choice.get()
        return choice[1] if choice and choice[0] == agent_id else ""

    def apply(self, settings):
        rule = self.current()
        if rule is None and not self._choice.get():
            return settings
        agents = []
        for item in settings.agents:
            permitted = rule is None or item.id in rule.allowed
            updates = {"enabled": item.enabled and permitted}
            if rule is not None and permitted and item.id in rule.models:
                updates["model"] = rule.models[item.id].default
            if chosen := self.selected_model(item.id):
                updates["model"] = chosen
            if updates.get("model") == SERVICE_DEFAULT:
                updates["model"] = ""
            agents.append(item.model_copy(update=updates))
        return settings.model_copy(update={"default_id":rule.default_id if rule is not None else settings.default_id, "agents":agents})

    def save(self, entry, edit, settings, config):
        if entry not in BY_ID:
            raise HTTPException(404, "找不到此交互入口。")
        rule = edit.rule
        if rule is not None:
            supported = {a.id for *_, a in slot_agents(settings) if a and a.enabled}
            if len(set(rule.allowed)) != len(rule.allowed) or set(rule.allowed) - supported:
                raise HTTPException(422, "请只选择已启用且支持此入口的 Agent。")
            if (rule.allowed and rule.default_id not in rule.allowed) or (not rule.allowed and rule.default_id):
                raise HTTPException(422, "默认 Agent 必须在本入口的允许名单内。")
            if set(rule.models) != set(rule.allowed):
                raise HTTPException(422, "请为每个允许的 Agent 选择可用模型和默认模型。")
            for agent in settings.agents:
                if agent.id in rule.models:
                    validate_models(agent, rule.models[agent.id], config)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            revision, _ = self.get(entry, db)
            if edit.revision != revision:
                raise HTTPException(409, "该入口的设置已更改，请重新载入。")
            db.execute("""INSERT INTO entry_agent_permissions VALUES(?,?,?)
                ON CONFLICT(entry) DO UPDATE SET revision=excluded.revision,rule=excluded.rule""",
                (entry, revision+1, rule.model_dump_json() if rule is not None else None))


MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}")


@lru_cache(maxsize=8)
def cached_codex_names(path, modified):
    try:
        models = json.loads(path.read_text()).get("models", [])
        return tuple(m["slug"] for m in models if isinstance(m, dict) and m.get("visibility") == "list"
                     and isinstance(m.get("slug"), str) and MODEL_ID.fullmatch(m["slug"]))
    except (OSError, ValueError, AttributeError, TypeError):
        return ()


def codex_models(driver):
    args = driver.cli_args
    default = ""
    for i, arg in enumerate(args):
        if arg in ("-m", "--model") and i + 1 < len(args):
            default = args[i+1]
        elif arg.startswith("--model="):
            default = arg.partition("=")[2]
    root = Path((driver.cli_env or {}).get("CODEX_HOME") or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    cache = root / "models_cache.json"
    try:
        names = cached_codex_names(cache, cache.stat().st_mtime_ns)
    except OSError:
        names = ()
    if not default:
        try:
            import tomllib
            with (root/"config.toml").open("rb") as stream:
                prefs = tomllib.load(stream)
            profile = prefs.get("profiles", {}).get(prefs.get("profile", ""), {})
            default = profile.get("model") or prefs.get("model", "")
        except (ImportError, OSError, ValueError, AttributeError):
            pass
    return default, names


def catalog(agent, config):
    if agent.kind == "loop":
        return FLASH, [FLASH, PRO], False
    if agent.kind == "codex":
        driver = config.codex
        if agent.directory:
            driver = replace(driver, cli_env={**driver.cli_env, "CODEX_HOME": agent.directory})
        cli, cached = codex_models(driver)
        default = agent.model or cli or SERVICE_DEFAULT
        return default, list(dict.fromkeys(v for v in [default, *cached] if v)), True
    default = agent.model or SERVICE_DEFAULT
    return default, [default], not agent.native and agent.model != "archatlas-memory"


def validate_models(agent, selection, config):
    _, known, editable = catalog(agent, config)
    ids = selection.allowed
    if selection.default not in ids or len({m.casefold() for m in ids}) != len(ids):
        raise HTTPException(422, f"{agent.name} 的默认模型必须在本入口的允许名单内，型号不可重复。")
    for name in ids:
        valid = bool(name and len(name) <= 160 and name.strip() == name and name.isprintable())
        valid = valid and (MODEL_ID.fullmatch(name) or name == SERVICE_DEFAULT and name in known)
        if not valid or (not editable and name not in known):
            raise HTTPException(422, f"此连接不支持所选的 {agent.name} 型号。")


def named_model(text, routes):
    """Return ordinary @ syntax plus an optional model choice for this turn only."""
    match = re.match(r"^\s*[@＠]([^\s\[【]+?)(?:\[([^\]\n]+)\]|【([^】\n]+)】)\s*[:：]?\s*(.*)$", text, re.S)
    if not match:
        return text, None
    name, model = match[1].casefold(), (match[2] or match[3]).strip()
    agent = next((a for a in routes.settings().agents if name in {a.id.casefold(), a.name.casefold(), a.alias.casefold()}), None)
    if agent is None or not agent.enabled:
        raise HTTPException(409, "当前入口没有允许点名的这个 Agent。")
    if not model or len(model) > 160:
        raise HTTPException(422, "请填写有效的型号名称。")
    routes.permissions.check_model(agent.id, model)
    validate_models(agent, ModelRule(allowed=[model], default=model), routes.config)
    return f"@{agent.alias} {match[4]}".strip(), (agent.id, model)


def inherited(entry, settings, config):
    candidates = [a for *_, a in slot_agents(settings) if a and a.enabled]
    allowed = [a.id for a in candidates]
    sam = next((a.id for a in candidates if a.kind == "loop"), "")
    if entry in {"desktop", "feishu_dm", "dingtalk_personal"} and sam:
        default = sam
    else:
        default = settings.default_id
    if default not in allowed:
        default = sam or (allowed[0] if len(allowed) == 1 else "")
    models = {}
    for a in candidates:
        current, names, _ = catalog(a, config)
        if current:
            models[a.id] = ModelRule(allowed=names, default=current)
    return EntryRule(allowed=allowed, default_id=default, models=models)


def mount_entry_permissions(app, routes, config_path):
    from .config_loader import load_config
    from .desktop_agents import DesktopAgents
    from .desktop_store import DesktopStore

    @lru_cache(maxsize=2)
    def independent(path, modified, size):
        cfg = load_config(str(path), resolve_credentials=False)
        return DesktopAgents(DesktopStore(cfg), cfg), cfg

    def receiver():
        secondary = routes.config.independent_feishu_config
        if not secondary:
            return routes, routes.config
        try:
            path = (Path(config_path).parent / secondary).resolve()
            stamp = path.stat()
            return independent(path, stamp.st_mtime_ns, stamp.st_size)
        except (ValueError, OSError) as error:
            raise HTTPException(409, "无法读取独立飞书接收配置，请先核对服务连接。") from error

    def describe(entry, backend, cfg):
        settings = backend.settings()
        revision, saved = backend.permissions.get(entry.id)
        rule = saved if saved is not None else inherited(entry.id, settings, cfg)
        agents = []
        for slot, name, alias, kind, agent in slot_agents(settings):
            model, models, editable = catalog(agent, cfg) if agent else ("", [], False)
            agents.append(dict(slot=slot, id=agent.id if agent else slot, name=name,
                               alias=agent.alias if agent else alias, kind=kind, model=model,
                               models=models, custom_models=editable, enabled=bool(agent and agent.enabled),
                               configured=agent is not None, supported=True))
        return dict(id=entry.id, name=entry.name, group=entry.group, detail=entry.detail, revision=revision,
                    inherited=saved is None, rule=rule.model_dump(), agents=agents)

    @app.get("/entry-agent-permissions")
    def get_entry_permissions():
        entries = []
        try:
            remote, cfg = receiver()
        except HTTPException as error:
            remote, cfg = None, None
            problem = error.detail
        for entry in ENTRIES:
            if not entry.id.startswith("feishu_"):
                entries.append(describe(entry, routes, routes.config))
            elif remote is not None:
                entries.append(describe(entry, remote, cfg))
            else:
                agents = [dict(slot=slot, id=slot, name=name, alias=alias, kind=kind, model="", models=[],
                               custom_models=False, enabled=False, configured=False, supported=False)
                          for slot, name, alias, kind in SLOTS]
                entries.append(dict(id=entry.id, name=entry.name, group=entry.group, detail=entry.detail,
                                    revision=0, inherited=False, rule=EntryRule(allowed=[], default_id="").model_dump(),
                                    agents=agents, unavailable=problem))
        return {"entries": entries}

    @app.put("/entry-agent-permissions/{entry_id}")
    def save_entry_permission(entry_id: str, edit: EntryEdit):
        entry = BY_ID.get(entry_id)
        if entry is None:
            raise HTTPException(404, "找不到此交互入口。")
        backend, cfg = receiver() if entry_id.startswith("feishu_") else (routes, routes.config)
        backend.permissions.save(entry_id, edit, backend.settings(), cfg)
        return describe(entry, backend, cfg)
