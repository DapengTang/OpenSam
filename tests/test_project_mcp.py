import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from im_bridge.config_loader import Config, SessionConfig
from im_bridge.desktop_server import create_app
from im_bridge.desktop_store import DesktopStore
from im_bridge.project_mcp import ProjectTools


@pytest.fixture
def prepared(tmp_path):
    project = tmp_path / "示例 项目"
    project.mkdir()
    config = Config(session=SessionConfig(enabled=True, db_path=str(tmp_path / "sessions.db")))
    client = TestClient(create_app(config, "config", str(tmp_path), "fixture-token", desktop_agent_routing=True))
    assert client.get("/project-mcp?revision=0").status_code == 401
    client.headers["X-Desktop-Token"] = "fixture-token"
    client.put("/project-workspace", json={"revision": 0, "path": str(project)}).raise_for_status()
    return client, DesktopStore(config), project


def access(client, revision=1, version=0, enabled=True):
    return client.post("/project-mcp", json={"revision": revision, "version": version, "enabled": enabled})


def test_disabled_exact_binding_archive_and_revoke(prepared):
    client, store, path = prepared
    assert not client.get("/project-mcp?revision=1").json()["enabled"]
    with pytest.raises(PermissionError):
        ProjectTools(store.path, str(path))
    access(client).raise_for_status()
    assert access(client).status_code == 409
    tools = ProjectTools(store.path, str(path))
    child = path / "child"
    child.mkdir()
    with pytest.raises(ValueError):
        ProjectTools(store.path, str(child))
    with pytest.raises(ValueError):
        tools.memory_submit("api_key=blocked")
    note = tools.memory_submit("已处理工单")
    assert not tools.memory_search()
    client.post("/work-ledger", json={"action": "approve", "id": note["id"], "revision": 1,
                                      "version": 1}).raise_for_status()
    assert tools.memory_search("工单")[0]["body"] == "已处理工单"
    client.put("/project-workspace", json={"revision": 1, "path": str(child)}).raise_for_status()
    assert access(client).status_code == 409
    access(client, revision=2).raise_for_status()
    other = ProjectTools(store.path, str(child))
    assert other.memory_search() == []
    assert tools.memory_search()[0]["body"] == "已处理工单"
    access(client, revision=2, version=1, enabled=False).raise_for_status()
    with pytest.raises(PermissionError):
        other.memory_submit("拒绝")
    client.post("/workspaces/mutate", json={"operation": "archive", "path": str(path), "revision": 2}).raise_for_status()
    with pytest.raises(ValueError):
        tools.memory_search()
    client.post("/workspaces/mutate", json={"operation": "restore", "path": str(path), "revision": 3}).raise_for_status()
    with pytest.raises(PermissionError):
        tools.memory_search()


def test_stdio_handshake_copy_config_and_candidate(prepared):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    client, _, path = prepared
    settings = access(client).json()
    params = next(iter(json.loads(settings["configuration"])["mcpServers"].values()))
    assert str(path) in settings["codex"]

    async def protocol():
        async with (stdio_client(StdioServerParameters(**params)) as (read, write),
                    ClientSession(read, write) as session):
            await session.initialize()
            assert {t.name for t in (await session.list_tools()).tools} == {
                "memory_search", "memory_submit", "project_context"}
            assert not (await session.call_tool("project_context", {})).isError
            result = await session.call_tool("memory_submit", {"text": "完成第一阶段"})
            assert not result.isError
            result = await session.call_tool("memory_search", {"query": "完成"})
            assert not result.isError and "完成第一阶段" not in str(result)
            access(client, version=1, enabled=False).raise_for_status()
            assert (await session.call_tool("memory_search", {})).isError

    asyncio.run(asyncio.wait_for(protocol(), timeout=20))
    assert client.get("/work-ledger").json()["notes"][0]["body"] == "完成第一阶段"
