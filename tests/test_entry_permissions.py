"""Per-entry policy through the same desktop API and receiver routes used in production."""
import sys
import time
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, PersonalReplyRule, SessionConfig
from im_bridge.deepseek_provider import FLASH, PRO
from im_bridge.desktop_server import create_app
from im_bridge.message_router import IncomingMessage, MessageRouter


ROWS = ["桌面聊天", "飞书私聊", "飞书群聊", "钉钉私聊", "钉钉群聊", "钉钉群内本人待回"]
COLUMNS = ["SAM", "Codex", "DeepSeek Harness", "TRAE 个人版"]


def rule(default="", **models):
    return {"allowed": list(models), "default_id": default,
            "models": {key: {"allowed": names, "default": names[0]} for key, names in models.items()}}


def write(client, entry, selection, revision=0):
    return client.put("/entry-agent-permissions/" + entry, json={"revision": revision, "rule": selection})


@pytest.fixture
def system(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "account"))
    monkeypatch.setenv("CYBERSAM_DEEPSEEK_PROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-only")
    config = Config(session=SessionConfig(enabled=True, db_path=str(tmp_path / "session.db")))
    config.codex.cli_command = sys.executable
    config.codex.cli_working_dir = str(tmp_path)

    def start(loop=True):
        config.agent.loop_enabled = loop
        router = MessageRouter(config)
        client = TestClient(create_app(config, str(tmp_path / "desktop.yaml"), str(tmp_path), "fixture",
                                       desktop_agent_routing=True), headers={"X-Desktop-Token": "fixture"})
        return client, router
    return start, config


def register(client):
    settings = client.get("/desktop-agents").json()
    settings.pop("issues")
    for agent_id, name, alias in [("old-id", "DeepSeek Harness", "harness"),
                                 ("trae-personal", "我的 TRAE", "my-trae"), ("custom", "其他", "other")]:
        settings["agents"].append(dict(id=agent_id, name=name, alias=alias, kind="http", model="bridge-model",
                                       url="http://127.0.0.1:1/v1/chat/completions"))
    assert client.put("/desktop-agents", json=settings).is_success


def test_catalog_persistence_conflict_and_restore(system):
    start, _ = system
    client, _ = start()
    path = "/entry-agent-permissions"
    assert client.get(path, headers={"X-Desktop-Token": "wrong"}).status_code in {401, 403}
    rows = client.get(path).json()["entries"]
    assert [row["name"] for row in rows] == ROWS
    assert all([a["name"] for a in row["agents"]] == COLUMNS for row in rows)
    assert [a["configured"] for a in rows[0]["agents"]] == [True, True, False, False]
    assert write(client, "desktop", rule("trae-personal", **{"trae-personal": ["m"]})).status_code == 422
    register(client)
    assert write(client, "desktop", rule("custom", custom=["bridge-model"])).status_code == 422
    assert write(client, "history", rule()).status_code == 404
    assert write(client, "desktop", rule("codex", codex=["服务默认"])).is_success
    assert write(client, "desktop", rule()).status_code == 409
    reopened, _ = start()
    rows = reopened.get(path).json()["entries"]
    assert rows[0]["rule"] == rule("codex", codex=["服务默认"])
    assert rows[0]["revision"] == 1 and rows[1]["inherited"]
    assert [a["id"] for a in rows[0]["agents"]][2:] == ["old-id", "trae-personal"]
    assert write(reopened, "desktop", None, 1).json()["inherited"]
    assert write(client, "voice", rule()).status_code == 404


