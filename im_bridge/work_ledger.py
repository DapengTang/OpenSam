"""Project-scoped execution index and memory outbox. Never copy raw chats into the queue."""

import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import time
import uuid
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import work_validity
from .project_workspace import _binding, canonical_directory, read_choice, read_scope


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS work_runs(
        id TEXT PRIMARY KEY, workspace TEXT NOT NULL, project TEXT NOT NULL,
        revision INTEGER NOT NULL, policy INTEGER, status TEXT NOT NULL,
        attempts INTEGER DEFAULT 0, lease_until REAL DEFAULT 0, claim TEXT DEFAULT '')""")
    db.execute("CREATE INDEX IF NOT EXISTS work_queue ON work_runs(status,lease_until)")
    db.execute(
        "CREATE INDEX IF NOT EXISTS work_project ON work_runs(workspace,project)"
    )
    db.execute("""CREATE TABLE IF NOT EXISTS work_notes(
        id TEXT PRIMARY KEY, workspace TEXT NOT NULL, project TEXT NOT NULL,
        origin TEXT NOT NULL, body TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 1, updated REAL NOT NULL, UNIQUE(workspace,project,origin))""")
    work_validity.install(db)
    db.execute("""CREATE TABLE IF NOT EXISTS work_note_history(
        note TEXT, revision INTEGER, body TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(note,revision))""")
    db.execute(
        "CREATE TABLE IF NOT EXISTS work_feishu_grants(note TEXT PRIMARY KEY,owner TEXT NOT NULL)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS note_scope ON work_notes(workspace,project,updated)"
    )


def current(db, revision=None):
    selection = read_choice(db)
    if revision is not None and selection.revision != revision:
        raise HTTPException(409, "项目已切换，请刷新后重试。")
    scope = read_scope(db, selection.path)
    if not all(scope):
        raise HTTPException(409, "请先在项目工作区选择一个有效目录。")
    return scope


def start(db, rid, cid, selection=None):
    from .memory_models import enabled_revision

    choice = selection or read_choice(db)
    if not choice.path:
        return
    workspace, project = read_scope(db, choice.path)
    if not workspace:
        return
    # External messages retain their original audience. Never export their text to another provider.
    local = db.execute(
        "SELECT 1 FROM conversations WHERE id=? AND platform='desktop'", (cid,)
    ).fetchone()
    policy = enabled_revision(db, workspace) if local else None
    db.execute(
        """INSERT INTO work_runs(id,workspace,project,revision,policy,status)
                VALUES (?,?,?,?,?,'running') ON CONFLICT(id) DO UPDATE SET status='running'
                WHERE work_runs.status='interrupted'""",
        (rid, workspace, project, choice.revision, policy),
    )


def finish(db, rid, state):
    if state == "completed":
        db.execute(
            """UPDATE work_runs SET status=CASE WHEN policy IS NULL THEN 'recorded' ELSE 'pending' END
                     WHERE id=? AND status='running'""",
            (rid,),
        )
    else:
        db.execute(
            "UPDATE work_runs SET status=? WHERE id=? AND status='running'",
            (state, rid),
        )


def clean(text):
    from .memory_models import redact_memory

    return redact_memory(text).strip()[:4000]


def process_one(store):
    from .memory_models import extract_memory

    claim = uuid.uuid4().hex
    with store.connect() as db:
        # Idle workers should not contend for SQLite's writer lock.
        if not db.execute(
            "SELECT 1 FROM work_runs WHERE status IN ('pending','processing') AND lease_until<=? LIMIT 1",
            (time.time(),),
        ).fetchone():
            return False
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        job = db.execute(
            """SELECT r.*,m.text FROM work_runs r JOIN executions e ON e.id=r.id
            LEFT JOIN chat_messages m ON m.message_key=e.message_key||':reply'
                AND m.role='assistant' AND m.conversation_id=e.conversation_id
            WHERE r.status IN ('pending','processing') AND r.lease_until<=? ORDER BY e.started_at LIMIT 1""",
            (now,),
        ).fetchone()
        if not job:
            return False
        if not db.execute(
            """SELECT 1 FROM cybersam_catalog p JOIN cybersam_catalog w ON p.root=w.path
                             WHERE p.project_id=? AND p.workspace_id=? AND p.archived=0 AND w.archived=0""",
            (job["project"], job["workspace"]),
        ).fetchone():
            db.execute(
                "UPDATE work_runs SET status='skipped', claim='' WHERE id=?",
                (job["id"],),
            )
            return True
        if job["attempts"] >= 3:
            db.execute("UPDATE work_runs SET status='error' WHERE id=?", (job["id"],))
            return True
        db.execute(
            """UPDATE work_runs SET status='processing',attempts=attempts+1,lease_until=?,claim=?
                   WHERE id=?""",
            (now + 240, claim, job["id"]),
        )
    summary = ""
    try:
        source = clean(job["text"] or "")
        if source:
            summary = clean(
                extract_memory(
                    store, job["workspace"], source, expected_revision=job["policy"]
                )
            )
        status = "extracted" if summary else "skipped"
    except Exception as exc:  # noqa: BLE001 - untrusted adapter errors must not stop other projects
        logging.getLogger(__name__).warning("未完成记忆整理 (%s)", type(exc).__name__)
        status = "pending" if job["attempts"] < 2 else "error"
    with store.connect() as db:
        changed = db.execute(
            """UPDATE work_runs SET status=?,lease_until=?,claim=''
                  WHERE id=? AND claim=? AND status='processing'""",
            (status, time.time() + 30, job["id"], claim),
        )
        if changed.rowcount and summary:
            _, duplicate, _ = submit(
                db, (job["workspace"], job["project"]), summary, job["id"]
            )
            if duplicate:
                db.execute(
                    "UPDATE work_runs SET status='duplicate' WHERE id=?", (job["id"],)
                )
    return True


def run_worker(store, stop):
    while not stop.is_set():
        try:
            if process_one(store):
                continue
        except sqlite3.Error:
            logging.getLogger(__name__).warning("暂时无法读取记忆队列，将自动重试。")
        stop.wait(3)


def approved(db, scope, query="", limit=10, *, prompt=""):
    return [
        dict(r)
        for r in db.execute(
            """SELECT id,body,updated FROM work_active
        WHERE workspace=? AND project=? AND (instr(lower(body),lower(?))>0 OR instr(topic_key,?)>0)
        ORDER BY (topic_key != '' AND instr(?,topic_key)>0) DESC,updated DESC,id LIMIT ?""",
            (
                *scope,
                query,
                work_validity.key(query) if query.strip() else query,
                work_validity.key(prompt),
                limit,
            ),
        )
    ]


def context(store, choice, prompt=""):
    if not choice or not choice.path:
        return ""
    with store.connect() as db:
        scope = read_scope(db, choice.path)
        if not all(scope):
            return ""
        return "\n".join(
            n["body"] for n in approved(db, scope, limit=5, prompt=prompt)
        )[:3600]


def owner_hash(owner):
    return hashlib.sha256(owner.encode()).hexdigest() if owner else ""


def _feishu_owner(config):
    from .feishu_task_resume import owner_id
    # The independently configured receiver, if any, is the identity authority.
    owner = owner_id(config)
    if not isinstance(owner, str) or not re.fullmatch(
        r"ou_[A-Za-z0-9_-]{1,100}", owner
    ):
        return ""
    return owner_hash(owner)


def _grant_context(db, config, choice):
    owner = _feishu_owner(config)
    binding = _binding(db, "feishu_dm")
    status = "pinned" if binding["path"] else "following"
    if not owner:
        status = "unconfigured"
    elif binding["suspended"]:
        status = "suspended"
    elif binding["path"] and binding["path"] != choice.path:
        status = "other_project"
    elif not binding["path"]:
        try:
            if canonical_directory(choice.path) != choice.path:
                status = "suspended"
        except ValueError:
            status = "suspended"
    return owner, status, binding["version"]


def _grant_state(existing, owner):
    if existing is None:
        return "none"
    if not owner:
        return "unknown"
    return "current" if existing == owner else "other"


def _grant_token(secret, context, revision, note, version, existing):
    """Bind a displayed grant decision to the receiver and note without exposing IDs."""
    owner, status, binding = context
    if status not in {"pinned", "following"} or existing == owner:
        return ""
    data = json.dumps([revision, binding, note, version, owner, existing]).encode()
    return hmac.new(secret, data, "sha256").hexdigest()


def recall(store, msg, text):
    """Manual lookup, only after private_entry and entry ACL checks. Never sent to a classifier."""
    if msg.platform != "desktop" and (
        msg.platform != "feishu"
        or not msg.is_direct
        or not msg.sender_id
        or _feishu_owner(store.config) != owner_hash(msg.sender_id)
    ):
        from .deepseek_provider import LoopError

        raise LoopError(
            "飞书本人身份未配置或已变更，请核对接收账号后在本人私聊中查询。"
        )
    with store.connect() as db:
        db.execute("BEGIN")
        return _recall(db, msg.workspace_snapshot.path, msg, text)


def recall_still_allowed(routes, msg, reply):
    """An in-flight private lookup may lose its grant between generation and delivery."""
    from .deepseek_provider import LoopError
    from .listener_controls import read_rule
    from .private_assignment import private_entry
    from .project_workspace import entry_choice

    if msg.platform == "dingtalk":
        from .work_handoff import handle
        query, actor = reply.project_recall
        try:
            return handle(routes, msg, query, actor, delivery=True) == reply.text
        except LoopError:
            return False
    if (
        msg.platform != "feishu"
        or not private_entry(routes.config, msg)
        or _feishu_owner(routes.config) != owner_hash(msg.sender_id)
    ):
        return False
    query, actor = reply.project_recall
    try:
        from .work_language import START

        if START.match(query) or query.split(maxsplit=1)[:1] == ["/project-task"]:
            from .work_handoff import handle

            return handle(routes, msg, query, actor, delivery=True) == reply.text
        with routes.store.connect() as db:
            db.execute("BEGIN")
            choice = entry_choice(db, "feishu_dm")
            _, rule = routes.permissions.get("feishu_dm", db)
            return (
                choice.revision == msg.queued_revision
                and routes.store.allows(
                    "feishu", True, msg.chat_id, msg.sender_id, db=db
                )
                and read_rule(db, "direct").enabled
                and (rule is None or actor in rule.allowed)
                and _recall(db, choice.path, msg, query) == reply.text
            )
    except LoopError:
        return False


def _recall(db, path, msg, text):
    from .deepseek_provider import LoopError

    term = text[len("/project-memory") :].strip()
    scope = read_scope(db, path)
    if not all(scope):
        raise LoopError("请先在本机选择项目工作区。")
    if msg.platform == "desktop":
        rows = approved(db, scope, term, 5)
    else:
        rows = db.execute(
            """SELECT n.id,n.body FROM work_active n JOIN work_feishu_grants g ON n.id=g.note
                   WHERE n.workspace=? AND n.project=? AND n.approved=1 AND g.owner=?
                   AND instr(lower(n.body),lower(?))>0 ORDER BY n.updated DESC LIMIT 5""",
            (*scope, owner_hash(msg.sender_id), term),
        ).fetchall()
    if rows and msg.platform == "feishu":
        return "已授权项目记忆 · 发 /project-task 查看交接用法\n" + "\n".join(
            f"编号 {r['id']}\n{r['body'][:640]}" for r in rows
        )
    return (
        "已确认的项目记忆\n" + "\n".join("· " + r["body"][:640] for r in rows)
        if rows
        else "当前项目没有匹配且已授权给此入口的记忆。"
    )


class NoteChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int
    action: Literal[
        "submit",
        "approve",
        "edit",
        "delete",
        "grant",
        "regrant",
        "revoke",
        "replace",
        "policy",
        "expire",
        "renew",
    ]
    topic: str = Field(default="", max_length=64)
    days: int | None = Field(default=None, ge=0, le=3650)
    grant_token: str = Field(default="", max_length=64, pattern=r"^[0-9a-f]*$")
    id: str = Field(default="", max_length=32)
    version: int = 0
    body: str = Field(default="", max_length=4000)
    target: str = Field(default="", max_length=32)
    target_version: int = Field(default=0, ge=0)


def identical(db, scope, text, exclude=""):
    return db.execute(
        """SELECT id,approved AND NOT expired AS approved FROM work_visible WHERE workspace=? AND project=?
           AND body=? AND id<>? ORDER BY approved DESC,updated DESC LIMIT 1""",
        (*scope, text, exclude),
    ).fetchone()


def submit(db, scope, text, origin):
    """All callers hold SQLite's write lock across duplicate check and insert."""
    text = clean(text)
    if not text:
        raise HTTPException(422, "请填写不包含凭据的记忆内容。")
    existing = db.execute(
        "SELECT id,approved AND NOT expired AS approved FROM work_visible WHERE workspace=? AND project=? AND origin=?",
        (*scope, origin),
    ).fetchone() or identical(db, scope, text)
    if existing:
        return existing[0], True, bool(existing[1])
    identity = uuid.uuid4().hex
    db.execute(
        "INSERT INTO work_notes(id,workspace,project,origin,body,updated) VALUES (?,?,?,?,?,?)",
        (identity, *scope, origin, text, time.time()),
    )
    return identity, False, False


