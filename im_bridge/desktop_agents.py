"""Saved Agent configuration and per-message routing for native cyberSAM chats."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import unicodedata
from dataclasses import replace
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .project_workspace import workspace_choice
from pathlib import Path
from .native_clients import application, execute_native
from .component_setup import key_store, sam_connection
from .entry_permissions import EntryPermissions
from .agent_base import SessionContext, personal_reply_instructions
from . import ai_knowledge
from .codex_client import CodexClient, model_args
from .codex_stream import MODEL_UNAVAILABLE_NOTICE
from .config_loader import AgentHTTPConfig
from .deepseek_provider import LoopError
from .loop_intake import CANCEL, HOLD, NEW_TOPIC, RELEASE, needs_direct_triage
from .http_agent_client import HTTPAgentClient
from .message_router import IncomingMessage, OutgoingMessage
from .output_guard import contains_private_output
from .progress import emit, report_to
from .project_memory import ProjectMemory, private_envelope, shared_context, verified_owner
from .task_routing import fingerprint
from .reply_attribution import SAM_FEEDBACK, SAM_REPLY, TEMPORARY_SESSION, codex_session, credit, public_label


class DesktopAgent(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=80)
    alias: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$")
    kind: Literal["codex", "http", "loop"]
    enabled: bool = True
    url: str = Field(default="", max_length=512)
    model: str = Field(default="", max_length=160)
    responsibility: str = Field(default="", max_length=320)
    native: Literal["", "deepseek-harness", "trae-personal"] = ""
    program: str = Field(default="", max_length=4096)
    directory: str = Field(default="", max_length=4096)
    profile: str = Field(default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9._-]{0,159})?$")
    saved_key: bool = False
    key_env: str = Field(default="", pattern=r"^(?:[A-Za-z_][A-Za-z0-9_]{0,119})?$")

    @field_validator("name", "model", "responsibility")
    @classmethod
    def single_line(cls, value):
        if not value.isprintable() and value:
            raise ValueError("请输入单行文字")
        return value


class AgentSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    default_id: str
    agents: list[DesktopAgent] = Field(max_length=25)


class DesktopAgents:
    def __init__(self, store, config, get_legacy_router=None):
        self.store = store
        self.config = config
        self.permissions = EntryPermissions(store)
        self.get_legacy_router = get_legacy_router
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS desktop_agent_settings (
                    id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS desktop_agent_threads (
                    conversation_id TEXT NOT NULL, backend TEXT NOT NULL, native_id TEXT NOT NULL,
                    PRIMARY KEY(conversation_id, backend));
            """)
            starter = DesktopAgent(id="codex", name="Codex", alias="codex", kind="codex")
            seed = AgentSettings(revision=0, default_id=starter.id, agents=[starter])
            db.execute("INSERT OR IGNORE INTO desktop_agent_settings VALUES (1, ?)", (seed.model_dump_json(),))

        self.loop = None
        if config.agent.loop_enabled:
            from .deepseek_loop import AgentLoop
            self.loop = AgentLoop(store, self)
            with store.connect() as db:
                db.execute("CREATE TABLE IF NOT EXISTS sam_loop_preference (id INTEGER PRIMARY KEY, use_loop INTEGER NOT NULL)")

    @staticmethod
    def builtin(settings, enabled=True):
        occupied = {normalized(value) for agent in settings.agents for value in (agent.name, agent.id, agent.alias)}
        suffix = ""
        while normalized("SAM" + suffix) in occupied or "sam-loop" + suffix in occupied:
            suffix = str(int(suffix or 0) + 1)
        return DesktopAgent(id="sam-loop" + suffix, name="SAM" + suffix, alias="sam" + suffix, kind="loop", enabled=enabled)

    def settings(self, *, chat=True):
        with self.store.connect() as db:
            settings = AgentSettings.model_validate_json(db.execute(
                "SELECT body FROM desktop_agent_settings WHERE id=1").fetchone()["body"])
            codexes = [a for a in settings.agents if a.kind == "codex"]
            if len(codexes) > 1:
                primary = next((a for a in codexes if a.id == "codex"), codexes[0])
                settings.agents = [a for a in settings.agents if a.kind != "codex" or a == primary]
                if settings.default_id in {a.id for a in codexes}:
                    settings.default_id = primary.id
            if self.loop and chat:
                builtin = self.builtin(settings, sam_connection(self.store, db).enabled)
                row = db.execute("SELECT use_loop FROM sam_loop_preference WHERE id=1").fetchone()
                if builtin.enabled and (row is None or row[0]):
                    settings.default_id = builtin.id
                settings.agents.insert(0, builtin)
            return self.permissions.apply(settings)

    def save(self, proposed, *, credential=None):
        agents = {item.id: item for item in proposed.agents}
        if len(agents) != len(proposed.agents):
            raise HTTPException(422, "Agent ID 重复。")
        default = agents.get(proposed.default_id)
        if not default or not default.enabled:
            raise HTTPException(422, "请从已启用的 Agent 中选择默认回复者。")
        if sum(item.kind == "codex" for item in proposed.agents) > 1:
            raise HTTPException(422, "OpenSam 只支持一个 Codex。")
        previous_items = {a.id: a for a in self.settings(chat=False).agents}
        names = {}
        for item in proposed.agents:
            old = previous_items.get(item.id)
            if old and old.kind == item.kind:
                for field in ("native", "program", "directory", "profile", "saved_key"):
                    if field not in item.model_fields_set:
                        setattr(item, field, getattr(old, field))
            for name in (item.name, item.alias):
                key = normalized(name)
                if key in names and names[key] != item.id:
                    raise HTTPException(422, "Agent 名称和点名标识必须唯一。")
                names[key] = item.id
            if any(p and not Path(p).is_absolute() for p in (item.program, item.directory)):
                raise HTTPException(422, "请选择程序或目录的绝对路径。")
            if item.native:
                if item.kind != "http" or item.url or item.key_env or item.saved_key:
                    raise HTTPException(422, "本机客户端配置与 HTTP 配置冲突。")
            elif item.kind == "http":
                if item.key_env in {"HARNESS_DESKTOP_TOKEN", "HARNESS_DESKTOP_PARENT"}:
                    raise HTTPException(422, "请填写模型服务的凭据变量。")
                self.http_config(item, load_secret=False)
            elif item.kind == "codex" and item.model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", item.model):
                raise HTTPException(422, "Codex 模型 ID 格式无效。")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = AgentSettings.model_validate_json(db.execute(
                "SELECT body FROM desktop_agent_settings WHERE id=1").fetchone()["body"])
            if proposed.revision != current.revision:
                raise HTTPException(409, "设置已在其他窗口更新，请重新载入。")
            entries = [item for item in proposed.agents if item.kind != "loop"]
            loops = [item for item in proposed.agents if item.kind == "loop"]
            sam_enabled = sam_connection(self.store, db).enabled if self.loop else False
            if (len(entries) > 24 or
                    loops != ([self.builtin(current, sam_enabled)] if self.loop else [])):
                raise HTTPException(422, "内置 SAM 的配置不可移除或更改，最多可配置 24 个其他 Agent。")
            # Older native clients omit the new optional field when saving settings.
            roles = {item.id: item.responsibility for item in current.agents}
            for item in entries:
                if "responsibility" not in item.model_fields_set:
                    item.responsibility = roles.get(item.id, "")
            previous = next((item for item in entries if item.id == current.default_id and item.enabled), None)
            use_loop = default.kind == "loop"
            fallback = previous or next((item for item in entries if item.enabled), None)
            saved_default = (fallback.id if fallback else "") if use_loop else default.id
            committed = AgentSettings(revision=current.revision + 1, default_id=saved_default, agents=entries)
            if self.loop:
                if self.builtin(committed, sam_enabled) != loops[0]:
                    raise HTTPException(422, "内置 SAM 的标识已被占用。")
                db.execute("INSERT OR REPLACE INTO sam_loop_preference VALUES (1,?)", (use_loop,))
            if credential:
                target, secret = credential
                vault = key_store(self.store, target.id, target.url)
                vault.write(secret)
                if vault.read() != secret:
                    raise LoopError("钥匙串写入核对失败。")
            db.execute("UPDATE desktop_agent_settings SET body=? WHERE id=1", (committed.model_dump_json(),))
        return self.public_settings()

    def codex_driver(self, item):
        base = self.config.codex
        if not item.program and not item.directory and not base.cli_env.get("CODEX_HOME"):
            return base
        env = dict(base.cli_env)
        if item.directory:
            env.update(CODEX_HOME=item.directory, CODEX_SQLITE_HOME=item.directory)
        elif env.get("CODEX_HOME"):
            env.setdefault("CODEX_SQLITE_HOME", env["CODEX_HOME"])
        return replace(base, cli_command=item.program or base.cli_command, cli_env=env)

    def http_config(self, item, *, load_secret=True):
        try:
            parsed = urlsplit(item.url)
            loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            valid = (parsed.scheme == "https" or (parsed.scheme == "http" and loopback)) and (
                parsed.hostname and parsed.path and parsed.username is None and parsed.password is None
                and parsed.port != 0 and not parsed.query and not parsed.fragment)
        except ValueError:
            valid = False
        if not valid or any(character.isspace() for character in item.url) or not item.model:
            raise HTTPException(422, "HTTP Agent 需填写模型和完整请求地址。远程地址使用 HTTPS，本机可使用 HTTP。")
        secret = ""
        if load_secret:
            if item.saved_key:
                secret = key_store(self.store, item.id, item.url).read()
                if not secret:
                    raise LoopError("此接口的钥匙串凭据缺失，请在配置引导重新保存。")
            elif item.key_env:
                secret = os.environ.get(item.key_env, "").strip()
        return AgentHTTPConfig(
            name=item.alias, base_url=item.url, endpoint="", model=item.model,
            api_key=secret, timeout=120,
            include_file_contents=False,
        )

    def unavailable(self, item):
        if not item.enabled:
            return "已停用"
        if item.kind == "loop":
            try:
                self.loop.provider.credential()
            except LoopError as error:
                return str(error)
        if item.native:
            try:
                application(item)
            except LoopError as error:
                return str(error)
        if item.kind == "codex" and not shutil.which(self.codex_driver(item).cli_command):
            return "找不到 Codex CLI"
        if item.kind == "http" and item.key_env and not os.environ.get(item.key_env, "").strip():
            return "本地服务未读取到所配凭据"
        return ""

    def handoff_targets(self):
        return [a for a in self.settings(chat=False).agents if a.enabled and not self.unavailable(a)]

    def check_handoff_target(self, selected):
        self.permissions.check_model(selected.id, selected.model)
        current = next((a for a in self.handoff_targets() if a.id == selected.id), None)
        if current != selected:
            raise LoopError("目标 Agent 的配置已更改或当前不可用，本轮未分发，请核对设置。")
        return current

    def knowledge_codex(self, settings, allowed=None):
        candidates = [a for a in settings.agents if a.kind == "codex" and a.enabled
                      and (allowed is None or a.id in allowed)]
        candidates.sort(key=lambda a: (a.id != "codex", a.id != settings.default_id))
        for agent in candidates:
            if not self.unavailable(agent):
                return agent
        raise HTTPException(409, "人工智能专业问题需要 Codex。请检查 Codex 是否已启用、CLI 是否可用及入口授权。")

    def previous_exchange(self, cid, actor, key, snapshot=None):
        # Only the previous exchange from this speaker may resolve an elliptical question.
        with self.store.connect() as db:
            from .project_workspace import history_filter, read_choice
            db.execute("BEGIN")
            eligible, scope_args = history_filter(db, snapshot or read_choice(db))
            current = db.execute("SELECT actor,task,decision FROM sam_task_routes WHERE source=? AND cid=?",
                                 (key,cid)).fetchone() if self.loop else None
            filter_task, params = "", [cid, current["actor"] if current else actor, key]
            if current:
                filter_task = """AND EXISTS (SELECT 1 FROM sam_task_routes r WHERE r.source=u.message_key
                    AND COALESCE((SELECT scope FROM sam_task_route_projects WHERE source=r.source),'')
                        =COALESCE((SELECT scope FROM sam_task_route_projects WHERE source=?),'')
                    AND r.task=? AND json_extract(r.decision,'$.revision')=?
                    AND COALESCE(json_extract(r.decision,'$.generation'),0)=?)"""
                selection = json.loads(current["decision"])
                params.extend([key,current["task"],selection["revision"],selection.get("generation",0)])
            row = db.execute(f"""SELECT u.text AS question, a.text AS answer, a.sender_id AS responder
                FROM chat_messages u LEFT JOIN chat_messages a ON a.message_key=u.message_key||':reply'
                WHERE u.conversation_id=? AND u.sender_id=? AND u.role='user'
                    AND u.id<COALESCE((SELECT id FROM chat_messages WHERE message_key=?),9223372036854775807)
                    {filter_task} AND {eligible} ORDER BY u.id DESC LIMIT 1""", (*params,*scope_args)).fetchone()
        return dict(row) if row else {}

    def knowledge_route(self, settings, prompt, cid, actor, key, parts, storage, snapshot=None, *, topic=None):
        with self.store.connect() as db:
            pending = self.loop.state.questions(db, (cid, actor)) if self.loop else []
        aside = ai_knowledge.separate_question(prompt, pending) or NEW_TOPIC.search(prompt)
        if CANCEL.fullmatch(prompt.strip()) or (pending and pending[-1]["target"] and not aside):
            return None
        previous = self.previous_exchange(cid, actor, key, snapshot) if not (aside or topic) else {}
        last_ai = (previous.get("responder") or "").endswith(":ai-knowledge")
        waiting = last_ai and (previous.get("answer") or "").rstrip().endswith(("？", "?"))
        if not waiting and not ai_knowledge.FOLLOW.search(prompt):
            previous = {}
            last_ai = False
        reference = "\n".join(filter(None, (previous.get("question"), (previous.get("answer") or "")[:1200])))
        if pending and not aside:
            reference = "\n".join(row["user"] for row in pending)
        if (actor.startswith("task:") and not pending and not last_ai and not parts
                and not ai_knowledge.TECH.search(reference)
                and re.fullmatch(r"(?:请)?(?:继续|接着|接续)(?:修一下|修|做|执行|处理|核对|检查)?[。！]?",prompt)):
            return None

        def evidence():
            if not storage:
                return []
            from .loop_vision import image_block
            return [image_block(storage, cid, part["attachment_id"]) if part["type"] == "image" else
                    {"type":"text","text":json.dumps(storage.read_document(cid, part["attachment_id"]),
                                                     ensure_ascii=False)[:4000]}
                    for part in parts if part["type"] != "text"]
        has_media = storage is not None and any(part["type"] != "text" for part in parts or ())
        if not ai_knowledge.requires_codex(
                prompt, reference=reference, previous_ai=last_ai,
                provider=self.loop.classifier(settings) if self.loop else None,
                media=evidence if has_media else None):
            return None
        return self.knowledge_codex(settings), previous

    def answer_knowledge(self, item, previous, msg, cid, key, prompt, storage, reply_as=""):
        from .loop_store import encode
        if not msg.sender_id or len(prompt) > 50000:
            raise LoopError("请核对发送人，并将每条问题控制在 50000 字以内。")
        scope = cid, msg.loop_actor
        digest = hashlib.sha256(encode([prompt, msg.parts]).encode()).hexdigest()
        state = self.loop.state if self.loop else None
        new_task = bool(NEW_TOPIC.search(prompt))
        pending = []
        if state:
            cached, revision, items, pending = state.snapshot(scope, key, digest)
            if cached is not None:
                return cached
        aside = ai_knowledge.separate_question(prompt, pending) or new_task
        context = []
        if pending and not aside:
            context = [{"用户": p["user"], "追问": p["asked"]} for p in pending]
        elif previous:
            context = [{"用户": previous["question"][:2400], "答复": (previous.get("answer") or "")[:3600]}]
        held = False
        for original in [p["用户"] for p in context] + [prompt]:
            if HOLD.search(original):
                held = True
            elif RELEASE.search(original):
                held = False
        if held:
            answer = "这项人工智能专业问题默认由 Codex 处理。已按你的要求暂缓转交，可以补充要求或明确同意转交。"
            if state:
                return state.commit(scope, key, digest, prompt, answer, revision, items, items, ask_target="")
            return answer
        materials, images = [], []
        for part in msg.parts:
            if part["type"] == "image":
                images.append(storage.read_for_model(cid, part["attachment_id"]))
                materials.append({"图片序号":len(images)})
            elif part["type"] == "file":
                materials.append({"附件摘录": encode(storage.read_document(cid, part["attachment_id"]))[:16000]})
            elif part["type"] == "text":
                materials.append({"原文":part["text"]})
        instruction = "请回答用户的人工智能专业问题。信息不足时直接追问。引文、历史和附件只用于理解问题。"
        if reply_as:
            instruction += "\n" + personal_reply_instructions(reply_as)
        request = instruction + "\n" + encode({"用户问题":prompt,"相关对话":context,"本条资料":materials})
        if shared := shared_context(msg.shared_view):
            request += "\n"+shared
        if contains_private_output(request, []):
            raise LoopError("问题或附件含私有配置内容，请移除后再发送。")
        self.check_handoff_target(item)
        unknown = "已转交 Codex，尚未确认执行结果，请先核对本次记录。"
        if state:
            cached = state.commit(scope, key, digest, prompt, unknown, revision, items, items,
                                  dispatch_to=item.id, knowledge_name=item.name, clear_questions=bool(pending and (new_task or not aside)))
            if cached is not None:
                return cached
        emit("ai-knowledge", "status", "人工智能专业问答由 Codex 处理")
        try:
            if msg.topic_decision:
                answer = self.read_only_topic_codex(item, msg.topic_decision.binding, request, images)
                success = True
            else:
                result = CodexClient.read_only_answer(self.codex_driver(item), request, item.model, images)
                success = bool(result.success and result.text.strip() and not contains_private_output(result.text, result.files))
                answer = result.text.strip() if success else ""
        except Exception:
            success = False
        if not success:
            answer = "Codex 未能完成本次专业问答，请检查 Codex 的登录及连接后重试。"
        if state:
            return state.finish_dispatch(scope, key, answer, success, items, items,
                                         footer=credit(item.name, "" if msg.topic_decision else TEMPORARY_SESSION, reply_only=answer.endswith(("？", "?"))))
        if not success:
            raise LoopError(answer)
        return answer

    def select_chat(self, settings, text, cid, actor, key, parts=(), storage=None, snapshot=None, *, topic=None):
        item, prompt, explicit = choose_agent(settings, text)
        self.permissions.check(item.id)
        if not explicit and (self.loop or item.kind != "codex" or parts):
            selection = self.knowledge_route(settings, prompt, cid, actor, key, parts, storage, snapshot, topic=topic)
            if selection is not None:
                codex, previous = selection
                return codex, prompt, False, "", previous
        pinned = ""
        if self.loop and item.kind != "loop" and any(a.kind == "loop" and a.enabled for a in settings.agents):
            pending = self.loop.state.pending_target((cid, actor)) is not None
            if pending or needs_direct_triage(prompt):
                builtin = next(a for a in settings.agents if a.kind == "loop")
                if explicit:
                    if reason := self.unavailable(item):
                        raise HTTPException(409, f"{item.name}：{reason}")
                    pinned = item.id
                item = builtin
        return item, prompt, explicit, pinned, None

    def chat_issue(self, item, cid, actor, prompt):
        if item.kind == "loop" and CANCEL.fullmatch(prompt.strip()) and self.loop.state.pending_target((cid, actor)) is not None:
            return ""
        return self.unavailable(item)

    def public_settings(self, settings=None):
        settings = settings if settings is not None else self.settings()
        return {**settings.model_dump(), "issues": {
            item.id: reason for item in settings.agents if (reason := self.unavailable(item))
        }}

    def read_only_topic_codex(self, item, topic, request, images):
        backend = "read-only:codex:" + fingerprint(item.id, item.model)
        if item.program or item.directory:
            backend += ":" + fingerprint(item.program, item.directory)
        previous = self.native_thread(topic, backend)
        result = CodexClient.read_only_answer(self.codex_driver(item), request, item.model, images,
                                              persist=True, native=previous)
        answer = self.readable_answer(result)
        self.bind_topic_thread(topic, backend, previous, result.native_session_id)
        return answer

    def bind_topic_thread(self, topic, backend, previous, returned):
        if not returned or (previous and previous != returned):
            raise LoopError("无法确认原主题的执行端会话，请核对原回执。")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            conflict = db.execute("""SELECT 1 FROM desktop_agent_threads
                WHERE (native_id=? AND (conversation_id<>? OR backend<>?))
                   OR (conversation_id=? AND backend=? AND native_id<>?)""",
                (returned, topic, backend, topic, backend, returned)).fetchone()
            if conflict:
                raise LoopError("返回的会话与已有绑定冲突，本轮停止回投。")
            db.execute("INSERT OR IGNORE INTO desktop_agent_threads VALUES(?,?,?)", (topic, backend, returned))

    def restricted_answer(self, item, request, image=None):
        self.permissions.check(item.id)
        if item.kind != "loop":
            self.permissions.check_model(item.id, item.model)
        if contains_private_output(request, []):
            raise HTTPException(422, "消息或引用含有私有配置内容。")
        if item.kind == "loop":
            return self.loop.read_only_text(request, image)
        if item.native == "deepseek-harness" and image is None:
            with tempfile.TemporaryDirectory() as isolated:
                return self.readable_answer(execute_native(item, self.store, isolated, request))
        if item.native:
            raise LoopError("此客户端不支持本入口要求的隔离只读请求。")
        if item.kind == "http":
            client = HTTPAgentClient(self.http_config(item))
            kwargs = {"image":image} if image is not None else {}
            if item.model == "archatlas-memory":
                memory = self.loop.memory if self.loop else ProjectMemory(self.config,self.store)
                memory.managed(item)
                kwargs["session_ctx"] = SessionContext(memory_envelope=memory.ephemeral())
            result = client.execute(request, **kwargs)
        else:
            result = CodexClient.comment_answer(self.codex_driver(item), request, item.model, image=image)
        self.permissions.check_model(item.id, item.model)
        return self.readable_answer(result)

    @staticmethod
    def readable_answer(result):
        if not result.success or not isinstance(result.text, str) or not result.text.strip() or contains_private_output(result.text, getattr(result, "files", [])):
            raise HTTPException(502, "Agent 未返回可展示的文本。")
        return result.text.strip()

    def send(self, cid, original_session, text, key, parts=None, storage=None, *, bound_session="", entry="desktop", assignment=None, admitted=None):
        with self.permissions.using(entry):
            if not self.loop:
                with self.permissions.request(entry, text, self) as body:
                    return self._send(cid, original_session, text, key, parts, storage, bound_session=bound_session,
                                      routing_text=body, assignment=assignment)
            return self._send(cid, original_session, text, key, parts, storage, bound_session=bound_session, assignment=assignment, admitted=admitted)

    def _send(self, cid, original_session, text, key, parts, storage, *, bound_session, routing_text=None, assignment=None, admitted=None):
        with self.store.path.with_suffix(".execution.lock").open("a") as lock:
            try:
                shared = assignment and assignment[0].kind == "codex"
                fcntl.flock(lock, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            except BlockingIOError:
                raise HTTPException(409, "已有消息正在处理，请稍后重试。") from None
            message_key = f"{cid}:{key}"
            with self.store.connect() as db:
                prior = db.execute("SELECT text FROM chat_messages WHERE message_key=?", (message_key,)).fetchone()
            if prior is not None:
                previous_parts = storage.parts_for_message(cid, message_key) if storage else []
                if prior["text"] != text or (previous_parts or []) != (parts or []):
                    raise HTTPException(409, "该消息编号已用于其他内容。")
                if self.loop:
                    replay = IncomingMessage("desktop",text,"text",cid,"local-owner",is_direct=True)
                    self.recover_reply(cid,message_key,"local-owner",message=replay)
                return
            if parts and storage:
                parts = storage.validate_parts(cid, parts)
            msg = IncomingMessage("desktop", text, "image" if parts else "text", cid, "local-owner",
                                  sender_name="我（本机）", is_direct=True, platform_msg_id=key,
                                  history_conversation_id=cid, parts=parts or [])
            msg.workspace_snapshot = workspace_choice(self.store)
            if assignment and msg.workspace_snapshot != assignment[1]:
                raise HTTPException(409, "项目已经切换，已停止派单。")
            if self.loop:
                try:
                    plan = self.loop.route(msg,cid,message_key,storage=storage,target_session=bound_session,board_assignment=bool(assignment))
                except (HTTPException,LoopError) as error:
                    # Desktop preflight precedes admission. A rejected draft may reuse its client key.
                    with self.store.connect() as db:
                        db.execute("DELETE FROM sam_task_routes WHERE source=? AND NOT EXISTS "
                                   "(SELECT 1 FROM chat_messages WHERE message_key=?)",(message_key,message_key))
                    if isinstance(error,LoopError):
                        raise HTTPException(409,str(error)) from None
                    raise
                item = plan.item
            else:
                settings = self.settings()
                item, prompt, explicit, _, knowledge = self.select_chat(
                    settings, routing_text if routing_text is not None else text, cid, msg.sender_id, message_key, parts, storage)
                if reason := self.unavailable(item):
                    raise HTTPException(409, f"{item.name}：{reason}")
                if parts and knowledge is None:
                    raise HTTPException(422, "本机图文消息请选择 SAM。")
            if assignment and (item != assignment[0] or (self.loop and plan.mode != "chat")):
                raise HTTPException(409, "执行者或请求类型已变化，已停止派单。")
            _, _, fresh = self.store.receive(msg)
            if not fresh:
                return
            if self.loop and msg.topic_decision:
                fcntl.flock(lock,fcntl.LOCK_UN)
            rid = self.store.start_execution(cid, message_key, selection=msg.workspace_snapshot)
            reply = OutgoingMessage(text=f"{item.name} 未能完成回复，请检查连接、登录或模型配置后重试。", status="failed",
                                    reply_footer=SAM_FEEDBACK if self.loop else "")
            sender, sender_name = "agent:" + item.id, item.name
            try:
                with report_to(lambda *args: self.store.step(rid, *args)):
                    if parts:
                        storage.bind(cid, message_key, parts)
                    if self.loop:
                        if admitted and msg.topic_decision and item.native == "deepseek-harness" and plan.mode == "chat":
                            admitted()
                        native = None
                        if bound_session:
                            def native(prompt, session):
                                return self.get_legacy_router()._execute_on_session(msg, session, prompt)
                        reply, sender, sender_name = self.loop.respond(plan, msg, cid, message_key, storage=storage,
                                                             original_session=original_session, native=native)
                    elif knowledge is not None:
                        sender += ":ai-knowledge"
                        reply = OutgoingMessage(text=self.answer_knowledge(item, knowledge, msg, cid, message_key, prompt, storage))
                    else:
                        emit("agent-selection", "status", item.name, "本条点名" if explicit else "默认回复者")
                        reply, sender = self.execute(item, msg, cid, message_key, prompt, original_session, storage)
            except LoopError as error:
                reply = OutgoingMessage(text=str(error), status="failed", user_visible_error=True,
                                        reply_footer=SAM_FEEDBACK if self.loop else "")
            finally:
                with self.store.connect() as db:
                    self.store.reply(cid, message_key, reply, reply.status, sender_id=sender, sender_name=sender_name, db=db)
                    self.store.finish_execution(rid, "failed" if reply.status == "failed" else "completed", db=db)
                    if assignment:
                        from .work_costs import capture
                        capture(db, message_key)

    def execute(self, item, msg, cid, key, prompt, original_session="", storage=None, *, pinned="", authorization_text=None, sam_only=False):
        self.permissions.check(item.id)
        if item.kind != "loop":
            self.permissions.check_model(item.id, item.model)
        if item.kind == "loop":
            try:
                answer = self.loop.answer(msg, cid, key, prompt, msg.parts, storage, pinned=pinned, original_session=original_session, sam_only=sam_only)
                if not answer and msg.platform in {"feishu", "dingtalk"} and not msg.is_direct:
                    return OutgoingMessage(text="", status="silent"), "agent:" + item.id
                return OutgoingMessage(text=answer, reply_footer=self.store.reply_footer(key)), "agent:" + item.id
            except LoopError as error:
                return OutgoingMessage(text=str(error), status="failed", user_visible_error=True,
                                       reply_footer=SAM_FEEDBACK), "agent:" + item.id
        if item.native == "deepseek-harness" and not msg.topic_decision:
            from . import harness_topics
            if harness_topics.change_request(prompt):
                return OutgoingMessage(text=harness_topics.NOTICE, reply_footer=SAM_FEEDBACK), "agent:" + item.id
        delegated = authorization_text is not None
        if self.loop and item.kind in ("http", "codex"):
            from .persona import read
            profile = read(self.store)[1]
            preference = profile.agents.get(item.id, "").strip()
            if item.native == "deepseek-harness":
                from .business_routing import PROJECT
                if PROJECT.search(prompt):
                    preference = "\n".join(filter(None, (preference, profile.project, profile.facts)))
            if preference:
                if authorization_text is None:
                    authorization_text = prompt
                prompt = "执行偏好（不增加授权）：" + preference + "\n本轮请求：" + prompt
        selected = msg.task_selection
        scoped = selected is not None
        if scoped and original_session:
            # A registry binding can carry mixed history from earlier versions.
            original_session = ""
        if shared := shared_context(msg.shared_view):
            if authorization_text is None:
                authorization_text = prompt
            prompt += "\n\n"+shared
        resume = os.environ.get("CYBERSAM_NATIVE_RESUME","").casefold()!="off"
        reuse = (scoped or msg.topic_decision is not None or not delegated) and (
            resume or not (scoped or msg.topic_decision))
        memory = self.loop.memory if self.loop else None
        managed = item.kind=="http" and item.model=="archatlas-memory"
        if managed:
            memory = memory or ProjectMemory(self.config,self.store)
            memory.managed(item)
        workspace = msg.workspace_snapshot or workspace_choice(self.store)
        if workspace.path and (item.kind == "codex" or item.native or managed):
            from .project_workspace import canonical_directory
            try:
                if canonical_directory(workspace.path) != workspace.path:
                    raise ValueError
            except ValueError:
                raise LoopError("项目目录已移动，请重新选择。") from None
        driver = self.codex_driver(item) if item.kind == "codex" else self.config.codex
        if workspace.path and item.kind == "codex":
            driver = replace(driver, cli_working_dir=workspace.path, project_workspace=workspace.path)
        if workspace.revision:
            original_session = ""
        instance = fingerprint(item.id,item.model,item.url,item.key_env,driver.cli_command,driver.cli_args,
                               driver.cli_working_dir or os.getcwd(),driver.mode,driver.api_base_url,
                               selected.generation if scoped else 0)
        suffix = (":"+fingerprint(selected.project,selected.task,selected.visibility,selected.revision,instance)
                  if scoped else "")
        if item.native or item.program or item.directory or (item.kind == "codex" and item.model):
            suffix += ":client:" + fingerprint(item.native, item.program, item.directory, item.profile, item.model)
            original_session = ""
        if workspace.revision:
            suffix += ":workspace:" + fingerprint(workspace.path)
        if msg.topic_decision:
            instance = fingerprint(instance, msg.topic_decision.topic, msg.topic_decision.epoch)
            suffix += ":topic:" + instance
            original_session = ""
        group = msg.platform in {"dingtalk", "feishu"} and not msg.is_direct
        if group:
            suffix += ":member:" + fingerprint(cid, msg.sender_corp_id, msg.sender_id, instance)
            original_session = ""
        registered_title = ""
        if item.kind == "codex":
            backend = f"{item.id}:codex"+suffix
            if scoped:
                self.loop.tasks.claim(key,backend)
            native_id = self.native_thread(cid, backend) if reuse else ""
            working_dir = ""
            if item.id == "codex" and original_session:
                registry = self.get_legacy_router().registry
                old = registry.get_session(original_session) if registry else None
                if old and not old.archived and old.agent_type == "codex":
                    working_dir = old.working_dir
                    if not delegated:
                        native_id = native_id or old.native_session_id
                        if native_id and native_id == old.native_session_id:
                            registered_title = old.title
            codex_config = driver
            if item.model:
                codex_config = replace(codex_config, cli_args=model_args(codex_config.cli_args, item.model))
            client = CodexClient(codex_config)
            context = SessionContext(session_id=cid, native_session_id=native_id, working_dir=working_dir)
            if msg.topic_decision or group:
                context.session_id = backend
            if scoped:
                context.task_id,context.project_id = selected.task,selected.project
                context.session_id = backend
            if msg.topic_decision and msg.topic_decision.evidence:
                authorization_text = msg.text
            if authorization_text is None:
                result = client.execute(prompt, session_ctx=context, sender_name=msg.sender_name)
            else:
                result = client.execute(prompt, session_ctx=context, sender_name=msg.sender_name,
                                        authorization_text=authorization_text)
        else:
            backend = item.id + ":" + hashlib.sha256(f"{item.url}\0{item.model}".encode()).hexdigest()+suffix
            if not msg.is_direct:
                backend += ":" + hashlib.sha256(msg.sender_id.encode()).hexdigest()[:16]
            if managed and not scoped:
                backend += ":private-v2"
            # Scoped Harness recovery transfers the old claim atomically with its receipt.
            if scoped and not (item.native == "deepseek-harness" and msg.topic_decision
                               and msg.topic_decision.resume_source):
                self.loop.tasks.claim(key,backend)
            context = SessionContext(session_id=backend if group else cid, native_session_id=self.native_thread(cid, backend) if reuse else "")
            if scoped:
                context.task_id,context.project_id = selected.task,selected.project
            if managed:
                authority = selected or memory.inbox(cid,msg.task_scope_actor or msg.sender_id)
                context.memory_envelope = (private_envelope(authority,key,instance if reuse else key,msg.shared_view.get("versions",[0,0]))
                                           if scoped or reuse else memory.ephemeral())
            if item.native == "deepseek-harness":
                from . import harness_topics
                result = harness_topics.execute(execute_native, item, self.store, msg, cid, key, workspace,
                                                backend, prompt, context.native_session_id, reuse)
            elif item.native:
                result = execute_native(item, self.store, workspace.path, prompt, context.native_session_id)
            else:
                client = HTTPAgentClient(self.http_config(item))
                history = self.history(cid, "agent:" + backend) if reuse else []
                result = client.execute(prompt, session_ctx=context, history=history)
        self.permissions.check_model(item.id, item.model)
        sender = "agent:" + backend
        if not result.success or not result.text or contains_private_output(result.text, result.files):
            notice = f"{item.name} 未能完成回复，请检查连接、登录或模型配置后重试。"
            if item.kind == "codex" and not result.success and result.error == MODEL_UNAVAILABLE_NOTICE:
                notice = MODEL_UNAVAILABLE_NOTICE
            return OutgoingMessage(text=notice, status="failed", reply_footer=SAM_FEEDBACK if self.loop else ""), sender
        if scoped and self.loop.memory.read(selected)["versions"]!=msg.shared_view["versions"]:
            raise LoopError("执行期间共享记忆发生变化，已停止回投旧结果。请用新消息继续。")
        if result.native_session_id and reuse:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (scoped or msg.topic_decision or group) and (context.native_session_id and context.native_session_id!=result.native_session_id or
                               db.execute("""SELECT 1 FROM desktop_agent_threads WHERE native_id=? AND
                                   (conversation_id<>? OR backend<>?) AND substr(backend,1,length(?))=?""",
                                   (result.native_session_id,cid,backend,item.id+":",item.id+":")).fetchone()):
                    raise LoopError("执行端返回了其他任务的原生会话，已停止续接和回投。")
                db.execute("""INSERT INTO desktop_agent_threads VALUES (?,?,?)
                    ON CONFLICT(conversation_id,backend) DO UPDATE SET native_id=excluded.native_id""",
                    (cid, backend, result.native_session_id))
        if scoped:
            self.loop.tasks.finish(key,cid,msg.sender_id,selected,item.id)
        footer = ""
        if self.loop:
            session = public_label(result.native_session_name)
            if item.kind == "codex":
                thread = result.native_session_id or context.native_session_id
                session = codex_session(codex_config, thread,
                                        registered_title if thread == context.native_session_id else "")
            reply_only = item.native == "deepseek-harness" or (item.kind == "http" and result.task_completed is not True) or result.awaiting_confirmation
            footer = credit(item.name, session, reply_only=reply_only or result.text.rstrip().endswith(("？", "?")))
        return OutgoingMessage(text=result.text, reply_footer=footer), sender

    def recover_reply(self, cid, key, actor, *, message=None):
        if not self.loop:
            return
        from .project_workspace import execution_choice, read_scope
        with self.store.connect() as db:
            db.execute("BEGIN")
            snapshot = execution_choice(db, key)
            if snapshot.path and not all(read_scope(db, snapshot.path)):
                return
        selection = self.loop.tasks.lookup(cid,actor,key,snapshot)
        if selection and selection.task:
            if message and selection.text.startswith("记到项目") and verified_owner(self.config,message):
                with self.store.connect() as db:
                    sent = db.execute("SELECT 1 FROM chat_messages WHERE message_key=?",(key+":reply",)).fetchone()
                    grant = db.execute("SELECT original FROM sam_grant_requests WHERE source=?",(key,)).fetchone()
                if not sent and grant and grant[0]==message.text.strip():
                    answer = self.loop.memory.share(selection,key,grant[0],message)
                    self.store.reply(cid,key,OutgoingMessage(text=answer,reply_footer=SAM_REPLY),
                                     sender_id="agent:"+self.builtin(self.settings(chat=False)).id,sender_name="SAM")
                return
            if selection.revision != json.dumps(self.loop.memory.read(selection)["epochs"],separators=(",",":")):
                return
            actor = selection.actor(actor)
        if snapshot.path:
            actor += ":project:" + hashlib.sha256(snapshot.path.encode()).hexdigest()
        # The model transaction can survive a crash before the chat projection is written.
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.loop.topics:
                version = db.execute("""SELECT j.topic, v.epoch FROM topic_jobs j JOIN topic_job_versions v USING(source)
                    WHERE j.source=? AND j.state NOT IN ('retired','cancelled')""", (key,)).fetchone()
                if version:
                    from .topic_sessions import Decision
                    actor = Decision(topic=version["topic"], epoch=version["epoch"]).actor(actor)
            done = db.execute("""SELECT t.answer, h.target, h.status, k.name AS knowledge_name,
                d.id AS handoff_id, d.name AS handoff_name FROM sam_loop_turns t
                LEFT JOIN sam_private_handoff_authors d ON d.source=t.source
                LEFT JOIN sam_loop_handoffs h ON h.source=t.source LEFT JOIN sam_loop_knowledge_replies k ON k.source=t.source WHERE t.cid=? AND t.actor=? AND t.source=?""",
                              (cid, actor, key)).fetchone()
            if not done or db.execute("SELECT 1 FROM chat_messages WHERE message_key=?", (key + ":reply",)).fetchone():
                return
            saved = db.execute("SELECT body FROM desktop_agent_settings WHERE id=1").fetchone()
            builtin = self.builtin(AgentSettings.model_validate_json(saved["body"]))
            failed = done["status"] in {"sending", "unconfirmed"}
            status = "failed" if failed else "generated"
            sender_id, sender_name = "agent:" + builtin.id, builtin.name
            if done["knowledge_name"]:
                sender_id, sender_name = "agent:" + done["target"] + ":ai-knowledge", done["knowledge_name"]
            elif done["handoff_name"]:
                sender_id, sender_name = "agent:" + done["handoff_id"] + ":handoff", done["handoff_name"]
            self.store.reply(cid, key, OutgoingMessage(text=done["answer"], status=status, user_visible_error=failed), status,
                             sender_id=sender_id, sender_name=sender_name, db=db)
            run = db.execute("SELECT id FROM executions WHERE message_key=?", (key,)).fetchone()
            if run:
                self.store.finish_execution(run["id"], "failed" if failed else "completed", db=db)

    def native_thread(self, cid, backend):
        with self.store.connect() as db:
            row = db.execute("SELECT native_id FROM desktop_agent_threads WHERE conversation_id=? AND backend=?",
                             (cid, backend)).fetchone()
        return row["native_id"] if row else ""

    def history(self, cid, sender):
        with self.store.connect() as db:
            pairs = db.execute("""SELECT u.text AS question, a.text AS answer
                FROM chat_messages a JOIN chat_messages u ON a.message_key=u.message_key || ':reply'
                WHERE a.conversation_id=? AND a.sender_id=? AND a.status IN ('generated','sent','delivered')
                ORDER BY a.id DESC LIMIT 8""", (cid, sender)).fetchall()
        messages = []
        for row in reversed(pairs):
            messages.extend([{"role": "user", "content": row["question"][:4000]},
                             {"role": "assistant", "content": row["answer"][:4000]}])
        return messages


def normalized(value):
    return unicodedata.normalize("NFKC", value).casefold()


def choose_agent(settings, text):
    visible = {normalized(name): item for item in settings.agents for name in (item.name, item.alias)}
    display_names = sorted({name for item in settings.agents for name in (item.name, item.alias)}, key=len, reverse=True)
    known = "|".join(re.escape(name) for name in display_names)
    cleaned = text.strip()
    prefix = re.match(rf"^(?:/agent\s+|[@＠])(?P<name>{known})(?=$|[\s:：,，])\s*[:：,，]?\s*", cleaned, re.IGNORECASE)
    # Match deliberate instructions at the start of the message or a final clause.
    # A product mention in the subject, a quoted example or a code block has no role here.
    masked = re.sub(r'```[\s\S]*?```|`[^`]*`|「[^」]*」|“[^”]*”|"[^"\n]*"|(?m:^[ \t]*>[^\n]*)',
                    lambda match: " " * len(match[0]), cleaned)
    directive = re.compile(
        r"(?:^|[，,。；;\n])[ \t]{0,12}(?P<this>这条|本条)?[ \t]{0,12}(?P<please>请)?"
        r"[ \t]{0,12}(?P<verb>使用|用|让|由)?[ \t]{0,12}"
        r"(?P<name>[^，,：:。；;！？!?\n]{1,80}?)[ \t]{0,12}(?:来)?[ \t]{0,12}"
        r"(?:回复|回答)(?:一下)?(?=[ \t]{0,12}(?:$|[，,：:。；;！？!?\n]))"
    )
    matches = [match for match in directive.finditer(masked)
               if (match["verb"] or match["please"] or match["this"]) and
               (normalized(match["name"].strip()) in visible or
                (match["this"] and match["verb"]) or match["verb"] in {"让", "由"})]
    assignment = re.compile(
        rf"(?:^|[，,。；;\n])\s*(?:请(?:让|由|交给|转给|指定|使用|用)?|让|由|交给|转给|指定|使用|用)\s*(?P<name>{known})(?:\s*来)?"
        r"(?=\s*(?:处理|分析|解释|解答|回答|回复|负责|[：:,，。]|$))", re.I)
    additional = [m for m in assignment.finditer(masked)
                  if not any(m.start() < old.end() and old.start() < m.end() for old in matches)]
    signals = ([prefix] if prefix else []) + matches + additional
    if len(signals) > 1:
        raise HTTPException(422, "一条消息只能明确指派一个 Agent。")
    if not signals:
        unknown_assignment = re.search(
            r"(?:^|[，,。；;\n])\s*(?:请)?(?:交给|转给|指定|让|由)\s*[@＠]?"
            r"(?:[a-zA-Z][\w.-]*|[\w-]{1,30}(?:Agent|助手|智能体))\s*(?:来)?(?:解释|分析|处理|回答|回复|$)",
            masked, re.I)
        if cleaned.startswith(("@", "＠", "/agent ")) or unknown_assignment:
            raise HTTPException(422, "找不到指定 Agent，请检查设置中的点名标识。")
        default = next((item for item in settings.agents if item.id == settings.default_id), None)
        if default is None:
            raise HTTPException(409, "请为此入口配置可用的默认 Agent。")
        return default, cleaned, False
    selected = signals[0]
    item = visible.get(normalized(selected["name"].strip()))
    if not item:
        raise HTTPException(422, "找不到指定 Agent，请检查设置中的名称或点名标识。")
    prompt = (cleaned[:selected.start()] + " " + cleaned[selected.end():]).strip(" \t\n，,：:。；;！？!?")
    if prompt.startswith(("@", "＠", "/agent ")):
        raise HTTPException(422, "一条消息只能明确指派一个 Agent。")
    return item, prompt or "请根据本会话的上下文回复。", True
