"""
审计日志查询 API

- GET 列表：分页 + 筛选（admin）
- GET actions / actors：枚举下拉选项（admin）
- POST export：导出 CSV（admin）
- POST record：前端埋点写入入口（任意已登录用户）
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import select, func, or_

from backend.core.config import settings
from backend.core.database import get_db
from backend.core.datetime_utils import get_current_time
from backend.models.audit_log import AuditLog
from backend.api.auth import get_current_user_required
from backend.services.audit_service import record_action


router = APIRouter(tags=["审计日志"])


def _require_admin(user_info: dict) -> None:
    if user_info.get("loginid") != settings.ADMIN_USER:
        raise HTTPException(status_code=403, detail="仅管理员可访问")


# ——— 入参 ———
class RecordRequest(BaseModel):
    """前端埋点写入入口"""
    action: str
    target_type: str | None = None
    target_id: str | None = None
    detail: dict[str, Any] | None = None


# ——— 序列化 ———
def _serialize(row: AuditLog) -> dict:
    return {
        "id": row.id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "actor_loginid": row.actor_loginid,
        "actor_name": row.actor_name,
        "actor_role": row.actor_role,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "target_label": row.target_label,
        "ip": row.ip,
        "user_agent": row.user_agent,
        "result": row.result,
        "detail": row.detail,
    }


# ——— 接口 ———
@router.get("/admin/audit-logs")
async def list_audit_logs(
    actor_loginid: str | None = None,
    action: str | None = None,
    target_type: str | None = None,
    keyword: str | None = None,
    start_time: str | None = None,  # ISO
    end_time: str | None = None,
    include_page_view: bool = Query(False, description="是否包含 page.view 类，默认 false"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user_info: dict = Depends(get_current_user_required),
):
    """审计日志列表（admin）"""
    _require_admin(user_info)
    db = await get_db().__anext__()

    stmt = select(AuditLog)
    count_stmt = select(func.count(AuditLog.id))

    # 默认隐藏 page.view 类噪音；但用户显式按 action 筛选时不隐藏，
    # 否则下拉里选了 page.view 却查不出任何结果。
    if not include_page_view and not action:
        stmt = stmt.where(AuditLog.action != "page.view")
        count_stmt = count_stmt.where(AuditLog.action != "page.view")

    if actor_loginid:
        stmt = stmt.where(AuditLog.actor_loginid == actor_loginid)
        count_stmt = count_stmt.where(AuditLog.actor_loginid == actor_loginid)

    if action:
        # action 由下拉框枚举，必须精确匹配：
        # 前缀匹配会让 auth.login 把 auth.login_fail 也带出来
        stmt = stmt.where(AuditLog.action == action)
        count_stmt = count_stmt.where(AuditLog.action == action)

    if target_type:
        stmt = stmt.where(AuditLog.target_type == target_type)
        count_stmt = count_stmt.where(AuditLog.target_type == target_type)

    if keyword:
        like_kw = f"%{keyword}%"
        kw_cond = or_(
            AuditLog.target_label.like(like_kw),
            AuditLog.actor_loginid.like(like_kw),
            AuditLog.actor_name.like(like_kw),
        )
        stmt = stmt.where(kw_cond)
        count_stmt = count_stmt.where(kw_cond)

    if start_time:
        try:
            dt = datetime.fromisoformat(start_time)
            stmt = stmt.where(AuditLog.created_at >= dt)
            count_stmt = count_stmt.where(AuditLog.created_at >= dt)
        except ValueError:
            pass

    if end_time:
        try:
            dt = datetime.fromisoformat(end_time)
            stmt = stmt.where(AuditLog.created_at <= dt)
            count_stmt = count_stmt.where(AuditLog.created_at <= dt)
        except ValueError:
            pass

    total = (await db.execute(count_stmt)).scalar() or 0

    offset = (page - 1) * page_size
    stmt = stmt.order_by(AuditLog.created_at.desc()).offset(offset).limit(page_size)
    rows = (await db.execute(stmt)).scalars().all()
    items = [_serialize(r) for r in rows]

    await db.close()
    return {"success": True, "items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/admin/audit-logs/actions")
async def list_actions(
    user_info: dict = Depends(get_current_user_required),
):
    """枚举所有出现过的 action（admin，下拉用）"""
    _require_admin(user_info)
    db = await get_db().__anext__()
    stmt = (
        select(AuditLog.action, func.count(AuditLog.id).label("cnt"))
        .group_by(AuditLog.action)
        .order_by(func.count(AuditLog.id).desc())
    )
    rows = (await db.execute(stmt)).all()
    await db.close()
    items = [{"action": r[0], "count": r[1]} for r in rows]
    return {"success": True, "items": items}


@router.get("/admin/audit-logs/actors")
async def list_actors(
    user_info: dict = Depends(get_current_user_required),
):
    """枚举所有出现过的操作人（admin，下拉用）

    按 loginid 去重：同一个人历史上可能有多个姓名/角色快照（改名、角色调整），
    若按 (loginid, name, role) 分组会返回重复的 loginid，
    Element Plus 的下拉会因 value 重复互相覆盖，导致输入关键词后过滤失效。
    这里取该 loginid 最近一次出现的姓名/角色作为展示值。
    """
    _require_admin(user_info)
    db = await get_db().__anext__()

    # 每个 loginid 只保留一行：总数 + 最近一次（优先非空姓名）的姓名/角色快照
    ranked = (
        select(
            AuditLog.actor_loginid.label("loginid"),
            AuditLog.actor_name.label("name"),
            AuditLog.actor_role.label("role"),
            func.count(AuditLog.id).over(partition_by=AuditLog.actor_loginid).label("cnt"),
            func.row_number().over(
                partition_by=AuditLog.actor_loginid,
                order_by=[
                    AuditLog.actor_name.is_(None),   # 非空姓名优先
                    AuditLog.created_at.desc(),
                    AuditLog.id.desc(),
                ],
            ).label("rn"),
        )
        .subquery()
    )
    stmt = (
        select(ranked.c.loginid, ranked.c.name, ranked.c.role, ranked.c.cnt)
        .where(ranked.c.rn == 1)
        .order_by(ranked.c.cnt.desc())
    )
    rows = (await db.execute(stmt)).all()
    await db.close()
    items = [
        {"loginid": r[0], "name": r[1], "role": r[2], "count": r[3]}
        for r in rows
    ]
    return {"success": True, "items": items}


@router.get("/admin/audit-logs/target-types")
async def list_target_types(
    include_page_view: bool = Query(False, description="是否包含 page.view 类，默认 false"),
    user_info: dict = Depends(get_current_user_required),
):
    """枚举所有出现过的 target_type（admin，下拉用）

    与列表页的 include_page_view 口径保持一致：开关关闭时剔除只由 page.view
    产生的类型，保证下拉里的每个选项都能查回结果。
    """
    _require_admin(user_info)
    db = await get_db().__anext__()
    stmt = (
        select(AuditLog.target_type, func.count(AuditLog.id).label("cnt"))
        .where(AuditLog.target_type.isnot(None))
        .group_by(AuditLog.target_type)
        .order_by(func.count(AuditLog.id).desc())
    )
    if not include_page_view:
        stmt = stmt.where(AuditLog.action != "page.view")
    rows = (await db.execute(stmt)).all()
    await db.close()
    items = [{"target_type": r[0], "count": r[1]} for r in rows if r[0]]
    return {"success": True, "items": items}


@router.get("/admin/audit-logs/export")
async def export_logs(
    actor_loginid: str | None = None,
    action: str | None = None,
    target_type: str | None = None,
    keyword: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    include_page_view: bool = False,
    http_request: Request = None,
    user_info: dict = Depends(get_current_user_required),
):
    """导出筛选结果为 CSV（admin）"""
    _require_admin(user_info)
    db = await get_db().__anext__()

    stmt = select(AuditLog)
    if not include_page_view and not action:
        stmt = stmt.where(AuditLog.action != "page.view")
    if actor_loginid:
        stmt = stmt.where(AuditLog.actor_loginid == actor_loginid)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if target_type:
        stmt = stmt.where(AuditLog.target_type == target_type)
    if keyword:
        like_kw = f"%{keyword}%"
        stmt = stmt.where(or_(
            AuditLog.target_label.like(like_kw),
            AuditLog.actor_loginid.like(like_kw),
            AuditLog.actor_name.like(like_kw),
        ))
    if start_time:
        try:
            dt = datetime.fromisoformat(start_time)
            stmt = stmt.where(AuditLog.created_at >= dt)
        except ValueError:
            pass
    if end_time:
        try:
            dt = datetime.fromisoformat(end_time)
            stmt = stmt.where(AuditLog.created_at <= dt)
        except ValueError:
            pass

    stmt = stmt.order_by(AuditLog.created_at.desc()).limit(10000)
    rows = (await db.execute(stmt)).scalars().all()
    await db.close()

    # 记录"导出行为"自身（用前端埋点绕过 5 分钟去重，避免与中间件冲突）
    await record_action(
        actor=user_info,
        action="audit_logs.export",
        target_type="audit_log",
        request=http_request,
        detail={
            "exported_count": len(rows),
            "filters": {
                "actor_loginid": actor_loginid,
                "action": action,
                "target_type": target_type,
                "keyword": keyword,
                "include_page_view": include_page_view,
            },
        },
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "id", "created_at", "actor_loginid", "actor_name", "actor_role",
        "action", "target_type", "target_id", "target_label",
        "ip", "user_agent", "result", "detail",
    ])
    for r in rows:
        writer.writerow([
            r.id,
            r.created_at.isoformat() if r.created_at else "",
            r.actor_loginid, r.actor_name or "", r.actor_role or "",
            r.action, r.target_type or "", r.target_id or "", r.target_label or "",
            r.ip or "", r.user_agent or "", r.result,
            json.dumps(r.detail, ensure_ascii=False) if r.detail else "",
        ])

    csv_bytes = buf.getvalue().encode("utf-8-sig")  # BOM 便于 Excel 打开
    filename = f"audit_logs_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/admin/audit-logs/record")
async def record_frontend_action(
    payload: RecordRequest,
    http_request: Request,
    user_info: dict = Depends(get_current_user_required),
):
    """前端埋点写入入口（任意已登录用户）。
    主要用于 page.view / Tab 切换 / 筛选按钮等纯 UI 操作。
    """
    await record_action(
        actor=user_info,
        action=payload.action,
        target_type=payload.target_type,
        target_id=payload.target_id,
        request=http_request,
        detail=payload.detail,
    )
    return {"success": True}