def replace_note(db, scope, change):
    """Confirm an explicit replacement under one write lock. Keep the candidate's source."""
    statement = """SELECT * FROM work_visible WHERE workspace=? AND project=?
                   AND id=? AND revision=? AND approved=?"""
    new = db.execute(statement, (*scope, change.id, change.version, 0)).fetchone()
    old = db.execute(
        statement, (*scope, change.target, change.target_version, 1)
    ).fetchone()
    if not new or not old or old["expired"]:
        raise HTTPException(409, "候选或原记忆已变更，请刷新后重新核对两条内容。")
    if identical(db, scope, old["body"], old["id"]) or identical(
        db, scope, new["body"], new["id"]
    ):
        raise HTTPException(409, "项目中存在内容相同的旧记录，请先核对并删除重复项。")

    work_validity.activate(db, scope, new, old)
    # Move both histories onto the surviving ID. The replaced text is always the
    # newest historical version, even when the candidate was edited many times.
    offset = new["revision"] - 1
    db.execute(
        "UPDATE work_note_history SET note=?,revision=revision+? WHERE note=?",
        (new["id"], offset, old["id"]),
    )
    db.execute(
        "INSERT INTO work_note_history(note,revision,body,updated) VALUES(?,?,?,?)",
        (new["id"], offset + old["revision"], old["body"], old["updated"]),
    )
    db.execute(
        "DELETE FROM work_feishu_grants WHERE note IN (?,?)", (old["id"], new["id"])
    )
    db.execute("DELETE FROM work_notes WHERE id=?", (old["id"],))
    db.execute(
        "UPDATE work_notes SET approved=1,revision=?,updated=? WHERE id=?",
        (new["revision"] + old["revision"], time.time(), new["id"]),
    )


