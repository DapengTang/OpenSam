"""Local, read-only history by admitted project. Never infer a project from a shared conversation."""

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .project_workspace import canonical_directory, read_choice
from .work_ledger import current


class ProjectHistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)
    before: int = Field(default=0, ge=0, le=2**63 - 1)
    query: str = Field(default="", max_length=200)
    limit: int = Field(default=20, ge=1, le=50)


def mount(app, store):
    @app.post("/project-history")
    def history(request: ProjectHistoryQuery):
        with store.connect() as db:
            db.execute("BEGIN")
            scope = current(db, request.revision)
            path = read_choice(db).path
            try:
                if canonical_directory(path) != path:
                    raise ValueError
            except ValueError:
                raise HTTPException(
                    409, "项目目录无法访问，请重新选择后再查询。"
                ) from None
            # A single IM timeline or desktop thread may contain turns for multiple projects.
            # Never expose its global title, attachment paths or other turns in this projection.
            text = request.query.strip()
            rows = db.execute(
                """SELECT u.id, u.created_at, c.platform, e.state,
                          u.text AS question, coalesce(a.text,'') AS answer,
                          coalesce(a.sender_name,'') AS agent
                   FROM work_runs r JOIN executions e ON e.id=r.id
                   JOIN chat_messages u ON u.conversation_id=e.conversation_id
                        AND u.message_key=e.message_key AND u.role='user'
                   JOIN conversations c ON c.id=e.conversation_id
                   LEFT JOIN chat_messages a ON a.conversation_id=u.conversation_id
                        AND a.message_key=e.message_key||':reply' AND a.role='assistant'
                   WHERE r.workspace=? AND r.project=? AND (?=0 OR u.id<?)
                     AND (?='' OR instr(lower(u.text),lower(?)) OR instr(lower(a.text),lower(?)))
                   ORDER BY u.id DESC LIMIT ?""",
                (
                    *scope,
                    request.before,
                    request.before,
                    text,
                    text,
                    text,
                    request.limit + 1,
                ),
            ).fetchall()
        return {
            "revision": request.revision,
            "items": [dict(r) for r in rows[: request.limit]],
            "has_more": len(rows) > request.limit,
        }
