"""Durable, deterministic task selection inside an admitted chat or comment."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from uuid import uuid4

from . import feishu_task_resume
from .deepseek_provider import LoopError
from .project_workspace import read_choice, read_scope

PROJECT = re.compile(r"(?:^|[\s，,；;])([A-Za-z0-9][\w.-]{0,30}|[\u3400-\u9fff]{1,12})\s*项目(?:的)?")
# A request for a portfolio or its status is not a declaration of a project/task.
INVENTORY = re.compile(
    r"(?:哪些|多少|几个|什么|所有|全部|各个|全部的|现有的|目前的|当前的|在做的|在研的|在推进的)\s*项目"
    r"|项目(?:都有|有|包括|共|一共)?(?:哪些|几个|多少|什么)"
    r"|^(?:请|帮我|给我|想|我想|看看|看下|列出|列一下|盘点|查一下|现在|目前|当前|我们|的|所有|一下)*"
    r"项目(?:清单|列表|总览|概况|汇总|情况|进展|进度|吗|呢|[？?。]|$)"
)
PREFIX = re.compile(r"^(?:[@＠][\w.-]+|/agent\s+\S+)\s*")
CONTINUE = re.compile(r"^(?:请)?(?:接着|接续|继续|还是刚才|回到|接下来|再(?:检查|改|看)|按刚才|刚才那个)")
ACTION = re.compile(
    r"^(?:请|帮我|请帮我)?(?:修复|修正|改一下|实现|开发|部署|提交|执行|跑一下|核对验收|更新代码)"
)
GRANT = re.compile(r"^记到项目(?:$|[\s，,:：])")
SAFE_NAME = re.compile(r"[\w.-][\w .-]{0,47}")
SWITCH_TOPIC = re.compile(r"^(?:我们|我想)?(?:换(?:一个|个)(?:话题|任务)|新话题|另问(?:一个|个)问题|说件别的事)(?:[\s，,：:。；;]+|$)")
THIS_TASK = re.compile(r"^(?:请)?(?:这个任务|这项任务|该任务|本任务|这件事)")
PICK = {"一": 1, "二": 2, "三": 3, "1": 1, "2": 2, "3": 3}


def fingerprint(*values):
    return hashlib.sha256(
        json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass
class Selection:
    text: str
    project: str = ""
    task: str = ""
    title: str = ""
    visibility: str = ""
    agent: str = ""
    notice: str = ""
    question: bool = False
    revision: str = ""
    generation: int = 0

    def actor(self, sender):
        return (
            "task:" + fingerprint(sender, self.task, self.visibility, self.revision, self.generation)
            if self.task
            else sender
        )


def task_project(db, snapshot):
    """Empty scope preserves all pre-catalog IDs and private focus keys exactly once."""
    choice = snapshot if snapshot is not None else read_choice(db)
    project = read_scope(db, choice.path)[1]
    if choice.path and not project:
        raise LoopError("项目已归档或未登记，请在项目工作区重新选择。")
    legacy = db.execute("SELECT project FROM cybersam_initial_project WHERE id=1").fetchone()[0]
    return "" if project == legacy else project or "unscoped"


class TaskRouter:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sam_tasks(
                    id TEXT PRIMARY KEY, project TEXT NOT NULL, project_name TEXT NOT NULL, name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sam_task_access(
                    cid TEXT, actor TEXT, task TEXT REFERENCES sam_tasks(id), agent TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(cid,actor,task));
                CREATE TABLE IF NOT EXISTS sam_task_projects(
                    task TEXT PRIMARY KEY REFERENCES sam_tasks(id), scope TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sam_owned_tasks(id TEXT PRIMARY KEY REFERENCES sam_tasks(id));
                CREATE TABLE IF NOT EXISTS sam_task_generation(cid TEXT,actor TEXT,task TEXT, epoch INTEGER NOT NULL,
                    PRIMARY KEY(cid,actor,task));
                CREATE TABLE IF NOT EXISTS sam_task_focus(cid TEXT,actor TEXT,task TEXT NOT NULL,PRIMARY KEY(cid,actor));
                CREATE TABLE IF NOT EXISTS sam_task_reply_ids(cid TEXT,remote TEXT,source TEXT NOT NULL,PRIMARY KEY(cid,remote));
                CREATE TABLE IF NOT EXISTS sam_task_routes(
                    source TEXT PRIMARY KEY, cid TEXT NOT NULL, actor TEXT NOT NULL, digest TEXT NOT NULL,
                    task TEXT NOT NULL, decision TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS sam_task_source_scope ON sam_task_routes(cid,actor,task);
                CREATE TABLE IF NOT EXISTS sam_task_route_projects(source TEXT PRIMARY KEY, scope TEXT NOT NULL);
                CREATE TRIGGER IF NOT EXISTS sam_task_route_cleanup AFTER DELETE ON sam_task_routes
                    BEGIN DELETE FROM sam_task_route_projects WHERE source=OLD.source; END;
                CREATE TABLE IF NOT EXISTS sam_task_questions(
                    source TEXT PRIMARY KEY, cid TEXT, actor TEXT, original TEXT, candidates TEXT, expires REAL);
                CREATE INDEX IF NOT EXISTS sam_task_waiting ON sam_task_questions(cid,actor);
                CREATE TABLE IF NOT EXISTS sam_task_question_answers(
                    question TEXT PRIMARY KEY, answer TEXT NOT NULL);
                CREATE TRIGGER IF NOT EXISTS sam_task_question_cleanup AFTER DELETE ON sam_task_questions
                    BEGIN DELETE FROM sam_task_question_answers WHERE question=OLD.source; END;
                CREATE VIEW IF NOT EXISTS sam_task_pending_questions AS
                    SELECT q.* FROM sam_task_questions q WHERE NOT EXISTS (
                        SELECT 1 FROM sam_task_question_answers a JOIN sam_task_routes r ON r.source=a.answer
                        WHERE a.question=q.source);
                CREATE TABLE IF NOT EXISTS sam_task_executions(
                    source TEXT PRIMARY KEY, binding TEXT NOT NULL, state TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS sam_task_inflight ON sam_task_executions(binding) WHERE state='started';
            """)
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS sam_task_migration(id INTEGER PRIMARY KEY, cutoff INTEGER NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO sam_task_migration SELECT 1,COALESCE(MAX(id),0) FROM chat_messages"
            )

    def inherited_history(self, cid, snapshot=None):
        with self.store.connect() as db:
            if task_project(db, snapshot):
                return False
            return bool(
                db.execute(
                    """SELECT 1 FROM chat_messages WHERE conversation_id=?
                AND id<=(SELECT cutoff FROM sam_task_migration WHERE id=1) LIMIT 1""",
                    (cid,),
                ).fetchone()
            )

    def enter_private_inbox(self, source, selection):
        with self.store.connect() as db:
            db.execute(
                "UPDATE sam_task_routes SET task=?,decision=? WHERE source=? AND task=''",
                (selection.task, json.dumps(asdict(selection), ensure_ascii=False), source),
            )

    @staticmethod
    def visible(db, cid, actor, scope):
        return list(
            db.execute(
                """SELECT t.*, a.agent FROM sam_tasks t JOIN sam_task_access a ON a.task=t.id
                   LEFT JOIN sam_task_projects p ON p.task=t.id
                   WHERE a.cid=? AND a.actor=? AND COALESCE(p.scope,'')=? ORDER BY a.rowid DESC""",
                (cid, actor, scope),
            )
        )

    @staticmethod
    def create(db, cid, actor, project, name, rows, scope):
        project_id = next((r["project"] for r in rows if r["project_name"] == project), "p-" + uuid4().hex)
        task = "t-" + uuid4().hex
        db.execute("INSERT INTO sam_tasks VALUES (?,?,?,?)", (task, project_id, project, name))
        db.execute("INSERT INTO sam_task_projects VALUES (?,?)", (task, scope))
        db.execute("INSERT INTO sam_task_access(cid,actor,task) VALUES (?,?,?)", (cid, actor, task))
        return db.execute("SELECT *, '' AS agent FROM sam_tasks WHERE id=?", (task,)).fetchone()

    def select(self, msg, cid, source, body, *, owner=False):
        actor = msg.sender_id
        digest = fingerprint(body, msg.parts, msg.reply_to_msg_id)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            scope = task_project(db, getattr(msg, "workspace_snapshot", None))
            if scope:
                digest = fingerprint(scope, digest)
            prev = db.execute("SELECT * FROM sam_task_routes WHERE source=?", (source,)).fetchone()
            if prev:
                if (cid, actor, digest) != (prev["cid"], prev["actor"], prev["digest"]):
                    raise LoopError("此消息编号已用于不同内容，请以新消息重新提交。")
                return Selection(**json.loads(prev["decision"]))
            rows = self.visible(db, cid, actor, scope)
            decision = self._resolve(db, msg, cid, source, body, rows, owner and msg.is_direct, scope)
            if decision.task:
                row = db.execute(
                    "SELECT epoch FROM sam_task_generation WHERE cid=? AND actor=? AND task=?",
                    (cid, actor, decision.task),
                ).fetchone()
                decision.generation = row[0] if row else 0
            if owner and decision.task:
                db.execute("INSERT OR IGNORE INTO sam_owned_tasks VALUES (?)", (decision.task,))
            db.execute(
                "INSERT INTO sam_task_routes VALUES (?,?,?,?,?,?)",
                (source, cid, actor, digest, decision.task, json.dumps(asdict(decision), ensure_ascii=False)),
            )
            db.execute("INSERT INTO sam_task_route_projects VALUES (?,?)", (source, scope))
            return decision

    def _resolve(self, db, msg, cid, source, body, rows, private_owner, scope):
        # Only the local focus/question keys are namespaced. Source IDs, chat
        # identities and sender keys remain compatible with platform receipts.
        local_cid = "project:" + fingerprint(cid, scope) if scope else cid
        actor = msg.sender_id
        visibility = (
            "v-" + (fingerprint("verified-private-owner") if private_owner else fingerprint(cid, actor))[:32]
        )

        def selected(row, text=body, notice=""):
            return Selection(
                text,
                row["project"],
                row["id"],
                row["project_name"] + " / " + row["name"],
                visibility,
                row["agent"],
                notice,
            )

        def ask(text):
            return Selection(body, notice=text, question=True)

        def focus(task):
            db.execute("INSERT OR REPLACE INTO sam_task_focus VALUES(?,?,?)", (local_cid, actor, task))

        def bind(row, *, followup=""):
            db.execute("INSERT OR IGNORE INTO sam_task_access(cid,actor,task) VALUES(?,?,?)",
                       (cid, actor, row["id"]))
            focus(row["id"])
            local = next(r for r in self.visible(db, cid, actor, scope) if r["id"] == row["id"])
            if followup:
                return selected(local, text=followup)
            return selected(local, notice=f"已选择 {local['project_name']} / {local['name']}。")

        def choose(candidates, original):
            shown = candidates[:3]
            db.execute(
                "INSERT INTO sam_task_questions VALUES (?,?,?,?,?,?)",
                (source, local_cid, actor, original, json.dumps([r["id"] for r in shown]), time.time() + 1800),
            )
            options = "；".join(f"{i}. {r['project_name']} / {r['name']}" for i, r in enumerate(shown, 1))
            if feishu_task_resume.resume_request(original):
                return ask(f"要接着哪一个飞书私信任务？{options}。请说序号，或重新说明项目名和任务名。")
            return ask(
                f"这条消息属于哪个任务？{options}。请回复序号或任务全名，也可以用 /task new 项目 / 任务 新建。"
            )

        text = PREFIX.sub("", body).strip()
        db.execute("DELETE FROM sam_task_questions WHERE expires<=?", (time.time(),))
        pending = list(
            db.execute(
                "SELECT * FROM sam_task_pending_questions WHERE cid=? AND actor=? ORDER BY expires DESC", (local_cid, actor)
            )
        )
        # A platform reference must resolve in this speaker's current conversation.
        ref_key = cid + ":" + msg.reply_to_msg_id if msg.reply_to_msg_id else ""
        if ref_key:
            receipt = db.execute(
                "SELECT source FROM sam_task_reply_ids WHERE cid=? AND remote=?", (cid, msg.reply_to_msg_id)
            ).fetchone()
            if receipt:
                ref_key = receipt[0]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='reply_deliveries'").fetchone():
                receipt = db.execute(
                    """SELECT t.source_message_key FROM reply_deliveries d JOIN agent_turns t
                    ON t.turn_id=d.source_turn_id WHERE d.conversation_id=? AND d.status='sent'
                    AND d.platform_message_id=? AND d.platform_message_id<>'' LIMIT 1""",
                    (cid, msg.reply_to_msg_id),
                ).fetchone()
                if receipt:
                    ref_key = receipt[0]
        quoted = (
            db.execute(
                """SELECT r.task,COALESCE(p.scope,'') FROM sam_task_routes r
                   LEFT JOIN sam_task_route_projects p ON p.source=r.source
                   WHERE r.source=? AND r.cid=? AND r.actor=?""", (ref_key, cid, actor)
            ).fetchone()
            if ref_key
            else None
        )
        if quoted and quoted[1] != scope:
            return ask("引用的消息属于其他项目，请切换回原项目，或去掉引用后重新提交。")
        linked = next((r for r in rows if quoted and r["id"] == quoted[0]), None)

        # The desktop also has a read-only follow-up entry on IM history. Only a
        # normal desktop conversation or the verified Feishu DM may bind a task.
        def private_feishu_owner():
            if not private_owner or msg.platform not in {"desktop", "feishu"}:
                return ""
            origin = db.execute("SELECT platform,is_direct FROM conversations WHERE id=?", (cid,)).fetchone()
            if not origin or origin["platform"] != msg.platform or not origin["is_direct"]:
                return ""
            if msg.platform == "feishu":
                return actor if actor == self.store.config.feishu.owner_open_id else ""
            return feishu_task_resume.owner_id(self.store.config)

        resume = feishu_task_resume.resume_request(body)
        if resume and private_owner and msg.platform in {"desktop", "feishu"}:
            owner = private_feishu_owner()
            if not owner:
                return ask("无法在当前对话核验飞书本人私信。请在本机对话检查飞书接收配置后再试。")
            if ref_key:
                return ask("请单独说明要接续的飞书私信任务，不要同时引用当前入口的消息。")
            reference, followup = resume
            # A new spoken selection replaces old Feishu choices from this speaker only.
            for question in pending:
                if feishu_task_resume.resume_request(question["original"]):
                    db.execute("DELETE FROM sam_task_questions WHERE source=?", (question["source"],))
            matches = feishu_task_resume.candidates(db, owner, visibility, reference, scope)
            if not matches:
                return ask("在本人飞书私信中没有找到匹配的任务。请核对项目名和任务名，也可输入 /task use 和完整任务编号。")
            if len(matches) > 1:
                return choose(matches, body)
            return bind(matches[0], followup=followup)

        if text.startswith("/task"):
            cmd = text.split(maxsplit=2)
            op = cmd[1] if len(cmd) > 1 else "list"
            arg = cmd[2].strip() if len(cmd) > 2 else ""
            if op == "list":
                return Selection(
                    body,
                    notice="\n".join(f"{r['project_name']} / {r['name']}  {r['id']}" for r in rows)
                    or "此入口还没有任务。可用 /task new 项目 / 任务 新建。",
                )
            if op == "cancel":
                db.execute("DELETE FROM sam_task_questions WHERE cid=? AND actor=?", (local_cid, actor))
                db.execute("DELETE FROM sam_task_focus WHERE cid=? AND actor=?", (local_cid, actor))
                return Selection(body, notice="已取消当前入口待选择的任务。")
            if op == "memory":
                pin = db.execute(
                    "SELECT task FROM sam_task_focus WHERE cid=? AND actor=?", (local_cid, actor)
                ).fetchone()
                visible = [r for r in rows if not pin or r["id"] == pin[0]]
                if len(visible) == 1:
                    return selected(visible[0])
                return ask("请先用 /task use 任务编号 选择要查看共享记忆的任务。")
            if op == "new":
                names = [x.strip() for x in arg.split("/")]
                if len(names) == 2 and all(SAFE_NAME.fullmatch(x) for x in names):
                    row = self.create(db, cid, actor, *names, rows, scope)
                    focus(row["id"])
                    return selected(row, notice=f"已新建 {arg}，任务编号 {row['id']}。")
            if op in {"use", "reset"}:
                matches = [
                    r for r in rows if arg in (r["id"], r["name"], r["project_name"] + " / " + r["name"])
                ]
                if not matches and op == "use" and private_owner and re.fullmatch(r"t-[0-9a-f]{32}", arg):
                    # Only tasks previously admitted for the verified owner may cross to another private entry.
                    owned = db.execute(
                        """SELECT o.id FROM sam_owned_tasks o LEFT JOIN sam_task_projects p ON p.task=o.id
                           WHERE o.id=? AND COALESCE(p.scope,'')=?""", (arg, scope)
                    ).fetchone()
                    if owned:
                        origin = db.execute(
                            """SELECT c.platform,c.is_direct FROM sam_task_access a
                               JOIN conversations c ON c.id=a.cid WHERE a.task=? ORDER BY a.rowid LIMIT 1""",
                            (arg,),
                        ).fetchone()
                        if (origin and origin["platform"] == "feishu" and origin["is_direct"]
                                and msg.platform in {"desktop", "feishu"}):
                            matches = feishu_task_resume.candidates(db, private_feishu_owner(), visibility, arg, scope)
                            if not any(row["id"] == arg for row in matches):
                                return ask("当前身份没有可接续的这项飞书私信任务。")
                        row = db.execute("SELECT * FROM sam_tasks WHERE id=?", (arg,)).fetchone()
                        return bind(row)
                if len(matches) == 1:
                    focus(matches[0]["id"])
                    if op == "reset":
                        db.execute(
                            """INSERT INTO sam_task_generation VALUES(?,?,?,1) ON CONFLICT(cid,actor,task)
                            DO UPDATE SET epoch=epoch+1""",
                            (cid, actor, matches[0]["id"]),
                        )
                        return selected(
                            matches[0], notice="已为该任务启用干净的会话。原工单和共享版本可继续核对。"
                        )
                    return selected(
                        matches[0],
                        notice="已选择 " + matches[0]["project_name"] + " / " + matches[0]["name"] + "。",
                    )
            return ask(
                "请使用 /task list 查看本入口任务，或用 /task new 项目 / 任务、/task use 任务编号、/task cancel。"
            )

        if pending:
            choices = [q for q in pending if q["source"] == ref_key] if ref_key else pending
            number = re.fullmatch(r"(?:第)?([一二三123])(?:个|项|条)?[。！]?", text)
            for q in choices[:1] if len(choices) == 1 else ():
                resume = feishu_task_resume.resume_request(q["original"])
                choices_now = (feishu_task_resume.candidates(db, private_feishu_owner(), visibility, resume[0], scope)
                               if resume else rows)
                candidates = [
                    next((r for r in choices_now if r["id"] == i), None) for i in json.loads(q["candidates"])
                ]
                matches = [
                    r
                    for r in candidates
                    if r
                    and text.removesuffix("那个")
                    in (r["name"], r["project_name"], r["id"], r["project_name"] + " / " + r["name"])
                ]
                if number:
                    index = PICK[number[1]] - 1
                    matches = [candidates[index]] if index < len(candidates) and candidates[index] else []
                if len(matches) == 1:
                    # A rejected desktop preflight removes its route. Keep the original choices
                    # available in that case so a retry of “第二个” restores the user's real request.
                    db.execute("INSERT OR REPLACE INTO sam_task_question_answers VALUES (?,?)",
                               (q["source"], source))
                    if resume:
                        return bind(matches[0], followup=resume[1])
                    if GRANT.match(q["original"]) or THIS_TASK.match(q["original"]):
                        focus(matches[0]["id"])
                    return selected(matches[0], q["original"])
            if number or (
                len(choices) > 1 and not GRANT.match(text) and any(text in (r["name"], r["id"]) for r in rows)
            ):
                return ask("请引用对应的追问再选择，或用 /task cancel 取消后重新发送原请求。")

        if private_owner and msg.platform in {"desktop", "feishu"} and not ref_key:
            switch = SWITCH_TOPIC.match(text)
            if switch:
                db.execute("DELETE FROM sam_task_focus WHERE cid=? AND actor=?", (local_cid, actor))
                db.execute("DELETE FROM sam_task_questions WHERE cid=? AND actor=?", (local_cid, actor))
                text = text[switch.end():].strip()
                if not PROJECT.match(text):
                    return Selection(body)

        grant = bool(GRANT.match(body))
        probe = GRANT.sub("", text).lstrip(" ，,:：") if grant else text
        if CONTINUE.match(probe):
            probe = CONTINUE.sub("", probe, count=1).lstrip()
        probe = re.sub(r"^项目\s+([A-Za-z0-9][\w.-]{0,30})\s*(?:的|[：:，,])?\s*", r"\1 项目", probe)
        projects = list(PROJECT.finditer(probe))
        if not grant and not linked and INVENTORY.search(probe):
            return Selection(body)
        if len(projects) > 1:
            return ask("这条消息涉及多个项目，请分别发送每个任务的请求及要共享的原句。")
        if projects and projects[0].start() == 0:
            project = projects[0].group(1)
            rest = probe[projects[0].end() :].strip(" 的：:，,")
            title = re.split(r"[，,。；;：:\n！？!?]", rest, maxsplit=1)[0].strip()
            candidates = [r for r in rows if r["project_name"] == project]
            exact = [
                r
                for r in candidates
                if r["name"] == title or (r["name"] and rest.startswith(r["name"] + " "))
            ]
            if os.environ.get("CYBERSAM_TASK_MODE", "").casefold() == "explicit" and not linked:
                pin = db.execute(
                    "SELECT task FROM sam_task_focus WHERE cid=? AND actor=?", (local_cid, actor)
                ).fetchone()
                if len(exact) != 1 or not pin or pin[0] != exact[0]["id"]:
                    return ask("当前采用显式选择，请先用 /task new 或 /task use 确定任务。")
            if not exact and not title:
                exact = candidates
            if linked and (len(exact) != 1 or linked["id"] != exact[0]["id"]):
                return ask("引用的消息和本条指定的任务不一致，请去掉引用并写明目标任务。")
            if len(exact) == 1:
                return selected(exact[0])
            if len(exact) > 1:
                return choose(exact, body)
            if title and SAFE_NAME.fullmatch(title) and not grant:
                return selected(self.create(db, cid, actor, project, title, rows, scope))
            if candidates:
                return choose(candidates, body)
            if title or grant:
                return ask("请先用 /task new 项目 / 任务 明确目标，再发送这条消息。")
        if linked:
            return selected(linked)
        if ref_key and rows and not quoted:
            return ask("找不到当前发言人可接续的引用，请用 /task use 任务编号 明确选择。")
        if (
            not pending
            and re.fullmatch(r"(?:第)?[一二三123](?:个|项|条)?[。！]?", text)
            and db.execute("SELECT 1 FROM sam_task_pending_questions WHERE cid=? LIMIT 1", (local_cid,)).fetchone()
        ):
            return ask("你在此入口没有待选择的问题，请由原发言人回复。")
        follows = bool(CONTINUE.match(text) or grant)
        pin = db.execute("SELECT task FROM sam_task_focus WHERE cid=? AND actor=?", (local_cid, actor)).fetchone()
        pinned = next((r for r in rows if pin and r["id"] == pin[0]), None)
        if private_owner and msg.platform in {"desktop", "feishu"} and rows and THIS_TASK.match(text):
            # A named task can be selected for one turn without being pinned. Resolve
            # “this task” against the latest admitted turn before persisting its focus.
            previous = db.execute(
                """SELECT r.task FROM sam_task_routes r LEFT JOIN sam_task_route_projects p ON p.source=r.source
                   WHERE r.cid=? AND r.actor=? AND COALESCE(p.scope,'')=? ORDER BY r.rowid DESC LIMIT 1""",
                (cid, actor, scope),
            ).fetchone()
            last = next((r for r in rows if previous and r["id"] == previous["task"]), None)
            target = last or pinned
            if target is None:
                return choose(rows, body)
            focus(target["id"])
            return selected(target)
        if pinned:
            return selected(pinned)
        if follows and len(rows) == 1:
            return selected(rows[0])
        if follows and rows:
            return choose(rows, body)
        if rows and ACTION.match(text):
            return choose(rows, body)
        if grant:
            return ask(
                "要记到哪个项目的哪项任务？请先用 /task new 项目 / 任务 或 /task use 任务编号，再发送「记到项目，原句」。"
            )
        return Selection(body)

    def lookup(self, cid, actor, key, snapshot=None):
        with self.store.connect() as db:
            db.execute("BEGIN")
            scope = task_project(db, snapshot)
            row = db.execute(
                """SELECT r.decision FROM sam_task_routes r
                   LEFT JOIN sam_task_route_projects p ON p.source=r.source
                   WHERE r.source=? AND r.cid=? AND r.actor=? AND COALESCE(p.scope,'')=?""",
                (key, cid, actor, scope)
            ).fetchone()
        return Selection(**json.loads(row[0])) if row else None

    def link_reply(self, cid, source, remote):
        if not remote or len(remote) > 256:
            return
        with self.store.connect() as db:
            db.execute(
                """INSERT OR IGNORE INTO sam_task_reply_ids SELECT cid,?,source FROM sam_task_routes
                          WHERE cid=? AND source=?""",
                (remote, cid, source),
            )

    def link_platform_reply(self, platform, bot, chat, inbound, remote):
        with self.store.connect() as db:
            rows = db.execute(
                """SELECT c.id,r.source FROM conversations c JOIN sam_task_routes r
                ON r.cid=c.id AND r.source=c.id||':'||? WHERE c.platform=? AND c.bot_instance=? AND c.chat_id=?""",
                (inbound, platform, bot, chat),
            ).fetchall()
            if not rows and platform in ("feishu", "dingtalk") and remote and len(remote)<=256:
                public = db.execute("""SELECT c.id,m.message_key FROM conversations c JOIN chat_messages m
                    ON m.conversation_id=c.id AND m.message_key=c.id||':'||? WHERE c.platform=?
                    AND c.bot_instance=? AND c.chat_id=? AND m.role='user'""",(inbound,platform,bot,chat)).fetchall()
                if len(public)==1:
                    db.execute("INSERT OR IGNORE INTO sam_task_reply_ids VALUES(?,?,?)",(public[0][0],remote,public[0][1]))
                    return
            if not rows and db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_jobs'").fetchone():
                rows = db.execute("""SELECT c.id,j.source FROM conversations c JOIN topic_jobs j
                    ON j.source=c.id||':'||? WHERE c.platform=? AND c.bot_instance=? AND c.chat_id=?""",
                    (inbound,platform,bot,chat)).fetchall()
                if len(rows)==1 and remote and len(remote)<=256:
                    db.execute("INSERT OR IGNORE INTO sam_task_reply_ids VALUES(?,?,?)",(rows[0][0],remote,rows[0][1]))
                    return
        if len(rows) == 1:
            self.link_reply(rows[0][0], rows[0][1], remote)

    def current(self, cid, actor, selection):
        with self.store.connect() as db:
            row = db.execute(
                "SELECT epoch FROM sam_task_generation WHERE cid=? AND actor=? AND task=?",
                (cid, actor, selection.task),
            ).fetchone()
        return selection.generation == (row[0] if row else 0)

    def bind_revision(self, key, selection):
        with self.store.connect() as db:
            db.execute(
                "UPDATE sam_task_routes SET decision=? WHERE source=? AND task=?",
                (json.dumps(asdict(selection), ensure_ascii=False), key, selection.task),
            )

    def claim(self, source, binding):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM sam_task_executions WHERE source=? OR (binding=? AND state='started')",
                (source, binding),
            ).fetchone():
                raise LoopError("此任务的执行尚需核对，或本条请求已有回执。请检查原消息。")
            db.execute("INSERT INTO sam_task_executions VALUES (?,?,'started')", (source, binding))

    def finish(self, source, cid, actor, selection, agent):
        with self.store.connect() as db:
            db.execute("UPDATE sam_task_executions SET state='done' WHERE source=?", (source,))
            db.execute(
                "UPDATE sam_task_access SET agent=? WHERE cid=? AND actor=? AND task=?",
                (agent, cid, actor, selection.task),
            )
