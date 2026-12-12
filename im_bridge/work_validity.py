"""Project memory lifecycle. All mutations run inside the ledger write transaction."""

import time
import unicodedata

from fastapi import HTTPException


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS work_validity(
        note TEXT PRIMARY KEY,topic TEXT NOT NULL,topic_key TEXT NOT NULL,
        days INTEGER NOT NULL,expires INTEGER NOT NULL)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS work_validity_delete AFTER DELETE ON work_notes
        BEGIN DELETE FROM work_validity WHERE note=OLD.id; END""")
    db.execute("""CREATE VIEW IF NOT EXISTS work_visible AS
        SELECT n.*,coalesce(v.topic,'') topic,coalesce(v.topic_key,'') topic_key,
        coalesce(v.days,0) days,coalesce(v.expires,0) expires,
        coalesce(v.expires>0 AND v.expires<=CAST(strftime('%s','now') AS INTEGER),0) expired
        FROM work_notes n LEFT JOIN work_validity v ON n.id=v.note""")
    db.execute("""CREATE VIEW IF NOT EXISTS work_active AS
        SELECT * FROM work_visible WHERE approved=1 AND expired=0""")


def key(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def write(db, note, topic, days, active):
    expires = int(time.time()) + days * 86400 if days and active else 0
    db.execute(
        "INSERT OR REPLACE INTO work_validity VALUES(?,?,?,?,?)",
        (note, topic, key(topic), days, expires),
    )


def check_topic(db, scope, topic, note, old=""):
    if (
        topic
        and db.execute(
            """SELECT 1 FROM work_active WHERE workspace=? AND project=?
            AND topic_key=? AND id NOT IN (?,?)""",
            (*scope, key(topic), note, old),
        ).fetchone()
    ):
        raise HTTPException(
            409,
            "同一项目已有该主题的有效记忆。请核对现有内容，再选择「替换已有记忆」或修改主题。",
        )


def activate(db, scope, row, old=None):
    topic, days = row["topic"], row["days"]
    if old:
        if topic and old["topic"] and row["topic_key"] != old["topic_key"]:
            raise HTTPException(409, "两条记忆主题不同，请先核对要替换的内容。")
        topic = topic or old["topic"]
        if not db.execute(
            "SELECT 1 FROM work_validity WHERE note=?", (row["id"],)
        ).fetchone():
            days = old["days"]
    check_topic(db, scope, topic, row["id"], old["id"] if old else "")
    write(db, row["id"], topic, days, True)


def configure(db, scope, change):
    from .work_ledger import clean

    row = db.execute(
        """SELECT * FROM work_visible WHERE workspace=? AND project=? AND id=? AND revision=?""",
        (*scope, change.id, change.version),
    ).fetchone()
    if not row or bool(row["expired"]) != (change.action == "renew"):
        raise HTTPException(409, "记忆已变化或已到期，请刷新并重新核对。")
    if change.action == "expire":
        if not row["approved"]:
            raise HTTPException(409, "只能停用已确认的有效记忆。")
        write(db, row["id"], row["topic"], row["days"], False)
        db.execute(
            "UPDATE work_validity SET expires=CAST(strftime('%s','now') AS INTEGER) WHERE note=?",
            (row["id"],),
        )
    else:
        topic = change.topic.strip()
        if change.days is None or (
            topic and (not clean(topic) or not topic.isprintable() or not key(topic))
        ):
            raise HTTPException(422, "请选择有效期，主题请使用不含凭据的单行文字。")
        if row["approved"]:
            check_topic(db, scope, topic, row["id"])
        write(db, row["id"], topic, change.days, row["approved"])
    db.execute(
        "UPDATE work_notes SET revision=revision+1,updated=? WHERE id=?",
        (time.time(), row["id"]),
    )
    db.execute("DELETE FROM work_feishu_grants WHERE note=?", (row["id"],))