@pytest.mark.parametrize("loop", [True, False])
def test_desktop_default_named_override_and_revocation(system, monkeypatch, loop):
    start, _ = system
    client, router = start(loop)
    register(client)
    selection = rule("old-id", **{"old-id": ["first", "second"]})
    assert write(client, "desktop", selection).is_success
    calls = []
    def execute(backend, prompt, **kwargs):
        calls.append(backend.config.model)
        return AgentResult(True, text="桥接回复")
    monkeypatch.setattr("im_bridge.http_agent_client.HTTPAgentClient.execute", execute)
    cid = client.post("/conversations").json()["id"]
    path = f"/conversations/{cid}/messages"
    for i, text in enumerate(["普通消息", "@harness[second] 帮我回复", "另一条普通消息"]):
        assert client.post(path, json={"text": text, "client_message_id": str(i)}).is_success
    assert calls == ["first", "second", "first"]
    for text in ["@codex 你好", "@harness[unknown] 你好", "@other 你好"]:
        assert client.post(path, json={"text": text}).status_code in {409, 422}
    if loop:
        routes = router.agent_routing
        msg = IncomingMessage("desktop", "@harness 帮我回复", "text", cid, "local-owner", is_direct=True)
        plan = routes.loop.route(msg, cid, "in-flight")
    assert write(client, "desktop", rule(), 1).is_success
    if loop:
        with pytest.raises(HTTPException):
            routes.loop.respond(plan, msg, cid, "in-flight")
    assert client.post(path, json={"text": "你好"}).status_code == 409
    assert calls == ["first", "second", "first"]


@pytest.mark.parametrize("loop", [True, False])
def test_im_rows_and_personal_identity(system, monkeypatch, loop):
    start, cfg = system
    cfg.dingtalk.personal_reply_rules = [PersonalReplyRule(conversation_id="group", profile="pilot",
                                                         user_name="测试身份", open_dingtalk_id="self")]
    client, router = start(loop)
    register(client)
    monkeypatch.setattr(router.desktop_store, "allows", lambda *args: True)
    calls = []
    def execute(backend, prompt, **kwargs):
        calls.append((backend.config.model, prompt))
        return AgentResult(True, text="收到")
    monkeypatch.setattr("im_bridge.http_agent_client.HTTPAgentClient.execute", execute)
    for platform, direct, personal, entry in [
        ("feishu", True, False, "feishu_dm"), ("feishu", False, False, "feishu_group"),
        ("dingtalk", True, False, "dingtalk_dm"), ("dingtalk", False, False, "dingtalk_group"),
        ("dingtalk", False, True, "dingtalk_personal")]:
        assert write(client, entry, rule("trae-personal", **{"trae-personal": [entry]})).is_success
        msg = IncomingMessage(platform, "@my-trae[" + entry + "] 你好", "text", "group", "member", is_direct=direct,
                              platform_msg_id=entry, bot_instance="dws-personal:pilot" if personal else "bot",
                              raw={"type": "user_im_message_receive_at"} if personal else None)
        assert router.process(msg).text == "收到"
        assert calls[-1][0] == entry
    assert "测试身份" in calls[-1][1]
    msg.sender_id = "self"
    assert not router.process(msg).text
    monkeypatch.setattr(router.desktop_store, "allows", lambda *args: False)
    assert not router.process(IncomingMessage("feishu","你好","text","unapproved","member")).text
    assert len(calls) == 5




def test_sam_checks_actual_model_and_topic_cannot_reuse_denied_agent(system, monkeypatch):
    start, cfg = system
    cfg.agent.topic_routing = True
    client, router = start()
    routes = router.agent_routing
    saved = rule("sam-loop", **{"sam-loop": [PRO]})
    assert write(client, "desktop", saved).is_success
    msg = IncomingMessage("desktop", "你好", "text", "desk", "local-owner", is_direct=True)
    plan = routes.loop.route(msg, "desk", "turn")
    assert plan.item.model == PRO
    post = Mock()
    monkeypatch.setattr(httpx, "post", post)
    with routes.permissions.using("desktop"):
        assert routes.loop.classifier(routes.settings()) is None
        with pytest.raises(HTTPException):
            routes.loop.provider.complete(FLASH, [], time.monotonic() + 10)
    post.assert_not_called()
    cfg.agent.topic_routing = False
    assert write(client, "desktop", rule("codex", codex=["new"]), 1).is_success
    with pytest.raises(HTTPException):
        routes.loop.respond(plan, msg, "desk", "turn")


