"""Small, explicit Chinese project requests. Never infer authority from free text."""

import re
import sqlite3
from dataclasses import dataclass

from .deepseek_provider import LoopError
from .project_workspace import entry_choice, read_scope
from .work_ledger import owner_hash

GUIDE = """例如「帮我总结项目记忆《上线计划》」会建草稿。
直接执行需已授权并明确说「自动总结项目记忆《上线计划》」或「自动提取项目记忆《上线计划》的待办」。
也可发「把项目记忆《上线计划》交给 Codex：检查进度」或「把项目记忆《上线计划》拆成两项：核对风险；列出缺口」。"""
PREFIX = r"(?:(?:请|麻烦)(?:你)?)?(?:帮我)?\s*"
NOTE = r'项目记忆\s*(?:「([^「」\n]+)」|《([^《》\n]+)》|“([^“”\n]+)”|"([^"\n]+)")\s*'
PLAN = re.compile(r"^(?:请)?帮我规划[：:]\s*(.*)$", re.DOTALL)
START = re.compile(
    r"^(?:请)?帮我规划[：:]|"
    + PREFIX
    + r"(?:自动)?(?:(?:整理|总结|概括|提取|把|将|根据|基于)\s*)?项目记忆(?:\s*[「《“\"]|[里中]关于)"
)
TOPIC = re.compile(
    PREFIX
    + r"(自动)?(总结|概括|整理|提取)项目记忆[里中]关于([\w .-]{1,120}?)的(待办事项|待办|进展|摘要)[。！!]?"
)
SUMMARY = re.compile(
    PREFIX
    + r"(自动)?(总结|概括|整理|提取)\s*"
    + NOTE
    + r"(?:的?(待办事项|待办|摘要|进展))?[。！!]?"
)
ASSIGN = re.compile(
    PREFIX
    + r"(?:把|将|根据|基于)?\s*"
    + NOTE
    + r"[，,]?\s*(?:交给|指派给|让|请)\s*([\w-]+)\s*(?:[:：，,]|\s)\s*(.+)",
    re.IGNORECASE,
)
SPLIT = re.compile(
    PREFIX
    + r"(?:把|将)?\s*"
    + NOTE
    + r"拆(?:分)?成([两二三四五六2-6])项(?:任务)?\s*[:：]\s*(.+)",
    re.DOTALL,
)


@dataclass(frozen=True)
class Request:
    term: str
    titles: tuple[str, ...]
    op: str = ""
    agent: str = "codex"


def parse(text):
    if m := SUMMARY.fullmatch(text) or TOPIC.fullmatch(text):
        auto, verb, *values, kind = m.groups()
        term = next(v for v in values if v).strip()
        todo = kind in ("待办", "待办事项")
        if (
            not term
            or (verb == "提取" and not todo)
            or (verb in ("总结", "概括") and todo)
        ):
            return None
        op = "待办" if todo else "摘要"
        return Request(
            term, ("提取待办事项" if todo else "总结项目进展",), op if auto else ""
        )
    if m := ASSIGN.fullmatch(text):
        *values, agent, title = m.groups()
        return Request(
            next(v for v in values if v).strip(), (title.strip(),), agent=agent.lower()
        )
    if m := SPLIT.fullmatch(text):
        *values, count, items = m.groups()
        size = (
            int(count)
            if count.isdigit()
            else "〇一二三四五六".index(count.replace("两", "二"))
        )
        titles = tuple(x.strip() for x in re.split(r"[；;\n]", items))
        if len(titles) == size and all(titles):
            return Request(next(v for v in values if v).strip(), titles)
    return None


def resolve(db, scope, owner, request):
    if not request.term or len(request.term) > 120:
        raise LoopError("请提供 1 到 120 字的项目记忆关键词。")
    matches = db.execute(
        """SELECT n.id,n.revision FROM work_active n JOIN work_feishu_grants g ON n.id=g.note
        WHERE n.workspace=? AND n.project=? AND n.approved=1 AND g.owner=?
        AND instr(lower(substr(n.body,1,640)), lower(?))>0 LIMIT 2""",
        (*scope, owner, request.term),
    ).fetchall()
    if len(matches) != 1:
        reason = "匹配到多条记忆" if matches else "没有匹配的已授权记忆"
        raise LoopError(
            reason
            + "。请换用更具体的关键词，或发送 /project-memory 关键词 核对编号。未派单。"
        )
    row = db.execute(
        "SELECT generation FROM work_remote WHERE workspace=? AND project=?", scope
    ).fetchone()
    return (*scope, *matches[0], row[0] if row and request.op else "")


def capture(store, msg):
    """Pin the exact authorized input and automation generation before queueing."""
    if not msg.is_direct or msg.msg_type != "text" or not START.match(msg.text.strip()):
        return
    request = parse(msg.text.strip())
    if not request:
        return
    try:
        with store.connect() as db:
            db.execute("BEGIN")
            scope = read_scope(db, entry_choice(db, "feishu_dm").path)
            msg.project_intent = resolve(db, scope, owner_hash(msg.sender_id), request)
    except (sqlite3.Error, LoopError):
        # The permission-checked handler supplies the user-facing diagnosis.
        return
