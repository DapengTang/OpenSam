"""Explicit task selection from the verified owner's Feishu private conversations."""

import re

import yaml

from .config_loader import load_config


_RESUME = re.compile(
    r"^(?:请|帮我|请帮我)?(?:继续|接着|接续|回到|切换到|切到)"
    r"\s*(?:我(?:在|的)?)?飞书(?:的)?(?:(?:私信|私聊)(?:里|上|中)?|里|上|中)"
    r"(?:面)?(?:的)?\s*(?:刚才|之前)?(?:聊过|聊的|聊过的|说的|说过的)?"
    r"(?:的)?(?:那个|那项|那条)?\s*"
)


def resume_request(text):
    """Return the spoken task reference and any separate follow-up question."""
    match = _RESUME.match(text)
    if not match:
        return None
    parts = re.split(r"[，,。；;：:！？!?\n]", text[match.end():].strip(), maxsplit=1)
    reference = re.sub(r"任务[吧啊呀呢]?$", "", parts[0].strip()).strip(" 的「」“”")
    reference = re.sub(r"^(?:任务)?编号\s*(?=t-)", "", reference)
    return reference, (parts[1].strip() if len(parts) == 2 else "")


def owner_id(config):
    if config.independent_feishu_config is None:
        return config.feishu.owner_open_id
    if not config.source_path or not isinstance(config.independent_feishu_config, str):
        return ""
    try:
        receiver = load_config(config.source_path.parent / config.independent_feishu_config,
                               resolve_credentials=False)
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        return ""
    return receiver.feishu.owner_open_id


def candidates(db, owner, visibility, reference, scope):
    if not owner:
        return []
    # Both current identity and a verified private route in that identity's DM are required.
    # Only task metadata travels across the conversation boundary.
    rows = db.execute("""
        SELECT DISTINCT t.*, '' AS agent FROM conversations c
        JOIN sam_task_routes r ON r.cid=c.id AND r.actor=?
        JOIN sam_tasks t ON t.id=r.task
        LEFT JOIN sam_task_projects p ON p.task=t.id
        WHERE COALESCE(p.scope,'')=? AND c.platform='feishu' AND c.is_direct=1 AND json_extract(r.decision,'$.visibility')=?
        ORDER BY t.project_name,t.name,t.id
    """, (owner, scope, visibility))
    exact, partial = [], []
    query = "".join(reference.casefold().split())
    for row in rows:
        if re.fullmatch(r"t-[0-9a-f]{32}", query):
            if row["id"] == query:
                return [row]
            continue
        project = "".join(row["project_name"].casefold().split())
        name = "".join(row["name"].casefold().split())
        names = (name, f"{project}/{name}", f"{project}的{name}", f"{project}项目的{name}", f"{project}项目{name}")
        if query and (query in names or query + "任务" in names):
            exact.append(row)
        elif not query or query in name or query == project:
            partial.append(row)
    return exact or partial
