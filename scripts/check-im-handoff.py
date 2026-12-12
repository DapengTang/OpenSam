"""Offline IM handoff rehearsal. Exercise real receiver parsing, never start a listener or send."""

import json
import os
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import patch

OWNER = "ou_sample_owner"
SECOND_OWNER = "ou_other_receiver"
FIRST = "Alpha-621"
SECOND = "Beta-438"


@contextmanager
def receivers(root, *, cli=None):
    from fastapi.testclient import TestClient

    from im_bridge.config_loader import Config, SessionConfig
    from im_bridge.desktop_server import create_app
    from im_bridge.dingtalk_stream_bot import DingTalkStreamBot
    from im_bridge.feishu_bot import FeishuBot
    from im_bridge.message_router import MessageRouter

    cfg = Config(session=SessionConfig(enabled=True, db_path=str(root / "sessions.db")))
    cfg.agent.loop_enabled = cfg.agent.topic_routing = True
    cfg.codex.cli_command = cli or sys.executable
    if cli:
        cfg.codex.cli_args = ["--ignore-user-config", "--ephemeral"]
    cfg.feishu.owner_open_id = OWNER
    cfg.feishu.cli_path = str(root / "offline")
    cfg.dingtalk.mode = "stream"
    cfg.dingtalk.robot_code = "sample-robot"
    cfg.dingtalk.allowed_direct_users = [{"corp_id": "sample-corp", "user_id": OWNER}]

    with ExitStack() as stack:
        for target in (
            "socket.socket.connect",
            "im_bridge.feishu_bot.FeishuBot._cli_run",
            "im_bridge.deepseek_provider.DeepSeekProvider.complete",
            "im_bridge.deepseek_provider.DeepSeekProvider.json_reply",
            "im_bridge.codex_client.CodexClient.execute",
        ):
            stack.enter_context(patch(target, side_effect=AssertionError(target)))
        stack.enter_context(
            patch("im_bridge.deepseek_credentials.MacKeychain")
        ).return_value.read.return_value = None
        app = create_app(cfg, "unused", str(root), "sample", desktop_agent_routing=True)
        client = stack.enter_context(
            TestClient(app, headers={"X-Desktop-Token": "sample"})
        )
        router = MessageRouter(cfg)
        stack.callback(router.registry.close)
        stack.callback(router.dispatcher.stop)
        fs = FeishuBot(cfg.feishu, router, root)
        dt = DingTalkStreamBot(cfg.dingtalk, router, root)
        stack.callback(dt._feedback.shutdown)
        sent = []
        fs._send_text_reply = lambda mid, chat, text: sent.append(text)
        dt._send_text = lambda group, chat, user, text, *args: sent.append(text)
        dt._set_status = lambda *_: None
        yield client, fs, dt, sent


def ask(
    fs, sent, key, user=OWNER, *, group=False, queued=False, text="/project-memory"
):
    sent.clear()
    future = fs._handle_event(
        {
            "header": {"event_type": "im.message.receive_v1"},
            "event": {
                "message": {
                    "chat_id": "sample-group" if group else "sample-dm",
                    "chat_type": "group" if group else "p2p",
                    "message_type": "text",
                    "message_id": key,
                    "content": json.dumps({"text": text}),
                },
                "sender": {"sender_type": "user", "sender_id": {"open_id": user}},
            },
        }
    )
    if queued:
        return future
    if future is not None:
        future.result(timeout=10)
    return "".join(sent)


def current(client):
    return client.get("/project-workspace").raise_for_status().json()["revision"]


def select(client, path, operation="switch"):
    client.post(
        "/workspaces/mutate",
        json={
            "operation": operation,
            "path": str(path),
            "root": str(path.parent) if operation == "project" else "",
            "revision": current(client),
        },
    ).raise_for_status()


def bind(client, entry="feishu_dm"):
    rows = client.get("/workspace-entries").raise_for_status().json()
    version = next(row["version"] for row in rows if row["entry"] == entry)
    client.post(
        "/workspace-entries",
        json={
            "entry": entry,
            "bind": True,
            "version": version,
            "revision": current(client),
        },
    ).raise_for_status()


