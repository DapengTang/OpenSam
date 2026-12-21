"""Resolve owner feedback against a verified DM and immutable notice versions.

A quote identifies a notice, never an instruction. Only the new owner text can
approve a specific pending draft. Unknown or ambiguous feedback stays here.
"""

import hashlib
import json
import re
import subprocess
import time

from .ding_inbox import CODE, TTL
from .group_context import quote
from .sam_policy import sensitive

READ_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    AttributeError,
    TypeError,
    KeyError,
    subprocess.SubprocessError,
)
ACTIVE = ("pending", "notice", "investigating")
HEADER = re.compile(r"^OpenSam · (?:待确认|提醒|查证中) (" + CODE + r")\s")
PUNCT = re.compile(r"[\s。！!，,、；;]+")
OPS = re.compile(
    r"执行|白名单|加白|代操作|操作一下|增删|改配置|部署|发布上线|生产变更|修改权限|开通权限|重启服务"
)
FOLLOW = re.compile(
    r"回复|不回|不用|别发|别回|取消|接管|我来|已回|这么回|这样回|就发|发送|发吧|改稿|重拟|改成|改为|帮我查|查一下|查下|进度|按原稿|确认|处理一下|待办|托管|查证"
)
DONE = {
    "answered": "你已经回复了原消息，不会再发。",
    "cancelled": "已取消，不会发送。",
    "taken": "已由你接管。",
    "sent": "这条已提交，勿重复发送。",
    "expired": "已超时，未发送。",
    "unknown": "送达状态不明，请核对原会话，勿重发。",
    "changed": "原消息或规则已变更。",
}
LABEL = {"pending": "待确认", "notice": "仅提醒", "investigating": "查证中"}


def fingerprint(text):
    return hashlib.sha256(text.strip().replace("\r\n", "\n").encode()).hexdigest()


def ref(row):
    return f"{row['code']}-{row['version']}"


def intent(text):
    clean = PUNCT.sub("", text)
    if re.fullmatch(
        r"(?:好的?|行|嗯)?(?:不用了|不回(?:复)?了?|不用(?:再)?回(?:复)?了?|无需回复|不要回(?:复)?|别回了?|不要发(?:送)?|别发了?|取消(?:发送)?|忽略)(?:我?(?:已经|已)?回(?:复)?(?:过)?了?)?|我?(?:已经|已)回(?:复)?(?:过)?了?|我回(?:复)?过了",
        clean,
    ):
        return "不回", ""
    if clean in {"接管", "我来", "我来处理", "我自己处理", "我自己回", "我来回复"}:
        return "接管", ""
    if clean in {
        "发送",
        "发吧",
        "就这么回",
        "就这么回吧",
        "就这么回复吧",
        "按这个回复",
        "按这个回复吧",
        "发出去吧",
        "就这么回复",
        "就这样回",
        "就这样回复",
        "按原稿发",
        "按原稿发送",
        "确认发送",
        "直接回复",
        "就这么发",
        "就这样发",
        "可以发送",
        "帮我发送",
        "按这个发",
        "好的就这么回",
    }:
        return "发送", ""
    edit = re.fullmatch(
        r"(改为|改成|改稿|回复为|替我回复|重拟|重新拟稿|语气改成)[\s：:,，]*(.+)",
        text,
        re.DOTALL,
    )
    if edit:
        return (
            "重拟" if edit[1] in {"重拟", "重新拟稿", "语气改成"} else "改稿"
        ), edit[2].strip()
    if OPS.search(text):
        return "操作", ""
    if re.search(
        "查一下|帮我查|查下|查证|查得|进度|结果呢|原因呢|查看|怎么样了", clean
    ):
        return "进度", ""
    return "", ""


def history(inbox, account, msg):
    """Use the exact incoming Stream ID. Never infer a quote from nearby text."""
    client = inbox.client(account)
    client._verify_owner()
    for delay in (0, 0.45):
        if delay:
            time.sleep(delay)
        rc, out, _ = client._dws_run(
            [
                "chat",
                "+chat-messages",
                "--conversation-id",
                msg.chat_id,
                "--limit",
                "50",
                "--order",
                "desc",
                "--no-reactions",
                "-f",
                "json",
            ],
            timeout=5,
        )
        data = json.loads(out)
        if (
            rc
            or data.get("partial")
            or data.get("failedCount")
            or data.get("success") is False
        ):
            break
        items = data.get("messages", [])
        for i, m in enumerate(items):
            if m.get("messageId") != msg.platform_msg_id:
                continue
            if (
                m.get("conversationId") != msg.chat_id
                or m.get("senderId") != account.open_dingtalk_id
                or m.get("text", "").strip() != msg.text.strip()
                or invalid(m)
            ):
                raise ValueError
            q = m.get("quotedMessage")
            raw = msg.raw or {}
            hint = (
                msg.reply_to_msg_id
                or quote(raw)
                or quote(raw.get("text"))
                or quote(raw.get("content"))
            )
            if not q and (hint or m.get("messageType") == "reply"):
                raise ValueError
            if q and (
                not q.get("messageId")
                or q.get("conversationId") != msg.chat_id
                or (hint and hint != q["messageId"])
                or invalid(q)
            ):
                raise ValueError
            # History is newest-first. Never bind to a notice arriving AFTER the command.
            earlier = [
                x for x in items[i + 1 :] if x.get("conversationId") == msg.chat_id
            ]
            if q:
                original = next(
                    (x for x in earlier if x.get("messageId") == q["messageId"]), None
                )
                if (
                    not original
                    or invalid(original)
                    or original.get("senderId") in (None, "", account.open_dingtalk_id)
                    or original.get("text") != q.get("text")
                ):
                    raise ValueError
                return original.get("text", ""), True
            last = next(
                (
                    x
                    for x in earlier
                    if x.get("senderId") != account.open_dingtalk_id
                    and HEADER.match(x.get("text") or "")
                ),
                None,
            )
            return (last.get("text", "") if last and not invalid(last) else ""), False
    raise ValueError


