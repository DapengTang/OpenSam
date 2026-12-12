"""Read-only task history. A version can have several paid planning attempts."""

import hashlib
import json

from fastapi import HTTPException, Query

from .work_costs import _settings
from .work_ledger import current

PAGE = 30
TREE = """WITH RECURSIVE tree(id) AS (
 SELECT id FROM work_tasks WHERE workspace=:w AND project=:p AND id=:root
 UNION
 SELECT t.id FROM work_tasks t JOIN tree ON t.parent=tree.id
 WHERE :children AND t.workspace=:w AND t.project=:p
), fees AS (
 SELECT e.* FROM work_cost_entries e JOIN tree ON e.task=tree.id
 WHERE e.workspace=:w AND e.project=:p
) """

LABELS = {
    "create": "创建草稿",
    "assign": "调整执行者",
    "reviewer": "调整复核人",
    "ready": "准备执行",
    "pause": "暂停",
    "run": "派发执行",
    "inspect": "发起复核",
    "review": "收到结果，待验收",
    "inspected": "收到复核意见",
    "return": "退回草稿",
    "accept": "验收完成",
    "cancel": "取消任务",
    "split": "拆分任务",
    "plan": "生成方案",
    "plan_memory": "结合记忆生成方案",
    "approve_plan": "确认方案并创建草稿",
    "execute_plan": "授权执行方案",
    "discard_plan": "放弃方案",
    "verify": "人工核对回执",
    "reconcile": "结束等待",
    "apply_patch": "应用修改",
    "recovered": "从回执恢复",
    "share_plan": "分享方案",
    "hide_plan": "撤回方案分享",
    "share_reply": "分享汇总",
    "hide_reply": "撤回汇总分享",
    "share_result": "分享结果",
    "hide_result": "撤回结果分享",
    "check_passed": "自动检查通过",
    "check_rejected": "自动检查未通过",
    "unknown": "执行回执待核对",
    "inspect_unknown": "复核回执待核对",
    "failed": "执行失败",
    "rejected": "请求未确认",
    "interrupted": "处理中断",
}


ROUTES = {
    "plan": "SAM 规划",
    "plan_memory": "SAM 带记忆规划",
    "split": "SAM 拆分",
    "check": "SAM 自动检查",
    "run": "看板指定执行者",
    "inspect": "看板指定复核人",
    "parallel": "看板并行派单",
    "sequence_run": "按方案依赖派单",
    "sequence_parallel": "按方案并行派单",
    "remote": "飞书授权模板",
}
MEMORY = {
    "recorded": "只记录执行",
    "running": "执行中",
    "pending": "等待整理",
    "processing": "整理中",
    "extracted": "已提取候选",
    "duplicate": "重复已跳过",
    "skipped": "已跳过",
    "interrupted": "执行中断",
    "error": "整理失败，请核对记忆模型连接",
    "failed": "执行失败",
}


def origin(db, params):
    row = db.execute(
        """WITH RECURSIVE lineage(id,parent) AS (
        SELECT id,parent FROM work_tasks WHERE id=:root AND workspace=:w AND project=:p
        UNION SELECT t.id,t.parent FROM work_tasks t JOIN lineage l ON t.id=l.parent
        WHERE t.workspace=:w AND t.project=:p)
        SELECT r.owner,h.task FROM lineage l LEFT JOIN work_requests r ON r.task=l.id
        LEFT JOIN work_handoffs h ON h.task=l.id WHERE l.parent=''""",
        params,
    ).fetchone()
    if not row:
        return "来源未关联"
    if row["owner"]:
        return "钉钉私聊规划" if row["owner"].startswith("ding:") else "飞书私聊规划"
    return "飞书私聊交接" if row["task"] else "Mac 任务看板"


def advice(outcome, action):
    if outcome == "failed":
        if action == "split":
            return "未保存有效方案。请检查模型连接、任务约束与项目状态，再决定是否重新规划。"
        return "未取得可应用的修改提案。请查看任务回执，核对目标文件和差异。"
    return {
        "rejected": "派单未被接收。请核对当前项目、执行者和入口权限。",
        "unknown": "无法确认执行是否完成。先核对原会话和文件变化，避免重复派单。",
        "inspect_unknown": "缺少可确认的复核回执。请核对复核账号和原会话后再处理。",
        "interrupted": "处理过程已中断。请先核对回执和账单，再决定是否重试。",
        "check_failed": "未获得有效检查结论。请核对检查模型连接和任务状态。",
        "check_rejected": "结果未通过自动检查。请对照验收条件查看任务反馈。",
    }.get(outcome, "")