def ledger_note(client):
    data = client.get("/work-ledger").raise_for_status().json()
    assert OWNER not in str(data) and SECOND_OWNER not in str(data)
    (note,) = data["notes"]
    return note


def edit(client, action, *, note=None, expected=200, **options):
    note = note or ledger_note(client)
    data = {
        **options,
        "revision": current(client),
        "action": action,
        "id": note["id"],
        "version": note["revision"],
    }
    if action in {"grant", "regrant"}:
        data["grant_token"] = note["grant_token"]
    response = client.post("/work-ledger", json=data)
    assert response.status_code == expected, (action, response.status_code)


def check_owner_switch(client, fs, sent, marker=FIRST):
    receiver = fs.router.config.feishu
    previous = ledger_note(client)
    assert previous["feishu_grant"] == "none"
    receiver.owner_open_id = SECOND_OWNER
    edit(client, "grant", note=previous, expected=409)
    assert "没有匹配" in ask(fs, sent, "no-transfer", SECOND_OWNER)
    receiver.owner_open_id = OWNER
    edit(client, "grant")
    assert ledger_note(client)["granted"]
    assert marker in ask(fs, sent, "granted")
    assert not ask(fs, sent, "granted")
    receiver.owner_open_id = SECOND_OWNER
    other = ledger_note(client)
    assert other["feishu_grant"] == "other" and not other["granted"]
    assert marker not in ask(fs, sent, "former-owner")
    assert marker not in ask(fs, sent, "new-owner", SECOND_OWNER)
    edit(client, "grant", note=other, expected=409)
    edit(client, "regrant", note=other)
    assert marker in ask(fs, sent, "switched", SECOND_OWNER)
    receiver.owner_open_id = OWNER
    assert marker not in ask(fs, sent, "switched-back")
    assert ledger_note(client)["feishu_grant"] == "other"
    receiver.owner_open_id = ""
    assert ledger_note(client)["feishu_grant"] == "unknown"
    edit(client, "revoke")
    receiver.owner_open_id = OWNER
    assert ledger_note(client)["feishu_grant"] == "none"
    edit(client, "grant")
    print(
        "PASS · stale account rejected, explicit Feishu reassignment and unconfigured owner revocation"
    )


def submit(client, fs, target, marker):
    from im_bridge.project_mcp import ProjectTools

    client.post(
        "/project-mcp",
        json={
            "revision": current(client),
            "enabled": True,
            "version": 0,
        },
    ).raise_for_status()
    tools = ProjectTools(fs.router.desktop_store.path, str(target))
    assert tools.memory_submit(marker)["status"] == "待确认"
    assert not tools.memory_search(marker)
    return tools


