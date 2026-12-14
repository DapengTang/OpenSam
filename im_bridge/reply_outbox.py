"""Persist ordinary IM reply steps alongside the final conversation message."""
import hashlib
import json
import time
import uuid

from .delivery_outbox import DeliveryError, DeliveryQueue, ROUTE_FIELDS, _json
from .delivery_sender import identity_ref
from .reply_delivery import chunks, introduction

# An unspecified CLI profile can be used by its original receiver, but a new
# process cannot assert that the ambient CLI login still represents that account.
_PROCESS_IDENTITY = uuid.uuid4().hex


def personal_rule(config, source):
    if (source["platform"] != "dingtalk" or source["is_direct"]
            or (source.get("raw") or {}).get("type") != "user_im_message_receive_at"):
        return None
    for rule in config.dingtalk.personal_reply_rules:
        if (rule.bot_instance == source["bot_instance"] and rule.conversation_id == source["chat_id"]
                and source["sender_id"] and source["sender_id"] != rule.open_dingtalk_id):
            return rule
    return None


def reply_identity(config, source):
    platform, bot = source["platform"], source["bot_instance"]
    if platform not in ("dingtalk", "feishu") or not getattr(config, platform).enabled:
        return ""
    cfg = getattr(config, platform)
    if bot.startswith("dws-personal:"):
        rule = personal_rule(config, source)
        if not rule or cfg.mode != "stream":
            return ""
        identity = [bot, rule.profile, rule.user_id, rule.open_dingtalk_id, rule.conversation_id, cfg.dws_path]
    elif platform == "dingtalk" and cfg.mode == "stream":
        if not bot or bot != (cfg.robot_code or cfg.app_key):
            return ""
        identity = [platform, "stream", bot, cfg.app_key, cfg.profile, cfg.dws_path]
    else:
        if (platform == "dingtalk" and cfg.webhook_token and not source["is_direct"]
                and cfg.webhook_conversation_id != source["chat_id"]):
            return ""
        stable = identity_ref(config, source)
        if stable:
            return stable
        executable = cfg.dws_path if platform == "dingtalk" else cfg.cli_path
        if not bot or bot != executable or cfg.mode not in ("cli", "dws"):
            return ""
        # Legacy webhook bindings and unspecified profiles are not portable.
        webhook = getattr(cfg, "webhook_token", "")
        identity = [platform, cfg.mode, bot, cfg.profile, _PROCESS_IDENTITY, webhook]
    return "reply-v1:" + hashlib.sha256(_json(identity).encode()).hexdigest()


def _outbound(source, text):
    from .group_context import mask
    if source["platform"] in ("dingtalk", "feishu") and not source["is_direct"]:
        return mask(text)
    return text


def _steps(text, admission, *, fallback=False):
    budget = admission["chunk_bytes"]
    if fallback:
        return [("text", "Markdown 附件未能完成发送，以下为完整正文（分段）："),
                *(("text", part) for part in chunks(text, budget))]
    if admission["personal"]:
        return [("text", part) for part in chunks(text)]
    if len(text) > admission["long_threshold"] or len(text.encode()) > budget:
        return [("text", introduction(text, budget)), ("markdown", text)]
    return [("text", text)]