def invalid(item):
    return any(
        item.get(k)
        for k in ("isRecall", "recalled", "isRecalled", "deleted", "isDeleted")
    )


def choices(rows):
    return "\n".join(
        f"{ref(r)} · {LABEL[r['state']]} · {r['title']} · {r['question'][:32]}"
        for r in rows[:10]
    )


def resolve(inbox, msg, owner, account, revision, cfg):
    """Return a canonical command, False for ordinary chat, or True when handled."""
    text = msg.text.strip()
    op, body = intent(text)
    raw = msg.raw or {}
    hinted = bool(
        msg.reply_to_msg_id
        or quote(raw)
        or quote(raw.get("text"))
        or quote(raw.get("content"))
    )
    with inbox.store.connect() as db:
        rows = db.execute(
            """SELECT * FROM ding_inbox WHERE owner=? AND revision=?
          AND state IN ('pending','notice','investigating') AND created>? AND notice<>''
          ORDER BY created DESC""",
            (owner, revision, time.time() - TTL),
        ).fetchall()
        recent = db.execute(
            "SELECT 1 FROM ding_notices WHERE owner=? AND alerted>? LIMIT 1",
            (owner, time.time() - TTL),
        ).fetchone()
    explicit_task = text.startswith(("/", "@", "另开话题", "新问题：", "新问题:"))
    if (
        not hinted
        and not (op or FOLLOW.search(text) or re.search(CODE, text))
        and (not recent or explicit_task)
    ):
        return False
    if not (
        rows
        or recent
        or hinted
        or re.search(CODE, text)
        or (cfg.rules and (op or FOLLOW.search(text)))
    ):
        return False
    if explicit_task and not hinted and not re.search(CODE, text) and op != "操作":
        return False

    def say(line):
        inbox.notify(owner, line)
        return True

    if (
        not recent
        and not rows
        and not hinted
        and not re.search(CODE, text)
        and not op
        and len(text) > 14
    ):
        return False
    if cfg.paused:
        return say("托管已暂停，未执行。")
    if (
        not recent
        and not rows
        and not hinted
        and not re.search(CODE, text)
        and op == "进度"
        and not re.search("回复|通知|托管|进度", text)
    ):
        return False
    if not msg.platform_msg_id or not msg.chat_id:
        return say("无法核对原消息，请带编号回复。")
    try:
        original, quoted = history(inbox, account, msg)
    except READ_ERRORS:
        return say("暂时无法核对引用，未执行。请用「待确认」查看编号，再带编号回复。")
    match = HEADER.match(original)
    if not match:
        if (
            quoted
            and not hinted
            and not op
            and not FOLLOW.search(text)
            and not re.search(CODE, text)
        ):
            return False
        if quoted or op or FOLLOW.search(text) or re.search(CODE, text):
            return say("没有匹配的有效托管通知，未执行。请引用原通知或发送「待确认」。")
        return False
    if (
        not quoted
        and not op
        and not FOLLOW.search(text)
        and not re.search(CODE, text)
        and len(text) > 32
    ):
        return False
    tag = match[1]
    code, version = tag.split("-")
    with inbox.store.connect() as db:
        approved = db.execute(
            "SELECT 1 FROM ding_notices WHERE owner=? AND code=? AND version=? AND digest=?",
            (owner, code, int(version), fingerprint(original)),
        ).fetchone()
    if not approved:
        return say("无法核实这条通知，未执行。请发送「待确认」。")
    if not quoted and len(rows) > 1:
        return say(
            "有多条事项，请引用对应通知，或回复「查看 编号」。\n" + choices(rows)
        )
    row = inbox.row(code)
    if (
        not row
        or row["owner"] != owner
        or row["revision"] != revision
        or row["created"] + TTL <= time.time()
    ):
        return say("通知已过期或规则已变更，未执行。请发送「待确认」。")
    state = row["state"]
    if state not in ACTIVE:
        return say(tag + " · " + DONE.get(state, "这条正在处理或已结束，未重复执行。"))
    if ref(row) != tag:
        return say("这条已有新版，请核对新稿。未执行。\n查看 " + ref(row))
    if not quoted and (len(rows) != 1 or ref(rows[0]) != tag):
        return say("没有唯一匹配的待办，请引用对应通知。")
    if sensitive(text) or re.search(CODE, text):
        return say("请单独回复「查看 编号」，再按通知操作。未执行。")
    # A redelivered, unnumbered instruction must never target a later draft.
    receipt = fingerprint(json.dumps([owner, msg.chat_id, msg.platform_msg_id]))
    with inbox.store.connect() as db:
        if not db.execute(
            "INSERT OR IGNORE INTO ding_controls VALUES(?,?)", (receipt, time.time())
        ).rowcount:
            return True
    title = f"{tag} · {row['title']}\n"
    if op in ("不回", "接管"):
        return op + " " + tag
    if op == "操作":
        return say(
            title
            + "未执行，也未发给对方。托管只能处理回复和已授权的只读查证。名单、权限或数据变更请走单独的授权流程。"
        )
    if state == "investigating":
        return say(
            title
            + "正在只读查证原问题，请勿重复提交。查证后按已有规则处理，超时转你确认。"
        )
    if state == "notice":
        return say(
            title
            + "这条仅提醒，未授权执行或发送。你可以回复「我来处理」或「不用回了」。"
        )
    if op == "进度":
        return "查看 " + tag
    if op in ("发送", "改稿", "重拟"):
        return f"{op} {tag}" + (" " + body if body else "")
    return say(
        title
        + "已定位到这条待办，未执行。可回复「就这么回」「不用回了」「改成 新正文」或「我来处理」。如需另开任务，请另发「新问题：具体要求」。"
    )


