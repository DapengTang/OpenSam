from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from im_bridge.config_loader import Config, SessionConfig
from im_bridge.desktop_agents import DesktopAgents
from im_bridge.desktop_server import create_app
from im_bridge.desktop_store import DesktopStore
from im_bridge.message_router import IncomingMessage, OutgoingMessage
from im_bridge.project_workspace import execution_choice, workspace_choice


@pytest.fixture
def env(tmp_path):
    cfg = Config(
        session=SessionConfig(enabled=True, db_path=str(tmp_path / "sessions.db"))
    )
    cfg.codex.cli_working_dir = str(tmp_path)
    app = create_app(
        cfg, "unused", str(tmp_path), "fixture", desktop_agent_routing=True
    )
    store = DesktopStore(cfg)
    with TestClient(app, headers={"X-Desktop-Token": "fixture"}) as client:

        def choose(name):
            directory = tmp_path / name
            directory.mkdir(exist_ok=True)
            client.put(
                "/project-workspace",
                json={
                    "revision": workspace_choice(store).revision,
                    "path": str(directory) if name else "",
                },
            ).raise_for_status()
            return workspace_choice(store)

        def turn(name, start=True):
            message = IncomingMessage(
                "feishu",
                name,
                "text",
                "common",
                "actor",
                is_direct=True,
                platform_msg_id=name,
                workspace_snapshot=workspace_choice(store),
            )
            cid, key, _ = store.receive(message)
            if start:
                rid = store.start_execution(
                    cid, key, selection=message.workspace_snapshot
                )
                store.step(
                    rid, "context", "search", "quoted", name + " quote", "completed"
                )
                store.finish_execution(rid, "completed")
            store.reply(cid, key, OutgoingMessage(text=name + " answer"), "sent")
            return cid, key

        yield client, store, choose, turn


def test_read_only_timeline_is_paged_by_project_and_turn(env):
    client, _, choose, turn = env
    turn("legacy", False)
    a = choose("a")
    turn("first")
    b = choose("b")
    turn("private")

    def page(choice, **kw):
        return client.post("/project-history", json={"revision": choice.revision, **kw})

    assert page(a).status_code == 409
    assert "private" in page(b).text and "first" not in page(b).text
    a = choose("a")
    turn("second")
    snapshot = page(a, limit=1).json()
    assert snapshot["has_more"]
    assert snapshot["items"][0]["question"] == "second"
    older = page(a, before=snapshot["items"][0]["id"], limit=1).json()
    assert not older["has_more"] and older["items"][0]["answer"] == "first answer"
    assert page(a, query="private").json()["items"] == []
    assert len(page(a, query="ANSWER").json()["items"]) == 2
    assert "legacy" not in page(a).text
    assert page(a, limit=0).status_code == 422
    assert page(a, project="b").status_code == 422
    assert (
        client.post(
            "/project-history",
            json={"revision": a.revision},
            headers={"X-Desktop-Token": "wrong"},
        ).status_code
        == 401
    )
    assert page(choose("")).status_code == 409


def test_shared_conversation_never_feeds_other_project_to_model(env):
    _, store, choose, turn = env
    turn("unassigned")
    a = choose("a")
    turn("alpha")
    b = choose("b")
    turn("bravo")
    choose("a")
    cid, key = turn("latest")
    choose("b")
    assert "alpha" in str(store.reception_history(cid, key))
    assert "bravo" not in str(store.reception_history(cid, key))
    agents = SimpleNamespace(store=store, loop=None)
    assert (
        DesktopAgents.previous_exchange(agents, cid, "actor", key, a)["question"]
        == "alpha"
    )
    assert (
        DesktopAgents.previous_exchange(agents, cid, "actor", key, b)["question"]
        == "bravo"
    )
    choose("")
    _, clear = turn("clear")
    assert "alpha" not in str(store.reception_history(cid, clear))


def test_restarting_interrupted_execution_does_not_reassign_legacy_turns(env):
    _, store, choose, turn = env
    cid, legacy = turn("legacy")
    a = choose("a")
    _, scoped = turn("alpha")
    choose("b")
    for key, path in [(legacy, ""), (scoped, a.path)]:
        with store.connect() as db:
            db.execute(
                "UPDATE executions SET state='interrupted' WHERE message_key=?", (key,)
            )
        store.start_execution(cid, key, resume=True)
        with store.connect() as db:
            assert execution_choice(db, key).path == path
