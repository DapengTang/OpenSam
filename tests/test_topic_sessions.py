from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from im_bridge.config_loader import Config, SessionConfig, load_config
from im_bridge.desktop_store import DesktopStore
from im_bridge.deepseek_provider import LoopError
from im_bridge.message_router import IncomingMessage
from im_bridge.task_routing import TaskRouter
from im_bridge.topic_sessions import TopicSessions


@pytest.mark.parametrize(("profile", "expected"), [
    ("type: codex", (True, True)),
    ("type: codex, topic_routing: false", (True, False)),
    ("type: codex, loop_enabled: false", (False, False)),
    ("type: http", (False, False)),
])
def test_loaded_profile_defaults_and_explicit_optout(tmp_path, profile, expected):
    config = tmp_path / "config.yaml"
    config.write_text("agent: {" + profile + "}\n")
    agent = load_config(config, resolve_credentials=False).agent
    assert (agent.loop_enabled, agent.topic_routing) == expected


@pytest.fixture
def system(tmp_path):
    cfg = Config(
        session=SessionConfig(enabled=True, db_path=str(tmp_path / "sessions.db"))
    )
    cfg.agent.topic_routing = True
    store = DesktopStore(cfg)
    TaskRouter(store)
    return TopicSessions(store)


def message(text, key="one", **extra):
    return IncomingMessage(
        "feishu",
        text,
        "text",
        "chat",
        "owner",
        platform_msg_id=key,
        is_direct=True,
        **extra,
    )


def admit(router, text, key, **extra):
    msg = message(text, key, **extra)
    cid, source, _ = router.store.receive(msg)
    msg.topic_decision = router.resolve(msg, cid, source, text, "", None)
    return msg, cid, source


def done(router, msg, cid, source, agent, answer):
    router.reserve(msg, cid, source, agent)
    with router.executing(msg, cid, source, agent):
        router.finish(msg, cid, source, agent, answer)


def test_quote_changes_target_without_changing_source_evidence(system):
    a, cid, ka = admit(system, "数据库扩容风险", "a")
    done(system, a, cid, ka, "codex", "一、读。二、写。")
    b, _, kb = admit(system, "单独看看上线计划", "b")
    done(system, b, cid, kb, "codex", "分批发布")
    c = message("@codex 用这份风险清单更新上线计划", "c", reply_to_msg_id="a")
    _, kc, _ = system.store.receive(c)
    classifier = Mock()
    classifier.json_reply.return_value = {"choice": 1}
    dec = system.resolve(c, cid, kc, c.text, "", classifier)
    assert dec.topic == b.topic_decision.topic and "二、写" in dec.evidence
    independent = replace(c, text="@writer 独立评估设计")
    assert not system.resolve(
        independent, cid, kc, independent.text, "", classifier
    ).evidence


def test_wait_for_result_and_reset_without_replaying(system):
    a, cid, ka = admit(system, "计算容量", "a")
    system.reserve(a, cid, ka, "codex")
    b, _, kb = admit(system, "等这版出来，再展开第二条", "b")
    assert b.topic_decision.dependency == ka
    system.reserve(b, cid, kb, "codex")

    def follow():
        with system.executing(b, cid, kb, "codex"):
            assert "二、余量" in b.topic_decision.evidence
            system.finish(b, cid, kb, "codex", "详细说明")

    with ThreadPoolExecutor() as pool:
        future = pool.submit(follow)
        with system.executing(a, cid, ka, "codex"):
            system.finish(a, cid, ka, "codex", "一、容量。二、余量。")
        future.result(3)
    pref = a.topic_decision.topic[:12]
    assert "干净" in system.command(a, cid, "/topic isolate " + pref, True)
    with pytest.raises(LoopError):
        system.assert_current(ka)
    c, _, _ = admit(system, "把第二条展开", "c", reply_to_msg_id="a")
    assert c.topic_decision.notice and not c.topic_decision.evidence


def test_only_named_owner_document_and_original_turn_can_read_excerpt(system):
    a, _, key = admit(system, "分享给文档 doc1234：预算为十万元", "grant")
    receipt = system.release_excerpt(a, key, a.text, True)
    code = receipt.split("带入分享 ")[1][:16]
    ask = "带入分享 " + code
    c = replace(a, platform="feishu-comment", chat_id="comment:doc1234:thread2")
    for msg, owner in [
        (replace(c, sender_id="guest"), False),
        (replace(c, chat_id="comment:doc4567:thread2"), True),
    ]:
        with pytest.raises(LoopError):
            system.excerpt(msg, "s", ask, owner)
    assert "十万元" in system.excerpt(c, "s", ask, True)
    with pytest.raises(LoopError):
        system.excerpt(c, "another", ask, True)