def test_independent_feishu_receiver_writes_its_own_store(system, tmp_path):
    start, cfg = system
    secondary = tmp_path / "secondary"
    secondary.mkdir()
    path = secondary / "feishu.yaml"
    path.write_text("agent:\n  type: codex\n  loop_enabled: true\nsession:\n  enabled: true\n  db_path: " +
                    str(secondary / "sessions.db") + "\n")
    cfg.independent_feishu_config = str(path)
    client, router = start()
    assert write(client, "feishu_group", rule("codex", codex=["secondary"])).is_success
    assert write(client, "desktop", rule("codex", codex=["local"])).is_success
    rows = {r["id"]: r for r in client.get("/entry-agent-permissions").json()["entries"]}
    assert rows["feishu_group"]["rule"]["models"]["codex"]["default"] == "secondary"
    assert router.agent_routing.permissions.get("feishu_group") == (0, None)
    assert router.agent_routing.permissions.get("desktop")[0] == 1

    path.unlink()
    rows = {r["id"]: r for r in client.get("/entry-agent-permissions").json()["entries"]}
    assert "独立飞书" in rows["feishu_dm"]["unavailable"]
    assert rows["desktop"]["revision"] == 1
    assert write(client, "feishu_dm", rule()).status_code == 409


@pytest.mark.parametrize("loop", [True, False])
def test_dingtalk_recipient_and_agent_are_separate(system, monkeypatch, tmp_path, loop):
    from im_bridge.personal_reply_bot import AT_EVENT, PersonalReplyBot

    start, cfg = system
    owner = PersonalReplyRule(conversation_id="group", profile="pilot",
                              user_name="测试身份", open_dingtalk_id="self")
    cfg.dingtalk.personal_reply_rules = [owner]
    client, router = start(loop)
    register(client)
    assert write(client, "dingtalk_personal",
                 rule("trae-personal", **{"trae-personal": ["bridge-model"]})).is_success
    execute = Mock(return_value=AgentResult(True, text="正常回答"))
    monkeypatch.setattr("im_bridge.http_agent_client.HTTPAgentClient.execute", execute)
    bot = PersonalReplyBot(cfg.dingtalk, router, tmp_path, [owner])
    bot._verify_owner = Mock()
    bot._acknowledge = Mock()
    bot._dws_run = Mock(return_value=(0, '{"success":true}', ""))

    def mention(key, text):
        bot._handle_event(dict(type=AT_EVENT, conversation_id="group", message_id=key,
                               sender_open_dingtalk_id="friend", content=text))

    original = "@Sam·昵称☞测试身份 你好"
    mention("plain", original)
    mention("explicit", "＠测试身份： @my-trae[bridge-model] 你好")
    assert execute.call_count == bot._dws_run.call_count == 2
    assert all("你好" in call.args[0] and "☞" not in call.args[0] for call in execute.call_args_list)
    bot._seen_msg_ids.clear()
    mention("plain", original)
    mention("empty", "@Sam·昵称☞测试身份 ")
    mention("unknown", "@测试身份 @missing 你好")
    mention("blocked", "@测试身份 @codex 你好")
    assert execute.call_count == bot._dws_run.call_count == 2
    with router.desktop_store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM chat_messages WHERE text=?", (original,)).fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM chat_messages WHERE role='assistant' AND status='failed'").fetchone()[0] == 2


def test_only_one_exact_leading_recipient_is_removed():
    from im_bridge.message_router import personal_message_body

    owner = "测试.本人"
    for text in ["@codex 你好", "@其他人 你好", "@测试.本人甲 你好", "正文里 @测试.本人",
                 "@测试X本人 你好", "@同事 @测试.本人 你好", "@别人测试.本人 你好"]:
        assert personal_message_body(text, owner) == text
    assert personal_message_body(" ＠小名☞测试.本人，@sam 你好", owner) == "@sam 你好"
    assert personal_message_body("@测试.本人 @测试.本人 你好", owner) == "@测试.本人 你好"
