"""One manager for the pinned personal DWS profile and the owner's robot DM."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import subprocess
import threading
import time

import httpx

from . import ding_inbox as rules
from .ding_inbox import AT, GROUP, DIRECT, TTL, CONTROL
from .personal_reply_bot import PersonalReplyBot
from .reply_sender import ReplySender
from .sam_policy import sensitive
from .sender import DingTalkSender, DINGTALK_BASE
from .work_inbox import ding_id

log = logging.getLogger(__name__)


def subscriptions(cfg):
    if cfg.paused:
        return {}
    result = {}
    for r in cfg.rules:
        if r.mode == "off" or (r.kind == "group" and r.trigger == "at"):
            continue
        key, flag = (
            (DIRECT, "--open-dingtalk-id") if r.kind == "direct" else (GROUP, "--group")
        )
        result[r.kind + ":" + r.target] = [
            "event",
            "consume",
            key,
            flag,
            r.target,
            "--flatten",
            "-f",
            "ndjson",
        ]
    return result


def token(row):
    return f"{row['code']}-{row['version']}"


def prompt_text(row):
    label = "待确认" if row["state"] == "pending" else "提醒"
    tag = token(row)
    text = (
        f"OpenSam · {label} {tag}\n来自 {row['title']}\n"
        f"来信节选：{row['question'][:240]}\n原因：{row['reason']}"
    )
    if label == "待确认":
        text += (
            f"\n拟回复：\n{row['draft'] or '（请补充回复内容）'}\n——\n"
            f"发送 {tag}   /   不回 {tag}\n改稿 {tag} 新正文\n重拟 {tag} 你的要求\n"
            f"我来处理 {tag}\n{time.strftime('%H:%M', time.localtime(row['created'] + TTL))} 前有效，未确认不发送。"
        )
    return text


class Inbox:
    def __init__(self, config, router):
        self.config, self.router = config, router
        self.store = router.desktop_store
        rules.install(self.store)
        self.sender = DingTalkSender(config)
        self.stopped = threading.Event()
        self.children = {}
        self.state = {}
        self.lock = threading.Lock()
        with self.store.connect() as db:
            db.execute("UPDATE ding_inbox SET state='unknown' WHERE state='sending'")
            db.execute(
                "UPDATE ding_inbox SET state='interrupted' WHERE state IN ('thinking','auto','checking')"
            )
            db.execute("DELETE FROM ding_listener")

    def current(self, db):
        owner, account = rules.binding(self.store, db)
        revision, cfg = rules.settings(db, owner)
        return owner, account, revision, cfg

    def row(self, code):
        with self.store.connect() as db:
            return db.execute(
                "SELECT * FROM ding_inbox WHERE code=?", (code,)
            ).fetchone()

    def change(self, row, state, **fields):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if state in (
                "pending",
                "sending",
                "checking",
                "notice",
                "auto",
                "demo_done",
            ):
                owner, _, rev, cfg = self.current(db)
                if (
                    owner != row["owner"]
                    or rev != row["revision"]
                    or cfg.paused
                    or self.stopped.is_set()
                    or row["created"] + TTL <= time.time()
                ):
                    return False
            values = {"state": state, **fields}
            return (
                db.execute(
                    "UPDATE ding_inbox SET "
                    + ",".join(k + "=?" for k in values)
                    + " WHERE code=? AND version=? AND state=?",
                    (*values.values(), row["code"], row["version"], row["state"]),
                ).rowcount
                == 1
            )

    def notify(self, owner, text):
        """Never use the incoming sender's ID as notification target."""
        with self.store.connect() as db:
            current, account = rules.binding(self.store, db)
        if not account or owner != current or self.stopped.is_set() or sensitive(text):
            return False
        try:
            headers = self.sender._headers()
            with self.store.connect() as db:
                if rules.binding(self.store, db)[0] != owner:
                    return False
            resp = httpx.post(
                f"{DINGTALK_BASE}/v1.0/robot/oToMessages/batchSend",
                headers=headers,
                json={
                    "robotCode": self.sender.robot_code,
                    "userIds": [account.user_id],
                    "msgKey": "sampleText",
                    "msgParam": json.dumps({"content": text}, ensure_ascii=False),
                },
                timeout=15,
            )
            data = resp.json()
            return bool(
                self.sender._send_succeeded(resp)
                and data.get("processQueryKey")
                and not data.get("filteredStaffIdList")
            )
        except Exception:
            return False

    def alert(self, row):
        if row["state"] not in ("pending", "notice"):
            return
        ok = self.notify(row["owner"], prompt_text(row))
        with self.store.connect() as db:
            db.execute(
                "UPDATE ding_inbox SET notice=? WHERE code=? AND version=?",
                ("accepted" if ok else "unknown", row["code"], row["version"]),
            )
        if not ok:
            status = getattr(self.router, "channel_status", None)
            if status:
                with self.store.connect() as db:
                    _, account = rules.binding(self.store, db)
                if account:
                    key = (
                        "dingtalk-personal:"
                        + hashlib.sha256(account.profile.encode()).hexdigest()[:12]
                    )
                    status.activity(key, result="reply_failed")

    def receive(self, profile, event, expected=None):
        """Return False only for unmanaged legacy AT events."""
        if not isinstance(event, dict) or event.get("type") not in (AT, GROUP, DIRECT):
            return False
        et = event["type"]
        kind = "direct" if et == DIRECT else "group"
        chat, sender, mid, text = (
            event.get(k)
            for k in (
                "conversation_id",
                "sender_open_dingtalk_id",
                "message_id",
                "content",
            )
        )
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            owner, account, revision, cfg = self.current(db)
            if not account or profile != account.profile:
                # Once a group was managed, losing the owner must never restore legacy auto-reply.
                if et != AT:
                    return True
                for r in self.config.dingtalk.personal_reply_rules:
                    if r.profile == profile:
                        old = ding_id(
                            self.sender.robot_code, profile.partition(":")[0], r.user_id
                        )
                        if any(
                            x.kind == "group" and x.target == chat
                            for x in rules.settings(db, old)[1].rules
                        ):
                            return True
                return False
            selected = rules.select(cfg, kind, chat, sender, et)
            if selected is None:
                if not chat or not mid or et != AT:
                    return False
                source = hashlib.sha256(
                    json.dumps([profile, chat, mid]).encode()
                ).hexdigest()
                return bool(
                    db.execute(
                        "SELECT 1 FROM ding_inbox WHERE source=?", (source,)
                    ).fetchone()
                )
            if (
                not selected
                or self.stopped.is_set()
                or sender == account.open_dingtalk_id
                or not all(
                    isinstance(x, str) and x.strip() for x in (chat, sender, mid, text)
                )
                or (
                    expected
                    and expected != kind + ":" + (sender if kind == "direct" else chat)
                )
            ):
                return True
            mode, prompt, title = selected
            if len(text) > 6000 or sensitive(text):
                return True
            if (
                event.get("sender")
                and isinstance(event["sender"], str)
                and kind == "group"
            ):
                title += " · " + " ".join(event["sender"].split())[:48]
            source = hashlib.sha256(
                json.dumps([profile, chat, mid]).encode()
            ).hexdigest()
            if kind == "group":
                from .desktop_store import DesktopStore
                from .message_router import IncomingMessage

                legacy = IncomingMessage(
                    "dingtalk", "", "text", chat, "", bot_instance=account.bot_instance
                )
                if db.execute(
                    "SELECT 1 FROM chat_messages WHERE message_key=?",
                    (DesktopStore.conversation_id(legacy) + ":" + mid,),
                ).fetchone():
                    return True
            code = secrets.token_hex(4).upper()
            if not db.execute(
                """INSERT OR IGNORE INTO ding_inbox
                (code,source,owner,revision,kind,chat,sender,mid,title,question,created)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    code,
                    source,
                    owner,
                    revision,
                    kind,
                    chat,
                    sender,
                    mid,
                    title,
                    text.strip(),
                    time.time(),
                ),
            ).rowcount:
                return True
            existing = db.execute(
                "SELECT 1 FROM ding_inbox WHERE owner=? AND chat=? AND state='taken' AND created>?",
                (owner, chat, time.time() - TTL),
            ).fetchone()
        row = self.row(code)
        if existing:
            self.change(row, "paused")
            return True
        try:
            decision = rules.evaluate(self.router.agent_routing, prompt, text)
        except Exception:
            decision = rules.Decision(
                action="ask",
                reason="判断失败，请本人处理。",
                draft="",
                personal_claim=False,
            )
        state = {
            "silent": "silent",
            "notice": "notice",
            "ask": "pending",
            "send": "pending",
        }[decision.action]
        if mode == "observe":
            state = "observe_" + decision.action
        if mode == "live" and decision.action == "send":
            state = "auto"
        if not self.change(row, state, draft=decision.draft, reason=decision.reason):
            return True
        if mode == "live" and decision.action == "send":
            self.deliver(self.row(code), automatic=True)
        elif state in ("pending", "notice"):
            self.alert(self.row(code))
        return True

    def client(self, account):
        return PersonalReplyBot(
            self.config.dingtalk,
            self.router,
            self.config.server.file_storage,
            [account],
        )

    @staticmethod
    def preflight(client, row, target):
        """Check the current conversation, including intervening manual messages."""
        rc, out, _ = client._dws_run(
            [
                "chat",
                "+chat-messages",
                *target,
                "--limit",
                "30",
                "--order",
                "desc",
                "--no-reactions",
                "-f",
                "json",
            ],
            timeout=18,
        )
        data = json.loads(out)
        if (
            rc
            or data.get("success") is False
            or data.get("partial")
            or data.get("failedCount")
        ):
            return "uncertain"
        for m in data.get("messages", []):
            if m.get("conversationId") != row["chat"]:
                return "uncertain"
            if m.get("messageId") == row["mid"]:
                if (
                    m.get("recalled")
                    or m.get("isRecalled")
                    or m.get("deleted")
                    or m.get("senderId") != row["sender"]
                    or m.get("isRecall")
                    or (
                        m.get("text") is not None
                        and str(m["text"]).strip() != row["question"]
                    )
                ):
                    return "changed"
                return "ok"
            if m.get("senderId") in (
                client.owner.open_dingtalk_id,
                client.owner.user_id,
            ):
                return "answered"
            if not m.get("senderId") or m.get("senderId") == row["sender"]:
                return "changed"
        return "uncertain"

    def deliver(self, row, automatic=False):
        if (
            not row["draft"]
            or sensitive(row["draft"])
            or row["state"] != ("auto" if automatic else "pending")
        ):
            return "未发送，请先改稿。"
        if row["kind"] == "demo":
            return (
                "演练成功，未向任何群或联系人发消息。"
                if self.change(row, "demo_done")
                else "演练已结束。"
            )
        if not self.change(row, "checking"):
            return "请求已失效或正在处理。"
        row = self.row(row["code"])
        target = (
            ["--open-dingtalk-id", row["sender"]]
            if row["kind"] == "direct"
            else ["--group", row["chat"]]
        )
        try:
            with self.store.connect() as db:
                owner, account, rev, cfg = self.current(db)
            if owner != row["owner"] or rev != row["revision"] or cfg.paused:
                return "授权已变更，未发送。"
            client = self.client(account)
            client._verify_owner()
            result = self.preflight(client, row, target)
        except Exception:
            result = "uncertain"
        if result != "ok":
            if result in ("changed", "answered"):
                self.change(row, result)
                return "原会话已有新情况，本次已取消。"
            if self.change(
                row,
                "pending",
                reason="无法核实原消息，请查看原会话后手动处理。",
                version=row["version"] + 1,
            ):
                self.alert(self.row(row["code"]))
            return "未能核实原消息，未发送。"
        if not self.change(row, "sending"):
            return "请求已失效，未发送。"
        row = self.row(row["code"])
        try:
            rc, out, _ = client._dws_run(
                [
                    "chat",
                    "+messages-reply",
                    "--as",
                    "user",
                    *target,
                    "--message-id",
                    row["mid"],
                    "--content",
                    row["draft"],
                    "--idempotency-key",
                    row["source"],
                    "--yes",
                    "-f",
                    "json",
                ],
                timeout=30,
            )
            accepted = (
                ReplySender._dws_receipt(rc, out, {"chat_id": row["chat"]}).status
                == "sent"
            )
        except Exception:
            accepted = False
        self.change(row, "sent" if accepted else "unknown")
        if automatic and not accepted:
            self.notify(
                row["owner"],
                f"OpenSam {token(row)} 投递状态不明，请核对原会话，勿重复发送。",
            )
        return (
            "平台已接受回复。"
            if accepted
            else "投递状态不明，请核对原会话，勿重复发送。"
        )

    def control(self, msg):
        """Parse only the actual authenticated robot DM, never quoted or group content."""
        if not msg.is_direct or msg.msg_type not in ("text", "richText"):
            return False
        text = msg.text.strip()
        match = CONTROL.fullmatch(text)
        # An ID followed by free text always requests a new draft, never an implicit send.
        free = re.fullmatch(r"#?(" + rules.CODE + r")[\s，,:：]+(.+)", text, re.S)
        if free:
            suffix = free[2].strip()
            op = (
                suffix
                if suffix
                in {"不回", "不回复", "我来处理", "接管", "发送", "确认发送", "查看"}
                else "重拟"
            )
            match = CONTROL.fullmatch(
                op + " " + free[1] + (" " + suffix if op == "重拟" else "")
            )
        if (
            not match
            and text not in ("待确认", "托管测试")
            and not re.match(
                r"^(?:发送|确认|改稿|重拟|不回|接管|我来处理|查看)\s*#?[0-9a-fA-F]{8}",
                text,
            )
        ):
            return False
        identity = ding_id(msg.bot_instance, msg.sender_corp_id, msg.sender_id)
        with self.store.connect() as db:
            owner, account, revision, cfg = self.current(db)
            if not account or owner != identity or msg.platform != "dingtalk":
                return True
            if text == "待确认":
                pending = [
                    token(r) + " " + r["title"]
                    for r in db.execute(
                        "SELECT * FROM ding_inbox WHERE owner=? AND state='pending' AND created>? ORDER BY created DESC LIMIT 15",
                        (owner, time.time() - TTL),
                    )
                ]
        if text == "托管测试":
            if cfg.paused:
                self.notify(owner, "托管已暂停，请在 Mac 中恢复后测试。")
                return True
            code = secrets.token_hex(4).upper()
            with self.store.connect() as db:
                db.execute(
                    """INSERT OR IGNORE INTO ding_inbox
                    (code,source,owner,revision,kind,chat,sender,mid,title,question,created,state,draft,reason)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        code,
                        "demo:" + msg.platform_msg_id,
                        owner,
                        revision,
                        "demo",
                        "demo",
                        "demo",
                        msg.platform_msg_id,
                        "本人演练 · 不对外发送",
                        "今晚能发布吗？",
                        time.time(),
                        "pending",
                        "还需要核实测试结果。",
                        "模拟时间承诺，请决定如何回复。",
                    ),
                )
                if db.execute("SELECT changes()").fetchone()[0] != 1:
                    return True
            self.alert(self.row(code))
            return True
        if text == "待确认":
            self.notify(
                owner,
                "待确认（发送「查看 编号」）\n" + "\n".join(pending)
                if pending
                else "暂无待确认回复。",
            )
            return True
        if not match:
            self.notify(owner, "请按通知中的编号和版本回复，例如「发送 1234ABCD-1」。")
            return True
        action, ref, body = match.groups()
        row = self.row(ref.split("-")[0].upper())
        if (
            not row
            or row["owner"] != owner
            or token(row) != ref.upper()
            or row["revision"] != revision
            or cfg.paused
            or row["state"] != "pending"
            or row["created"] + TTL <= time.time()
        ):
            self.notify(
                owner, "该编号已过期、变更或已处理。发送「待确认」查看当前列表。"
            )
            return True
        if action == "查看":
            self.alert(row)
            return True
        if action in ("发送", "确认发送", "确认", "直接回复") and not body:
            reply = self.deliver(row)
        elif action in ("不回", "不回复", "忽略", "接管", "我来处理") and not body:
            take = action in ("接管", "我来处理")
            reply = "此会话由你接手至本条有效期结束。" if take else "已取消。"
            if not self.change(row, "taken" if take else "cancelled"):
                reply = "该请求已变更。"
            elif take:
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE ding_inbox SET state='paused' WHERE owner=? AND chat=? AND state IN ('thinking','pending','checking')",
                        (owner, row["chat"]),
                    )
        elif (
            action in ("改稿", "改为", "重拟", "补充", "处理")
            and body
            and len(body) <= 1000
            and not sensitive(body)
        ):
            draft = body.strip()
            if action not in ("改稿", "改为") and row["kind"] == "demo":
                reply = "演练不调用模型。请使用「改稿 编号 新正文」。"
                self.notify(owner, reply)
                return True
            if action not in ("改稿", "改为"):
                target = row["chat"] if row["kind"] == "group" else row["sender"]
                rule = next(
                    r for r in cfg.rules if r.kind == row["kind"] and r.target == target
                )
                prompt = next(
                    (
                        m.prompt
                        for m in rule.members
                        if m.target == row["sender"] and m.prompt
                    ),
                    rule.prompt or cfg.prompt,
                )
                try:
                    draft = rules.evaluate(
                        self.router.agent_routing,
                        prompt,
                        row["question"],
                        body,
                        row["draft"],
                    ).draft
                except Exception:
                    draft = ""
            if draft and self.change(
                row,
                "pending",
                draft=draft,
                version=row["version"] + 1,
                reason="新稿待确认。",
                notice="",
            ):
                self.alert(self.row(row["code"]))
                return True
            reply = "未生成新稿，请核对编号或直接改稿。"
        else:
            reply = "未执行。请回复「发送 编号」「不回 编号」「改稿 编号 正文」或「重拟 编号 要求」。"
        self.notify(owner, ref + " " + reply)
        return True

    def run_child(self, key, args, client):
        def status(value):
            with self.lock:
                if self.children.get(key) is client:
                    self.state[key] = value

        try:
            client._verify_owner()
            with client._lifecycle_lock:
                if client._stop.is_set():
                    return
                proc = client._process = subprocess.Popen(
                    client._dws_base_args() + args,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    start_new_session=True,
                )

            def ready():
                for line in proc.stderr:
                    if "[event] ready" in line:
                        status("online")

            threading.Thread(target=ready, daemon=True).start()
            from .dingtalk_bot import DingTalkBot

            def accept(event):
                if isinstance(event, dict) and event.get("type") == args[2]:
                    self.receive(client.owner.profile, event, key)

            DingTalkBot._read_stdout(client, proc, "personal", handle=accept)
            proc.wait()
        except Exception:
            log.warning(
                "Personal subscription failed, check the pinned account and DWS"
            )
        finally:
            status("failed")

    def reconcile(self):
        with self.store.connect() as db:
            owner, account, revision, cfg = self.current(db)
            db.execute(
                "UPDATE ding_inbox SET state='expired' WHERE state IN ('pending','thinking','auto','checking') AND created<=?",
                (time.time() - TTL,),
            )
            db.execute(
                "UPDATE ding_inbox SET state='changed' WHERE owner<>? AND state IN ('pending','thinking','auto','checking')",
                (owner,),
            )
            db.execute(
                "UPDATE ding_inbox SET question='',draft='',reason='',title='' WHERE created<? AND title<>''",
                (time.time() - 7 * 86400,),
            )
        wanted = subscriptions(cfg) if account else {}
        for key, client in list(self.children.items()):
            if key not in wanted or account.profile != client.owner.profile:
                with self.lock:
                    self.children.pop(key)
                    self.state.pop(key, None)
                client.stop()
        for key, args in wanted.items():
            # A failed subscription stays stopped until the user disables/enables it or restarts.
            if key not in self.children and not self.stopped.is_set():
                client = self.client(account)
                with self.lock:
                    self.children[key] = client
                    self.state[key] = "connecting"
                threading.Thread(
                    target=self.run_child, args=(key, args, client), daemon=True
                ).start()
        with self.lock:
            status = dict(self.state)
        with self.store.connect() as db:
            db.execute("DELETE FROM ding_listener")
            db.executemany(
                "INSERT INTO ding_listener VALUES(?,?,?)",
                [
                    (key, state, time.time())
                    for key, state in {**status, "manager": "online"}.items()
                ],
            )

    def run(self):
        try:
            while not self.stopped.is_set():
                try:
                    self.reconcile()
                except Exception:
                    log.error("Personal rule refresh failed")
                self.stopped.wait(3)
        finally:
            for client in list(self.children.values()):
                client.stop()

    def stop(self):
        self.stopped.set()
        self.thread.join(timeout=12)


def start(config, router):
    dt = config.dingtalk
    if not (
        dt.enabled
        and dt.mode == "stream"
        and dt.personal_reply_rules
        and getattr(router, "agent_routing", None)
    ):
        return []
    manager = router.ding_inbox = Inbox(config, router)
    thread = manager.thread = threading.Thread(
        target=manager.run, name="ding-personal-rules", daemon=True
    )
    thread.receiver = manager
    thread.start()
    return [thread]
