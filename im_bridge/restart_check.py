"""Local deployment checks. Never resume work or return provider data."""

import hashlib
import json
import threading
import time
from contextlib import contextmanager

from fastapi import HTTPException, Response

from .project_workspace import (
    DM_ENTRIES,
    _binding,
    canonical_directory,
    read_choice,
    read_scope,
)


class RestartGate:
    """Cover entire board requests, including intervals between automatic steps."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.until = 0

    @contextmanager
    def board(self):
        with self.lock:
            if self.until > time.monotonic():
                raise HTTPException(
                    409, "正在准备重启，未接受看板操作。请在重连后刷新。"
                )
            self.active += 1
        try:
            yield
        finally:
            with self.lock:
                self.active -= 1

    def prepare(self, check):
        with self.lock:
            if self.active or self.until > time.monotonic():
                raise HTTPException(409, "看板仍有操作或已准备重启，请稍后再试。")
            result = check()
            if result["blockers"]:
                raise HTTPException(409, "未重启。" + "".join(result["blockers"]))
            # Expire automatically if the desktop disconnects before stopping its helper.
            self.until = time.monotonic() + 15
            return result


def report(db):
    choice = read_choice(db)
    project = "empty"
    if choice.path:
        project = "unavailable"
        try:
            if canonical_directory(choice.path) == choice.path and all(
                read_scope(db, choice.path)
            ):
                project = "ready"
        except ValueError:
            pass
    bindings = [_binding(db, entry) for entry in DM_ENTRIES]
    catalog = [
        tuple(r)
        for r in db.execute(
            "SELECT workspace_id,project_id,archived FROM cybersam_catalog ORDER BY project_id"
        )
    ]
    identity = hashlib.sha256(
        json.dumps([choice.path, choice.revision, catalog, bindings]).encode()
    ).hexdigest()
    tables = {
        r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }

    def count(sql):
        return db.execute(sql).fetchone()[0]

    return {
        "project": project,
        "selection": identity,
        "projects": len(catalog),
        "suspended": [b["entry"] for b in bindings if b["suspended"]],
        "messages": count("SELECT count(*) FROM chat_messages"),
        "tasks": count("SELECT count(*) FROM work_tasks"),
        "notes": count("SELECT count(*) FROM work_notes"),
        "unknown": count(
            "SELECT count(*) FROM work_tasks WHERE state IN ('unknown','inspect_unknown')"
        ),
        "recovered": count("SELECT count(*) FROM work_tasks WHERE recovered=1"),
        "pending": count(
            "SELECT count(*) FROM work_cost_entries WHERE state='pending'"
        ),
        "memory_errors": count("SELECT count(*) FROM work_runs WHERE status='error'"),
        "active_board": count(
            "SELECT count(*) FROM work_tasks WHERE state IN ('running','inspecting')"
        ),
        "planning": count(
            "SELECT count(*) FROM work_cost_entries WHERE action='split' AND state='running'"
        ),
        "memory": count(
            "SELECT count(*) FROM work_runs WHERE status='processing' AND lease_until>strftime('%s','now')"
        ),
        "executing": count("SELECT count(*) FROM executions WHERE state='running'"),
        "turns": count(
            "SELECT count(*) FROM agent_turns WHERE status IN ('accepted','interpreting')"
        )
        if "agent_turns" in tables
        else 0,
        "engineering": count(
            "SELECT count(*) FROM engineering_jobs WHERE status IN ('queued','dispatching','running')"
        )
        if "engineering_jobs" in tables
        else 0,
    }


def mount(app, store, setup):
    gate = RestartGate()

    def snapshot(response):
        response.headers["Cache-Control"] = "no-store"
        with store.connect() as db:
            db.execute("BEGIN")
            result = report(db)
        jobs = setup.state() if setup else {}
        reasons = []
        if gate.active or result["active_board"] or result["planning"]:
            reasons.append("任务看板正在执行、规划或复核，请等待本轮结束。")
        if result["executing"] or result["turns"] or result["engineering"]:
            reasons.append("仍有对话或工程任务未结束，请在任务列表核对。")
        if result["memory"]:
            reasons.append("记忆正在整理，请完成后再试。")
        if any(
            j.get("phase") == "working" and not j.get("automatic")
            for j in jobs.values()
        ):
            reasons.append("组件正在配置、授权或部署，请等待完成或取消后再试。")
        return dict(result, blockers=reasons)

    @app.get("/restart-check")
    def check(response: Response):
        return snapshot(response)

    @app.post("/restart-check/prepare")
    def prepare(response: Response):
        return gate.prepare(lambda: snapshot(response))

    return gate