def read(db, scope, key, children, offset, stamp):
    params = {
        "w": scope[0],
        "p": scope[1],
        "root": key,
        "children": children,
        "offset": offset,
        "limit": PAGE + 1,
    }
    versions = db.execute(
        TREE
        + """SELECT t.id,t.version FROM work_tasks t
        JOIN tree ON t.id=tree.id ORDER BY t.id""",
        params,
    ).fetchall()
    if not versions:
        raise HTTPException(404, "当前项目中找不到这项任务。")
    policy = _settings(db, scope)
    token = hashlib.sha256(
        json.dumps(
            [scope, key, children, policy["version"], [tuple(r) for r in versions]]
        ).encode()
    ).hexdigest()
    if offset and token != stamp:
        raise HTTPException(409, "任务或费用已更新，请刷新执行记录。")
    totals = dict(
        db.execute(
            TREE
            + """SELECT count(*) attempts,
        coalesce(sum(calls),0) calls,
        coalesce(sum(CASE WHEN state='confirmed' THEN amount ELSE 0 END),0) confirmed,
        coalesce(sum(CASE WHEN state='estimated' THEN amount ELSE 0 END),0) estimated,
        coalesce(sum(CASE WHEN state IN ('pending','running') THEN amount ELSE 0 END),0) held,
        count(*) FILTER (WHERE state='unpriced') unpriced,
        count(*) FILTER (WHERE state='pending') pending
        FROM fees""",
            params,
        ).fetchone()
    )
    rows = db.execute(
        TREE
        + """ , timeline AS (
        SELECT h.at,h.task,h.version,h.action,h.agent,0 fee FROM work_transitions h
        JOIN tree ON h.task=tree.id
        UNION ALL
        SELECT started,task,version,action,agent,id FROM fees
        ) SELECT t.*,e.state,e.outcome,e.amount,e.calls,e.missing,e.input_tokens,e.cached_tokens,
        e.output_tokens,e.elapsed_ms,e.source,e.previous_amount,e.confirmed_at,x.route,r.status memory
        FROM timeline t LEFT JOIN work_cost_entries e ON e.id=t.fee AND t.fee>0
        LEFT JOIN work_attempt_trace x ON x.fee=e.id
        LEFT JOIN work_runs r ON r.id=x.execution AND r.workspace=:w AND r.project=:p
        ORDER BY t.at DESC,t.task,t.version DESC,t.fee DESC LIMIT :limit OFFSET :offset""",
        params,
    ).fetchall()
    events = []
    for r in rows[:PAGE]:
        item = {k: r[k] for k in ("task", "version", "at", "agent")}
        if r["fee"]:
            cost = dict(r)
            route = cost.pop("route")
            item["route"] = ROUTES.get(route, "派单方式未记录")
            item["memory"] = MEMORY.get(
                cost.pop("memory"),
                "未关联" if r["action"] != "split" and route != "remote" else "不适用",
            )
            cost["id"] = cost.pop("fee")
            cost["started"] = cost.pop("at")
            item.update(
                label="调用记录", hint=advice(r["outcome"], r["action"]), cost=cost
            )
        else:
            item.update(label=LABELS.get(r["action"], "任务状态更新"), hint="")
        events.append(item)
    return dict(
        **totals,
        origin=origin(db, params),
        currency=policy["currency"],
        stamp=token,
        events=events,
        older=len(rows) > PAGE,
        tasks=len(versions),
    )


def mount(app, store):
    @app.get("/work-board/trace")
    def trace(
        revision: int,
        task: str = Query(min_length=1, max_length=128),
        children: bool = True,
        offset: int = Query(0, ge=0, le=2147483647),
        stamp: str = "",
    ):
        with store.connect() as db:
            db.execute("BEGIN")
            return read(db, current(db, revision), task, children, offset, stamp)
