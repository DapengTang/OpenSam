"""Local project estimates in millionths of a currency unit. No raw model receipts."""

import json
import os
import time
from typing import Annotated, Literal

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from . import usage_meter
from .channel_status import process_started
from .usage_meter import Meter
from .work_ledger import current

MILLION = 1_000_000
PAGE = 50
Money = Annotated[int, Field(ge=0, le=MILLION * MILLION)]
RecordID = Annotated[int, Field(ge=0, le=(1 << 63) - 1)]
AgentID = Annotated[str, Field(pattern=r"^([a-zA-Z0-9_-]{1,64}|@split)$")]


class Rate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    input: Money
    cached: Money
    output: Money


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: RecordID
    version: RecordID


class Configure(Edit):
    action: Literal["configure"]
    currency: Literal["CNY", "USD"]
    cap: Money
    reserve: Money
    rates: dict[AgentID, Rate] = Field(max_length=256)


class Confirm(Edit):
    action: Literal["confirm"]
    id: RecordID
    amount: Money


def install(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS work_cost_settings(
            workspace TEXT, project TEXT, version INTEGER NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'CNY', cap INTEGER NOT NULL DEFAULT 0,
            reserve INTEGER NOT NULL DEFAULT 0, rates TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(workspace,project));
        CREATE TABLE IF NOT EXISTS work_cost_entries(
            id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT NOT NULL, project TEXT NOT NULL,
            task TEXT NOT NULL, version INTEGER NOT NULL, action TEXT NOT NULL, agent TEXT NOT NULL,
            source TEXT NOT NULL, rate TEXT, reserve INTEGER NOT NULL, amount INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'running', outcome TEXT NOT NULL DEFAULT 'running',
            started REAL NOT NULL, elapsed_ms INTEGER NOT NULL DEFAULT 0, pid INTEGER, owner_start TEXT,
            calls INTEGER NOT NULL DEFAULT 0, missing INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0, confirmed_at REAL, previous_amount INTEGER,
            matched INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS work_attempt_trace(
            fee INTEGER PRIMARY KEY, route TEXT NOT NULL, execution TEXT);
        CREATE INDEX IF NOT EXISTS work_cost_project ON work_cost_entries(workspace,project,id);
        CREATE UNIQUE INDEX IF NOT EXISTS work_cost_running ON work_cost_entries(task)
            WHERE state='running';
    """)


def _settings(db, scope):
    row = db.execute(
        "SELECT * FROM work_cost_settings WHERE workspace=? AND project=?", scope
    ).fetchone()
    return {
        "currency": row["currency"] if row else "CNY",
        "cap": row["cap"] if row else 0,
        "reserve": row["reserve"] if row else 0,
        "version": row["version"] if row else 0,
        "rates": json.loads(row["rates"]) if row else {},
    }


def _totals(db, scope):
    row = db.execute(
        """SELECT count(*) AS total,
                  coalesce(sum(CASE WHEN state IN ('estimated','confirmed') THEN amount ELSE 0 END),0) AS spent,
                  coalesce(sum(CASE WHEN state IN ('running','pending') THEN amount ELSE 0 END),0) AS held,
                  count(*) FILTER (WHERE state='pending') AS pending,
                  count(*) FILTER (WHERE state='unpriced') AS unpriced,
                  count(*) FILTER (WHERE state='running') AS running,
                  count(*) FILTER (WHERE state IN ('estimated','confirmed') OR reserve>0 OR rate IS NOT NULL) AS locked,
                  coalesce(sum(input_tokens),0) AS input_tokens,
                  coalesce(sum(cached_tokens),0) AS cached_tokens,
                  coalesce(sum(output_tokens),0) AS output_tokens
           FROM work_cost_entries WHERE workspace=? AND project=?""",
        scope,
    ).fetchone()
    totals = dict(row)
    totals["currency_locked"] = bool(totals.pop("locked"))
    return totals


def snapshot(db, scope, before=None):
    rows = db.execute(
        """SELECT id,task,agent,action,state,outcome,amount,rate,reserve,started,elapsed_ms,previous_amount,confirmed_at,
                   calls,missing,input_tokens,cached_tokens,output_tokens
           FROM work_cost_entries WHERE workspace=? AND project=? AND id<?
           ORDER BY id DESC LIMIT ?""",
        (*scope, before if before is not None else (1 << 63) - 1, PAGE + 1),
    ).fetchall()
    entries = [
        dict(r, rate=json.loads(r["rate"]) if r["rate"] else None) for r in rows[:PAGE]
    ]
    return {
        **_settings(db, scope),
        **_totals(db, scope),
        "entries": entries,
        "older": len(rows) > PAGE,
    }


def _bump(db, scope):
    db.execute(
        """INSERT INTO work_cost_settings(workspace,project,version) VALUES (?,?,1)
           ON CONFLICT(workspace,project) DO UPDATE SET version=version+1""",
        scope,
    )


def _check_version(policy, version):
    if version != policy["version"]:
        raise HTTPException(409, "项目用量或预算已变化，请刷新后重新核对。")


def _configure(db, scope, policy, edit, agents):
    if bool(edit.cap) != bool(edit.reserve) or edit.reserve > edit.cap:
        raise HTTPException(
            422,
            "请同时填写正的金额上限和单次预留，预留不能超过上限。两项同时设为 0 可关闭限额。",
        )
    if set(edit.rates) - set(agents) - set(policy["rates"]) - {"@split"}:
        raise HTTPException(422, "单价中包含未登记的执行者，请刷新后重新设置。")
    totals = _totals(db, scope)
    if totals["running"]:
        raise HTTPException(409, "看板仍在拆解、执行或复核，请在回合结束后修改预算。")
    if totals["currency_locked"] and edit.currency != policy["currency"]:
        raise HTTPException(409, "本项目已有计价或预留记录，请保持原币种，避免混算。")
    db.execute(
        """UPDATE work_cost_settings SET currency=?,cap=?,reserve=?,rates=? WHERE workspace=? AND project=?""",
        (
            edit.currency,
            edit.cap,
            edit.reserve,
            json.dumps(edit.model_dump()["rates"]),
            *scope,
        ),
    )


def mount(app, store, agents):
    @app.get("/work-costs")
    def history(
        revision: int, before: int | None = Query(default=None, ge=1, le=(1 << 63) - 1)
    ):
        with store.connect() as db:
            db.execute("BEGIN")
            return snapshot(db, current(db, revision), before)

    @app.post("/work-costs")
    def update(edit: Configure | Confirm):
        known = agents() if isinstance(edit, Configure) else None
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            scope = current(db, edit.revision)
            policy = _settings(db, scope)
            _check_version(policy, edit.version)
            _bump(db, scope)
            if isinstance(edit, Configure):
                _configure(db, scope, policy, edit, known)
            elif not db.execute(
                """UPDATE work_cost_entries SET previous_amount=amount,amount=?,state='confirmed',confirmed_at=?
                   WHERE id=? AND workspace=? AND project=? AND state IN ('estimated','unpriced','pending')""",
                (edit.amount, time.time(), edit.id, *scope),
            ).rowcount:
                raise HTTPException(
                    409,
                    "本项目没有此笔待核对费用，可能仍在执行或已经核对。请刷新明细。",
                )
        return {"saved": True}


def reserve(db, scope, version, jobs, *, route=""):
    """Caller holds BEGIN IMMEDIATE across both task admission and all reservations."""
    policy = _settings(db, scope)
    cap, hold = policy["cap"], policy["reserve"]
    if cap or version is not None:
        _check_version(policy, version)
    if cap:
        totals = _totals(db, scope)
        left = max(0, cap - totals["spent"] - totals["held"])
        if hold * len(jobs) > left:
            raise HTTPException(
                409,
                f"项目费用预算不足。本次需预留 {hold * len(jobs) / MILLION:.6f} {policy['currency']}，"
                f"剩余 {left / MILLION:.6f}。请先核对待确认费用或调整预算。本次未派单。",
            )
    # Non-split attempts already carry their owner's identity in work_tasks.
    pid = os.getpid()
    owner_start = process_started(pid) if jobs[0][2] == "split" else None
    for task, attempt, action, agent, kind in jobs:
        rate = policy["rates"].get(agent)
        cursor = db.execute(
            """INSERT INTO work_cost_entries(workspace,project,task,version,action,agent,source,
                   reserve,amount,rate,started,pid,owner_start) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                *scope,
                task,
                attempt,
                action,
                agent,
                kind,
                hold,
                hold,
                json.dumps(rate) if rate else None,
                time.time(),
                pid,
                owner_start,
            ),
        )
        db.execute(
            "INSERT INTO work_attempt_trace(fee,route) VALUES(?,?)",
            (cursor.lastrowid, route),
        )
    _bump(db, scope)


