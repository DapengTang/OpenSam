from pathlib import Path
import sqlite3
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from im_bridge.config_loader import Config, SessionConfig
from im_bridge.desktop_store import DesktopStore
from im_bridge.project_workspace import (
    active_scope,
    mount_project_workspace,
    scope_for_path,
)


@pytest.fixture
def store(tmp_path):
    return DesktopStore(Config(session=SessionConfig(enabled=True, db_path=str(tmp_path / "sessions.db"))))


@pytest.fixture
def client(store):
    app = FastAPI()
    mount_project_workspace(app, store, on_change=Mock())
    return TestClient(app)


def mutate(client, operation, path, root="", expected=200, revision=None):
    if revision is None:
        revision = client.get("/project-workspace").json()["revision"]
    response = client.post("/workspaces/mutate", json={
        "operation": operation, "path": str(path), "revision": revision, "root": str(root),
    })
    assert response.status_code == expected, response.text
    return response.json()


def test_idempotent_legacy_import_preserves_history(tmp_path):
    db_path = tmp_path / "desktop.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE cybersam_project_workspace (id INTEGER PRIMARY KEY,path TEXT,revision INTEGER)")
        db.execute("INSERT INTO cybersam_project_workspace VALUES(1,?,42)", (str(tmp_path),))
    config = Config(session=SessionConfig(enabled=True, db_path=str(tmp_path / "sessions.db")))
    store = DesktopStore(config)
    first = active_scope(store)
    assert all(first)
    with store.connect() as db:
        db.execute("INSERT INTO conversations VALUES ('old','desktop','','','保留',1,'',0)")
    assert active_scope(DesktopStore(config)) == first
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM cybersam_catalog").fetchone()[0] == 1
        assert db.execute("SELECT title FROM conversations").fetchone()[0] == "保留"
        assert db.execute("SELECT revision FROM cybersam_project_workspace").fetchone()[0] == 42


def test_nested_git_candidates_escape_archive_and_switch(tmp_path, store, client):
    root, other = tmp_path / "空间", tmp_path / "空间2"
    project = root / "developer"/ "child"
    nested = project / "src"
    nested.mkdir(parents=True)
    (project / ".git").touch()
    (other / ".git").mkdir(parents=True)
    link = root / "link"
    link.symlink_to(other, target_is_directory=True)
    assert active_scope(store) == ("", "")
    first = mutate(client, "workspace", root)
    owner, base = active_scope(store)
    assert first["selection"] == {"path": str(root), "revision": 1}
    assert scope_for_path(store, other) == ("", "")
    assert scope_for_path(store, link) == ("", "")
    assert client.get("/workspaces/discover?revision=1").json()["paths"] == [str(project)]
    for invalid in (other, root, link):
        mutate(client, "project", invalid, root, expected=422)
    mutate(client, "project", project, root)
    saved = active_scope(store)
    assert saved == scope_for_path(store, nested)
    assert saved[0] == owner and saved[1] != base
    assert client.get("/workspaces/discover?revision=1").status_code == 409
    mutate(client, "workspace", other, revision=1, expected=409)
    mutate(client, "workspace", other)
    assert active_scope(store)[0] != owner
    assert scope_for_path(store, nested) == saved
    mutate(client, "switch", project)
    assert active_scope(DesktopStore(store.config)) == saved
    assert client.get("/project-workspace").json() == {"path": str(project), "revision": 4}
    mutate(client, "archive", root)
    assert active_scope(store) == scope_for_path(store, nested) == ("", "")
    assert (project / ".git").exists()
    mutate(client, "switch", project, expected=409)
    mutate(client, "restore", root)
    mutate(client, "switch", project)
    assert active_scope(store) == saved
    mutate(client, "archive", project)
    assert scope_for_path(store, project) == ("", "")
    assert scope_for_path(store, root) == (owner, base)
    assert client.put("/project-workspace", json={"path": str(project), "revision": 8}).status_code == 409


def test_legacy_selector_nests_child_and_switch_refuses_retarget(tmp_path, store, client):
    folder = tmp_path / "child"
    folder.mkdir()
    mutate(client, "workspace", tmp_path)
    owner, project = active_scope(store)
    assert client.put("/project-workspace", json={"path": str(folder), "revision": 1}).status_code == 200
    assert active_scope(store)[0] == owner and active_scope(store)[1] != project
    mutate(client, "switch", tmp_path)
    folder.rmdir()
    folder.symlink_to(tmp_path, target_is_directory=True)
    mutate(client, "switch", folder, expected=422)
    assert scope_for_path(store, folder) == ("", "")
    assert active_scope(store) == (owner, project)


def test_separate_nested_workspace_blocks_parent_scope(store, client, tmp_path):
    folder = tmp_path / "other"
    child = folder / "child"
    child.mkdir(parents=True)
    mutate(client, "workspace", tmp_path)
    owner = active_scope(store)
    mutate(client, "workspace", folder)
    assert active_scope(store)[0] != owner[0]
    mutate(client, "project", child, tmp_path, expected=409)
    mutate(client, "archive", folder)
    assert scope_for_path(store, child) == ("", "")