def test_old_comment_messages_are_preserved_outside_chat_lists(tmp_path):
    cfg = Config(
        session=SessionConfig(enabled=True, db_path=str(tmp_path / "session.db"))
    )
    store = DesktopStore(cfg)
    ids = []
    for n in ("a", "b"):
        msg = replace(
            message("老评论", n), chat_id="comment:doc123:" + n, is_direct=False
        )
        ids.append(store.receive(msg)[1])
    cfg.agent.topic_routing = True
    store = DesktopStore(cfg)
    rows = store.conversation_page()["items"]
    assert rows == []
    with store.connect() as db:
        assert [r[0] for r in db.execute("SELECT message_key FROM chat_messages ORDER BY id")] == ids


def test_unmentioned_agent_selected_from_allowed_roles(system):
    from types import SimpleNamespace

    msg = message("审查这段实现", "new")
    cid, key, _ = system.store.receive(msg)
    classifier = Mock()
    agent = SimpleNamespace(id="codex", name="Codex", responsibility="代码审查")
    classifier.json_reply.return_value = {"choice": 0, "agent": "codex"}
    assert system.resolve(msg, cid, key, msg.text, "", classifier, [agent]).agent == "codex"
    classifier.json_reply.return_value = {"choice": 0, "agent": "unknown"}
    assert not system.resolve(msg, cid, key, msg.text, "", classifier, [agent]).agent


def test_continue_asks_when_two_topics_are_in_flight(system):
    for key, prompt in [("a", "数据库风险"), ("b", "单独看看发布步骤")]:
        msg, cid, source = admit(system, prompt, key)
        system.reserve(msg, cid, source, "codex")
    query, _, _ = admit(system, "继续", "c")
    assert "数据库风险" in query.topic_decision.notice
    assert "发布步骤" in query.topic_decision.notice


def test_explicit_new_topic_can_have_the_same_title(system):
    one, cid, key = admit(system, "单独看看上线计划", "first")
    done(system, one, cid, key, "codex", "原方案")
    two, _, _ = admit(system, "单独看看上线计划", "second")
    assert two.topic_decision.topic != one.topic_decision.topic
    assert not two.topic_decision.evidence


def test_restart_holds_interrupted_turn_for_review(system):
    a, cid, key = admit(system, "计算容量", "lost")
    system.reserve(a, cid, key, "codex")
    with system.store.connect() as db:
        db.execute("UPDATE topic_job_owners SET pid=-1, started='gone' WHERE source=?", (key,))
    with patch("im_bridge.channel_status.process_started", side_effect=lambda pid: "" if pid == -1 else "live"):
        TopicSessions(system.store)
    with system.store.connect() as db:
        assert db.execute("SELECT state FROM topic_jobs WHERE source=?", (key,)).fetchone()[0] == "review"
    with pytest.raises(LoopError):
        with system.executing(a, cid, key, "codex"):
            pytest.fail("uncertain work was replayed")


def test_project_switch_scopes_topics_commands_and_excerpts(system):
    from im_bridge.project_workspace import WorkspaceChoice

    a = WorkspaceChoice(path="/example/A", revision=1)
    b = WorkspaceChoice(path="/example/B", revision=2)
    first, cid, key = admit(system, "项目安排", "one", workspace_snapshot=a)
    done(system, first, cid, key, "codex", "仅 A 可见")
    other, _, _ = admit(system, "继续", "two", workspace_snapshot=b)
    assert other.topic_decision.notice and not other.topic_decision.evidence
    assert "项目安排" not in system.command(other, cid, "/topic list", True)
    scoped, _, _ = admit(system, "项目安排", "three", workspace_snapshot=b)
    assert first.topic_decision.topic != scoped.topic_decision.topic
    back, _, _ = admit(system, "继续", "four", workspace_snapshot=a.model_copy(update={"revision": 3}))
    assert "仅 A 可见" in back.topic_decision.evidence
    assert "项目安排" in system.command(back, cid, "/topic list", True)