def _estimate(entry, usage):
    # Use the admitted tariff, not today's settings. Round up once per board attempt.
    reserve = entry["reserve"]
    if not entry["rate"]:
        return ("pending", reserve) if reserve else ("unpriced", 0)
    if not usage.calls or usage.sources != {entry["source"]}:
        return "pending", reserve
    rate = json.loads(entry["rate"])
    total = (
        (usage.input_tokens - usage.cached_tokens) * rate["input"]
        + usage.cached_tokens * rate["cached"]
        + usage.output_tokens * rate["output"]
    )
    known = (total + MILLION - 1) // MILLION
    if usage.missing:
        return "pending", max(reserve, known)
    return "estimated", known


def capture(db, message_key):
    """Save counters alongside the durable board reply, before the state transition."""
    usage = usage_meter.current()
    if usage is None or not usage.calls:
        return
    source = next(iter(usage.sources)) if len(usage.sources) == 1 else ""
    db.execute(
        """UPDATE work_cost_entries SET calls=?,missing=?,input_tokens=?,cached_tokens=?,output_tokens=?,
                 matched=(source=?),elapsed_ms=MAX(0,CAST((?-started)*1000 AS INTEGER))
           WHERE state='running' AND (task, version) IN
              (SELECT id,version FROM work_tasks WHERE message_key=? AND state IN ('running','inspecting'))""",
        (
            usage.calls,
            usage.missing,
            usage.input_tokens,
            usage.cached_tokens,
            usage.output_tokens,
            source,
            time.time(),
            message_key,
        ),
    )


