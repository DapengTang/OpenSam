"""Owner Feishu DM → local board. Only explicitly authorized, fixed transformations may run remotely."""

import hashlib
import time
import uuid

from fastapi import HTTPException

from .deepseek_provider import LoopError
from .listener_controls import read_rule
from .private_assignment import private_entry
from .project_workspace import entry_choice, read_scope
from .work_dispatch import record
from .work_ledger import _feishu_owner, clean, owner_hash

HELP = """本人私聊项目任务
发送「帮我规划：具体目标」可在 Mac 创建规划需求。
先发 /project-memory 关键词，复制记忆编号。
/project-task 指派 记忆编号 codex 任务说明
/project-task 进度 任务编号
/project-task 验收 任务编号 版本号
/project-task 追问 已验收任务编号 问题
指派和追问只建草稿。请在 Mac 看板确认执行并单独允许查看结果。"""
STATES = {
    "draft": "草稿，等待本机确认",
    "ready": "等待本机执行",
    "paused": "已暂停",
    "running": "执行中",
    "review": "待验收",
    "done": "已验收",
    "cancelled": "已取消",
    "failed": "执行失败",
    "unknown": "请在本机核对回执",
    "inspecting": "复核中",
    "inspected": "请在本机验收",
    "inspect_unknown": "复核待核对",
}
DENIED = "找不到可用的交接记录。请核对当前项目、本人账号与记忆授权。"


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS work_handoffs(
        task TEXT PRIMARY KEY, event TEXT NOT NULL UNIQUE, owner TEXT NOT NULL,
        note TEXT NOT NULL, revision INTEGER NOT NULL, agent TEXT NOT NULL,
        shared INTEGER NOT NULL DEFAULT -1)""")


def link(db, task):
    return db.execute("SELECT * FROM work_handoffs WHERE task=?", (task,)).fetchone()


def note(db, scope, key, owner):
    return db.execute(
        """SELECT n.revision,n.body FROM work_active n JOIN work_feishu_grants g ON n.id=g.note
        WHERE n.workspace=? AND n.project=? AND n.id=? AND n.approved=1 AND g.owner=?""",
        (*scope, key, owner),
    ).fetchone()


def context(db, scope, h, config):
    if not h or _feishu_owner(config) != h["owner"]:
        return ""
    n = note(db, scope, h["note"], h["owner"])
    return n["body"][:640] if n and n["revision"] == h["revision"] else ""


def eligible(db, row):
    return (
        row["state"] == "review"
        and not row["reviewer"]
        and not row["edit_path"]
        and not row["independent_review"]
        and 0 < len(row["result"]) <= 1200
        and clean(row["result"]) == row["result"]
        and not db.execute(
            "SELECT 1 FROM work_tasks WHERE parent=? AND state!='cancelled'",
            (row["id"],),
        ).fetchone()
    )


def share(db, scope, row, config, enabled):
    h = link(db, row["id"])
    if not h or (
        enabled
        and (
            h["agent"] != row["agent"]
            or not context(db, scope, h, config)
            or not eligible(db, row)
        )
    ):
        raise HTTPException(
            409,
            "请核对本人授权和原执行者。仅可分享无复核要求、结果不超过 1200 字的交接任务。",
        )
    db.execute(
        "UPDATE work_handoffs SET shared=? WHERE task=?",
        (row["version"] + 1 if enabled else -1, row["id"]),
    )


def handle(routes, msg, text, actor, *, delivery=False):
    from . import work_inbox

    ding = msg.platform == "dingtalk"
    entry = "dingtalk_dm" if ding else "feishu_dm"
    if not msg.platform_msg_id or not (
        (ding and msg.is_direct and msg.msg_type == "text")
        or (msg.platform == "feishu" and private_entry(routes.config, msg))
    ):
        raise LoopError(DENIED)
    store = routes.store
    owner = (
        work_inbox.ding_id(msg.bot_instance, msg.sender_corp_id, msg.sender_id)
        if ding
        else owner_hash(msg.sender_id)
    )
    args = text.split(maxsplit=4)
    op = args[1] if len(args) > 1 else ""
    agents = {
        a.id
        for a in routes.settings().agents
        if a.kind == "codex"
        and a.enabled
        and routes.codex_driver(a).mode == "cli"
    }
    with store.connect() as db:
        db.execute("BEGIN" if delivery else "BEGIN IMMEDIATE")
        choice = entry_choice(db, entry)
        scope = read_scope(db, choice.path)
        _, rule = routes.permissions.get(entry, db)
        if ding and (not owner or owner != work_inbox.ding_owner(store, db)):
            raise LoopError(
                "仅限指定的钉钉本人私聊。请在 Mac「聊天权限」中核对企业和用户 ID，勾选「任务本人」并保存。"
            )
        if (
            not all(scope)
            or choice.revision != msg.queued_revision
            or (not delivery and choice != msg.workspace_snapshot)
            or not owner
            or (not ding and owner != _feishu_owner(routes.config))
            or (not ding and not read_rule(db, "direct").enabled)
            or not store.allows(
                msg.platform,
                True,
                msg.chat_id,
                msg.sender_id,
                msg.sender_corp_id if ding else "",
                db=db,
            )
            or (rule is not None and actor not in rule.allowed)
        ):
            raise LoopError(DENIED)
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='work_handoffs'"
        ).fetchone():
            raise LoopError("请先启动新版 Mac 看板服务。")
        from . import work_language, work_remote

        event = hashlib.sha256((owner + "|" + msg.platform_msg_id).encode()).hexdigest()
        if match := work_language.PLAN.fullmatch(text):
            from .work_planning import request

            if msg.msg_type != "text":
                raise LoopError("请单独发送文字目标。")
            return request(db, scope, event, owner, actor, match[1], delivery)
        if (
            args[:1] == ["/project-task"]
            and len(args) >= 3
            and op in {"进度", "验收", "确认方案"}
            and (ding or work_inbox.lookup(db, args[2]))
        ):
            return work_inbox.respond(routes, db, scope, owner, args, event, delivery)
        if ding:
            raise LoopError(
                "请发送「帮我规划：具体目标」或 /project-task 进度 任务编号。钉钉不开放记忆交接。"
            )
        titles = ()
        if work_language.START.match(text):
            request = work_language.parse(text)
            if not request or msg.msg_type != "text":
                raise LoopError("未识别完整的项目任务，未派单。" + work_language.GUIDE)
            snapshot = work_language.resolve(db, scope, owner, request)
            if snapshot != msg.project_intent:
                raise LoopError(
                    "记忆或自动整理授权在排队期间发生变化，未继续处理。请核对后重新发送。"
                )
            source = snapshot[2]
            op = request.op or "指派"
            if request.op:
                args = ["/project-task", op, source, snapshot[-1][:10]]
            else:
                titles = request.titles
                args = ["/project-task", op, source, request.agent, titles[0]]
        if not op:
            return (
                HELP
                + "\n"
                + work_language.GUIDE
                + "\n"
                + work_remote.instructions(
                    work_remote.policy(db, scope, routes.config, choice)
                )
            )
        if (
            op not in {"指派", "进度", "验收", "追问", *work_remote.TEMPLATES}
            or len(args) < 3
        ):
            return HELP
        event = hashlib.sha256((owner + "|" + msg.platform_msg_id).encode()).hexdigest()

        def lookup(key):
            row = db.execute(
                "SELECT * FROM work_tasks WHERE id=? AND workspace=? AND project=?",
                (key, *scope),
            ).fetchone()
            h = link(db, key)
            if (
                not row
                or not h
                or h["owner"] != owner
                or h["agent"] != row["agent"]
                or not context(db, scope, h, routes.config)
                or h["agent"] not in agents
                or (rule and h["agent"] not in rule.allowed)
            ):
                raise LoopError(DENIED)
            return row, h

        if op in work_remote.TEMPLATES:
            if len(args) != 4:
                raise LoopError(
                    "请发送 /project-task 查看完整指令，自动整理不接受额外任务说明。"
                )
            existing = db.execute(
                "SELECT task FROM work_handoffs WHERE event=?", (event,)
            ).fetchone()
            if existing:
                key = existing[0]
                lookup(key)
            elif delivery:
                raise LoopError(DENIED)
            else:
                source, code = args[2:]
                n = note(db, scope, source, owner)
                if not n or "codex" not in agents:
                    raise LoopError(DENIED)
                key = work_remote.run(
                    db, routes, scope, choice, event, owner, n, source, op, code
                )
            return f"已登记自动整理。结果需在 Mac 核对并单独分享。查询状态请发送\n/project-task 进度 {key}"

        if op in {"指派", "追问"}:
            if op == "指派":
                if len(args) != 5:
                    return HELP
                source, agent, title = args[2:]
                previous = ""
            else:
                if len(args) < 4:
                    return HELP
                previous = args[2]
                row, h = lookup(previous)
                if row["state"] != "done" or h["shared"] != row["version"]:
                    raise LoopError("请先按已分享的结果版本在本人私聊中验收。")
                source, agent, title = h["note"], h["agent"], text.split(maxsplit=3)[3]
            n = note(db, scope, source, owner)
            if not n or agent not in agents or (rule and agent not in rule.allowed):
                raise LoopError("请核对记忆编号，并选择此入口已启用的本机 Codex ID。")
            keys = []
            for index, task_title in enumerate(titles or (title,)):
                if (
                    not task_title.strip()
                    or len(task_title) > 1000
                    or clean(task_title) != task_title.strip()
                ):
                    raise LoopError("请为每项任务提供 1 到 1000 字、不含凭据的说明。")
                token = event if index == 0 else f"{event}:{index}"
                existing = db.execute(
                    "SELECT task FROM work_handoffs WHERE event=?", (token,)
                ).fetchone()
                if existing:
                    key = existing[0]
                    row, h = lookup(key)
                    if (
                        h["note"] != source
                        or row["title"] != task_title
                        or row["agent"] != agent
                    ):
                        raise LoopError(DENIED)
                elif delivery:
                    raise LoopError(DENIED)
                else:
                    key = uuid.uuid4().hex
                    db.execute(
                        """INSERT INTO work_tasks(id,workspace,project,title,agent,state,parent,previous,updated)
                        VALUES(?,?,?,?,?,'draft','',?,?)""",
                        (key, *scope, task_title, agent, previous, time.time()),
                    )
                    db.execute(
                        "INSERT INTO work_handoffs(task,event,owner,note,revision,agent) VALUES(?,?,?,?,?,?)",
                        (key, token, owner, source, n["revision"], agent),
                    )
                    record(db, key, "create")
                keys.append(key)
            label = "草稿" if len(keys) == 1 else f"{len(keys)} 项草稿"
            return (
                f"已登记{label}，未调用模型。请在 Mac「需求与任务」确认执行。\n"
                + "\n".join(f"/project-task 进度 {key}" for key in keys)
            )

        key = args[2]
        row, h = lookup(key)
        version = row["version"]
        if op == "验收":
            if len(args) != 4:
                return HELP
            if not delivery:
                if (
                    not eligible(db, row)
                    or h["shared"] != version
                    or args[3] != str(version)
                ):
                    raise LoopError("该版本已变化或未开放私聊验收。请重新查进度。")
                db.execute(
                    "UPDATE work_tasks SET state='done',version=version+1,updated=? WHERE id=?",
                    (time.time(), key),
                )
                db.execute(
                    "UPDATE work_handoffs SET shared=shared+1 WHERE task=?", (key,)
                )
                record(db, key, "accept")
            elif (
                row["state"] != "done"
                or h["shared"] != version
                or str(version - 1) != args[3]
            ):
                raise LoopError(DENIED)
            return f"已验收。继续追问可发送\n/project-task 追问 {key} 问题"
        result = (
            f"任务 {key} · {STATES.get(row['state'], '请在本机核对')} · 版本 {version}"
        )
        if h["shared"] == version and row["state"] in {"review", "done"}:
            result += "\n本机已分享的结果（仅供核对）\n" + row["result"]
            if row["state"] == "review":
                result += f"\n核对无误后发送\n/project-task 验收 {key} {version}"
        elif row["state"] == "review":
            result += "\n结果未分享，请在 Mac 看板核对。"
        return result
