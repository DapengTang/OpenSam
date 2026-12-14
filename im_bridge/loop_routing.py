"""Execution decisions made at the CyberSAM Agent Loop boundary."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import HTTPException

from . import ai_knowledge
from .feishu_comment_context import CommentImage
from .loop_vision import vision_part
from .loop_intake import NEW_TOPIC, vague_direct_request

if TYPE_CHECKING:
    from .desktop_agents import DesktopAgent
    from .answer_followup import Answer


@dataclass(frozen=True)
class ReadScope:
    """An adapter may release its evidence only to these read-only responders."""
    surface: str
    allowed: tuple[str, ...]
    reference: str = ""
    previous_target: str = ""
    has_image: bool = False
    default_id: str = ""
    image: CommentImage | None = None
    selected_quote: str = ""


@dataclass(frozen=True)
class LoopRoute:
    item: DesktopAgent | None
    prompt: str
    mode: str = "chat"
    explicit: bool = False
    pinned: str = ""
    knowledge: dict | None = None
    session: str = ""
    reply_as: str = ""
    task_agent: str | None = None  # None leaves the task delegation alone, empty clears it.
    routing_snapshot: tuple[str, int, int, int] | None = None
    routing_reason: str = ""
    sam_only: bool = False
    project_query: str = ""
    entry: str = ""
    model_choice: tuple[str, str] | None = None
    answer_view: Answer | None = None


def scoped_route(loop, settings, text, scope):
    from .desktop_agents import choose_agent

    routes = loop.routes
    builtin = next(item for item in settings.agents if item.kind == "loop")
    allowed = set(scope.allowed)
    # The chat preference and the comment responder allowlist have separate owners.
    if scope.default_id:
        settings = settings.model_copy(update={"default_id": scope.default_id})
    elif settings.default_id not in allowed:
        configured = routes.settings(chat=False).default_id
        eligible = [agent.id for agent in settings.agents if agent.enabled and agent.id in allowed]
        if configured not in eligible:
            if builtin.id in eligible:
                configured = builtin.id
            elif len(eligible) == 1:
                configured = eligible[0]
        settings = settings.model_copy(update={"default_id": configured})
    item, prompt, explicit = choose_agent(settings, text)
    pending = scope.previous_target if not explicit and not NEW_TOPIC.search(prompt) else ""
    if pending:
        item = next((agent for agent in settings.agents if agent.id == pending), None)

    def evidence():
        return [vision_part(scope.image.data, scope.image.mime)] if scope.image else []

    classifier = loop.classifier(settings) if builtin.enabled and builtin.id in allowed and (not scope.has_image or scope.image) else None
    unclear = not prompt or vague_direct_request(prompt)
    if not unclear and not explicit and not pending and ai_knowledge.requires_codex(
            prompt, reference=scope.reference,
            provider=classifier, media=evidence if scope.has_image else None):
        item = routes.knowledge_codex(settings, allowed)
    if item is None or item.id not in allowed or not item.enabled:
        raise HTTPException(409, f"该 Agent 未获{scope.surface}使用授权或当前不可用。")
    pin = item.id if explicit or pending else ""
    if unclear:
        question = "你希望我处理什么问题？请说明要看的内容，以及希望得到的结果。"
        return LoopRoute(item, question, "clarify", explicit, pin)
    if reason := routes.unavailable(item):
        raise HTTPException(409, f"{item.name}：{reason}")
    return LoopRoute(item, prompt, "read_only", explicit, pin)
