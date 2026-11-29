"""
Logs API
API لاگ‌ها
"""

import asyncio
import time

from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from api.auth import get_current_admin
from models.admin import Admin
from models.connection_log import ConnectionLog
from models.database import get_db
from services.logging_service import log_reader

router = APIRouter(prefix="/api/logs", tags=["Logs"])

# One dispatch table for every log type: the four single-type endpoints
# and the SSE stream previously repeated the same if/elif chain.
_LOG_READERS = {
    "panel": log_reader.read_panel_logs,
    "traffic": log_reader.read_traffic_logs,
    "connections": log_reader.read_connection_logs,
    "ocserv": log_reader.read_ocserv_logs,
}


def _read_logs(log_type: str, lines: int):
    """Read ``lines`` lines of ``log_type`` (unknown types read panel)."""
    reader = _LOG_READERS.get(log_type, log_reader.read_panel_logs)
    return reader(lines)


@router.get("/panel")
async def get_panel_logs(
    lines: int = Query(default=100, le=500),
    current_admin: Admin = Depends(get_current_admin)
):
    """لاگ‌های پنل"""
    return {
        "logs": _read_logs("panel", lines),
        "type": "panel"
    }


@router.get("/traffic")
async def get_traffic_logs(
    lines: int = Query(default=100, le=500),
    current_admin: Admin = Depends(get_current_admin)
):
    """لاگ‌های ترافیک"""
    return {
        "logs": _read_logs("traffic", lines),
        "type": "traffic"
    }


@router.get("/connections")
async def get_connection_logs(
    lines: int = Query(default=100, le=500),
    current_admin: Admin = Depends(get_current_admin)
):
    """لاگ‌های اتصالات"""
    return {
        "logs": _read_logs("connections", lines),
        "type": "connections"
    }


@router.get("/ocserv")
async def get_ocserv_logs(
    lines: int = Query(default=100, le=500),
    current_admin: Admin = Depends(get_current_admin)
):
    """لاگ‌های OCServ"""
    return {
        "logs": _read_logs("ocserv", lines),
        "type": "ocserv"
    }


@router.get("/all")
async def get_all_logs(
    lines: int = Query(default=50, le=200),
    current_admin: Admin = Depends(get_current_admin)
):
    """همه لاگ‌ها"""
    return {
        "panel": _read_logs("panel", lines),
        "traffic": _read_logs("traffic", lines),
        "connections": _read_logs("connections", lines),
        "ocserv": _read_logs("ocserv", lines)
    }


def _connection_log_response(log: ConnectionLog) -> dict:
    """One connection-log row in the shape logs.html renders."""
    return {
        "id": log.id,
        "username": log.username,
        "client_ip": log.client_ip,
        "vpn_ip": log.vpn_ip,
        "connected_at": log.connected_at.isoformat() if log.connected_at else None,
        "disconnected_at": log.disconnected_at.isoformat() if log.disconnected_at else None,
        "duration_seconds": log.duration_seconds if log.connected_at else 0,
        "traffic_in": log.traffic_in or 0,
        "traffic_out": log.traffic_out or 0,
    }


@router.get("")
async def list_connection_logs(
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50, ge=1, le=100),
    username: Optional[str] = Query(default=None),
    from_date: Optional[str] = Query(default=None),
    to_date: Optional[str] = Query(default=None),
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """لیست لاگ‌های اتصال با فیلتر و صفحه‌بندی (صفحه لاگ‌ها)"""
    query = select(ConnectionLog)

    if username:
        query = query.where(ConnectionLog.username.ilike(f"%{username}%"))

    if from_date:
        try:
            start = datetime.fromisoformat(from_date)
        except ValueError:
            start = None
        if start is not None:
            query = query.where(ConnectionLog.connected_at >= start)

    if to_date:
        try:
            end = datetime.fromisoformat(to_date)
        except ValueError:
            end = None
        if end is not None:
            query = query.where(ConnectionLog.connected_at <= end)

    count_result = await db.execute(
        select(func.count()).select_from(query.subquery())
    )
    total = count_result.scalar() or 0

    query = query.order_by(ConnectionLog.connected_at.desc())
    query = query.offset((page - 1) * per_page).limit(per_page)

    result = await db.execute(query)
    logs = result.scalars().all()

    return {
        "logs": [_connection_log_response(log) for log in logs],
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": (total + per_page - 1) // per_page
    }


@router.get("/stats")
async def get_log_stats(
    current_admin: Admin = Depends(get_current_admin)
):
    """آمار فایل‌های لاگ"""
    return log_reader.get_log_stats()


@router.get("/stats/summary")
async def get_log_stats_summary(
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """آمار امروز لاگ‌های اتصال (صفحه لاگ‌ها)"""
    today_start = datetime.combine(date.today(), datetime.min.time())
    result = await db.execute(
        select(ConnectionLog).where(ConnectionLog.connected_at >= today_start)
    )
    today_logs = result.scalars().all()
    return {
        "today": {
            "connections": len(today_logs),
            "traffic_total": sum(
                (log.traffic_in or 0) + (log.traffic_out or 0)
                for log in today_logs
            ),
        }
    }


@router.delete("/cleanup")
async def cleanup_old_logs(
    days: int = Query(default=30, ge=0),
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """حذف لاگ‌های اتصال قدیمی‌تر از N روز (صفحه لاگ‌ها)"""
    cutoff = datetime.now() - timedelta(days=days)
    result = await db.execute(
        delete(ConnectionLog).where(ConnectionLog.connected_at < cutoff)
    )
    await db.commit()
    deleted = result.rowcount or 0
    return {
        "success": True,
        "message": f"{deleted} لاگ قدیمی‌تر از {days} روز حذف شد",
        "deleted": deleted,
    }


@router.get("/stream")
async def stream_logs(
    log_type: str = Query(default="panel"),
    current_admin: Admin = Depends(get_current_admin)
):
    """
    استریم لاگ real-time
    با Server-Sent Events
    حداکثر 5 دقیقه - بعد از آن باید مجدد وصل شود
    """
    async def event_generator():
        last_count = 0
        start_time = time.time()
        max_duration = 300  # 5 minutes timeout

        while True:
            # Check timeout to prevent unlimited connections
            if time.time() - start_time > max_duration:
                yield "event: timeout\ndata: connection_timeout\n\n"
                return

            # Get appropriate logs
            logs = _read_logs(log_type, 50)

            # If the file rotated/truncated, the count shrinks below
            # what was already sent; reset so the stream resumes from
            # the new head instead of stalling until the file regrows
            # past the old count.
            if len(logs) < last_count:
                last_count = 0

            # Send new logs only
            if len(logs) > last_count:
                new_logs = logs[last_count:]
                for log in new_logs:
                    yield f"data: {log}\n\n"
                last_count = len(logs)

            await asyncio.sleep(2)  # Check every 2 seconds

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive"
        }
    )