def check_board(client, fs, sent, marker):
    from im_bridge.agent_base import AgentResult

    def command(key, body):
        return ask(fs, sent, "board-" + key, text="/project-task " + body)

    def board():
        return client.get("/work-board").raise_for_status().json()

    def change(op):
        snapshot = board()
        item = snapshot["tasks"][0]
        reply = client.post(
            "/work-board",
            json={
                "revision": snapshot["revision"],
                "id": item["id"],
                "action": op,
                "version": item["version"],
            },
        )
        reply.raise_for_status()

    note = ledger_note(client)
    assert note["id"] in ask(fs, sent, "board-memory-id")
    order = f"指派 {note['id']} codex 分析当前进度"
    response = command("order", order)
    assert "草稿" in response, response
    assert not command("order", order)
    assert len(board()["tasks"]) == 1
    item = board()["tasks"][0]
    assert item["handoff"] == marker
    key = item["id"]
    assert key in response
    change("ready")
    with patch(
        "im_bridge.codex_client.CodexClient.execute",
        return_value=AgentResult(True, text="此次回执代号 QF8"),
    ) as model:
        change("run")
        assert model.call_count == 1 and marker in str(model.call_args)
    assert "QF8" not in command("hidden", "进度 " + key)
    change("share_result")
    v = board()["tasks"][0]["version"]
    result = command("visible", "进度 " + key)
    assert "QF8" in result, result
    for user, group in (("guest", False), (OWNER, True)):
        denied = ask(
            fs,
            sent,
            "forbidden-" + user,
            user,
            group=group,
            text="/project-task 进度 " + key,
        )
        assert "QF8" not in denied and marker not in denied
    process = fs.router.process

    def retract_before_delivery(*args, **kwargs):
        reply = process(*args, **kwargs)
        assert "QF8" in reply.text
        change("hide_result")
        return reply

    with patch.object(
        fs.router, "process", side_effect=retract_before_delivery
    ) as retract:
        assert not command("retract", "进度 " + key)
        retract.assert_called_once()
    command("obsolete", f"验收 {key} {v}")
    assert board()["tasks"][0]["state"] == "review"
    change("share_result")
    v = board()["tasks"][0]["version"]
    command("wrong-version", f"验收 {key} {v - 2}")
    assert board()["tasks"][0]["state"] == "review"
    assert "已验收" in command("accept", f"验收 {key} {v}")
    assert "草稿" in command("follow", f"追问 {key} 接下来做什么")
    assert board()["tasks"][0]["previous"] == key and board()["budget"]["used"] == 1
    change("ready")
    with patch(
        "im_bridge.codex_client.CodexClient.execute",
        return_value=AgentResult(True, text="后续已核对"),
    ) as follow:
        change("run")
        assert follow.call_count == 1 and "QF8" in str(follow.call_args)
    assert board()["budget"]["used"] == 2
    edit(client, "revoke")
    assert "QF8" not in command("revoked", "进度 " + key)
    assert not board()["tasks"][0]["handoff"]
    edit(client, "grant")
    assert "QF8" not in command("renewed", "进度 " + key)
    print(
        "PASS · Feishu task draft, local execution, explicit sharing, versioned acceptance, follow-up and revocation"
    )


def check_language(client, fs, sent):
    from im_bridge.work_language import parse

    assert not parse("我想讨论一下项目记忆")
    assert not parse("不要自动总结项目记忆《上线》")

    def board():
        return client.get("/work-board").raise_for_status().json()

    def send(key, text, **kw):
        return ask(fs, sent, "natural-" + key, text=text, **kw)

    count = len(board()["tasks"])
    text = "帮我总结项目记忆《Alpha》"
    reply = send("summary", text)
    assert "草稿" in reply, reply
    assert "草稿" in send("delegate", "把项目记忆「Alpha」交给 Codex：检查发布风险")
    assert board()["tasks"][0]["title"] == "检查发布风险"
    split = "把项目记忆《Alpha》拆成两项：检查进度；列出缺口"
    response = send("split", split)
    assert response.count("/project-task 进度") == 2, response
    send("split", split)
    assert "草稿" not in send("missing", "帮我总结项目记忆《Beta》")
    send("bad-agent", "把项目记忆《Alpha》交给 unknown：检查进度")
    send("extra", "自动总结项目记忆《Alpha》，然后发给所有人")
    send("invalid", split + "；多余项")
    send("rollback", split + "长" * 1001)
    send("group", text, group=True)
    send("guest", text, user="guest")
    store = fs.router.desktop_store
    with store.connect() as db:
        db.execute(
            "INSERT INTO work_notes SELECT 'copy',workspace,project,'copy',body,approved,revision,updated FROM work_notes WHERE body=?",
            (FIRST,),
        )
        db.execute(
            "INSERT INTO work_feishu_grants SELECT 'copy',owner FROM work_feishu_grants LIMIT 1"
        )
    assert "多条" in send("ambiguous", text)
    with store.connect() as db:
        db.execute("DELETE FROM work_feishu_grants WHERE note='copy'")
        db.execute("DELETE FROM work_notes WHERE id='copy'")
    assert len(board()["tasks"]) == count + 4
    process = fs.router.process

    def withdraw_before_send(*args, **kwargs):
        reply = process(*args, **kwargs)
        assert "草稿" in reply.text
        edit(client, "revoke")
        return reply

    with patch.object(
        fs.router, "process", side_effect=withdraw_before_send
    ) as changed:
        assert not send("withdraw", "帮我整理项目记忆里关于Alpha的待办")
        changed.assert_called_once()
    assert len(board()["tasks"]) == count + 5 and not board()["tasks"][0]["handoff"]
    edit(client, "grant")
    assert not board()["tasks"][0]["handoff"]
    print(
        "PASS · Chinese summary draft, assignment, atomic split, ambiguity, duplicate, scope and guest"
    )


