"""Message router - routes IM messages to the AI agent and returns responses.

Supports two modes:
  1. Single-agent mode (default): all messages go to one agent.
  2. Session routing mode: messages are directed to specific dev sessions
     via /tasks, /sessions, /status, /to, /use, /unuse commands.
"""

from __future__ import annotations

import logging
import fcntl
import hashlib
import re
import time
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from .agent_base import AgentClient, AgentResult, ReceptionContext, ReceptionPart, SessionContext
from .output_guard import contains_private_output
from .config_loader import Config
from .reply_attribution import SAM_FEEDBACK, codex_session, credit

logger = logging.getLogger(__name__)


@dataclass
class IncomingMessage:
    platform: str
    text: str
    msg_type: str
    chat_id: str
    sender_id: str
    sender_name: str = ""
    reply_token: str = ""
    local_files: list[str] = field(default_factory=list)
    # Session routing fields
    bot_instance: str = ""
    platform_msg_id: str = ""
    reply_to_msg_id: str = ""
    raw: Any = None
    is_direct: bool = False
    sender_corp_id: str = ""
    history_conversation_id: str = ""
    parts: list[dict] = field(default_factory=list)
    attachment_error: str = ""
    attachment_loader: Callable[..., list[dict]] | None = field(default=None, repr=False)
    durable_reply: bool = False
    reception_budget_seconds: float | None = field(default=None, repr=False)  # Ephemeral, never restored across processes.
    chat_title: str = ""
    verified_memory_owner: bool = False  # Set only by the bound Weixin receiver.
    task_selection: Any = field(default=None, repr=False)
    shared_view: dict = field(default_factory=dict, repr=False)
    task_scope_actor: str = ""
    public_turn: Any = field(default=None, repr=False)
    topic_decision: Any = field(default=None, repr=False)
    topic_audience: str = ""
    topic_lane: str = ""
    workspace_snapshot: Any = field(default=None, repr=False)
    project_intent: tuple | None = field(default=None, repr=False)
    queued_revision: int | None = field(default=None, repr=False)

    @property
    def loop_actor(self):
        actor = self.task_scope_actor or self.sender_id
        return self.topic_decision.actor(actor) if self.topic_decision else actor


@dataclass
class OutgoingMessage:
    public_turn: Any = field(default=None, repr=False, init=False)
    group_guard: Any = field(default=None, repr=False, init=False)
    before_send: Any = field(default=None, repr=False, init=False)
    text: str = ""
    file_paths: list[str] = field(default_factory=list)
    status: str = "generated"
    user_visible_error: bool = False  # Only server-owned attachment errors; never provider diagnostics.
    reception_status: str = field(default="", repr=False)
    memory_state: dict | None = field(default=None, repr=False)
    checkpoint_messages: list[dict] = field(default_factory=list, repr=False)
    engineering_job_id: str = field(default="", repr=False)
    context_update_id: str = field(default="", repr=False)
    reply_footer: str = ""
    project_recall: tuple[str, str] | None = field(default=None, repr=False)  # Query and actor for Feishu delivery checks.
    inline_only: bool = False


def personal_message_body(text: str, owner: str) -> str:
    """Strip one verified DWS recipient, leaving any agent directive in the body."""
    owner = owner.strip()
    if not owner:
        return text
    # DWS can prepend the group nickname to the configured name as 昵称☞姓名.
    # The at-me event alone does not identify every @ token in a multi-mention.
    recipient = re.match(
        rf"^\s*[@＠](?:[^@＠\s]{{1,100}}☞)?{re.escape(owner)}(?=$|[\s:：,，])",
        text,
    )
    if not recipient:
        return text
    return text[recipient.end():].lstrip().lstrip(":：,，").lstrip()


