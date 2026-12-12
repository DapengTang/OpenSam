"""Persistent admission limits and receipt reconciliation for the local task board."""

import logging
import subprocess
import time

from fastapi import HTTPException

from . import work_costs
from .channel_status import process_started
from .work_ledger import clean


def install(db):
    work_costs.install(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS work_tasks(
            id TEXT PRIMARY KEY, workspace TEXT NOT NULL, project TEXT NOT NULL,
            title TEXT NOT NULL, agent TEXT NOT NULL, state TEXT NOT NULL, parent TEXT NOT NULL,
            previous TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, result TEXT NOT NULL DEFAULT '',
            cid TEXT NOT NULL DEFAULT '', pid INTEGER, started TEXT, updated REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS board_scope ON work_tasks(workspace,project,updated);
        CREATE TABLE IF NOT EXISTS work_transitions(
            task TEXT, version INTEGER, action TEXT, state TEXT, agent TEXT, cid TEXT, at REAL,
            PRIMARY KEY(task,version));
        CREATE TABLE IF NOT EXISTS work_budgets(
            workspace TEXT, project TEXT, cap INTEGER NOT NULL, version INTEGER NOT NULL,
            PRIMARY KEY(workspace,project));
    """)
    db.execute("BEGIN IMMEDIATE")
    existing = {row["name"] for row in db.execute("PRAGMA table_info(work_tasks)")}
    for name in (
        "reviewer",
        "feedback",
        "message_key",
        "edit_path",
        "patch_pin",
        "patch_edits",
        "patch_diff",
        "patch_hash",
        "review_hash",
        "account_binding",
    ):
        if name not in existing:
            db.execute(
                f"ALTER TABLE work_tasks ADD COLUMN {name} TEXT NOT NULL DEFAULT ''"
            )
    if "independent_review" not in existing:
        db.execute(
            "ALTER TABLE work_tasks ADD COLUMN independent_review INTEGER NOT NULL DEFAULT 0"
        )
    if "recovered" not in existing:
        db.execute(
            "ALTER TABLE work_tasks ADD COLUMN recovered INTEGER NOT NULL DEFAULT 0"
        )


def record(db, task, action):
    db.execute(
        """INSERT INTO work_transitions
           SELECT id,version,?,state,
               CASE WHEN state IN ('inspecting','inspect_unknown','inspected') THEN reviewer ELSE agent END,
               cid,? FROM work_tasks WHERE id=?""",
        (action, time.time(), task),
    )


def budget(db, scope):
    # The transaction that changes state also appends the debit. Include pre-upgrade runs.
    row = db.execute(
        "SELECT cap,version FROM work_budgets WHERE workspace=? AND project=?", scope
    ).fetchone()
    used = db.execute(
        """SELECT COUNT(*) FROM work_tasks t JOIN work_transitions h ON t.id=h.task
           WHERE t.workspace=? AND t.project=? AND h.action IN ('run','inspect')""",
        scope,
    ).fetchone()[0]
    return {
        "limit": row["cap"] if row else 0,
        "version": row["version"] if row else 0,
        "used": used,
    }


def set_budget(db, scope, change):
    if change.limit is None:
        raise HTTPException(422, "请输入派单次数上限，0 表示不限。")
    if budget(db, scope)["version"] != change.version:
        raise HTTPException(409, "派单上限已变化，请刷新后重试。")
    db.execute(
        """INSERT INTO work_budgets VALUES(?,?,?,1) ON CONFLICT(workspace,project)
           DO UPDATE SET cap=excluded.cap,version=version+1""",
        (*scope, change.limit),
    )


def check_idle(db, scope):
    if db.execute(
        "SELECT 1 FROM work_cost_entries WHERE workspace=? AND project=? AND action='split' AND state='running'",
        scope,
    ).fetchone():
        raise HTTPException(409, "本项目仍在规划或检查结果，请等待本次调用结束。")
    if db.execute(
        """SELECT 1 FROM work_tasks WHERE workspace=? AND project=?
           AND state IN ('running','unknown','inspecting','inspect_unknown')""",
        scope,
    ).fetchone():
        raise HTTPException(409, "当前项目仍有任务在执行、复核或等待核对，请先处理。")


def check_admission(db, scope, count):
    check_idle(db, scope)
    usage = budget(db, scope)
    if usage["limit"] and usage["used"] + count > usage["limit"]:
        raise HTTPException(
            409,
            f"本项目累计已用 {usage['used']} 次，本次需要 {count} 次，超过上限 {usage['limit']} 次。请先调整上限。",
        )


def complete(db, task, version, *, recovered=False, rejected=False, usage=None):
    """Check the exact admitted turn. Callers hold the write lock but never during dispatch."""
    row = db.execute(
        """SELECT * FROM work_tasks WHERE id=? AND version=? AND state IN ('running','inspecting')""",
        (task, version),
    ).fetchone()
    if not row:
        return False
    inspection = row["state"] == "inspecting"
    # A legacy cid may belong to a previous attempt. Never use it to infer a fresh success.
    receipt = (
        db.execute(
            """SELECT a.text,a.sender_id,e.state,a.status,e.id FROM executions e
           JOIN work_runs r ON r.id=e.id
           JOIN conversations c ON c.id=e.conversation_id AND c.platform='desktop'
           LEFT JOIN chat_messages a ON a.conversation_id=e.conversation_id
                AND a.message_key=e.message_key||':reply' AND a.role='assistant'
           WHERE e.message_key=? AND e.conversation_id=? AND r.workspace=? AND r.project=?""",
            (row["message_key"], row["cid"], row["workspace"], row["project"]),
        ).fetchone()
        if row["message_key"]
        else None
    )
    text = ""
    if receipt:
        db.execute(
            """UPDATE work_attempt_trace SET execution=? WHERE fee IN
            (SELECT id FROM work_cost_entries WHERE task=? AND version=? AND state='running')""",
            (receipt["id"], task, version),
        )
    refused = False
    if (
        receipt
        and receipt["state"] == "completed"
        and receipt["status"] == "generated"
        and (
            (not inspection and not row["edit_path"])
            or receipt["sender_id"].split(":")[:2]
            == ["agent", row["reviewer"] if inspection else row["agent"]]
        )
    ):
        text = clean(receipt["text"])
    if text and row["edit_path"] and not inspection and not row["patch_hash"]:
        # A completed reply which failed validation carries only a safe explanation.
        state = "failed"
    elif text:
        state = "inspected" if inspection else "review"
    elif (
        rejected
        and not db.execute(
            "SELECT 1 FROM executions WHERE message_key=?", (row["message_key"],)
        ).fetchone()
    ):
        refused = True
        state = "review" if inspection else "failed"
    else:
        state = "inspect_unknown" if inspection else "unknown"
    result = row["result"] if inspection else text
    feedback = text if inspection and text else row["feedback"]
    confirmed = bool(text) and state != "failed"
    db.execute(
        """UPDATE work_tasks SET state=?,result=?,feedback=?,recovered=?,updated=?,version=version+1
           WHERE id=?""",
        (state, result, feedback, recovered and confirmed, time.time(), task),
    )
    action = (
        ("recovered" if confirmed else state if text else "interrupted")
        if recovered
        else ("rejected" if rejected and not text else state)
    )
    record(db, task, action)
    work_costs.finish(
        db,
        task,
        version,
        "inspect" if inspection else "run",
        # A rejected inspection rolls the task back to its previous successful result.
        "rejected" if refused else state,
        usage,
    )
    return confirmed


def recover(store):
    """Observe process identity outside SQLite. A failed observation is not a dead process."""
    with store.connect() as db:
        rows = db.execute(
            """SELECT id,pid,started,version,message_key,cid,NULL AS split_id FROM work_tasks WHERE state IN ('running','inspecting')
               UNION ALL SELECT task,pid,owner_start,version,NULL,NULL,id FROM work_cost_entries
               WHERE action='split' AND state='running'"""
        ).fetchall()
    identities = {}
    for row in rows:
        pid = row["pid"]
        if pid and pid not in identities:
            try:
                identities[pid] = process_started(pid)
            except (OSError, subprocess.SubprocessError):
                logging.getLogger(__name__).warning(
                    "暂时无法核对看板进程，将在下次刷新时重试。"
                )
                continue
        if (
            pid
            and identities[pid]
            and (not row["started"] or identities[pid] == row["started"])
        ):
            continue
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if row["split_id"] is not None:
                # Split retries can share the draft version. Match this exact reservation.
                if db.execute(
                    "SELECT 1 FROM work_cost_entries WHERE id=? AND state='running'",
                    (row["split_id"],),
                ).fetchone():
                    work_costs.finish(
                        db, row["id"], row["version"], "split", "interrupted"
                    )
                continue
            # Only close the matching attempt of that dead owner, never an unrelated run.
            if row["message_key"]:
                run = db.execute(
                    """SELECT id FROM executions WHERE message_key=? AND conversation_id=?
                       AND owner_pid=? AND owner_started=? AND state='running'""",
                    (row["message_key"], row["cid"], pid, row["started"]),
                ).fetchone()
                if run:
                    store.finish_execution(run["id"], "interrupted", db=db)
            complete(db, row["id"], row["version"], recovered=True)