def check_remote(client, fs, sent):
    from im_bridge.agent_base import AgentResult

    def board():
        return client.get("/work-board").raise_for_status().json()

    note = ledger_note(client)["id"]

    def configure(summary=False, todos=False):
        view = board()
        data = {
            "stamp": view["remote"]["stamp"],
            "revision": view["revision"],
            "summary": summary,
            "todos": todos,
            "limit": 1,
        }
        client.post("/work-board/remote", json=data).raise_for_status()
        assert client.post("/work-board/remote", json=data).status_code == 409
        return board()["remote"]["code"]

    def ask_auto(key, code, kind="摘要", **kw):
        return ask(
            fs, sent, "remote-" + key, text=f"/project-task {kind} {note} {code}", **kw
        )

    def budget(cap):
        view = board()
        client.post(
            "/work-board",
            json={
                "action": "budget",
                "limit": cap,
                "revision": view["revision"],
                "version": view["budget"]["version"],
            },
        ).raise_for_status()

    assert not board()["remote"]["configured"]
    with patch(
        "im_bridge.codex_client.CodexClient.read_only_answer",
        return_value=AgentResult(True, text="整理回执 R165"),
    ) as model:
        ask_auto("disabled", "0000")
        code = configure(True)
        assert code and code in ask(fs, sent, "help165", text="/project-task")
        ask_auto("todo", code, "待办")
        ask_auto("guest", code, user="guest")
        ask_auto("group", code, group=True)
        ask_auto("extra", code + " 写入文件")
        budget(2)
        ask_auto("over", code)
        assert not model.called and board()["remote"]["used"] == 0
        budget(0)
        project = Path(board()["path"])
        select(client, project.parent)
        assert not board()["remote"]["configured"]
        gate = Event()
        blocker = fs.router.dispatcher.submit(
            ("sample-dm", "natural-queued"), lambda: gate.wait(10)
        )
        try:
            pending = ask(
                fs,
                sent,
                "natural-queued",
                queued=True,
                text="自动总结项目记忆《Alpha》",
            )
            assert not pending.done()
            select(client, project)
            code = configure(True)
            select(client, project.parent)
        finally:
            gate.set()
        assert blocker.result(timeout=10)
        pending.result(timeout=10)
        assert not model.called
        reply = ask(fs, sent, "natural-ok", text="请帮我自动总结项目记忆《Alpha》")
        assert not board()["tasks"] and board()["budget"]["used"] == 0
        select(client, project)
        assert "已登记自动整理" in reply, reply
        assert (
            model.call_count == 1
            and FIRST in str(model.call_args)
            and model.call_args.kwargs["private_input"]
        )
        assert "R165" not in reply
        result = board()
        task = result["tasks"][0]
        assert (
            task["state"] == "review"
            and "R165" in task["result"]
            and not task["shared"]
        )
        assert result["budget"]["used"] == 3 and result["remote"]["used"] == 1
        ask_auto("ok", code)
        ask_auto("spent", code)
        new = configure(todos=True)
        ask_auto("old", code, "待办")
        edit(client, "revoke")
        ask_auto("revoked", new, "待办")
        edit(client, "grant")
        bind(client)
        ask_auto("rebind", new, "待办")
        assert model.call_count == 1 and not board()["remote"]["todos"]
        new = configure(todos=True)
        model.side_effect = TimeoutError()
        ask_auto("timeout", new, "待办")
        assert model.call_count == 2 and board()["tasks"][0]["state"] == "unknown"
        configure()
        ask_auto("closed", new, "待办")
        assert model.call_count == 2 and not board()["remote"]["configured"]
    print(
        "PASS · remote opt-in, templates, budget, duplicate, stale policy, grant, rebind, timeout and disable"
    )