class ReplyOutbox(DeliveryQueue):
    table = "reply_deliveries"

    @staticmethod
    def ensure_schema_tx(db):
        version = db.execute("SELECT MAX(version) FROM schema_migrations WHERE component='reply_delivery'").fetchone()[0]
        if version is not None and version != 1:
            raise DeliveryError("普通回复送达版本不受支持。")
        db.execute("""CREATE TABLE IF NOT EXISTS reply_admissions(
            turn_id TEXT PRIMARY KEY REFERENCES agent_turns(turn_id), identity_ref TEXT NOT NULL,
            personal INTEGER NOT NULL, long_threshold INTEGER NOT NULL, chunk_bytes INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS reply_deliveries(
            delivery_id TEXT PRIMARY KEY, event_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
            source_turn_id TEXT NOT NULL REFERENCES reply_admissions(turn_id), channel TEXT NOT NULL,
            identity_ref TEXT NOT NULL, route_json TEXT NOT NULL, part_index INTEGER NOT NULL, part_count INTEGER NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE, part_kind TEXT NOT NULL, payload_text TEXT NOT NULL,
            payload_hash TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','sending','sent','failed','unknown')),
            owner_id TEXT NOT NULL DEFAULT '',owner_pid INTEGER NOT NULL DEFAULT 0,owner_started TEXT NOT NULL DEFAULT '',
            owner_epoch INTEGER NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,next_attempt_at REAL NOT NULL DEFAULT 0,
            invoked_at REAL,platform_message_id TEXT NOT NULL DEFAULT '',receipt_json TEXT NOT NULL DEFAULT '{}',
            error_code TEXT NOT NULL DEFAULT '',created_at REAL NOT NULL,updated_at REAL NOT NULL,
            UNIQUE(event_id,part_index))""")
        db.execute("CREATE INDEX IF NOT EXISTS reply_pending ON reply_deliveries(status,next_attempt_at,created_at)")
        db.execute("CREATE INDEX IF NOT EXISTS reply_turn ON reply_deliveries(conversation_id,source_turn_id)")
        db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('reply_delivery',1,?)", (time.time(),))

    @classmethod
    def admit_tx(cls, db, config, turn_id, metadata):
        cls.ensure_schema_tx(db)
        threshold = config.server.long_reply_threshold
        budget = config.server.reply_chunk_bytes
        db.execute("INSERT INTO reply_admissions VALUES (?,?,?,?,?)", (turn_id, reply_identity(config, metadata),
            int(metadata["bot_instance"].startswith("dws-personal:")),
            threshold if type(threshold) is int and threshold > 0 else 2000,
            budget if type(budget) is int and budget >= 512 else 3000))

    @staticmethod
    def check_admitted_identity(db, config, turn):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='reply_admissions'").fetchone():
            return True
        row = db.execute("SELECT identity_ref FROM reply_admissions WHERE turn_id=?", (turn["turn_id"],)).fetchone()
        return row is None or bool(row[0] and row[0] == reply_identity(config, turn["source_metadata"]))

    @staticmethod
    def _insert(db, turn, admission, text, *, fallback=False):
        source = json.loads(turn["source_metadata_json"])
        route = {name: source[name] for name in ROUTE_FIELDS}
        steps = _steps(_outbound(source, text), admission, fallback=fallback)
        event_id = "reply:" + turn["turn_id"] + (":fallback" if fallback else "")
        now = time.time()
        for idx, (kind, payload) in enumerate(steps):
            key = hashlib.sha256(f"{event_id}:{idx}".encode()).hexdigest()[:48]
            db.execute("""INSERT INTO reply_deliveries(delivery_id,event_id,conversation_id,source_turn_id,
                channel,identity_ref,route_json,part_index,part_count,idempotency_key,part_kind,payload_text,
                payload_hash,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)""",
                ("reply_"+key, event_id, turn["conversation_id"], turn["turn_id"], source["platform"],
                 admission["identity_ref"], _json(route), idx, len(steps), key, kind, payload,
                 hashlib.sha256(payload.encode()).hexdigest(), now, now))

    @classmethod
    def enqueue_tx(cls, db, turn, text, *, failed=False):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='reply_admissions'").fetchone():
            return
        admission = db.execute("SELECT * FROM reply_admissions WHERE turn_id=?", (turn["turn_id"],)).fetchone()
        if admission is None or not text:
            return
        if failed and admission["personal"] and not json.loads(turn["source_metadata_json"]).get("attachment_error"):
            return
        cls._insert(db, turn, admission, text)

    def source(self, claim):
        tid = claim["source_turn_id"]
        with self.connect() as db:
            row = db.execute("""SELECT t.source_metadata_json,t.result_json,t.status,u.text AS question,m.text AS answer,a.*
                FROM reply_admissions a JOIN agent_turns t ON t.turn_id=a.turn_id
                JOIN chat_messages u ON u.message_key=t.source_message_key AND u.conversation_id=t.conversation_id
                JOIN chat_messages m ON m.message_key='turn:'||t.turn_id||':final' AND m.conversation_id=t.conversation_id
                WHERE t.turn_id=? AND t.conversation_id=?""", (tid, claim["conversation_id"])).fetchone()
        if row is None:
            raise DeliveryError("回复来源不存在。")
        source = json.loads(row["source_metadata_json"])
        result = json.loads(row["result_json"])
        answer = result["error"] if row["status"] == "failed" else result["text"]
        fallback = claim["event_id"] == "reply:" + tid + ":fallback"
        if claim["event_id"] != "reply:" + tid and not fallback:
            raise DeliveryError("回复步骤标识不一致。")
        steps = _steps(_outbound(source, answer), row, fallback=fallback)
        idx = claim["part_index"]
        expected_key = hashlib.sha256(f"{claim['event_id']}:{idx}".encode()).hexdigest()[:48]
        if (claim["idempotency_key"] != expected_key or claim["delivery_id"] != "reply_" + expected_key
                or row["answer"] != answer or row["identity_ref"] != claim["identity_ref"]
                or {name:source[name] for name in ROUTE_FIELDS} != claim["route"]
                or claim["channel"] != source["platform"]
                or len(steps) != claim["part_count"] or not 0 <= idx < len(steps)
                or steps[idx] != (claim["part_kind"], claim["payload_text"])
                or hashlib.sha256(claim["payload_text"].encode()).hexdigest() != claim["payload_hash"]):
            raise DeliveryError("送达步骤与原回复不一致。")
        source["text"] = row["question"] or "[图片或文件]"
        return source

    def after_finish(self, db, row, outcome, status, code):
        if (row["part_kind"] != "markdown" or status != "failed" or not outcome.definitely_not_sent
                or outcome.error_code not in {"file_unsupported", "file_upload_rejected", "file_preparation_failed",
                                              "transport_before_send", "authentication_unavailable"}):
            return
        tid = row["source_turn_id"]
        turn = db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (tid,)).fetchone()
        admission = db.execute("SELECT * FROM reply_admissions WHERE turn_id=?", (tid,)).fetchone()
        self._insert(db, turn, admission, row["payload_text"], fallback=True)
        db.execute("UPDATE reply_deliveries SET error_code='fallback_started' WHERE delivery_id=?", (row["delivery_id"],))
