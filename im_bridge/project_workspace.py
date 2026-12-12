"""Local operator's project selection, shared by desktop and IM receivers."""

import os
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .deepseek_provider import LoopError
ENTRY_REVISION = 10**12
from .workspace_catalog import (
    change,
    discover,
    entries,
    install_catalog,
    read_scope,
    snapshot,
    visible,
)

__all__ = [
    "CatalogRequest", "WorkspaceChoice", "active_scope", "active_scope_from_db", "canonical_directory", "choice_for_entry", "entry_choice", "queued_revision",
    "execution_choice", "history_filter", "install_catalog", "mount_project_workspace", "read_choice", "read_scope", "scope_for_path", "workspace_choice",
]


class WorkspaceChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(max_length=4096)
    revision: int = Field(ge=0)


class CatalogRequest(WorkspaceChoice):
    operation: Literal["workspace", "project", "switch", "archive", "restore"]
    root: str = Field(default="", max_length=4096)


def canonical_directory(value):
    try:
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError
        path = path.resolve(strict=True)
        if not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise ValueError("请选择本机可读取的项目文件夹。") from None
    return str(path)


def read_choice(db):
    row = db.execute("SELECT path, revision FROM cybersam_project_workspace WHERE id=1").fetchone()
    return WorkspaceChoice(path=row[0], revision=row[1]) if row else WorkspaceChoice(path="", revision=0)


def execution_choice(db, key):
    """Unassigned legacy messages stay unassigned, even after a workspace is selected."""
    row = db.execute("""SELECT c.path,r.revision FROM executions e
        JOIN work_runs r ON r.id=e.id
        JOIN cybersam_catalog c ON c.workspace_id=r.workspace AND c.project_id=r.project
        WHERE e.message_key=?""", (key,)).fetchone()
    return WorkspaceChoice(path=row[0], revision=row[1]) if row else WorkspaceChoice(path="", revision=0)


def history_filter(db, choice, user_key="u.message_key"):
    """Scope an SQL history query. user_key is an internal SQL expression, never user input."""
    lookup = f"""SELECT 1 FROM executions scope_e JOIN work_runs scope_r ON scope_r.id=scope_e.id
                  WHERE scope_e.message_key={user_key}"""
    if not choice.path:
        return f"NOT EXISTS ({lookup})", ()
    scope = read_scope(db, choice.path)
    if not all(scope):
        return "0", ()
    return f"EXISTS ({lookup} AND scope_r.workspace=? AND scope_r.project=?)", scope


def active_scope_from_db(db):
    return read_scope(db, read_choice(db).path)


def active_scope(store):
    with store.connect() as db:
        db.execute("BEGIN")
        return active_scope_from_db(db)


def scope_for_path(store, path):
    try:
        # A captured directory that has become a symlink must never silently
        # select the other project's model, policy or memory.
        if canonical_directory(path) != str(path):
            return "", ""
    except ValueError:
        return "", ""
    with store.connect() as db:
        return read_scope(db, path)


def workspace_choice(store, *, for_execution=False):
    with store.connect() as db:
        choice = read_choice(db)
    if for_execution and choice.path:
        try:
            if canonical_directory(choice.path) != choice.path:
                raise ValueError
        except ValueError:
            raise LoopError("选定的项目工作区已移动或无法读取。请在 OpenSam 设置中重新选择。") from None
    return choice


DM_ENTRIES = ("feishu_dm", "dingtalk_dm")