def mount(app, store):
    grant_secret = secrets.token_bytes(32)

    @app.get("/work-ledger")
    def ledger(q: str = "", approved_only: bool = False, expired_only: bool = False):
        with store.connect() as db:
            db.execute("BEGIN")
            choice = read_choice(db)
            scope = current(db)
            context = _grant_context(db, store.config, choice)
            owner, binding, _ = context
            notes = [
                dict(r)
                for r in db.execute(
                    """SELECT id,origin,body,approved,revision,updated,topic,days,expires,expired,
                EXISTS(SELECT 1 FROM work_validity WHERE note=id) AS configured,
                (SELECT owner FROM work_feishu_grants WHERE note=id) AS grant_owner FROM work_visible
                WHERE workspace=? AND project=? AND (instr(lower(body),lower(?))>0 OR instr(topic_key,?)>0) AND approved>=?
                AND (?=0 OR expired=0) AND (?=0 OR expired=1)
                ORDER BY approved,updated DESC LIMIT 100""",
                    (
                        *scope,
                        q,
                        work_validity.key(q),
                        int(approved_only),
                        approved_only,
                        expired_only,
                    ),
                )
            ]
            for note in notes:
                existing = note.pop("grant_owner")
                if note["expired"]:
                    existing = None
                note["feishu_grant"] = _grant_state(existing, owner)
                note["granted"] = int(note["feishu_grant"] == "current")
                note["grant_token"] = (
                    _grant_token(
                        grant_secret,
                        context,
                        choice.revision,
                        note["id"],
                        note["revision"],
                        existing,
                    )
                    if note["approved"] and not note["expired"]
                    else ""
                )
                note["history"] = [
                    dict(r)
                    for r in db.execute(
                        "SELECT revision,body,updated FROM work_note_history WHERE note=? ORDER BY revision DESC LIMIT 10",
                        (note["id"],),
                    )
                ]
            runs = [
                dict(r)
                for r in db.execute(
                    """SELECT r.id,r.status,e.state,e.started_at,e.ended_at,
                COALESCE(m.sender_name,'') agent, c.platform,
                COALESCE((SELECT text FROM execution_steps WHERE execution_id=r.id
                    AND item_key IN ('sam-routing','agent-selection') ORDER BY item_key DESC LIMIT 1),'') AS reason
                FROM work_runs r JOIN executions e ON r.id=e.id
                JOIN conversations c ON c.id=e.conversation_id
                LEFT JOIN chat_messages m ON m.message_key=e.message_key||':reply'
                WHERE r.workspace=? AND r.project=? ORDER BY e.started_at DESC LIMIT 50""",
                    scope,
                )
            ]
        return {
            "path": choice.path,
            "revision": choice.revision,
            "feishu_binding": binding,
            "notes": notes,
            "runs": runs,
        }

    @app.post("/work-ledger")
    def change(change: NoteChange):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            scope = current(db, change.revision)
            params = (*scope, change.id, change.version)
            condition = " WHERE workspace=? AND project=? AND id=? AND revision=?"
            if change.action in {"policy", "expire", "renew"}:
                work_validity.configure(db, scope, change)
                return {"saved": True}
            if change.action == "submit":
                identity, duplicate, confirmed = submit(
                    db, scope, change.body, "local:" + uuid.uuid4().hex
                )
                if (
                    duplicate
                    and db.execute(
                        "SELECT 1 FROM work_visible WHERE id=? AND expired=1",
                        (identity,),
                    ).fetchone()
                ):
                    return {
                        "saved": True,
                        "duplicate": True,
                        "approved": False,
                        "expired": True,
                    }
                return {"saved": True, "duplicate": duplicate, "approved": confirmed}
            if change.action == "replace":
                replace_note(db, scope, change)
                return {"saved": True}
            if change.action in {"grant", "regrant", "revoke"}:
                result = db.execute(
                    "UPDATE work_notes SET revision=revision+1"
                    + condition
                    + " AND id IN (SELECT id FROM work_active)",
                    params,
                )
                if result.rowcount and change.action != "revoke":
                    context = _grant_context(db, store.config, read_choice(db))
                    owner, binding, _ = context
                    if binding == "unconfigured":
                        raise HTTPException(
                            409,
                            "请先在配置引导中设置飞书本人的有效 Open ID，再刷新记忆。",
                        )
                    if binding not in {"pinned", "following"}:
                        raise HTTPException(
                            409,
                            "飞书私聊未指向当前有效项目。请在项目工作区核对绑定后刷新记忆。",
                        )
                    grant = db.execute(
                        "SELECT owner FROM work_feishu_grants WHERE note=?",
                        (change.id,),
                    ).fetchone()
                    existing = grant["owner"] if grant else None
                    expected = _grant_token(
                        grant_secret,
                        context,
                        change.revision,
                        change.id,
                        change.version,
                        existing,
                    )
                    if not expected or not hmac.compare_digest(
                        change.grant_token, expected
                    ):
                        raise HTTPException(
                            409,
                            "飞书账号、项目绑定或授权页面已变化。未更改授权，请刷新记忆后重新核对。",
                        )
                    if (existing is not None) != (change.action == "regrant"):
                        raise HTTPException(
                            409, "请核对旧授权并明确确认是否改授给当前飞书账号。"
                        )
                    db.execute(
                        "INSERT OR REPLACE INTO work_feishu_grants VALUES (?,?)",
                        (change.id, owner),
                    )
            elif change.action == "delete":
                result = db.execute("DELETE FROM work_notes" + condition, params)
            elif change.action == "approve":
                candidate = db.execute(
                    "SELECT * FROM work_visible" + condition + " AND approved=0", params
                ).fetchone()
                if candidate:
                    work_validity.activate(db, scope, candidate)
                result = db.execute(
                    "UPDATE work_notes SET approved=1,revision=revision+1,updated=?"
                    + condition
                    + " AND approved=0",
                    (time.time(), *params),
                )
            else:
                db.execute(
                    "INSERT INTO work_note_history SELECT id,revision,body,updated FROM work_notes"
                    + condition,
                    params,
                )
                body = clean(change.body)
                if not body:
                    raise HTTPException(422, "请填写不包含凭据的记忆内容。")
                if identical(db, scope, body, change.id):
                    raise HTTPException(
                        409, "此项目已存在相同内容，原记忆与授权保持不变。"
                    )
                result = db.execute(
                    "UPDATE work_notes SET body=?,approved=0,revision=revision+1,updated=?"
                    + condition,
                    (body, time.time(), *params),
                )
            if not result.rowcount:
                raise HTTPException(409, "记忆已更新或不属于当前项目，请刷新。")
            if change.action == "edit":
                db.execute(
                    "UPDATE work_validity SET expires=0 WHERE note=?", (change.id,)
                )
            if change.action == "delete":
                db.execute("DELETE FROM work_note_history WHERE note=?", (change.id,))
            if change.action in {"edit", "delete", "revoke"}:
                db.execute("DELETE FROM work_feishu_grants WHERE note=?", (change.id,))
        return {"saved": True}