def answered(messages, row, account):
    """A quote of another question or a group aside must not close this case."""
    found = False
    unquoted = False
    for m in messages:
        if m.get("conversationId") != row["chat"]:
            return False
        if m.get("messageId") == row["mid"]:
            return (
                m.get("senderId") == row["sender"]
                and not invalid(m)
                and (found or unquoted)
            )
        if invalid(m):
            continue
        q = quote(m)
        if m.get("senderId") in (account.open_dingtalk_id, account.user_id):
            if q == row["mid"]:
                found = True
            elif (
                not q
                and not m.get("quotedMessage")
                and row["kind"] == "direct"
                and m.get("messageType") in ("text", "richText")
                and m.get("text")
            ):
                unquoted = True
        elif m.get("senderId") == row["sender"]:
            unquoted = False
    return False


def sweep(inbox):
    """Run outside the subscription heartbeat. Never send to a peer here."""
    now = time.time()
    with inbox.store.connect() as db:
        owner, account, rev, cfg = inbox.current(db)
        if not account or cfg.paused:
            return
        rows = db.execute(
            """SELECT i.*,coalesce(n.reminded,0) reminded FROM ding_inbox i
             LEFT JOIN ding_notices n USING(owner,code,version)
             WHERE owner=? AND revision=? AND kind<>'demo' AND state IN ('pending','investigating','notice')
             AND created>? ORDER BY created DESC""",
            (owner, rev, now - TTL),
        ).fetchall()
    if not rows:
        return
    client = inbox.client(account)
    try:
        client._verify_owner()
    except READ_ERRORS:
        client = None
    cache = {}
    for row in rows:
        if inbox.stopped.is_set():
            return
        key = row["kind"], row["chat"], row["sender"] if row["kind"] == "direct" else ""
        if client and key not in cache:
            cache[key] = []
            target = (
                ["--group", row["chat"]]
                if row["kind"] == "group"
                else ["--open-dingtalk-id", row["sender"]]
            )
            try:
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
                    timeout=5,
                )
                data = json.loads(out)
                if (
                    not rc
                    and not data.get("partial")
                    and not data.get("failedCount")
                    and data.get("success") is not False
                ):
                    cache[key] = data.get("messages") or []
            except READ_ERRORS:
                cache[key] = []
        if answered(cache.get(key, []), row, account):
            inbox.change(row, "answered", reason="检测到本人已在原会话回复，已关闭。")
            continue
        age = time.time() - row["created"]
        if row["state"] == "investigating" and age >= 180:
            if inbox.change(
                row,
                "pending",
                draft="",
                reason="查证超时，已停止自动回复，请本人核对。",
                version=row["version"] + 1,
                notice="",
            ):
                inbox.alert(inbox.row(row["code"]))
        elif (
            row["state"] == "pending" and TTL - 300 <= age < TTL and not row["reminded"]
        ):
            with inbox.store.connect() as db:
                claimed = db.execute(
                    """UPDATE ding_notices SET reminded=1 WHERE code=? AND version=?
                    AND reminded=0 AND EXISTS(SELECT 1 FROM ding_inbox WHERE code=? AND version=? AND state='pending')""",
                    (row["code"], row["version"], row["code"], row["version"]),
                ).rowcount
            if claimed:
                inbox.alert(row)
