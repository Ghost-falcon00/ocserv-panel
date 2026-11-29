"""
Logs API
API لاگ‌ها
"""

import asyncio
import time

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from api.auth import get_current_admin
from models.admin import Admin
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


@router.get("/stats")
async def get_log_stats(
    current_admin: Admin = Depends(get_current_admin)
):
    """آمار فایل‌های لاگ"""
    return log_reader.get_log_stats()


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