class MessageRouter:
    """Routes IM messages to an AI agent, with optional session routing."""

    def __init__(self, config: Config, agent: AgentClient | None = None):
        if config.agent.type.lower() == "deepagents":
            from .sqlite_runtime import require_safe_sqlite
            require_safe_sqlite()
        self.config = config
        from .desktop_store import DesktopStore
        self.desktop_store = DesktopStore(config)
        self.agent_routing = None
        if config.agent.loop_enabled:
            from .desktop_agents import DesktopAgents
            self.agent_routing = DesktopAgents(self.desktop_store, config, lambda: self)
        self.entry_routes = self.agent_routing
        if self.entry_routes is None and config.agent.type.lower() == "codex" and config.codex.mode == "cli":
            from .desktop_agents import DesktopAgents
            self.entry_routes = DesktopAgents(self.desktop_store, config, lambda: self)
        self._attachment_store = None
        self._attachment_lock = threading.Lock()
        self.reply_runtime = None
        self.runtime = None
        from .reception_dispatcher import ReceptionDispatcher
        self.dispatcher = ReceptionDispatcher()
        if agent is not None:
            self.agent = agent
        else:
            from .agent_factory import create_agent
            self.agent = create_agent(config)
        logger.info("MessageRouter initialized with agent: %s", self.agent.name)

        self._session_enabled = config.session.enabled
        self._registry = None
        self._commands = None

        if self._session_enabled:
            from .session_registry import SessionRegistry
            from .session_commands import SessionCommands

            self._registry = SessionRegistry(config.session.db_path)
            self._commands = SessionCommands(
                self._registry,
                timezone_str=config.session.timezone,
                page_size=config.session.page_size,
            )
            self._heartbeat_timeout = config.session.heartbeat_timeout
            self._auto_register_default_session()
            logger.info("Session routing enabled (db=%s)", config.session.db_path)

    @property
    def session_enabled(self) -> bool:
        return self._session_enabled

    @property
    def registry(self):
        return self._registry

    @property
    def attachment_store(self):
        if self.config.agent.type.lower() != "deepagents" and not self.agent_routing:
            raise ValueError("Image reception is not enabled")
        with self._attachment_lock:
            if self._attachment_store is None:
                from .attachment_store import AttachmentStore
                self._attachment_store = AttachmentStore(self.config)
                self._attachment_store.cleanup()
        return self._attachment_store

    def _default_working_dir(self) -> str:
        """Prefer the agent's configured working dir (e.g. codex.cli.working_dir),
        which points at the parent of all whitelisted projects."""
        if self.config.agent.type.lower() == "deepagents":
            # A cloud receptionist has no engineering working directory. Switching
            # backend must not rewrite an existing project's root to process cwd.
            project = self._registry.get_project("imbridge-default") if self._registry else None
            if project and project.repo_entry:
                return project.repo_entry
            return self.config.codex.cli_working_dir or str(Path.cwd())
        wd = getattr(self.agent, "working_dir", "")
        return wd or str(Path.cwd())

    def _auto_register_default_session(self):
        """Auto-register a default project and session for single-user mode.

        When session routing is enabled but multi_agent_mode is false,
        this creates a default session so messages have context memory.
        """
        if not (self.config.agent.type.lower() == "deepagents"
                and self._registry.get_project("imbridge-default") is not None):
            self._registry.register_project(
                "imbridge-default",
                "IM Bridge",
                self._default_working_dir(),
            )
        sessions = self._registry.list_sessions()
        if not sessions:
            self._registry.register_session(
                project_id="imbridge-default",
                device_id="local",
                agent_type="codex" if self.config.agent.type.lower() == "deepagents" else self.agent.name,
                native_session_id="",
                working_dir=self._default_working_dir(),
                title="默认会话",
                owner="me",
            )
            logger.info("Auto-registered default session")

    def _get_or_create_default_session_id(self, msg: IncomingMessage) -> str:
        """Get the default session, auto-binding the user if needed."""
        if msg.is_direct:
            # Keep private conversation history out of the group's default Codex thread.
            identity = "\0".join((msg.platform, msg.bot_instance, msg.chat_id, msg.sender_id))
            device = "dm-" + hashlib.sha256(identity.encode()).hexdigest()[:20]
            if self.config.agent.type.lower() == "deepagents":
                existing = [s for s in self._registry.list_sessions(include_archived=True)
                            if s.project_id == "imbridge-default" and s.device_id == device]
                if existing:
                    session = next((s for s in existing if not s.archived), None)
                    if session:
                        self._registry.set_user_binding(msg.platform, msg.bot_instance, msg.chat_id,
                                                        msg.sender_id, session.session_id)
                    return session.session_id if session else ""
            session = self._registry.register_session(
                project_id="imbridge-default", device_id=device,
                agent_type="codex" if self.config.agent.type.lower() == "deepagents" else self.agent.name, native_session_id="",
                working_dir=self._default_working_dir(), title="私聊会话", owner=msg.sender_id,
            )
            self._registry.set_user_binding(msg.platform, msg.bot_instance, msg.chat_id,
                                            msg.sender_id, session.session_id)
            return session.session_id
        sessions = [s for s in self._registry.list_sessions() if not s.archived
                    and not s.device_id.startswith(("personal-", "engineering:"))]
        if not sessions:
            return ""
        default = sessions[0]

        binding = self._registry.get_user_binding(
            msg.platform, msg.bot_instance, msg.chat_id, msg.sender_id
        )
        if not binding:
            self._registry.set_user_binding(
                msg.platform, msg.bot_instance, msg.chat_id,
                msg.sender_id, default.session_id,
            )
            logger.info("Auto-bound user %s to session %s",
                        msg.sender_id, default.short_code)
        return default.session_id

    def process(self, msg: IncomingMessage, target_session_id: str = "",
                on_accepted: Callable[[], None] | None = None) -> OutgoingMessage:
        if msg.platform == "feishu-comment" or (msg.platform == "feishu" and msg.chat_id.startswith("comment:")):
            return OutgoingMessage()
        from .deepseek_provider import LoopError
        from .entry_permissions import entry_for
        from .project_workspace import ENTRY_REVISION, choice_for_entry

        entry = entry_for(msg) if msg.platform in {"feishu", "dingtalk"} else ""
        rejected = ""
        snapshot = None
        try:
            snapshot = choice_for_entry(self.desktop_store, entry)
            msg = replace(msg, workspace_snapshot=snapshot)
        except LoopError as error:
            rejected = str(error)

        # Legacy backends keep their execution serialization. Deep Agents owns
        # only a conversation lock; the background engineer owns the global slot.
        legacy = self.config.agent.type.lower() != "deepagents"
        private_topic = bool(self.agent_routing and self.agent_routing.loop and self.agent_routing.loop.topics
                             and msg.platform=="feishu" and msg.is_direct and not target_session_id)
        legacy = legacy and not private_topic
        suffix = ".execution.lock"
        if legacy and self.agent_routing and self.agent_routing.loop and self.personal_reply_rule(msg):
            # Personal built-in calls have independent state per conversation.
            suffix = f".{self.desktop_store.conversation_id(msg)}.execution.lock"
        lock_context = (self.desktop_store.path.with_suffix(suffix).open("a")
                        if legacy else nullcontext())
        with lock_context as lock:
            if legacy:
                fcntl.flock(lock, fcntl.LOCK_EX)
            personal = self.personal_reply_rule(msg)
            if msg.bot_instance.startswith("dws-personal:") and not personal:
                return OutgoingMessage()
            if personal and target_session_id:
                return OutgoingMessage()
            if not personal and msg.platform in {"dingtalk", "feishu"} and not self.desktop_store.allows(
                msg.platform, msg.is_direct, msg.chat_id, msg.sender_id, msg.sender_corp_id
            ):
                return OutgoingMessage()
            # Check normal sender and conversation permissions before reporting
            # binding problems. Revocation during the queue must not redirect work.
            if snapshot is not None and msg.queued_revision is not None and snapshot.revision != msg.queued_revision:
                rejected = "排队期间项目绑定已变更，请核对后重新发送。"
            if snapshot is not None and snapshot.revision >= ENTRY_REVISION:
                try:
                    if snapshot != choice_for_entry(self.desktop_store, entry):
                        rejected = "排队期间项目绑定已变更，请核对后重新发送。"
                    elif not self.agent_routing or self.config.agent.type.lower() == "deepagents" or target_session_id:
                        rejected = "此执行方式无法使用绑定的项目，请通过 SAM 普通私聊重试。"
                except LoopError as error:
                    rejected = str(error)
            if rejected:
                return OutgoingMessage(text=rejected, status="failed", user_visible_error=True, reply_footer=SAM_FEEDBACK)
            return self._recorded_process(msg, target_session_id, on_accepted)

    def personal_reply_rule(self, msg):
        if msg.platform != "dingtalk" or msg.is_direct:
            return None
        if not isinstance(msg.raw, dict) or msg.raw.get("type") != "user_im_message_receive_at":
            return None
        for rule in self.config.dingtalk.personal_reply_rules:
            if (msg.bot_instance == rule.bot_instance and msg.chat_id == rule.conversation_id
                    and msg.sender_id and msg.sender_id != rule.open_dingtalk_id):
                return rule
        return None

    def _recorded_process(self, msg, target_session_id, on_accepted=None):
        if self.config.agent.type.lower() == "deepagents":
            from .reception_service import process_reception
            return process_reception(self, msg, target_session_id, on_accepted)
        personal = self.personal_reply_rule(msg)
        body = personal_message_body(msg.text, personal.user_name) if personal else msg.text
        if personal and not body.strip() and not (msg.parts or msg.local_files or msg.attachment_loader):
            return OutgoingMessage()
        # Preserve the original text for history and duplicate-message checks.
        cid, key, fresh = self.desktop_store.receive(msg)
        if not fresh:
            if self.agent_routing:
                with self.desktop_store.connect() as db:
                    prior = db.execute("SELECT sender_id,text FROM chat_messages WHERE message_key=?", (key,)).fetchone()
                if prior and (prior["sender_id"],prior["text"]) != (msg.sender_id,msg.text):
                    return OutgoingMessage(text="该消息编号已用于不同内容，请用新消息提交。", status="failed",
                                           user_visible_error=True, reply_footer=SAM_FEEDBACK)
                self.agent_routing.recover_reply(cid,key,msg.sender_id,message=msg)
            return OutgoingMessage()
        if body != msg.text:
            msg = replace(msg, text=body)
        from .progress import report_to, emit
        rid = self.desktop_store.start_execution(cid, key, selection=msg.workspace_snapshot)
        try:
            if on_accepted:
                try:
                    on_accepted()
                except Exception:
                    # Optional IM acknowledgement must not block the actual answer.
                    logger.warning("Message acknowledgement failed", exc_info=False)
            with report_to(lambda *args: self.desktop_store.step(rid, *args)):
                emit("accepted", "status", "已接收，开始处理")
                sender, name = "assistant", "SAM"
                if self.agent_routing:
                    reply, sender, name = self._chat_reply(msg, cid, key, target_session_id)
                elif self.entry_routes and (result := self._legacy_entry_reply(msg, cid, key, target_session_id)) is not None:
                    reply, sender, name = result
                else:
                    reply = (self._execute_on_session(msg, target_session_id, msg.text)
                             if target_session_id else self._process_message(msg))
            self.desktop_store.reply(cid, key, reply, reply.status, sender_id=sender, sender_name=name)
            self.desktop_store.finish_execution(rid, "failed" if reply.status == "failed" else "completed")
        except Exception:
            self.desktop_store.reply(cid, key, OutgoingMessage(text="处理失败，请检查服务日志后重新发送。"), "failed")
            self.desktop_store.finish_execution(rid, "failed")
            raise
        return reply

    def _legacy_entry_reply(self, msg, cid, key, target_session_id):
        """Keep native session routing until this entry opts into its own rule."""
        from fastapi import HTTPException
        from .agent_base import personal_reply_instructions
        from .desktop_agents import choose_agent
        from .entry_permissions import entry_for

        routes = self.entry_routes
        personal = self.personal_reply_rule(msg)
        entry = "dingtalk_personal" if personal else entry_for(msg)
        try:
            with routes.permissions.request(entry, msg.text, routes) as body:
                if routes.permissions.current() is None and not routes.permissions.choice:
                    return None
                if self.session_enabled and not personal and body.startswith("/") and body.split()[0] != "/agent":
                    result = self._commands.parse_and_execute(body, msg.platform, msg.bot_instance, msg.chat_id,
                                                              msg.sender_id, msg.reply_to_msg_id)
                    if result.action != "redirect":
                        return OutgoingMessage(text=result.text), "assistant", "SAM"
                    target_session_id, body = result.target_session_id, result.payload
                item, prompt, explicit = choose_agent(routes.settings(), body)
                if target_session_id and not explicit:
                    item = next((a for a in routes.settings().agents if a.id == "codex"), item)
                routes.permissions.check_model(item.id, item.model)
                if reason := routes.unavailable(item):
                    raise HTTPException(409, reason)
                if msg.msg_type != "text" or msg.local_files or msg.attachment_error:
                    raise HTTPException(422, "此入口的当前 Agent 仅支持文字消息。")
                if personal:
                    text = routes.restricted_answer(item, personal_reply_instructions(personal.user_name) + "\n" + prompt)
                    reply, sender = OutgoingMessage(text=text), "agent:" + item.id
                else:
                    reply, sender = routes.execute(item, msg, cid, key, prompt, target_session_id)
                routes.permissions.check_model(item.id, item.model)
                return reply, sender, item.name
        except HTTPException as error:
            return OutgoingMessage(text=error.detail, status="failed", user_visible_error=True,
                                   reply_footer=SAM_FEEDBACK), "assistant", "SAM"

    def _chat_reply(self, msg, cid, key, target_session_id=""):
        from .entry_permissions import entry_for
        entry = "dingtalk_personal" if self.personal_reply_rule(msg) else entry_for(msg)
        with self.agent_routing.permissions.using(entry):
            return self._chat_reply_for_entry(msg, cid, key, target_session_id)

    def _chat_reply_for_entry(self, msg, cid, key, target_session_id):
        from fastapi import HTTPException
        from .attachment_store import AttachmentError
        from .deepseek_provider import LoopError
        from .desktop_agents import choose_agent
        from .private_assignment import private_assignment, private_entry

        routes = self.agent_routing
        personal = self.personal_reply_rule(msg)
        try:
            settings = routes.settings()
            private = not personal and private_entry(routes.config, msg)
            from .entry_permissions import named_model
            preflight, _ = named_model(msg.text, routes) if routes.permissions.active_entry else (msg.text, None)
            choice = private_assignment(settings, preflight) if private else None
            named = bool(choice.scope) if private else (choose_agent(settings, preflight)[2] if preflight.strip() and (
                not preflight.lstrip().startswith("/") or preflight.lstrip().startswith("/agent ")) else False)
            if named and not personal and msg.attachment_loader and msg.msg_type != "text":
                direct = choice.item if private else routes.select_chat(settings, preflight, cid, msg.sender_id, key, snapshot=msg.workspace_snapshot)[0]
                if direct.kind != "loop":
                    raise LoopError("此入口的图文消息请选择 SAM，或只发送文字给点名 Agent。")
            parts = msg.attachment_loader(cid) if msg.attachment_loader else msg.parts
            storage = None
            if parts:
                if any(p["type"] != "text" for p in parts):
                    storage = self.attachment_store
                    parts = storage.bind(cid, key, parts)
                msg = replace(msg, parts=parts)
            part_text = "".join(p["text"] for p in parts or [] if p["type"] == "text").strip()
            body = msg.text.strip() if named else (part_text or msg.text.strip())

            def command(text):
                return self._commands.parse_and_execute(text, msg.platform, msg.bot_instance,
                                                        msg.chat_id, msg.sender_id, msg.reply_to_msg_id)

            def native(prompt, session_id):
                if session_id:
                    return self._execute_on_session(msg, session_id, prompt)
                return self._process_message(replace(msg, text=prompt))

            plan = routes.loop.route(msg, cid, key, text=body, storage=storage,
                                     reply_as=personal.user_name if personal else "",
                                     command=command if self.session_enabled else None,
                                     target_session=target_session_id)
            session = ""
            if plan.item and plan.item.kind == "loop" and self.registry and not personal and not msg.task_selection:
                replied = self.registry.get_session_by_message(msg.platform, msg.bot_instance,
                    msg.reply_to_msg_id) if msg.reply_to_msg_id else ""
                session = self._resolve_target(msg, replied, plan.prompt)
            return routes.loop.respond(plan, msg, cid, key, storage=storage,
                                       original_session=session, native=native)
        except (AttachmentError, LoopError, HTTPException) as error:
            detail = error.detail if isinstance(error, HTTPException) else str(error)
            return OutgoingMessage(text=detail, status="failed", user_visible_error=True,
                                   reply_footer=SAM_FEEDBACK), "assistant", "SAM"

    def _reception_target(self, target):
        """Resolve a trusted engineering binding without executing or checking liveness."""
        if not self._registry:
            return None, "未启用工程会话，无法指定目标。"
        session = (self._registry.get_session_by_short_code(target.upper())
                   or self._registry.get_session(target))
        if not session:
            return None, "找不到指定会话，请使用 /sessions 查看。"
        if session.device_id.startswith("personal-"):
            return None, "该会话仅用于对应群的个人回复。"
        if session.device_id.startswith("engineering:"):
            return None, "工程任务线程仅能在原会话用 /continue <任务编号> <需求> 续接。"
        if session.archived:
            return None, "指定会话已归档，无法作为工程目标。"
        return session, ""

    def _process_reception(self, msg, cid, key, target_session_id, *,
                           prepared_parts, deadline=None, memory_state=None, engineering_submit_factory=None,
                           context_update_factory=None):
        """Text/image reception after admission, with server-owned engineering authority."""
        from .progress import emit
        deadline = deadline or time.monotonic() + self.config.agent.deepagents.turn_timeout_seconds
        personal = self.personal_reply_rule(msg)
        prompt = msg.text.strip()
        continue_job_id = ""
        parts = prepared_parts or []
        if not prompt and not msg.local_files and not parts:
            return OutgoingMessage(text="收到空消息，无内容可处理。")
        target = None
        control = prompt.split(maxsplit=2)
        if not personal and control and control[0].lower() in {"/task", "/continue"}:
            from .engineering_service import engineering_control
            response, continuation = engineering_control(self, cid, control, target_session_id)
            if response is not None:
                return response
            continue_job_id, target_session_id, prompt = continuation
        if target_session_id:
            target, error = self._reception_target(target_session_id)
            if error:
                return OutgoingMessage(text=error, status="failed")

        if self._session_enabled and not personal and not target_session_id:
            command_parts = prompt.split(maxsplit=2)
            command = command_parts[0].lower() if command_parts else ""
            if command == "/to":
                if len(command_parts) != 3:
                    return OutgoingMessage(text="用法: /to S02 <内容>")
                target, error = self._reception_target(command_parts[1])
                if error:
                    return OutgoingMessage(text=error, status="failed")
                prompt = command_parts[2].strip()
            else:
                # Reject personal targets before command execution can read or bind them.
                if command in {"/use", "/status"}:
                    requested = prompt.split(maxsplit=1)
                    candidate = requested[1].strip() if len(requested) > 1 else ""
                    if command == "/use" and not candidate:
                        candidate = self._registry.get_user_binding(
                            msg.platform, msg.bot_instance, msg.chat_id, msg.sender_id)
                    if candidate:
                        _, error = self._reception_target(candidate)
                        if error:
                            return OutgoingMessage(text=error, status="failed")
                result = self._commands.parse_and_execute(
                    text=prompt, platform=msg.platform, bot_instance=msg.bot_instance,
                    chat_id=msg.chat_id, user_id=msg.sender_id, reply_to_msg_id=msg.reply_to_msg_id)
                if result.handled:
                    return self._result_to_outgoing(AgentResult(True, text=result.text), private_status="failed")

            if target is None:
                reply_session = (self._registry.get_session_by_message(
                    msg.platform, msg.bot_instance, msg.reply_to_msg_id) if msg.reply_to_msg_id else "")
                resolved = self._resolve_target(msg, reply_session, prompt)
                if resolved:
                    target, error = self._reception_target(resolved)
                    if error:
                        return OutgoingMessage(text=error, status="failed")
                elif not self.config.session.multi_agent_mode:
                    if msg.is_direct:
                        target, _ = self._reception_target(self._get_or_create_default_session_id(msg))
                    else:
                        target = next((s for s in self._registry.list_sessions()
                                       if not s.archived and not s.device_id.startswith(("personal-", "engineering:"))), None)
                        if target:
                            self._registry.set_user_binding(msg.platform, msg.bot_instance, msg.chat_id,
                                                            msg.sender_id, target.session_id)
        if target is not None:
            self.desktop_store.bind(cid, target.session_id)

        # Reception history belongs to the transport conversation, never the shared
        # engineering session. Personal messages never parse commands or select a job.
        from .reception_context import image_page, memory_sources, recall_resolver
        catalog = image_page(self.desktop_store, cid, current_key=key, message_limit=4)["images"]
        sources = memory_sources(self.desktop_store, cid, key, memory_state or {},
                                 extra_keys=[p["source_message_key"] for p in catalog])
        from .memory_queue import has_pending
        with self.desktop_store.connect() as db:
            pending_memory = has_pending(db, cid)
        from .reception_context import document_context
        documents, resolve_document = document_context(self.desktop_store, self.attachment_store, cid, key)
        context = ReceptionContext(conversation_id=cid, message_key=key, memory_pending=pending_memory,
            document_catalog=documents, document_resolver=resolve_document,
            sender_id=msg.sender_id, platform=msg.platform, bot_instance=msg.bot_instance,
            reply_as=personal.user_name if personal else "",
            history=self.desktop_store.reception_history(cid, key, self.config.agent.deepagents.history_messages),
            target_session_id=target.session_id if target else "", original_text=msg.text,
            parts=tuple(ReceptionPart(p["type"], text=p.get("text", ""),
                                      attachment_id=p.get("attachment_id", "")) for p in parts),
            attachment_resolver=recall_resolver(self.attachment_store, cid, parts),
            deadline_monotonic=deadline, memory_state=memory_state or {}, memory_sources=sources,
            attachment_catalog=tuple(catalog), attachment_page=lambda before: image_page(
                self.desktop_store, cid, before, current_key=key), continue_job_id=continue_job_id)
        if engineering_submit_factory is not None:
            context = replace(context, engineering_submit=engineering_submit_factory(context))
        if continue_job_id and context_update_factory is not None:
            from .memory_queue import has_pending
            with self.desktop_store.connect() as db:
                if has_pending(db, cid):
                    return OutgoingMessage(text="历史上下文尚未核对，暂不能续接工程。请稍后重试。", reception_status="awaiting_user")
            receipt = context_update_factory(context)
            return OutgoingMessage(text=receipt["text"], reception_status="answered",
                                   context_update_id=receipt["context_update_id"])
        try:
            result = self.agent.execute_reception(prompt, context=context, file_paths=msg.local_files)
        except Exception:
            logger.warning("Reception failed; provider diagnostics omitted")
            emit("reception", "plan", "理解消息与上下文", status="failed")
            emit("reception:failed", "status", "接待处理失败", status="failed")
            return OutgoingMessage(text="接待处理失败，请稍后重试。", status="failed")
        if not result.success:
            emit("reception", "plan", "理解消息与上下文", status="failed")
            emit("reception:failed", "status", "接待处理失败", status="failed")
            return OutgoingMessage(text=("图片无法读取或超出本轮图片限制，请重新上传；未生成看图结论。"
                if result.reception_status == "attachment_failed" else "接待处理失败，请稍后重试。"), status="failed",
                user_visible_error=result.reception_status == "attachment_failed")
        reply = self._result_to_outgoing(result, private_status="failed")
        if reply.status == "failed":
            emit("reception", "plan", "理解消息与上下文", status="failed")
            emit("reception:failed", "status", "接待结果未通过检查", status="failed")
            return reply
        titles = {"answered": "接待已回答", "awaiting_user": "等待补充上下文",
                  "engineering_simulated": "工程交接验证完成（未执行）", "engineering_queued": "工程任务已接收"}
        if result.reception_status not in titles or (personal and result.reception_status.startswith("engineering_")):
            emit("reception", "plan", "理解消息与上下文", status="failed")
            emit("reception:failed", "status", "接待状态未通过检查", status="failed")
            return OutgoingMessage(text="接待结果状态无效，请重新说明需求。", status="failed")
        emit("reception", "plan", "理解消息与上下文", status="completed")
        emit("reception:" + result.reception_status, "status", titles[result.reception_status])
        reply.reception_status = result.reception_status
        reply.memory_state = getattr(result, "memory_state", None)
        reply.checkpoint_messages = getattr(result, "checkpoint_messages", [])
        reply.engineering_job_id = getattr(result, "engineering_job_id", "")
        return reply

    def _process_message(self, msg: IncomingMessage) -> OutgoingMessage:
        logger.info(
            "Processing %s message from %s (type=%s, files=%d)",
            msg.platform,
            msg.sender_name or msg.sender_id,
            msg.msg_type,
            len(msg.local_files),
        )

        prompt = msg.text.strip()
        if not prompt and msg.local_files:
            prompt = "请处理这些文件。"
        if not prompt:
            return OutgoingMessage(text="收到空消息，无内容可处理。")

        rule = self.personal_reply_rule(msg)
        if rule:
            # Never parse /to, /use or quoted mappings into another group's context.
            if not self._session_enabled:
                result = self.agent.execute(prompt, msg.local_files,
                    session_ctx=SessionContext(reply_as=rule.user_name), sender_name=msg.sender_name)
                return self._result_to_outgoing(result)
            identity = rule.bot_instance + "\0" + rule.conversation_id
            device = "personal-" + hashlib.sha256(identity.encode()).hexdigest()[:20]
            session = next((s for s in self._registry.list_sessions() if s.device_id == device), None)
            if session is None:
                session = self._registry.register_session(
                    project_id="imbridge-default", device_id=device,
                    agent_type=self.agent.name, native_session_id="", working_dir=self._default_working_dir(),
                    title=rule.name or "个人群回复", owner=rule.user_id)
            return self._execute_on_session(msg, session.session_id, prompt)

        if self._session_enabled:
            return self._process_with_sessions(msg, prompt)
        return self._process_single(msg, prompt)

    def _process_single(self, msg: IncomingMessage, prompt: str) -> OutgoingMessage:
        """Single-agent mode: all messages go to one agent."""
        result: AgentResult = self.agent.execute(
            prompt, msg.local_files, sender_name=msg.sender_name
        )
        return self._native_result(result)

    def _process_with_sessions(self, msg: IncomingMessage, prompt: str) -> OutgoingMessage:
        """Session routing mode: parse commands, resolve targets, dispatch."""

        # Dedup check: silently ignore duplicates (no reply)
        if msg.platform_msg_id and self._registry.is_command_seen(
            msg.platform, msg.bot_instance, msg.platform_msg_id
        ):
            logger.info("Duplicate message %s, skipping", msg.platform_msg_id)
            return OutgoingMessage(text="")

        self._registry.record_command(
            msg.platform, msg.bot_instance, msg.platform_msg_id
        )

        # Check for reply-to message routing
        reply_session_id = ""
        if msg.reply_to_msg_id:
            reply_session_id = self._registry.get_session_by_message(
                msg.platform, msg.bot_instance, msg.reply_to_msg_id
            )

        # Parse IM commands
        cmd_result = self._commands.parse_and_execute(
            text=prompt,
            platform=msg.platform,
            bot_instance=msg.bot_instance,
            chat_id=msg.chat_id,
            user_id=msg.sender_id,
            reply_to_msg_id=msg.reply_to_msg_id,
        )

        if cmd_result.handled:
            if cmd_result.action == "redirect":
                return self._execute_on_session(
                    msg, cmd_result.target_session_id, cmd_result.payload
                )
            # Query/bind/unbind responses
            self._registry.update_command_state(
                msg.platform, msg.bot_instance, msg.platform_msg_id, "done"
            )
            return OutgoingMessage(text=cmd_result.text)

        # Normal message - resolve target session
        target_session_id = self._resolve_target(msg, reply_session_id, prompt)

        if not target_session_id:
            if self.config.session.multi_agent_mode:
                sessions = [s for s in self._registry.list_sessions() if not s.archived]
                if not sessions:
                    return OutgoingMessage(
                        text="尚无已接入的开发会话，请先在开发工具中登记或绑定会话。"
                    )
                return OutgoingMessage(
                    text="请指定目标会话。发送 /sessions 查看可用会话，"
                         "或使用 /to S02 <内容> / /use S02 指定目标。"
                )
            # Auto-bind to default session for context memory
            target_session_id = self._get_or_create_default_session_id(msg)
            if not target_session_id:
                return self._process_single(msg, prompt)

        return self._execute_on_session(msg, target_session_id, prompt)

    def _resolve_target(self, msg: IncomingMessage,
                        reply_session_id: str, prompt: str) -> str:
        """Resolve target session per the routing rules:

        1. Reply-to message mapping (highest priority for normal messages)
        2. User binding (/use)
        3. No match -> empty (caller handles)
        """
        if reply_session_id:
            session = self._registry.get_session(reply_session_id)
            if session and not session.archived:
                return reply_session_id
            logger.info("Reply-to session %s not found or archived", reply_session_id)

        binding = self._registry.get_user_binding(
            msg.platform, msg.bot_instance, msg.chat_id, msg.sender_id
        )
        if binding:
            session = self._registry.get_session(binding)
            if session and not session.archived:
                return binding

        return ""

    def _execute_on_session(self, msg: IncomingMessage,
                            session_id: str, prompt: str) -> OutgoingMessage:
        """Execute the prompt on a specific session."""
        session = self._registry.get_session(session_id)
        if not session:
            return OutgoingMessage(text=f"找不到会话 {session_id}")
        if session.device_id.startswith("engineering:"):
            return OutgoingMessage(text="该线程由工程任务管理，不能从旧执行入口启动。")
        personal = self.personal_reply_rule(msg)
        if session.device_id.startswith("personal-"):
            identity = personal.bot_instance + "\0" + personal.conversation_id if personal else ""
            if not identity or session.device_id != "personal-" + hashlib.sha256(identity.encode()).hexdigest()[:20]:
                return OutgoingMessage(text="该会话仅用于对应群的个人回复。")
        self.desktop_store.bind(self.desktop_store.conversation_id(msg), session_id)

        if session.archived:
            return OutgoingMessage(text=f"会话 {session.short_code} 已归档")

        conn_state = self._registry.get_effective_connection_state(
            session_id, self._heartbeat_timeout
        )
        if conn_state == "offline":
            return OutgoingMessage(
                text=f"会话 {session.short_code} 当前离线，连接状态未知。"
            )

        self._registry.update_command_state(
            msg.platform, msg.bot_instance, msg.platform_msg_id, "processing"
        )

        task = self._registry.create_task(session_id)
        self._registry.update_task(task.task_id, status="running")

        session_ctx = SessionContext(
            session_id=session.session_id,
            short_code=session.short_code,
            native_session_id=session.native_session_id,
            working_dir=session.working_dir,
            project_id=session.project_id,
            device_id=session.device_id,
            task_id=task.task_id,
            reply_as=personal.user_name if personal else "",
        )

        try:
            result: AgentResult = self.agent.execute(
                prompt, msg.local_files, session_ctx=session_ctx,
                sender_name=msg.sender_name
            )
        except Exception:
            self._registry.update_task(task.task_id, status="failed")
            self._registry.update_command_state(
                msg.platform, msg.bot_instance, msg.platform_msg_id, "failed"
            )
            raise

        if msg.platform_msg_id:
            self._registry.record_message_mapping(
                msg.platform, msg.bot_instance, msg.chat_id,
                msg.platform_msg_id, session_id, task.task_id,
            )

        if result.success:
            self._registry.update_task(task.task_id, status="succeeded")
            # Save Codex thread_id for context memory on subsequent calls
            if result.native_session_id and not session.native_session_id:
                self._registry.set_native_session_id(session_id, result.native_session_id)
                logger.info("Saved native_session_id %s to session %s",
                            result.native_session_id, session.short_code)
        else:
            self._registry.update_task(task.task_id, status="failed")

        self._registry.update_command_state(
            msg.platform, msg.bot_instance, msg.platform_msg_id, "done"
        )

        return self._native_result(result, session=session)

    def _native_result(self, result, *, session=None, agent_name="Codex"):
        if not self.agent_routing:
            return self._result_to_outgoing(result)
        reply = self._result_to_outgoing(result, private_status="failed")
        if reply.status == "failed":
            reply.reply_footer = SAM_FEEDBACK
        else:
            thread = result.native_session_id or (session.native_session_id if session else "")
            title = codex_session(self.config.codex, thread, session.title if session else "")
            reply.reply_footer = credit(agent_name, title,
                                        reply_only=result.awaiting_confirmation or reply.text.rstrip().endswith(("？", "?")))
        return reply

    @staticmethod
    def _result_to_outgoing(result: AgentResult, *, private_status="generated") -> OutgoingMessage:
        if contains_private_output(result.text + "\n" + result.error, result.files):
            return OutgoingMessage(text="本次结果含后台配置或凭证内容，已拦截，未向群聊返回。请仅查询业务状态或脱敏日志。",
                                   status=private_status)
        if not result.success:
            logger.error("Agent error: %s", result.error)
            return OutgoingMessage(text=f"[处理失败] {result.error}", status="failed")
        return OutgoingMessage(
            text=result.text or "(无输出)",
            file_paths=result.files,
        )