def check(root):
    parent = root / "workspace"
    a, b = parent / "alpha", parent / "beta"
    a.mkdir(parents=True)
    b.mkdir()
    with receivers(root) as (client, fs, dt, sent):
        select(client, parent, "workspace")
        select(client, a, "project")
        bind(client)
        tools = submit(client, fs, a, FIRST)
        assert "没有匹配" in ask(fs, sent, "pending")
        edit(client, "approve")
        assert tools.memory_search(FIRST)[0]["body"] == FIRST
        assert "没有匹配" in ask(fs, sent, "approved")
        check_owner_switch(client, fs, sent)
        check_board(client, fs, sent, FIRST)
        goal = "帮我规划：分析启动慢的原因并给出检查方案"
        reply = ask(fs, sent, "plan-167", text=goal)
        assert "已登记规划需求" in reply, reply
        ask(fs, sent, "plan-167", text=goal)
        ask(fs, sent, "plan-guest", user="guest", text=goal)
        board = client.get("/work-board").raise_for_status().json()
        (pending,) = [t for t in board["tasks"] if t.get("needs_plan")]
        assert pending["id"] in reply and pending["state"] == "draft"
        for action in ("ready", "split", "approve_plan"):
            assert (
                client.post(
                    "/work-board",
                    json={
                        "action": action,
                        "id": pending["id"],
                        "version": pending["version"],
                        "revision": board["revision"],
                    },
                ).status_code
                == 409
            )
        print("PASS · owner-only planning inbox, no model or automatic execution")
        check_language(client, fs, sent)
        check_remote(client, fs, sent)
        first_id = ledger_note(client)["id"]
        select(client, b, "project")
        bind(client, "dingtalk_dm")
        submit(client, fs, b, SECOND)
        edit(client, "approve")
        assert not ledger_note(client)["grant_token"]
        edit(client, "grant", expected=409)
        bind(client)
        edit(client, "grant")
        select(client, a)
        bind(client)
        select(client, b)
        answer = ask(fs, sent, "pinned")
        assert FIRST in answer and SECOND not in answer
        for key, user, group in (("guest", "guest", False), ("group", OWNER, True)):
            denied = ask(fs, sent, key, user, group=group)
            assert (
                "本人飞书私聊" in denied
                and FIRST not in denied
                and SECOND not in denied
            )
        sent.clear()
        event = {
            "robotCode": "sample-robot",
            "conversationType": "1",
            "conversationId": "sample-ding",
            "senderCorpId": "sample-corp",
            "senderStaffId": OWNER,
            "msgtype": "text",
            "msgId": "ding",
            "text": {"content": "/project-memory"},
        }
        assert dt.accept(event)
        dt._process(*dt._pending.get_nowait())
        answer = "".join(sent)
        assert "本人飞书私聊" in answer and SECOND not in answer and FIRST not in answer
        assert dt.accept(dict(event, msgId="ding-queued"))
        sent.clear()
        select(client, a)
        bind(client, "dingtalk_dm")
        dt._process(*dt._pending.get_nowait())
        assert "排队期间项目绑定已变更" in "".join(sent)
        select(client, b)
        print(
            "PASS · MCP → approval → explicit grant → pinned Feishu owner only, no duplicate or DingTalk access"
        )

    with receivers(root) as (client, fs, _, sent):
        assert FIRST in ask(fs, sent, "restart")
        # Hold a callback between parsing the event and executing the command.
        gate = Event()
        key = "feishu-queued"
        blocker = fs.router.dispatcher.submit(("sample-dm", key), lambda: gate.wait(10))
        try:
            pending = ask(fs, sent, key, queued=True)
            assert not pending.done()
            bind(client)
        finally:
            gate.set()
        assert blocker.result(timeout=10)
        pending.result(timeout=10)
        notice = "".join(sent)
        assert (
            "排队期间项目绑定已变更" in notice
            and FIRST not in notice
            and SECOND not in notice
        )
        answer = ask(fs, sent, "rebind")
        assert SECOND in answer and FIRST not in answer
        denied = ask(
            fs,
            sent,
            "wrong-project",
            text=f"/project-task 指派 {first_id} codex 检查进度",
        )
        assert "草稿" not in denied and FIRST not in denied
        assert not client.get("/work-board").raise_for_status().json()["tasks"]
        check_revocations(client, fs, sent)
        assert "没有匹配" in ask(fs, sent, "revoked")
        print("PASS · queued IM rebind and pre-delivery memory revocation")
        edit(client, "grant")
        select(client, a)
        select(client, b, "archive")
        assert "重新绑定" in ask(fs, sent, "archive")
        print(
            "PASS · receiver restart, rebind, revocation and archived project suspension"
        )


