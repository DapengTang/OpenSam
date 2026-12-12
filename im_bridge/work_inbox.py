"""Private planning requests. Sharing is scoped to the origin and one board version."""

import json
import time

from fastapi import HTTPException

from . import work_planning
from .deepseek_provider import LoopError
from .work_dispatch import record
from .work_ledger import _feishu_owner, clean, owner_hash

ACTIONS = {"share_plan", "hide_plan", "share_reply", "hide_reply"}


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS work_inbox_access(
        task TEXT PRIMARY KEY, shared INTEGER DEFAULT -1, receipt TEXT DEFAULT '')""")


def ding_owner(store, db):
    cfg = store.config.dingtalk
    policy = store.policy("dingtalk", db)
    if (
        cfg.mode != "stream"
        or not cfg.robot_code
        or policy["direct_mode"] != "allowlist"
    ):
        return ""
    users = [u for u in policy["users"] if u.get("task_owner") == "yes"]
    if len(users) != 1:
        return ""
    user = users[0]
    return ding_id(cfg.robot_code, user["corp_id"], user["id"])


def ding_id(robot, corp, user):
    return (
        "ding:" + owner_hash(json.dumps([robot, corp, user]))
        if robot and corp and user
        else ""
    )


def lookup(db, key):
    return db.execute(
        """SELECT r.owner,a.shared,a.receipt FROM work_requests r
        LEFT JOIN work_inbox_access a ON a.task=r.task WHERE r.task=?""",
        (key,),
    ).fetchone()


def channel(store, db, owner):
    if owner.startswith("ding:"):
        return "钉钉" if owner == ding_owner(store, db) else ""
    return "飞书" if owner and owner == _feishu_owner(store.config) else ""


def describe(store, db, task):
    if info := lookup(db, task["id"]):
        task["inbox"] = channel(store, db, info["owner"])
        task["inbox_shared"] = info["shared"] == task["version"]


def plan_text(item):
    steps = work_planning.Plan.model_validate_json(item["body"]).steps
    return "\n".join(
        f"{i}. {s.agent}（前置步骤 {s.previous or '无'}）{s.title}\n理由：{s.reason}\n验收：{s.acceptance}"
        for i, s in enumerate(steps, 1)
    )


def eligible(db, row):
    return (
        row["state"] == "review"
        and not row["reviewer"]
        and not row["edit_path"]
        and not row["independent_review"]
        and 0 < len(row["result"]) <= 1200
        and clean(row["result"]) == row["result"]
        and not db.execute(
            """SELECT 1 FROM work_tasks WHERE parent=?
                AND state NOT IN ('done','cancelled')""",
            (row["id"],),
        ).fetchone()
    )


def share(store, db, row, action):
    key = row["id"]
    info = lookup(db, key)
    item = work_planning.preview(db, key)
    enabled = action.startswith("share_")
    if (
        not info
        or bool(item) != action.endswith("_plan")
        or (enabled and not channel(store, db, info["owner"]))
    ):
        raise HTTPException(409, "原私聊账号或任务已变化，请刷新后核对。")
    if item and (item["version"] != row["version"] or row["state"] != "draft"):
        raise HTTPException(409, "方案版本已变化，请刷新。")
    if enabled and item and not clean(plan_text(item)):
        raise HTTPException(409, "方案含有疑似凭据，请在 Mac 核对，未分享。")
    if enabled and item and len(plan_text(item)) > 1200:
        raise HTTPException(409, "方案超过 1200 字，请在 Mac 查看并确认完整方案。")
    if enabled and not item and not eligible(db, row):
        raise HTTPException(409, "仅可分享待验收且无需复核的完整汇总，限 1200 字。")
    if not enabled and info["shared"] != row["version"]:
        raise HTTPException(409, "本版未分享，请刷新。")
    version = row["version"] + 1
    db.execute(
        "UPDATE work_tasks SET version=?,updated=? WHERE id=?",
        (version, time.time(), key),
    )
    db.execute("UPDATE work_plans SET version=? WHERE task=?", (version, key))
    db.execute(
        "INSERT OR REPLACE INTO work_inbox_access(task,shared) VALUES(?,?)",
        (key, version if enabled else -1),
    )
    record(db, key, action)


def respond(routes, db, scope, owner, args, event, delivery):
    from .work_board import agent_list, available
    from .work_handoff import DENIED, STATES

    op, key = args[1:3]
    info = lookup(db, key)
    row = db.execute(
        "SELECT * FROM work_tasks WHERE id=? AND workspace=? AND project=?",
        (key, *scope),
    ).fetchone()
    if not info or info["owner"] != owner or not row:
        raise LoopError(DENIED)
    version = row["version"]
    shared = info["shared"] == version
    if op == "进度" and len(args) == 3:
        children = db.execute(
            "SELECT state FROM work_tasks WHERE parent=?", (key,)
        ).fetchall()
        done = sum(c["state"] == "done" for c in children)
        status = f"{key} · 第 {version} 版 · {STATES.get(row['state'], '请在 Mac 核对')}\n已验收子任务 {done}/{len(children)}"
        if (
            shared
            and (item := work_planning.preview(db, key))
            and item["version"] == version
        ):
            agents = available(routes, agent_list(routes))
            if (
                work_planning.inputs(db, scope, agents, item["memory"], row["title"])[1]
                != item["fingerprint"]
            ):
                return (
                    status + "\n执行者或项目记忆已变化，请在 Mac 放弃旧方案并重新规划。"
                )
            return (
                status
                + f"\n{plan_text(item)}\n仅创建草稿，不执行。确认请发送\n/project-task 确认方案 {key} {version}"
            )
        if shared and eligible(db, row):
            return (
                status
                + f"\n汇总结果：\n{row['result']}\n验收请发送\n/project-task 验收 {key} {version}"
            )
        return status
    if len(args) != 4 or op not in {"确认方案", "验收"}:
        raise LoopError("请发送 /project-task 进度 任务编号，再按最新提示操作。")
    approve = op == "确认方案"
    receipt = owner_hash(json.dumps([event, op, args[3]]))
    answer = (
        "已创建子任务草稿，尚未执行。请在 Mac 核对后派单。"
        if approve
        else "已验收本版汇总结果。"
    )
    if info["receipt"] == receipt and args[3] == str(version - 1):
        return answer
    if delivery or not shared or args[3] != str(version):
        raise LoopError("分享已撤回或版本已变化，请重新查询进度。")
    if approve:
        try:
            work_planning.decide(
                db, row, "approve_plan", available(routes, agent_list(routes))
            )
        except HTTPException as exc:
            raise LoopError(exc.detail) from exc
    elif eligible(db, row):
        db.execute(
            "UPDATE work_tasks SET state='done',version=version+1,updated=? WHERE id=?",
            (time.time(), key),
        )
        record(db, key, "accept")
    else:
        raise LoopError("当前结果需要在 Mac 核对，未验收。")
    db.execute(
        "UPDATE work_inbox_access SET shared=-1,receipt=? WHERE task=?", (receipt, key)
    )
    return answer
