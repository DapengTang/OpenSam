"""Local Harness controls. Only literal desktop commands grant a capability."""

import re

from .deepseek_credentials import LoopError
from .harness_runner import ERRORS, HarnessError
from .loop_routing import LoopRoute
from .project_workspace import workspace_choice
from .topic_sessions import Decision, digest

CHANGE = re.compile(
    r"改成|改为|调成|调为|调整到|设为|设置为|修改|更改|更新配置|删除|写入|新建文件|新增文件|"
    r"修复|重启|部署|上线发布|回滚|执行变更|\b(?:change|modify|edit|write|delete|deploy|restart|update|set)\b",
    re.IGNORECASE,
)
QUESTION = re.compile(
    r"怎么|怎样|如何|为什么|是否支持|只读|只查|仅分析|不要改|别改|不执行|\bhow (?:to|do|can)\b", re.IGNORECASE
)
EXTERNAL = re.compile(
    r"生产|线上|测试环境|远程|数据库|部署|发布到|重启|推送|\b(?:prod(?:uction)?|staging|deploy|database|push)\b",
    re.IGNORECASE,
)
RESUME = (
    "已核对上轮中断。仅只读核对已有进度和结果，说明尚未完成的工作。禁止重新执行原请求、写入或重试外部操作。"
)
NOTICE = (
    "本轮未执行变更。普通 Harness 请求只读。可用 /harness read 加完整问题排查。"
    "本机本人可用 /harness write 加完整的本地文件变更要求，单次授权当前工作区。"
    "外部环境变更需使用相应的授权流程。"
)


def change_request(text):
    return bool(CHANGE.search(text) and not QUESTION.search(text))


def lookup(store, audience, actor, prefix):
    with store.connect() as db:
        rows = db.execute(
            """SELECT j.*,v.epoch,r.sid,r.issue,r.mode FROM topic_jobs j
            JOIN topic_job_versions v USING(source) LEFT JOIN harness_receipts r USING(source)
            WHERE j.audience=? AND j.actor=? AND substr(j.topic,1,12)=?
            ORDER BY CASE j.state WHEN 'running' THEN 0 WHEN 'queued' THEN 1
                      WHEN 'review' THEN 2 ELSE 3 END,j.seq DESC""",
            (audience, actor, prefix),
        ).fetchall()
    if len({r["topic"] for r in rows}) != 1:
        raise LoopError("请用 /topic list 核对当前工作区和会话中的主题编号。")
    return rows[0]


def status(row):
    prefix = row["topic"][:12]
    state = row["state"]
    label = {
        "running": "执行中",
        "queued": "排队中",
        "review": "结果待核对",
        "cancelled": "已取消",
        "retired": "已停用",
        "done": "已有答复",
    }.get(state, "状态未知")
    result = f"主题 {prefix} · {label}"
    if row["mode"]:
        result += " · " + ("工作区写入" if row["mode"] == "write" else "只读")
    if row["issue"] in ERRORS:
        result += "。" + ERRORS[row["issue"]]
    if state == "review":
        if row["sid"]:
            result += f"\n核对后可用 /topic resume {prefix} 只读续接，不重发原任务。"
        else:
            result += "\n没有可核对的原生会话编号，不能自动续接。"
        result += f"\n确认旧任务已停止后，可用 /topic reset {prefix} 解除绑定，再完整说明需求。"
    return result


def route(loop, msg, cid, source, body, agents, owner):
    parts = body.split(maxsplit=2)
    if not parts:
        return None
    if parts[:2] not in (["/topic", "resume"], ["/topic", "status"]) and parts[0] != "/harness":
        return None
    if (
        not owner
        or msg.platform != "desktop"
        or not msg.is_direct
        or msg.text.strip() != body
        or msg.reply_to_msg_id
        or msg.local_files
        or msg.attachment_error
        or msg.msg_type != "text"
        or any(p.get("type") != "text" for p in msg.parts)
    ):
        raise LoopError("请由本人在原桌面会话单独输入纯文字指令。")
    topics = loop.topics
    audience = topics.audience(msg, cid)
    if len(parts) != 3 or parts[1] not in {"read", "write", "status", "resume"}:
        raise LoopError(
            "请使用 /harness read 问题、/harness write 本地文件变更要求或 /topic status 主题编号。"
        )
    op, text = parts[1:]
    if parts[0] == "/topic":
        row = lookup(topics.store, audience, msg.sender_id, text)
        if op == "status":
            return LoopRoute(agents[0], status(row), "command")
        if row["state"] != "review" or not row["sid"]:
            return LoopRoute(agents[0], status(row), "command")
        decision = Decision(
            row["topic"], row["title"], row["agent"], epoch=row["epoch"], resume_source=row["source"]
        )
        prompt = RESUME
    else:
        if op not in ("read", "write"):
            raise LoopError("请用 /harness read 或 /harness write 加完整要求。")
        write = op == "write"
        if write and (
            not msg.workspace_snapshot.path
            or EXTERNAL.search(text)
            or text.strip("。！ ") in ("继续", "继续执行", "执行", "确认", "同意", "是")
        ):
            raise LoopError("仅允许在已选本地工作区修改文件。远程或数据库变更请走对应授权流程。")
        decision = Decision(digest(audience, source), text[:72], "deepseek-harness", write=write)
        prompt = text
    item = next(
        (a for a in agents if a.id == decision.agent and a.native == "deepseek-harness" and a.enabled), None
    )
    if not item or loop.routes.unavailable(item):
        raise LoopError("当前入口未启用可用的本机 DeepSeek Harness。")
    plan = LoopRoute(item, prompt, explicit=True)
    loop.check_plan(plan)
    msg.topic_decision = decision
    topics.reserve(msg, cid, source, item.id)
    return plan


