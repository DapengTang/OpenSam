"""Local stdio tools bound to one explicitly enabled project, independent of UI selection."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

if __name__ == "__main__":
    # The generated launcher uses isolated mode. Never import code from the caller's cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from im_bridge import work_ledger
from im_bridge.project_workspace import canonical_directory, read_choice
from im_bridge.workspace_catalog import entries, visible


class AccessChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)
    version: int = Field(ge=0)
    enabled: bool


def _access(db, scope):
    return db.execute("SELECT enabled,version FROM cybersam_mcp_access WHERE workspace=? AND project=?",
                      scope).fetchone() or (False, 0)


def _scope(db, path):
    rows = entries(db)
    item = rows.get(path)
    if not item or not visible(item, rows):
        raise HTTPException(409, "请先切换到一个未归档的项目。")
    return item.workspace_id, item.project_id


def _validate(path):
    try:
        if canonical_directory(path) != path:
            raise ValueError
    except ValueError:
        raise HTTPException(409, "项目目录已移动或不可访问。请在工作区重新选择。") from None


def _settings(db, database, revision, change=None):
    choice = read_choice(db)
    if choice.revision != revision:
        raise HTTPException(409, "项目已切换，请刷新后重新操作。")
    scope = _scope(db, choice.path)
    enabled, version = _access(db, scope)
    if change:
        if version != change.version:
            raise HTTPException(409, "授权已在另一窗口变更，请刷新后重试。")
        if change.enabled:
            _validate(choice.path)
        enabled, version = change.enabled, version + 1
        db.execute("""INSERT INTO cybersam_mcp_access VALUES (?,?,?,?)
                   ON CONFLICT(workspace,project) DO UPDATE SET
                   enabled=excluded.enabled,version=excluded.version""", (*scope, enabled, version))
    codex = configuration = ""
    if enabled:
        name = "cybersam_" + scope[1][:12]
        command = sys.executable
        args = ["-I", "-B", str(Path(__file__).resolve()), "--database", str(database),
                "--project", choice.path]
        configuration = json.dumps({"mcpServers": {name: {"command": command, "args": args}}},
                                   ensure_ascii=False, indent=2)
        codex = (f"[mcp_servers.{name}]\ncommand = {json.dumps(command, ensure_ascii=False)}\n"
                 f"args = {json.dumps(args, ensure_ascii=False)}\n")
    return {"enabled": bool(enabled), "version": version, "codex": codex, "configuration": configuration}


def mount(app, store):
    @app.get("/project-mcp")
    def get_project_access(revision: int):
        with store.connect() as db:
            db.execute("BEGIN")
            return _settings(db, store.path, revision)

    @app.post("/project-mcp")
    def set_project_access(change: AccessChange):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return _settings(db, store.path, change.revision, change)


class ProjectTools:
    """All tools recheck identity and opt-in in the same transaction as the action."""

    def __init__(self, database, project):
        self.database = Path(database).resolve(strict=True).as_uri() + "?mode=rw"
        self.project = project
        with self.transaction() as (_, scope):
            self.scope = scope

    @contextmanager
    def transaction(self, *, write=False):
        try:
            _validate(self.project)
            with closing(sqlite3.connect(self.database, uri=True, timeout=4)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                scope = _scope(db, self.project)
                if scope != getattr(self, "scope", scope) or not _access(db, scope)[0]:
                    raise PermissionError("此项目未开启 MCP。请在 CyberSAM 项目工作区核对授权。")
                yield db, scope
        except HTTPException as error:
            raise ValueError(error.detail) from None
        except sqlite3.Error:
            raise RuntimeError("无法访问项目记忆库，请检查 CyberSAM 状态后重试。") from None

    def project_context(self) -> dict:
        """查看此连接绑定的项目名及范围标识。"""
        with self.transaction() as (_, scope):
            return {"name": Path(self.project).name, "workspace_id": scope[0], "project_id": scope[1]}

    def memory_search(self, query: str = "") -> list[dict]:
        """按关键词查找本项目已确认的记忆，最多返回最近十条。"""
        if len(query) > 256:
            raise ValueError("查询关键词不能超过 256 个字符。")
        with self.transaction() as (db, scope):
            return work_ledger.approved(db, scope, query)

    def memory_submit(self, text: str) -> dict:
        """提交本项目的进度或记忆候选。仅用户确认后才可检索，禁止提交凭据。"""
        if len(text) > 4000:
            raise ValueError("进度摘要不能超过 4000 个字符。")
        with self.transaction(write=True) as (db, scope):
            identity, duplicate, approved = work_ledger.submit(db, scope, text, "mcp:" + uuid4().hex)
            # Keep the same response for new and already-pending text. Do not
            # reveal the existence of a private candidate to a guessing client.
            if approved:
                return {"id": identity, "status": "已确认", "duplicate": duplicate}
            return {"id": identity, "status": "待确认"}


def main():
    from mcp.server.fastmcp import FastMCP

    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    try:
        tools = ProjectTools(args.database, args.project)
    except (PermissionError, OSError, ValueError, RuntimeError):
        parser.error("请检查项目目录和 CyberSAM 的 MCP 授权。")
    server = FastMCP("CyberSAM", log_level="WARNING")
    for tool in (tools.project_context, tools.memory_search, tools.memory_submit):
        server.add_tool(tool)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
