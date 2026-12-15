"""Stable workspace and project identities. Directory selection grants no file permissions."""

import os
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException


@dataclass(frozen=True)
class Entry:
    path: str
    root: str
    workspace_id: str
    project_id: str
    archived: bool

    @property
    def is_root(self):
        return self.path == self.root


def entries(db):
    return {path: Entry(path, root, workspace, project, bool(archived))
            for path, root, workspace, project, archived in db.execute(
                "SELECT path,root,workspace_id,project_id,archived FROM cybersam_catalog ORDER BY root,path"
            )}


def visible(entry, rows):
    return not entry.archived and not rows[entry.root].archived


def nearest(rows, path):
    """Check path components, never string prefixes. Archived matches stop inherited access."""
    folder = Path(path)
    if not folder.is_absolute() or ".." in folder.parts:
        return None
    for parent in (folder, *folder.parents):
        if str(parent) in rows:
            return rows[str(parent)]
    return None


def read_scope(db, path):
    """For use with an already canonical path in an admission transaction."""
    if not path:
        return "", ""
    rows = entries(db)
    item = nearest(rows, path)
    if item and visible(item, rows):
        return item.workspace_id, item.project_id
    return "", ""


def register(db, rows, path, root=None):
    workspace = rows[root].workspace_id if root else uuid4().hex
    db.execute("INSERT INTO cybersam_catalog VALUES (?,?,?,?,0)", (path, root or path, workspace, uuid4().hex))


def install_catalog(db):
    """Idempotently retain the old selected directory, even when temporarily offline."""
    db.execute("""CREATE TABLE IF NOT EXISTS cybersam_catalog(
        path TEXT PRIMARY KEY, root TEXT NOT NULL, workspace_id TEXT NOT NULL,
        project_id TEXT UNIQUE NOT NULL, archived INTEGER NOT NULL CHECK (archived IN (0,1)))""")
    db.execute("""CREATE TABLE IF NOT EXISTS cybersam_mcp_access(
        workspace TEXT NOT NULL, project TEXT NOT NULL, enabled INTEGER NOT NULL, version INTEGER NOT NULL,
        PRIMARY KEY(workspace,project))""")
    db.execute("""CREATE TABLE IF NOT EXISTS cybersam_entry_bindings(
        entry TEXT PRIMARY KEY CHECK(entry IN ('feishu_dm','dingtalk_dm')),
        path TEXT NOT NULL, revision INTEGER NOT NULL UNIQUE, suspended INTEGER NOT NULL)""")
    # One INSERT prevents concurrent desktop/receiver starts racing the legacy import.
    db.execute("""INSERT OR IGNORE INTO cybersam_catalog
                  SELECT path,path,lower(hex(randomblob(16))),lower(hex(randomblob(16))),0
                  FROM cybersam_project_workspace WHERE id=1 AND path<>''""")

    # Remember the original selection before the user can switch. Legacy task IDs
    # and project names belong to that one scope, even if TaskRouter starts later.
    db.execute("""CREATE TABLE IF NOT EXISTS cybersam_initial_project(
        id INTEGER PRIMARY KEY CHECK(id=1), project TEXT NOT NULL)""")
    db.execute("""INSERT OR IGNORE INTO cybersam_initial_project VALUES (1, COALESCE((
        SELECT c.project_id FROM cybersam_catalog c JOIN cybersam_project_workspace w ON w.path=c.path
        WHERE w.id=1),''))""")


def snapshot(db, selected):
    rows = entries(db)
    return {"selection": selected.model_dump(), "items": [asdict(item) for item in rows.values()]}


def change(db, selected, operation, path, root=""):
    """Called under BEGIN IMMEDIATE. Advance the legacy revision on catalog edits too."""
    rows = entries(db)
    current = selected.path
    entry = rows.get(path)
    if operation in {"archive", "restore"}:
        if not entry:
            raise HTTPException(404, "未找到要管理的目录，请刷新列表。")
        archived = operation == "archive"
        if entry.archived == archived:
            return selected
        db.execute("UPDATE cybersam_catalog SET archived=? WHERE path=?", (archived, path))
        if archived:
            db.execute("""UPDATE cybersam_entry_bindings SET suspended=1 WHERE path IN (
                SELECT path FROM cybersam_catalog WHERE workspace_id=? AND (? OR project_id=?))""",
                       (entry.workspace_id, entry.is_root, entry.project_id))
            db.execute("""UPDATE cybersam_mcp_access SET enabled=0,version=version+1
                       WHERE workspace=? AND (? OR project=?)""",
                       (entry.workspace_id, entry.is_root, entry.project_id))
        if archived and (path == current or (entry.is_root and current and rows[current].root == path)):
            current = ""
    else:
        if entry and not visible(entry, rows):
            raise HTTPException(409, "此目录或所属工作空间已归档，请先恢复。")
        if operation == "project":
            owner = rows.get(root)
            if not owner or not owner.is_root or owner.archived or path == root or Path(root) not in Path(path).parents:
                raise HTTPException(422, "请选择当前工作空间内的子目录。符号链接指向空间外时无法添加。")
            match = nearest(rows, path)
            if not match or match.root != root or not visible(match, rows):
                raise HTTPException(409, "该目录属于其他工作空间或已归档。")
        elif operation == "workspace":
            if entry and not entry.is_root:
                raise HTTPException(409, "该目录已登记为子项目，请从所属工作空间中切换。")
            if not entry and any(Path(path) in Path(item.path).parents and
                                 not item.is_root and Path(path) not in Path(item.root).parents
                                 for item in rows.values()):
                raise HTTPException(409, "此目录包含其他工作空间已登记的项目，请选择已有工作空间。")
        elif operation == "switch" and not entry:
            raise HTTPException(404, "目录未登记，请刷新后选择。")
        elif operation == "legacy" and path:
            match = nearest(rows, path)
            if match and not visible(match, rows):
                raise HTTPException(409, "目录所属项目已归档，请先恢复。")
            root = match.root if match else ""
        if path and not entry:
            register(db, rows, path, root if operation in {"project", "legacy"} else "")
        if current == path:
            return selected
        current = path

    revision = selected.revision + 1
    db.execute("INSERT OR REPLACE INTO cybersam_project_workspace VALUES (1,?,?)", (current, revision))
    return selected.model_copy(update={"path": current, "revision": revision})


def discover(rows, root, *, allowed=None):
    """Bounded, user-initiated directory scan. Never invoke git or descend into symlinks."""
    ignored = {"node_modules", "vendor", "dist", "build", "__pycache__", "target", "venv", "Pods"}
    candidates, pending = [], deque([Path(root)])
    remaining = 8000
    partial = False
    while pending:
        folder = pending.popleft()
        try:
            if folder.resolve(strict=True) != folder:
                continue
            with os.scandir(folder) as children:
                for child in children:
                    remaining -= 1
                    if remaining <= 0 or len(candidates) >= 60:
                        return {"paths": sorted(candidates), "partial": True}
                    if child.name.startswith(".") or child.name in ignored or not child.is_dir(follow_symlinks=False):
                        continue
                    path = Path(child.path)
                    if allowed is not None and not allowed(str(path)):
                        partial = True
                        continue
                    entry = rows.get(str(path))
                    if entry and (entry.root != root or entry.archived):
                        continue
                    marker = path / ".git"
                    if not entry and not marker.is_symlink() and (marker.is_file() or marker.is_dir()):
                        candidates.append(str(path))
                    if len(path.relative_to(root).parts) < 6:
                        pending.append(path)
                    else:
                        partial = True
        except (OSError, RuntimeError):
            partial = True
    return {"paths": sorted(candidates), "partial": partial}
