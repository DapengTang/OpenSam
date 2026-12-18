"""Additive desktop history and hot access policies, shared across processes."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path

from .conversation_titles import IM_PLATFORMS, display_name, im_title
from .reply_attribution import SAM_FEEDBACK


class DesktopStore:
    def __init__(self, config):
        self.config = config
        self.path = Path(config.session.db_path).resolve().with_name("desktop.sqlite3")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS opensam_sam_connection (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cybersam_project_workspace (
                    id INTEGER PRIMARY KEY CHECK(id=1), path TEXT NOT NULL, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS document_history_members(
                    member TEXT PRIMARY KEY, document TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS document_history_group ON document_history_members(document);
                CREATE TABLE IF NOT EXISTS listener_rules (source TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS access_policies (
                    platform TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY, platform TEXT NOT NULL, bot_instance TEXT NOT NULL,
                    chat_id TEXT NOT NULL, title TEXT NOT NULL, is_direct INTEGER NOT NULL,
                    session_id TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS personal_delivery (
                    source TEXT PRIMARY KEY, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL,
                    message_key TEXT UNIQUE NOT NULL, role TEXT NOT NULL,
                    sender_id TEXT NOT NULL, sender_name TEXT NOT NULL, corp_id TEXT NOT NULL,
                    text TEXT NOT NULL, files TEXT NOT NULL, status TEXT NOT NULL,
                    created_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS conversation_order ON conversations(updated_at DESC,id DESC);
                CREATE INDEX IF NOT EXISTS chat_history ON chat_messages(conversation_id, id);
                CREATE TABLE IF NOT EXISTS executions (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
                    message_key TEXT UNIQUE NOT NULL, state TEXT NOT NULL,
                    started_at REAL NOT NULL, updated_at REAL NOT NULL, ended_at REAL,
                    owner_pid INTEGER NOT NULL, owner_started TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS execution_steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, execution_id TEXT NOT NULL,
                    item_key TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
                    text TEXT NOT NULL, status TEXT NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE(execution_id, item_key));
                CREATE INDEX IF NOT EXISTS execution_changed ON executions(conversation_id,updated_at);
                CREATE INDEX IF NOT EXISTS execution_history ON executions(conversation_id, message_key);
                CREATE INDEX IF NOT EXISTS execution_step_history ON execution_steps(execution_id, id);
                CREATE TABLE IF NOT EXISTS reply_attributions (
                    message_key TEXT PRIMARY KEY, footer TEXT NOT NULL);
            """)

            from .project_workspace import install_catalog
            from .work_ledger import install
            install_catalog(db)
            install(db)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        try:
            with db:
                yield db
        finally:
            db.close()

    def policy(self, platform, db=None):
        with (self.connect() if db is None else nullcontext(db)) as connection:
            row = connection.execute("SELECT body FROM access_policies WHERE platform=?", (platform,)).fetchone()
        if row:
            return json.loads(row[0])
        cfg = getattr(self.config, platform)
        stream = platform == "dingtalk" and cfg.mode == "stream"
        return {
            "group_mode": "allowlist" if cfg.allow_group_only else "all",
            "direct_mode": "allowlist" if stream else ("deny" if cfg.allow_group_only else "all"),
            "groups": [dict(id=g.get("conversation_id", g.get("chat_id", "")), name=g.get("name", "")) for g in cfg.allowed_groups],
            "users": [dict(id=u.get("user_id", ""), corp_id=u.get("corp_id", ""), name=u.get("name", "")) for u in getattr(cfg, "allowed_direct_users", [])],
        }

    def save_policy(self, platform, body):
        if platform not in {"dingtalk", "feishu"}:
            raise ValueError("未知平台")
        if set(body) != {"group_mode", "direct_mode", "groups", "users"}:
            raise ValueError("权限字段不完整")
        for key in ("group_mode", "direct_mode"):
            if body[key] not in {"all", "allowlist", "deny"}:
                raise ValueError("未知权限模式")
        stream = platform == "dingtalk" and self.config.dingtalk.mode == "stream"
        if stream and body["direct_mode"] == "all":
            raise ValueError("企业机器人私聊必须使用双 ID 白名单")
        for key in ("groups", "users"):
            if not isinstance(body[key], list) or len(body[key]) > 1000:
                raise ValueError("名单必须为数组，最多 1000 项")
            for item in body[key]:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                    raise ValueError("每项必须填写 ID")
                if any(not isinstance(v, str) for v in item.values()):
                    raise ValueError("名单字段必须为文本")
                if stream and key == "users" and not item.get("corp_id", "").strip():
                    raise ValueError("钉钉私聊必须填写企业 ID")
        owners = [u for u in body["users"] if u.get("task_owner") == "yes"]
        if owners and (not stream or len(owners) != 1):
            raise ValueError("只可指定一位钉钉企业机器人任务本人。")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if stream:
                from .work_inbox import ding_owner
                previous = ding_owner(self, db)
            db.execute("INSERT OR REPLACE INTO access_policies VALUES (?, ?)", (platform, json.dumps(body)))
            if stream and previous and previous != ding_owner(self, db) and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='work_inbox_access'"
            ).fetchone():
                db.execute("""UPDATE work_inbox_access SET shared=-1
                    WHERE task IN (SELECT task FROM work_requests WHERE owner=?)""", (previous,))

    def allows(self, platform, direct, chat_id, sender_id, corp_id="", *, db=None):
        p = self.policy(platform, db)
        mode = p["direct_mode" if direct else "group_mode"]
        if mode == "deny":
            return False
        if mode == "all":
            return True
        if not direct:
            return any(g["id"] == chat_id for g in p["groups"])
        stream = platform == "dingtalk" and self.config.dingtalk.mode == "stream"
        return any(u["id"] == sender_id and (not stream or u.get("corp_id") == corp_id) for u in p["users"])

    @staticmethod
    def conversation_id(msg):
        if msg.history_conversation_id:
            return msg.history_conversation_id
        return hashlib.sha256(json.dumps([msg.platform, msg.bot_instance, msg.chat_id, msg.sender_id if msg.is_direct else ""], ensure_ascii=False).encode()).hexdigest()[:32]

    @staticmethod
    def upsert_conversation(db, cid, msg, title_override=None):
        name = display_name(msg.chat_title or (msg.sender_name if msg.is_direct else ""), msg.chat_id, msg.sender_id)
        title = (msg.sender_name or msg.sender_id) if msg.is_direct else msg.chat_id
        if msg.platform in IM_PLATFORMS:
            title = name or (msg.sender_id if msg.is_direct else msg.chat_id)
        if msg.platform == "desktop":
            title = msg.text.strip()[:28] or "新对话"
        if title_override is not None:
            title = title_override
        refresh_name = title_override is None and msg.platform in IM_PLATFORMS and bool(name)
        db.execute("""INSERT INTO conversations(id,platform,bot_instance,chat_id,title,is_direct,updated_at)
            VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            updated_at=excluded.updated_at,
            title=CASE WHEN ? OR (conversations.platform='desktop' AND conversations.title='新对话')
                THEN excluded.title ELSE conversations.title END""",
            (cid, msg.platform, msg.bot_instance, msg.chat_id, title, msg.is_direct, time.time(), refresh_name))

    def receive(self, msg, *, title_override=None, db=None):
        cid = self.conversation_id(msg)
        key = cid + ":" + (msg.platform_msg_id or uuid.uuid4().hex)
        with (self.connect() if db is None else nullcontext(db)) as db:
            self.upsert_conversation(db, cid, msg, title_override)
            if not msg.text and not msg.local_files and not (msg.parts or msg.attachment_loader or msg.attachment_error):
                return cid, key, True
            cursor = db.execute("""INSERT OR IGNORE INTO chat_messages
                (conversation_id,message_key,role,sender_id,sender_name,corp_id,text,files,status,created_at)
                VALUES (?,?,'user',?,?,?,?,?,'received',?)""",
                (cid, key, msg.sender_id, msg.sender_name, msg.sender_corp_id, msg.text,
                 json.dumps([] if self.config.agent.type.lower() == "deepagents" else msg.local_files), time.time()))
            if cursor.rowcount and msg.bot_instance.startswith("dws-personal:"):
                db.execute("""INSERT INTO personal_delivery VALUES (?, 'received')
                    ON CONFLICT(source) DO UPDATE SET state='received' WHERE state='queued'""", (key,))
        return cid, key, cursor.rowcount == 1

    def bind(self, cid, session_id):
        with self.connect() as db:
            db.execute("UPDATE conversations SET session_id=? WHERE id=?", (session_id, cid))


    def reception_history(self, cid, current_key, limit=60):
        """Return completed text pairs before this input, without attachment metadata.

        Failed provider diagnostics are never reused as conversational context.
        The current row supplies a stable cutoff even if later messages exist.
        """
        from .agent_base import ReceptionMessage
        from .progress import safe_text
        pairs = max(0, min(int(limit), 60)) // 2
        if not pairs:
            return ()
        with self.connect() as db:
            from .project_workspace import execution_choice, history_filter
            db.execute("BEGIN")
            eligible, args = history_filter(db, execution_choice(db, current_key))
            current = db.execute("SELECT id FROM chat_messages WHERE conversation_id=? AND message_key=? AND role='user'",
                                 (cid, current_key)).fetchone()
            if current is None:
                return ()
            has_turns = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_turns'").fetchone()
            final_key = ("COALESCE((SELECT 'turn:'||t.turn_id||':final' FROM agent_turns t "
                         "WHERE t.source_message_key=u.message_key AND t.conversation_id=u.conversation_id),u.message_key||':reply')"
                         if has_turns else "u.message_key||':reply'")
            rows = db.execute(f"""SELECT u.message_key AS user_key, u.text AS user_text, a.text AS assistant_text,
                u.status AS user_status, a.status AS assistant_status
                FROM chat_messages u JOIN chat_messages a
                  ON a.conversation_id=u.conversation_id AND a.message_key={final_key}
                  AND a.role='assistant'
                WHERE u.conversation_id=? AND u.role='user' AND u.id<? AND a.id<?
                  AND u.status IN ('generated','sent','delivered','failed')
                  AND a.status IN ('generated','sent','delivered','failed')
                  AND {eligible}
                ORDER BY u.id DESC LIMIT ?""", (cid, current["id"], current["id"], *args, pairs)).fetchall()
            image_counts = {}
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_attachments'").fetchone():
                image_counts = {row["user_key"]: db.execute(
                    "SELECT COUNT(*) FROM message_attachments r JOIN attachments a ON a.attachment_id=r.attachment_id WHERE r.message_key=? AND a.width>0", (row["user_key"],)).fetchone()[0]
                    for row in rows}
        messages = []
        for row in reversed(rows):
            failed = "failed" in (row["user_status"], row["assistant_status"])
            text = safe_text(row["user_text"])
            if image_counts.get(row["user_key"]):
                text += f"\n[该历史消息附有 {image_counts[row['user_key']]} 张图片；本轮未展开原图，不能据此读取图内新细节。]"
            messages.extend((ReceptionMessage("user", text),
                             ReceptionMessage("assistant", "上一轮处理失败，未完成请求。" if failed
                                              else safe_text(row["assistant_text"]))))
        return tuple(messages)

    @staticmethod
    def save_reply_footer(db, source, footer):
        if footer:
            db.execute("""INSERT INTO reply_attributions(message_key,footer) VALUES (?,?)
                ON CONFLICT(message_key) DO UPDATE SET footer=excluded.footer""", (source + ":reply", footer))

    def reply_footer(self, source, db=None):
        with (self.connect() if db is None else nullcontext(db)) as db:
            row = db.execute("SELECT footer FROM reply_attributions WHERE message_key=?", (source + ":reply",)).fetchone()
            return row["footer"] if row else ""

    def reply(self, cid, key, reply, status="generated", *, sender_id="assistant", sender_name="SAM", db=None):
        if status == "failed" and self.config.agent.loop_enabled and not reply.reply_footer:
            reply.reply_footer = SAM_FEEDBACK
        with (self.connect() if db is None else nullcontext(db)) as db:
            db.execute("UPDATE chat_messages SET status=? WHERE message_key=?", (status, key))
            db.execute("UPDATE personal_delivery SET state=? WHERE source=? AND state='received'",
                       (status, key))
            if reply.text or reply.file_paths:
                inserted = db.execute("""INSERT OR IGNORE INTO chat_messages
                    (conversation_id,message_key,role,sender_id,sender_name,corp_id,text,files,status,created_at)
                    VALUES (?,?,'assistant',?,?,'',?,?,?,?)""",
                    (cid, key + ":reply", sender_id, sender_name, reply.text, json.dumps(reply.file_paths), status, time.time()))
                if inserted.rowcount:
                    self.save_reply_footer(db, key, reply.reply_footer)
            db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (time.time(), cid))

    def conversations(self):
        with self.connect() as db:
            return self._conversation_rows(db, "ORDER BY updated_at DESC", ())

    def _conversation_rows(self, db, suffix, params):
        groups, people = {}, {}
        visible = "WHERE NOT (c.platform='feishu' AND c.chat_id GLOB 'comment:*')"
        for platform in IM_PLATFORMS:
            policy = self.policy(platform, db)
            groups.update({(platform, item["id"]): item.get("name") for item in policy["groups"]})
            people.update({(platform, item["id"], item.get("corp_id", "")): item.get("name") for item in policy["users"]})

        def title(platform, stored, chat_id, direct, sender_id, corp, sender_name, text, files):
            alias = groups.get((platform, chat_id))
            if direct:
                alias = people.get((platform, sender_id, corp)) or people.get((platform, sender_id, ""))
            return im_title(stored, chat_id, direct, sender_id, sender_name, text, files, alias)

        db.create_function("im_conversation_title", 9, title)
        rows = db.execute(f"""SELECT * FROM (
            SELECT c.*,
                CASE WHEN c.platform NOT IN ('feishu','dingtalk') THEN c.title
                ELSE im_conversation_title(c.platform,c.title,c.chat_id,c.is_direct,
                    opening.sender_id,opening.corp_id,
                    CASE WHEN c.is_direct=1 THEN (
                        SELECT m.sender_name FROM chat_messages m
                        WHERE m.conversation_id=c.id AND m.role='user' AND m.sender_name<>'' AND m.sender_id<>'local-owner'
                            AND m.sender_name<>m.sender_id ORDER BY m.id DESC LIMIT 1)
                    END,opening.text,opening.files)
                END AS display_title
            FROM conversations c
            LEFT JOIN chat_messages opening ON c.platform IN ('feishu','dingtalk')
                AND opening.id=(SELECT id FROM chat_messages WHERE conversation_id=c.id AND role='user' ORDER BY id LIMIT 1)
            {visible}
        ) AS titled {suffix}""", params)
        result = []
        for row in rows:
            item = dict(row)
            item["title"] = item.pop("display_title")
            result.append(item)
        return result

    def conversation_page(self, before_time=None, before_id="", query="", source="all", limit=50):
        source_case = "CASE WHEN platform='desktop' THEN 'desktop' WHEN is_direct=1 THEN 'direct' ELSE 'group' END"
        clause = "1"
        params = []
        if source != "all":
            clause = f"({source_case})=?"
            params.append(source)
        if query:
            clause += " AND instr(lower(display_title||title||chat_id||CASE platform WHEN 'desktop' THEN '本机' WHEN 'dingtalk' THEN '钉钉' ELSE '飞书' END),lower(?))>0"
            params.append(query)
        if before_time is not None:
            clause += " AND (updated_at,id)<(?,?)"
            params.extend((before_time,before_id))
        with self.connect() as db:
            db.execute("BEGIN")
            rows = self._conversation_rows(db, f"WHERE {clause} ORDER BY updated_at DESC,id DESC LIMIT ?",
                                           (*params,limit+1))
            visible = "WHERE NOT (platform='feishu' AND chat_id GLOB 'comment:*')"
            counts = dict(db.execute(f"SELECT {source_case} AS source,COUNT(*) FROM conversations {visible} GROUP BY source"))
        counts["all"] = sum(counts.values())
        return {"items":rows[:limit], "has_more":len(rows)>limit, "counts":counts}

    def activity(self):
        """Public lifecycle metadata for the persistent AI status, across conversations."""
        self.reconcile_executions()
        with self.connect() as db:
            row = db.execute("""SELECT id,conversation_id,state,started_at,updated_at,ended_at
                FROM executions ORDER BY (state='running') DESC, updated_at DESC, id DESC LIMIT 1""").fetchone()
            if row is None:
                return {"execution": None}
            execution = dict(row)
            step = db.execute("""SELECT kind FROM execution_steps
                WHERE execution_id=? AND status='running' ORDER BY updated_at DESC, id DESC LIMIT 1""",
                (execution['id'],)).fetchone() if execution['state'] == 'running' else None
            # Keep this endpoint metadata-only even as new public step types are introduced.
            execution['kind'] = step['kind'] if step and step['kind'] in {"summary", "search", "message", "command", "tool", "plan"} else None
            return {"execution": execution}

    def conversation(self, cid):
        with self.connect() as db:
            row = db.execute("SELECT * FROM conversations WHERE id=? "
                             "AND NOT (platform='feishu' AND chat_id GLOB 'comment:*')", (cid,)).fetchone()
        return dict(row) if row else None

    def messages(self, cid, before=0, limit=100, *, keys=None, oldest=0):
        self.reconcile_executions(cid)
        with self.connect() as db:
            db.execute("BEGIN")
            membership = "conversation_id=?"
            members = (cid,)
            if self.config.agent.topic_routing:
                membership = "(conversation_id=? OR conversation_id IN (SELECT member FROM document_history_members WHERE document=?))"
                members = (cid, cid)
            query = f"""SELECT m.*, a.footer AS reply_footer FROM chat_messages m
                LEFT JOIN reply_attributions a USING(message_key) WHERE {membership}"""
            if keys is None:
                rows = db.execute(query + " AND (?=0 OR id<?) ORDER BY id DESC LIMIT ?",
                                  (*members,before,before,limit)).fetchall()
            elif keys:
                marks = ",".join("?" for _ in keys)
                rows = db.execute(query + f" AND id>=? AND message_key IN ({marks}) ORDER BY id DESC",
                                  (*members,oldest,*keys)).fetchall()
            else:
                return []
            user_keys = [r["message_key"] for r in rows if r["role"] == "user"]
            marks = ",".join("?" for _ in user_keys)
            runs = {r["message_key"]:dict(r) for r in db.execute(f"""SELECT id,message_key,state,started_at,
                updated_at,ended_at FROM executions WHERE {membership} AND message_key IN ({marks})""",
                (*members,*user_keys))} if user_keys else {}
            if runs:
                ids = [run["id"] for run in runs.values()]
                steps = {rid:[] for rid in ids}
                marks = ",".join("?" for _ in ids)
                for step in db.execute(f"""SELECT * FROM (SELECT s.*,row_number() OVER(
                    PARTITION BY execution_id ORDER BY id DESC) AS rn FROM execution_steps s
                    WHERE execution_id IN ({marks})) WHERE rn<=101 ORDER BY execution_id,id DESC""", ids):
                    item = dict(step)
                    item.pop("rn")
                    steps[item["execution_id"]].append(item)
                for run in runs.values():
                    history = steps[run["id"]]
                    run.update(steps=list(reversed(history[:100])), has_older_steps=len(history)>100)
        result = [dict(r) for r in reversed(rows)]
        for row in result:
            row["files"] = json.loads(row["files"])
            if row["message_key"] in runs:
                row["execution"] = runs[row["message_key"]]
        return result

    def start_execution(self, cid, key, *, resume=False, db=None, selection=None):
        from .channel_status import process_started
        rid, now = uuid.uuid4().hex, time.time()
        started = process_started(os.getpid())
        with (self.connect() if db is None else nullcontext(db)) as db:
            sql = "INSERT INTO executions VALUES (?,?,?,?,?,?,NULL,?,?)"
            if resume:
                sql += """ ON CONFLICT(message_key) DO UPDATE SET state='running', ended_at=NULL,
                    updated_at=excluded.updated_at, owner_pid=excluded.owner_pid, owner_started=excluded.owner_started
                    WHERE executions.state='interrupted' OR executions.owner_pid!=excluded.owner_pid
                    OR executions.owner_started!=excluded.owner_started"""
            db.execute(sql, (rid, cid, key, "running", now, now, os.getpid(), started))
            if resume:
                saved_id = db.execute("SELECT id FROM executions WHERE message_key=?", (key,)).fetchone()["id"]
                if saved_id != rid:
                    # A resumed legacy run must never be claimed by the newly active project.
                    from .project_workspace import execution_choice
                    selection = execution_choice(db, key)
                    rid = saved_id
            from .work_ledger import start
            start(db, rid, cid, selection)
        return rid

    def step(self, rid, key, kind, title, text, status, *, db=None):
        from .progress import safe_text
        if status not in {"running", "completed", "failed", "interrupted"}:
            return
        now = time.time()
        with (self.connect() if db is None else nullcontext(db)) as db:
            db.execute("""INSERT INTO execution_steps(execution_id,item_key,kind,title,text,status,updated_at)
                SELECT ?,?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM executions WHERE id=? AND state='running')
                ON CONFLICT(execution_id,item_key) DO UPDATE SET
                  kind=excluded.kind,title=excluded.title,text=excluded.text,status=excluded.status,updated_at=excluded.updated_at""",
                (rid, key, kind, safe_text(title, 120), safe_text(text), status, now, rid))
            db.execute("UPDATE executions SET updated_at=? WHERE id=? AND state='running'", (now, rid))

    def finish_execution(self, rid, state, *, db=None):
        assert state in {"completed", "failed", "interrupted"}
        now = time.time()
        with (self.connect() if db is None else nullcontext(db)) as db:
            db.execute("UPDATE executions SET state=?,updated_at=?,ended_at=? WHERE id=? AND state='running'", (state, now, now, rid))
            from .work_ledger import finish
            finish(db, rid, state)
            # Missing completion events must not be invented as successful steps.
            db.execute("UPDATE execution_steps SET status='interrupted',updated_at=? WHERE execution_id=? AND status='running'", (now, rid))

    def reconcile_executions(self, cid=None):
        from .channel_status import process_started
        with self.connect() as db:
            running = db.execute("SELECT id,owner_pid,owner_started FROM executions WHERE state='running' AND (? IS NULL OR conversation_id=?)", (cid, cid)).fetchall()
        identities = {}
        for r in running:
            try:
                if r['owner_pid'] not in identities:
                    identities[r['owner_pid']] = process_started(r['owner_pid'])
                if not identities[r['owner_pid']] or identities[r['owner_pid']] != r['owner_started']:
                    self.finish_execution(r['id'], 'interrupted')
            except (OSError, subprocess.SubprocessError):
                pass  # An observation failure is not evidence that processing has ended.

    def execution_steps(self, cid, rid, before=0, limit=100):
        with self.connect() as db:
            if not db.execute("""SELECT 1 FROM executions WHERE id=? AND (conversation_id=? OR conversation_id IN
                    (SELECT member FROM document_history_members WHERE document=? AND ?))""",
                              (rid, cid, cid, self.config.agent.topic_routing)).fetchone():
                return None
            rows = db.execute("SELECT * FROM execution_steps WHERE execution_id=? AND (?=0 OR id<?) ORDER BY id DESC LIMIT ?",
                              (rid, before, before, limit + 1)).fetchall()
        return dict(steps=[dict(r) for r in reversed(rows[:limit])], has_older_steps=len(rows) > limit)