def test_task_ids_focus_feishu_and_question_scope_follow_snapshot(store, client, tmp_path):
    from im_bridge.deepseek_provider import LoopError
    from im_bridge.message_router import IncomingMessage
    from im_bridge.project_workspace import workspace_choice
    from im_bridge.task_routing import TaskRouter

    store.config.feishu.owner_open_id = "owner"
    router = TaskRouter(store)
    with store.connect() as db:
        for channel in ("feishu", "desktop"):
            db.execute("INSERT INTO conversations VALUES (?,?, '', '', '', 1, '', 0)", (channel, channel))

    def send(event, text, channel="desktop", snapshot=None, reply=""):
        msg = IncomingMessage(channel, text, "text", channel, "owner", is_direct=True, reply_to_msg_id=reply,
                              workspace_snapshot=snapshot or workspace_choice(store))
        return router.select(msg, channel, channel + ":" + event, text, owner=True)

    mutate(client, "workspace", tmp_path)
    a = workspace_choice(store)
    first = send("a", "/task new A组 / 安排", "feishu")
    send("a2", "/task new B组 / 安排", "feishu")
    assert send("a3", "继续飞书私信的安排任务").question
    local = send("a4", "/task new 共享 / 迭代")
    child = tmp_path / "child"
    child.mkdir()
    mutate(client, "project", child, tmp_path)
    assert first.task not in send("b", "/task list", "feishu").notice
    assert not send("b1", "/task use " + first.task).task
    assert not send("b2", "/task use " + local.task).task
    assert not send("b3", "1").task
    assert "没有找到" in send("b4", "继续飞书私信的安排任务").notice
    assert not router.lookup("desktop", "owner", "desktop:a4")
    with pytest.raises(LoopError):
        send("a4", "/task new 共享 / 迭代")
    second = send("b5", "/task new 共享 / 迭代")
    assert second.project != local.project
    assert send("b6", "继续", reply="a4").question
    assert send("b7", "继续", snapshot=a).task == local.task
    send("b8", "/task cancel")
    mutate(client, "switch", tmp_path)
    assert send("a5", "继续").task == local.task
    assert send("a6", "1").task == first.task


def test_task_migration_keeps_legacy_selection_once(store, client, tmp_path):
    from im_bridge.message_router import IncomingMessage
    from im_bridge.task_routing import TaskRouter

    def send(event, text):
        msg = IncomingMessage("desktop", text, "text", "room", "local", is_direct=True)
        return tasks.select(msg, "room", event, text, owner=True)

    tasks = TaskRouter(store)
    legacy = send("old", "/task new 历史 / 方案")
    with store.connect() as db:
        # Simulate a pre-upgrade database with a selected directory and tasks.
        db.execute("DELETE FROM sam_task_projects")
        db.execute("DELETE FROM sam_task_route_projects")
        db.execute("DELETE FROM cybersam_initial_project")
        db.execute("INSERT INTO cybersam_project_workspace VALUES (1,?,7)", (str(tmp_path),))
    store = DesktopStore(store.config)
    tasks = TaskRouter(store)
    assert send("new", "继续").task == legacy.task
    client.put("/project-workspace", json={"path": "", "revision": 7}).raise_for_status()
    assert not send("clear", "继续").task
    store = DesktopStore(store.config)
    tasks = TaskRouter(store)
    mutate(client, "switch", tmp_path)
    assert send("old", "/task new 历史 / 方案").task == legacy.task


def test_entry_bindings_follow_desktop_until_pinned_and_revoke_tickets(store, client, tmp_path):
    from im_bridge.deepseek_provider import LoopError
    from im_bridge.message_router import IncomingMessage, MessageRouter, OutgoingMessage
    from im_bridge.project_workspace import choice_for_entry

    def update(entry, version=0, bind=True, status=200):
        revision = client.get("/project-workspace").json()["revision"]
        response = client.post("/workspace-entries", json={
            "entry": entry, "bind": bind, "version": version, "revision": revision,
        })
        assert response.status_code == status
        return response.json()

    a, b, c = [tmp_path / name for name in ("A", "B", "C")]
    for folder in (a, b, c):
        folder.mkdir()
    mutate(client, "workspace", a)
    assert choice_for_entry(store, "feishu_dm").revision == 1
    update("feishu_group", status=422)
    update("feishu_dm")
    update("feishu_dm", status=409)
    first = choice_for_entry(store, "feishu_dm")
    mutate(client, "workspace", b)
    update("dingtalk_dm")
    second = choice_for_entry(store, "dingtalk_dm")
    mutate(client, "workspace", c)
    assert Path(choice_for_entry(store, "feishu_dm").path) == a
    assert Path(choice_for_entry(store, "dingtalk_dm").path) == b
    assert choice_for_entry(store, "feishu_group").path == str(c)
    assert choice_for_entry(store, "feishu_dm") == first

    router = MessageRouter(store.config)
    try:
        router.agent_routing = Mock(loop=None)
        router.desktop_store.allows = Mock(return_value=True)
        router._recorded_process = Mock(return_value=OutgoingMessage(text="ok"))
        incoming = IncomingMessage("feishu", "check", "text", "private", "sender", is_direct=True)
        assert router.process(incoming).text == "ok"
        assert router._recorded_process.call_args.args[0].workspace_snapshot == first
        mutate(client, "archive", a)
        with pytest.raises(LoopError):
            choice_for_entry(store, "feishu_dm")
        assert router.process(incoming).status == "failed"
        router.desktop_store.allows.return_value = False
        assert not router.process(incoming).text
        router._recorded_process.assert_called_once()
        mutate(client, "restore", a)
        assert client.get("/workspace-entries").json()[0]["suspended"]
        update("feishu_dm", first.revision, bind=False)
        assert choice_for_entry(store, "feishu_dm").path == str(c)
        b.rmdir()
        with pytest.raises(LoopError):
            choice_for_entry(store, "dingtalk_dm")
        update("dingtalk_dm", second.revision, bind=False)
        b.mkdir()
        assert choice_for_entry(store, "dingtalk_dm").path == str(c)
    finally:
        router.registry.close()