def check_revocations(client, fs, sent):
    """Revoke after generation but before the transport releases any text."""
    from im_bridge.listener_controls import ListenerRule

    process = fs.router.process
    store = fs.router.desktop_store

    def expect_block(key, revoke):
        def change_after_reply(*args, **kwargs):
            reply = process(*args, **kwargs)
            assert SECOND in reply.text
            revoke()
            return reply

        with patch.object(
            fs.router, "process", side_effect=change_after_reply
        ) as changed:
            assert not ask(fs, sent, key)
            changed.assert_called_once()

    def listener(enabled):
        with store.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO listener_rules VALUES ('direct', ?)",
                (ListenerRule(enabled=enabled).model_dump_json(),),
            )

    def allow_sam(enabled):
        client.put(
            "/entry-agent-permissions/feishu_dm",
            json={
                "revision": int(enabled),
                "rule": None if enabled else {"allowed": [], "default_id": ""},
            },
        ).raise_for_status()

    policy = store.policy("feishu")
    expect_block(
        "chat", lambda: store.save_policy("feishu", dict(policy, direct_mode="deny"))
    )
    store.save_policy("feishu", policy)
    expect_block("listener", lambda: listener(False))
    listener(True)
    expect_block("entry", lambda: allow_sam(False))
    allow_sam(True)
    receiver = fs.router.config.feishu
    expect_block("owner", lambda: setattr(receiver, "owner_open_id", SECOND_OWNER))
    receiver.owner_open_id = OWNER
    expect_block("binding", lambda: bind(client))
    edit(client, "policy", topic="接入验证", days=7)
    edit(client, "grant")
    note = ledger_note(client)

    def elapse():
        with store.connect() as db:
            db.execute("UPDATE work_validity SET expires=1 WHERE note=?", (note["id"],))

    expect_block("expiry", elapse)
    assert "没有匹配" in ask(fs, sent, "expired")
    edit(client, "renew", topic="接入验证", days=30)
    assert not ledger_note(client)["granted"]
    assert "没有匹配" in ask(fs, sent, "renewed-private")
    edit(client, "grant")
    expect_block("memory", lambda: edit(client, "revoke"))
    print(
        "PASS · expiry between generation and delivery; explicit renewal without grant"
    )


def run():
    with (
        tempfile.TemporaryDirectory() as folder,
        patch.dict(os.environ, {"HOME": folder, "CODEX_HOME": folder}, clear=True),
    ):
        check(Path(folder).resolve())


if __name__ == "__main__":
    bundled = Path(sys.executable).resolve().parents[2] / "engine"
    engine = (
        bundled
        if (bundled / "im_bridge").is_dir()
        else Path(__file__).resolve().parents[1]
    )
    sys.path.insert(0, str(engine))
    if not __debug__:
        raise SystemExit("验收时须启用断言。")
    run()
