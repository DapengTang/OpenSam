"""Conversation- and sender-scoped lightweight memory, todos and completed turns."""
from __future__ import annotations

import json
from uuid import uuid4

from .deepseek_provider import LoopError
from .reply_attribution import SAM_FEEDBACK, SAM_QUESTION, credit


class LoopStore:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sam_loop_turns (
                    seq INTEGER PRIMARY KEY, cid TEXT NOT NULL, actor TEXT NOT NULL,
                    source TEXT NOT NULL UNIQUE, digest TEXT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS sam_loop_history ON sam_loop_turns(cid, actor, seq);
                CREATE TABLE IF NOT EXISTS sam_loop_items (
                    cid TEXT NOT NULL, actor TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL,
                    text TEXT NOT NULL, done INTEGER NOT NULL, PRIMARY KEY(cid, actor, id));
                CREATE TABLE IF NOT EXISTS sam_loop_questions (
                    source TEXT PRIMARY KEY, cid TEXT NOT NULL, actor TEXT NOT NULL, target TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS sam_loop_open_questions ON sam_loop_questions(cid, actor);
                CREATE TABLE IF NOT EXISTS sam_loop_knowledge_replies (source TEXT PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sam_private_handoff_authors (
                    source TEXT PRIMARY KEY, id TEXT NOT NULL, name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sam_loop_handoffs (
                    source TEXT PRIMARY KEY, target TEXT NOT NULL, status TEXT NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            if "private_choice" not in {column[1] for column in db.execute("PRAGMA table_info(sam_loop_questions)")}:
                db.execute("ALTER TABLE sam_loop_questions ADD COLUMN private_choice INTEGER NOT NULL DEFAULT 0")

    def handoff_author(self, source):
        with self.store.connect() as db:
            row = db.execute("SELECT id,name FROM sam_private_handoff_authors WHERE source=?", (source,)).fetchone()
        return ("agent:" + row["id"] + ":handoff", row["name"]) if row else None

    def pending_target(self, scope):
        with self.store.connect() as db:
            row = db.execute("SELECT target FROM sam_loop_questions WHERE cid=? AND actor=? ORDER BY rowid DESC LIMIT 1",
                             scope).fetchone()
        return row["target"] if row else None

    def clear_questions(self, scope):
        with self.store.connect() as db:
            db.execute("DELETE FROM sam_loop_questions WHERE cid=? AND actor=?", scope)

    @staticmethod
    def cached(db, source, digest, scope):
        row = db.execute("SELECT * FROM sam_loop_turns WHERE source=?", (source,)).fetchone()
        if row and ((row["cid"], row["actor"]) != scope or row["digest"] != digest):
            raise LoopError("该消息编号已用于不同内容。")
        if row:
            handoff = db.execute("SELECT status FROM sam_loop_handoffs WHERE source=?", (source,)).fetchone()
            if handoff and handoff["status"] != "completed":
                raise LoopError(row["answer"])
            return row["answer"]
        return None

    def snapshot(self, scope, source, digest):
        with self.store.connect() as db:
            db.execute("BEGIN")
            cached = self.cached(db, source, digest, scope)
            revision = db.execute("SELECT MAX(seq) FROM sam_loop_turns WHERE cid=? AND actor=?", scope).fetchone()[0]
            items = {row["id"]: dict(row) for row in db.execute(
                "SELECT id,kind,text,done FROM sam_loop_items WHERE cid=? AND actor=? ORDER BY rowid", scope)}
            pending = self.questions(db, scope)
        return cached, revision, items, pending

    @staticmethod
    def questions(db, scope):
        return [dict(row) for row in db.execute("""SELECT t.question AS user, t.answer AS asked, q.target, q.private_choice
            FROM sam_loop_questions q JOIN sam_loop_turns t ON t.source=q.source
            WHERE q.cid=? AND q.actor=? ORDER BY t.seq""", scope)]

    def history(self, scope, revision, budget, *, image_catalog=None, exclude_questions=False, confirmed_only=False):
        """Add opaque references only for images bound to completed turns inside this history window."""
        messages, size = [], 0
        with self.store.connect() as db:
            with_bindings = image_catalog is not None and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_attachment_sets'").fetchone()
            join = (" LEFT JOIN message_attachment_sets s ON s.conversation_id=t.cid AND s.message_key=t.source"
                    if with_bindings else "")
            parts = "s.parts_json" if with_bindings else "NULL"
            other_turns = (" AND NOT EXISTS (SELECT 1 FROM sam_loop_questions q WHERE q.source=t.source)"
                           if exclude_questions else "")
            if confirmed_only:
                # Keep drafts local. Old turns without a receipt are not evidence of delivery.
                other_turns += (" AND EXISTS (SELECT 1 FROM personal_delivery d"
                                " WHERE d.source=t.source AND d.state='confirmed')")
            query = (f"SELECT t.seq,t.question,t.answer,{parts} FROM sam_loop_turns t{join} "
                     f"WHERE t.cid=? AND t.actor=? AND t.seq<=?{other_turns} ORDER BY t.seq DESC")
            for seq, question, answer, raw_parts in db.execute(query, (*scope, revision)):
                refs = image_refs(json.loads(raw_parts), f"t{seq}") if raw_parts else {}
                cost = len(question) + len(answer) + sum(len(ref) + 4 for ref in refs)
                if size + cost > budget:
                    break
                user = {"role": "user", "content": question}
                if refs:
                    user["images"] = list(refs)
                    image_catalog.update(refs)
                messages.append((user, {"role": "assistant", "content": answer}) if answer else (user,))
                size += cost
        return [entry for pair in reversed(messages) for entry in pair]

    @staticmethod
    def write_items(db, scope, original, items):
        for item_id in original.keys() - items.keys():
            db.execute("DELETE FROM sam_loop_items WHERE cid=? AND actor=? AND id=?", (*scope, item_id))
        for item_id, item in items.items():
            if item != original.get(item_id):
                db.execute("""INSERT INTO sam_loop_items VALUES (?,?,?,?,?,?)
                    ON CONFLICT(cid,actor,id) DO UPDATE SET text=excluded.text, done=excluded.done""",
                    (*scope, item_id, item["kind"], item["text"], item["done"]))

    def commit(self, scope, source, digest, question, answer, revision, original, items, *,
               ask_target=None, private_choice=False, clear_questions=False, dispatch_to=None, knowledge_name=None):
        """Return None only to the caller who acquired a new outgoing dispatch."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cached = self.cached(db, source, digest, scope)
            if cached is not None:
                return cached
            latest = db.execute("SELECT MAX(seq) FROM sam_loop_turns WHERE cid=? AND actor=?", scope).fetchone()[0]
            if latest != revision:
                raise LoopError("同一会话的内容已更新，请重新发送本轮请求。")
            if dispatch_to is None:
                self.write_items(db, scope, original, items)
                footer = SAM_QUESTION if ask_target is not None else credit()
            else:
                db.execute("INSERT INTO sam_loop_handoffs VALUES (?,?, 'sending')", (source, dispatch_to))
                footer = SAM_FEEDBACK
            self.store.save_reply_footer(db, source, footer)
            db.execute("INSERT INTO sam_loop_turns(cid,actor,source,digest,question,answer) VALUES (?,?,?,?,?,?)",
                       (*scope, source, digest, question, answer))
            if knowledge_name is not None:
                db.execute("INSERT INTO sam_loop_knowledge_replies VALUES (?,?)", (source, knowledge_name))
            if clear_questions:
                db.execute("DELETE FROM sam_loop_questions WHERE cid=? AND actor=?", scope)
            if ask_target is not None:
                db.execute("INSERT INTO sam_loop_questions(source,cid,actor,target,private_choice) VALUES (?,?,?,?,?)",
                           (source, *scope, ask_target, private_choice))
        return answer if dispatch_to is None else None

    def finish_dispatch(self, scope, source, answer, success, original, items, *, footer="", author=None):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if success and items != original:
                latest = db.execute("SELECT source FROM sam_loop_turns WHERE cid=? AND actor=? ORDER BY seq DESC LIMIT 1",
                                    scope).fetchone()
                if latest["source"] == source:
                    self.write_items(db, scope, original, items)
                else:
                    answer += "\n\n本机记录已被另一轮更新，本轮待办和记忆修改未保存。"
            if success and author:
                db.execute("INSERT OR IGNORE INTO sam_private_handoff_authors VALUES(?,?,?)", (source, *author))
            db.execute("UPDATE sam_loop_handoffs SET status=? WHERE source=?",
                       ("completed" if success else "unconfirmed", source))
            db.execute("UPDATE sam_loop_turns SET answer=? WHERE source=? AND cid=? AND actor=?", (answer, source, *scope))
            self.store.save_reply_footer(db, source, footer if success else SAM_FEEDBACK)
        if not success:
            raise LoopError(answer)
        return answer


def image_refs(parts, turn):
    images = [part["attachment_id"] for part in parts if part["type"] == "image"]
    return {f"{turn}.{index}": aid for index, aid in enumerate(images, 1)}


def put_item(items, kind, text, item_id=None):
    if not isinstance(text, str) or not text.strip() or len(text) > 1600:
        raise LoopError("记忆或待办内容为空或过长。")
    text = text.strip()
    if item_id is None:
        for item in items.values():
            if item["kind"] == kind and item["text"] == text and not item["done"]:
                return item
        if len(items) >= 256:
            raise LoopError("已达到当前会话记录上限，请先清理旧记录。")
        item_id = uuid4().hex[:12]
    else:
        owned_item(items, item_id, kind)
    item = {"id": item_id, "kind": kind, "text": text, "done": 0}
    items[item_id] = item
    return item


def owned_item(items, item_id, kind):
    if not isinstance(item_id, str) or item_id not in items or items[item_id]["kind"] != kind:
        raise LoopError("未找到当前会话中的这条记录。")
    return items[item_id]


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
