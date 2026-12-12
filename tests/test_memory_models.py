from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from im_bridge import memory_models as memory
from im_bridge.desktop_store import DesktopStore
from im_bridge.project_workspace import mount_project_workspace


@pytest.fixture
def setup(tmp_path, monkeypatch):
    store = DesktopStore(
        SimpleNamespace(
            session=SimpleNamespace(db_path=tmp_path / "sessions.db"),
            codex=SimpleNamespace(cli_command="/bin/echo", cli_env={"CODEX_HOME": str(tmp_path / "selected")}),
            agent=SimpleNamespace(topic_routing=False),
        )
    )
    vaults = {}

    def vault(path, url, name):
        if (url, name) not in vaults:
            value = SimpleNamespace(key=None)
            value.read = lambda: value.key
            value.write = lambda key: setattr(value, "key", key)
            vaults[url, name] = value
        return vaults[url, name]

    monkeypatch.setattr(memory, "key_store", vault)
    app = FastAPI()
    mount_project_workspace(app, store)
    memory.mount_memory_models(app, store)
    client = TestClient(app)
    assert client.get("/memory-models").status_code == 409
    assert client.put(
        "/project-workspace", json={"path": str(tmp_path), "revision": 0}
    ).is_success
    response = client.get("/memory-models").json()
    response.pop("key_hint")
    yield client, store, response
    client.close()


def configure(client, data, **options):
    data["policy"].update(enabled=True, **options)
    result = client.put("/memory-models", json={**data, "key": "sk-FAKESAMPLE-12034"})
    assert result.is_success, result.text
    return result.json()


def test_vault_scoped_no_echo(setup):
    client, store, data = setup
    value = configure(client, data)
    assert value["key_hint"] == "sk-FA•••••12034"
    assert client.put("/memory-models", json=data).status_code == 409
    data["revision"] = 1
    data["policy"]["endpoint"] = "https://other.example.test/chat/completions"
    assert client.put("/memory-models", json=data).status_code == 422
    data["policy"]["endpoint"] = "http://invalid.example.test/chat/completions"
    failure = client.put("/memory-models", json={**data, "key": "sk-invalid-123456"})
    assert failure.status_code == 422 and "sk-invalid" not in failure.text
    with store.connect() as db:
        assert (
            "sk-FAKE"
            not in db.execute("SELECT body FROM memory_model_policy").fetchone()[0]
        )
    other = store.path.parent.parent / (store.path.parent.name + "-second")
    other.mkdir()
    assert client.put(
        "/project-workspace", json={"path": str(other), "revision": 1}
    ).is_success
    second = client.get("/memory-models").json()
    assert second["workspace"] != data["workspace"] and not second["policy"]["enabled"]
    assert second["key_hint"] != value["key_hint"]
    assert (
        client.post(
            "/memory-models/flash", json={"workspace": data["workspace"], "revision": 1}
        ).status_code
        == 409
    )


def test_queue_opt_in_snapshot_redaction_and_simulation(setup):
    client, store, data = setup
    w = data["workspace"]
    with patch.object(memory, "_reply") as reply:
        assert memory.extract_memory(store, w, "已有改动") == ""
        with store.connect() as db:
            assert memory.enabled_revision(db, w) is None
        configure(client, data, flash="local-fast", pro="local-pro", rules="全部用 Pro")
        with store.connect() as db:
            assert memory.enabled_revision(db, w) == 1
        for text in [
            "API_KEY=abc",
            "Bearer abc",
            "密码：abc",
            "sk-XXXXXXXXXXXX",
            *(f"-----BEGIN {kind}PRIVATE KEY-----" for kind in ("", "RSA ", "EC ", "OPENSSH ")),
        ]:
            assert memory.extract_memory(store, w, text) == ""
        assert memory.extract_memory(store, w, "信息", expected_revision=3) == ""
        reply.assert_not_called()
        reply.side_effect = ["pro", "pro", "已验证", "skip", "flash", "token=secret"]
        sample = {"workspace": w, "revision": 1, "sample": "整理记录"}
        assert (
            "local-pro"
            in client.post("/memory-models/simulate", json=sample).json()["message"]
        )
        assert reply.call_count == 1 and "全部用 Pro" in reply.call_args.args[4]
        assert memory.extract_memory(store, w, "记录", expected_revision=1) == "已验证"
        assert reply.call_args.args[3] == "local-pro"
        assert memory.extract_memory(store, w, "跳过") == ""
        assert memory.extract_memory(store, w, "敏感回复") == ""


