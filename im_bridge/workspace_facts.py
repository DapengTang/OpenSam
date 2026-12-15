"""Read-only project facts. Only the local owner can request README content."""

import re
from pathlib import Path

from .sam_policy import sensitive
from .workspace_access import WorkspaceAccessPolicy

INVENTORY = re.compile(
    r"^(?:(?:那你|麻烦|请|帮我|你|再|能否|看一下|看看|查一下|列出|列一下|告诉我|现在|我们|的|当前|这个|在|一下|把)\s*)*"
    r"(?:工作空间|项目空间|工作区|项目目录|项目库|仓库|整个项目|项目)(?:里|下|内|中|面|的|目前|现在|都|维护|包含|管理|了|一共|有|着|\s)*"
    r"(?:哪些项目|什么项目|多少个?项目|项目清单|项目列表|什么|哪些仓库|什么子项目)[？?。！!呢啊\s]*$"
)


def inventory(text):
    return (
        len(text) <= 90
        and any(
            word in text
            for word in ("工作区", "工作空间", "项目目录", "项目空间", "项目库")
        )
        and bool(INVENTORY.fullmatch(text.strip()))
    )


def inventory_reply(routes, msg):
    """Only enumerate the admitted directory. Never climb from a child to siblings."""
    from .deepseek_provider import LoopError
    from .entry_permissions import entry_for
    from .project_workspace import (
        canonical_directory,
        choice_for_entry,
        discover,
        entries,
        visible,
    )

    snapshot = msg.workspace_snapshot
    if not snapshot or not snapshot.path:
        return "还没有选定项目目录。请在 OpenSam 的「项目工作区」选择目录，再查询项目清单。"
    root = snapshot.path
    try:
        if canonical_directory(root) != root:
            raise ValueError
    except (ValueError, OSError):
        raise LoopError("当前项目目录无法读取，请在「项目工作区」重新选择。") from None
    with routes.store.connect() as db:
        rows = entries(db)
    current = rows.get(root)
    if not current or not visible(current, rows):
        raise LoopError("当前项目不可用，请重新选择工作空间。")
    policy = WorkspaceAccessPolicy(project=Path(root))
    candidates = [
        p for p, e in rows.items() if e.root == root and p != root and visible(e, rows)
    ]
    registered = [p for p in candidates if policy.allows(p)]
    found = discover(rows, root, allowed=policy.allows)
    if choice_for_entry(routes.store, entry_for(msg)) != snapshot:
        raise LoopError("查询期间项目发生变化，请重新查询。")
    lines = [
        f"当前目录 {Path(root).name}，已登记 {len(registered)} 个子项目，另发现 {len(found['paths'])} 个 Git 仓库。"
    ]
    for title, paths in (("已登记", registered), ("发现的仓库", found["paths"])):
        if paths:
            lines.append(title)
            lines.extend(
                "• " + str(Path(path).relative_to(root)).replace("\n", " ")
                for path in paths
            )
    if found["partial"] or len(registered) < len(candidates):
        lines.append("部分目录未扫描，清单可能不完整。")
    lines.append(
        "按项目登记和 Git 标记统计，普通目录和文档条目未计入，不表示正在开发的项目数。"
    )
    result = "\n".join(lines)
    if sensitive(result):
        raise LoopError("项目目录名含私有配置，无法展示。")
    return result


def project_readme(routes, msg):
    """Only a bounded regular file under the active desktop project, never a model path."""
    import os
    import stat

    from .entry_permissions import entry_for
    from .project_workspace import canonical_directory, choice_for_entry

    snapshot = msg.workspace_snapshot
    if (
        entry_for(msg) != "desktop"
        or choice_for_entry(routes.store, "desktop") != snapshot
    ):
        return ""
    try:
        if canonical_directory(snapshot.path) != snapshot.path:
            return ""
        root = Path(snapshot.path)
        if not WorkspaceAccessPolicy(project=root).allows("README.md"):
            return ""
        fd = os.open(snapshot.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            file = os.open(
                "README.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
            )
            try:
                if not stat.S_ISREG(os.fstat(file).st_mode):
                    return ""
                data = os.read(file, 12000).decode("utf-8", errors="ignore")
            finally:
                os.close(file)
        finally:
            os.close(fd)
    except (ValueError, OSError):
        return ""
    if sensitive(data) or choice_for_entry(routes.store, "desktop") != snapshot:
        return ""
    return data.strip()