def finish(db, task, version, action, outcome, usage=None):
    entry = db.execute(
        """SELECT * FROM work_cost_entries WHERE task=? AND version=? AND action=? AND state='running'""",
        (task, version, action),
    ).fetchone()
    if not entry:
        return  # Pre-upgrade or already settled.
    if usage is None:
        elapsed = entry["elapsed_ms"]
        usage = Meter(
            calls=entry["calls"],
            missing=entry["missing"],
            input_tokens=entry["input_tokens"],
            cached_tokens=entry["cached_tokens"],
            output_tokens=entry["output_tokens"],
            sources={entry["source"]} if entry["matched"] else set(),
        )
    else:
        elapsed = max(0, round((time.time() - entry["started"]) * 1000))
    state, amount = _estimate(entry, usage)
    db.execute(
        """UPDATE work_cost_entries SET state=?,outcome=?,amount=?,elapsed_ms=?,calls=?,missing=?,
           input_tokens=?,cached_tokens=?,output_tokens=? WHERE id=? AND state='running'""",
        (
            state,
            outcome,
            amount,
            elapsed,
            usage.calls,
            usage.missing,
            usage.input_tokens,
            usage.cached_tokens,
            usage.output_tokens,
            entry["id"],
        ),
    )
    _bump(db, (entry["workspace"], entry["project"]))