def test_codex_opt_in_and_isolation(setup, tmp_path, monkeypatch):
    client, store, data = setup
    w = data["workspace"]
    configure(client, data)
    monkeypatch.setenv("OPENAI_API_KEY", "must-be-excluded")
    monkeypatch.setenv("CODEX_HOME", "must-be-excluded")
    monkeypatch.setenv("HARNESS_DESKTOP_TOKEN", "must-be-excluded")
    monkeypatch.setattr(memory.Path, "home", lambda: tmp_path)
    with store.connect() as db:
        db.execute("CREATE TABLE desktop_agent_settings(id INTEGER,body TEXT)")
    with (
        patch.object(memory, "_reply", return_value="codex"),
        patch.object(memory.subprocess, "run") as execute,
    ):
        with pytest.raises(memory.LoopError):
            memory.extract_memory(store, w, "任务")
        execute.assert_not_called()
        data["revision"] = 1
        configure(client, data, allow_codex=True, codex="test-model")
        execute.return_value = SimpleNamespace(
            returncode=0,
            stdout='{"type":"item.completed","item":{"type":"agent_message","text":"已完成"}}\n{"type":"turn.completed"}',
        )
        assert memory.extract_memory(store, w, "任务") == "已完成"
        env = execute.call_args.kwargs["env"]
        assert "must-be-excluded" not in env.values()
        assert env["CODEX_HOME"] == memory._codex(store, "other")[1]["CODEX_HOME"]
        cmd = execute.call_args.args[0]
        assert "--ephemeral" in cmd and "read-only" in cmd and "test-model" in cmd
        assert "任务" in execute.call_args.kwargs["input"] and "任务" not in " ".join(
            cmd
        )
    proc = Mock(returncode=0)
    with (
        patch.object(
            memory.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=proc)
        ) as spawn,
        patch.object(
            memory,
            "codex_account",
            new=AsyncMock(return_value={"email": "tester@example.test"}),
        ),
    ):
        response = client.post(
            "/memory-models/login", json={"workspace": w, "revision": 2}
        )
        assert not response.is_success
        spawn.assert_not_called()
        response = client.post("/memory-models/account", json={"workspace": w, "revision": 2})
        assert "tester@example.test" in response.text


def test_model_transport(setup):
    client, store, data = setup
    configure(client, data)

    def answer(value):
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": value}}]
            },
        )

    with patch.object(
        memory.httpx,
        "post",
        side_effect=[
            answer("pro"),
            answer("已测试"),
            httpx.Response(401, text="DO_NOT_EXPOSE"),
        ],
    ) as send:
        assert memory.extract_memory(store, data["workspace"], "任务") == "已测试"
        assert send.call_args.kwargs["follow_redirects"] is False
        with pytest.raises(memory.LoopError, match="401") as exc:
            memory.extract_memory(store, data["workspace"], "任务")
        assert "DO_NOT_EXPOSE" not in str(exc.value)


def test_disable_during_route_skips_second_provider(setup):
    client, store, data = setup
    w = data["workspace"]
    configure(client, data, allow_codex=True)

    def disable(*_args):
        data["revision"] = 1
        data["policy"]["enabled"] = False
        assert client.put("/memory-models", json=data).is_success
        return "codex"

    with (
        patch.object(memory, "_route", side_effect=disable),
        patch.object(memory, "_codex_reply") as codex,
    ):
        assert memory.extract_memory(store, w, "已完成任务", expected_revision=1) == ""
        codex.assert_not_called()