def execute(call, item, store, msg, cid, key, workspace, backend, prompt, native_id, reuse):
    d = msg.topic_decision
    if msg.platform == "dingtalk" and msg.is_direct:
        from .ding_feedback import OPS
        if OPS.search(msg.text) or re.search("密钥|令牌|密码|凭据|钥匙串",msg.text):
            raise LoopError("未执行。请从原通知处理托管事项，外部变更须单独授权。")
        return call(item, store, workspace.path, "仅分析项目问题，禁止查找认证资料、尝试登录或执行变更。\n"+prompt,
                    native_id, restricted_dm=True)
    if not d or msg.platform != "desktop" or not msg.is_direct or msg.sender_id != "local-owner":
        return call(item, store, workspace.path, prompt, native_id)
    if workspace_choice(store, for_execution=True) != workspace:
        raise LoopError("工作区已变化，请重新核对项目。")
    prefix = d.topic[:12]
    if d.write:
        parts = msg.text.strip().split(maxsplit=2)
        if (
            len(parts) != 3
            or parts[:2] != ["/harness", "write"]
            or not workspace.path
            or native_id
            or d.resume_source
            or EXTERNAL.search(parts[2])
        ):
            raise LoopError("本轮未取得独立工作区写入授权。")
        # Do not splice persona, quotes or task context into an authorized write.
        prompt = (
            "仅在当前工作区修改本地文件。不要修改外部服务、数据库、发布或推送。说明实际改动和验证结果。\n"
            + parts[2]
        )
    elif d.resume_source:
        prompt = RESUME
    else:
        prompt = "仅做只读分析，不执行本地或外部变更，不要声称已执行变更。\n" + prompt

    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if d.resume_source:
            old = db.execute(
                """SELECT r.sid FROM harness_receipts r JOIN topic_jobs j USING(source)
                JOIN topic_job_versions v USING(source)
                WHERE j.source=? AND j.topic=? AND j.actor=? AND j.agent=? AND j.state='review'
                  AND r.backend=? AND j.audience=(SELECT audience FROM topic_jobs WHERE source=?)
                  AND v.epoch=? AND r.sid<>''""",
                (d.resume_source, d.topic, msg.sender_id, item.id, backend, key, d.epoch),
            ).fetchone()
            if not reuse or not old or (native_id and native_id != old[0]):
                raise LoopError("恢复条件已变化，请核对原工作区、执行者及会话绑定。")
            native_id = old[0]
            if msg.task_selection:
                if (
                    db.execute(
                        """UPDATE sam_task_executions SET state='review'
                    WHERE source=? AND binding=? AND state='started'""",
                        (d.resume_source, backend),
                    ).rowcount
                    != 1
                    or db.execute(
                        "SELECT 1 FROM sam_task_executions WHERE binding=? AND state='started'", (backend,)
                    ).fetchone()
                ):
                    raise LoopError("无法核对原任务执行记录，已停止恢复。")
                db.execute("INSERT INTO sam_task_executions VALUES (?,?,'started')", (key, backend))
            db.execute("UPDATE topic_jobs SET state='retired' WHERE source=?", (d.resume_source,))
        db.execute(
            "INSERT INTO harness_receipts VALUES (?,?,?,?,?)",
            (key, backend, native_id, "write" if d.write else "read", ""),
        )

    def remember(sid):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                db.execute(
                    """SELECT 1 FROM desktop_agent_threads WHERE native_id=?
                AND (conversation_id<>? OR backend<>?)""",
                    (sid, cid, backend),
                ).fetchone()
                or db.execute(
                    "SELECT 1 FROM harness_receipts WHERE sid=? AND backend<>?", (sid, backend)
                ).fetchone()
            ):
                raise HarnessError("session")
            db.execute("UPDATE harness_receipts SET sid=? WHERE source=?", (sid, key))

    try:
        return call(item, store, workspace.path, prompt, native_id, write=d.write, on_session=remember)
    except HarnessError as exc:
        with store.connect() as db:
            db.execute("UPDATE harness_receipts SET issue=? WHERE source=?", (exc.code, key))
        raise LoopError(f"{exc}\n用 /topic status {prefix} 核对进度和恢复方式。") from None