class EntryChange(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    entry: Literal["feishu_dm", "dingtalk_dm"]
    bind: bool
    version: int = Field(ge=0)
    revision: int = Field(ge=0)


def _binding(db, entry):
    row = db.execute("SELECT path, revision, suspended FROM cybersam_entry_bindings WHERE entry=?",
                     (entry,)).fetchone()
    path, version, suspended = row or ("", 0, False)
    if path:
        rows = entries(db)
        try:
            suspended = (suspended or path not in rows or not visible(rows[path], rows)
                         or canonical_directory(path) != path)
        except ValueError:
            suspended = True
    return {"entry": entry, "path": path, "version": version, "suspended": bool(suspended)}


def choice_for_entry(store, entry):
    """Resolve the desktop selection or an explicit direct-message binding, never a client-supplied path."""
    with store.connect() as db:
        db.execute("BEGIN")
        return entry_choice(db, entry)


def entry_choice(db, entry):
    if entry in DM_ENTRIES:
        binding = _binding(db, entry)
        if binding["suspended"]:
            raise LoopError("私聊绑定的项目已归档、移动或无法读取。请在项目工作区重新绑定或解除绑定。")
        if binding["path"]:
            return WorkspaceChoice(path=binding["path"], revision=binding["version"])
    return read_choice(db)


def queued_revision(store, entry):
    """Capture only a comparison token at transport admission. Never trust an event-supplied path."""
    try:
        return choice_for_entry(store, entry).revision
    except LoopError:
        # A suspended binding must not become a valid request while it waits in the queue.
        return -1


def mount_project_workspace(app, store, on_change=None):
    from . import project_history, project_mcp
    project_mcp.mount(app, store)
    project_history.mount(app, store)

    @app.get("/workspace-entries")
    def get_entry_bindings():
        with store.connect() as db:
            db.execute("BEGIN")
            return [_binding(db, entry) for entry in DM_ENTRIES]

    @app.post("/workspace-entries")
    def save_entry_binding(edit: EntryChange):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            chosen = read_choice(db)
            current = _binding(db, edit.entry)
            if chosen.revision != edit.revision or current["version"] != edit.version:
                raise HTTPException(409, "入口绑定或当前项目已变更，请刷新后重试。")
            path = chosen.path if edit.bind else ""
            if edit.bind:
                rows = entries(db)
                try:
                    if not path or path not in rows or not visible(rows[path], rows) or canonical_directory(path) != path:
                        raise ValueError
                except ValueError:
                    raise HTTPException(422, "请先选择一个可访问的项目。") from None
            version = db.execute("SELECT COALESCE(MAX(revision),?) + 1 FROM cybersam_entry_bindings",
                                 (ENTRY_REVISION,)).fetchone()[0]
            db.execute("INSERT OR REPLACE INTO cybersam_entry_bindings VALUES(?,?,?,0)",
                       (edit.entry, path, version))
            return [_binding(db, entry) for entry in DM_ENTRIES]

    @app.get("/project-workspace")
    def get_workspace():
        return workspace_choice(store)

    def apply(choice, operation, root=""):
        path = choice.path
        if operation not in {"archive", "restore"} and (path or operation != "legacy"):
            try:
                directory = canonical_directory(path)
                if operation == "switch" and directory != path:
                    raise ValueError("目录指向已更改，请重新登记。")
                path = directory
            except ValueError as error:
                raise HTTPException(422, str(error)) from None
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            selected = read_choice(db)
            if choice.revision != selected.revision:
                raise HTTPException(409, "工作区已在另一窗口变更，请重新读取。")
            changed = change(db, selected, operation, path, root)
            result = changed if operation == "legacy" else snapshot(db, changed)
        if changed.revision != selected.revision and on_change:
            on_change()
        return result

    @app.put("/project-workspace")
    def set_workspace(choice: WorkspaceChoice):
        return apply(choice, "legacy")

    @app.get("/workspaces")
    def get_catalog():
        with store.connect() as db:
            db.execute("BEGIN")
            return snapshot(db, read_choice(db))

    @app.post("/workspaces/mutate")
    def mutate_catalog(choice: CatalogRequest):
        return apply(choice, choice.operation, choice.root)

    @app.get("/workspaces/discover")
    def discover_projects(revision: int):
        with store.connect() as db:
            db.execute("BEGIN")
            selection = read_choice(db)
            rows = entries(db)
        item = rows.get(selection.path)
        if selection.revision != revision or not item or not visible(item, rows):
            raise HTTPException(409, "请先选择工作空间，或刷新后重试。")
        try:
            if canonical_directory(item.root) != item.root:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "工作空间根目录已移动或无法读取。") from None
        return discover(rows, item.root)
