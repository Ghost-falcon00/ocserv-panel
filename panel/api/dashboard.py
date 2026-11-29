"""
Dashboard API
API داشبورد
"""

from datetime import datetime, date, timedelta
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import get_db
from models.admin import Admin
from models.user import User
from models.connection_log import ConnectionLog
from models.system_metric import SystemMetric
from services.ocserv import ocserv_service
from services.system_monitor import monitor_service
from services.traffic import traffic_service
from services.quota import quota_service
from services.xray_online import get_xray_online
from api.auth import get_current_admin

router = APIRouter(prefix="/api/dashboard", tags=["Dashboard"])


# ========== Schemas ==========

class OnlineUser(BaseModel):
    """کاربر آنلاین"""
    id: int
    username: str
    vpn_ip: str
    client_ip: str
    connected_at: str
    user_agent: str
    rx: int
    tx: int


class ServerStatus(BaseModel):
    """وضعیت سرور"""
    online: bool
    status: str
    uptime: str = ""
    version: str = ""


class DashboardStats(BaseModel):
    """آمار داشبورد"""
    total_users: int
    active_users: int
    online_users: int
    online_connections: int
    today_traffic: int
    total_traffic: int
    today_connections: int
    near_expiry_users: int
    near_quota_users: int


class TrafficChartData(BaseModel):
    """داده نمودار ترافیک"""
    labels: List[str]
    traffic_in: List[int]
    traffic_out: List[int]


# ========== Helpers ==========
# The "near a limit" rule (traffic >= 80%, expiry within 3 days) was
# written twice — once in get_dashboard_stats (counting) and once in
# get_alerts (listing). Both read the same predicates here, so the
# thresholds can no longer drift apart. (services/quota.py has a third
# copy of the same rule — Area 2's service; see MANIFEST.md.)

NEAR_QUOTA_PERCENT = 80
NEAR_EXPIRY_DAYS = 3


async def _count_users(db: AsyncSession, *criteria) -> int:
    """COUNT(users) with optional WHERE criteria, 0 when there are none."""
    stmt = select(func.count(User.id))
    if criteria:
        stmt = stmt.where(*criteria)
    result = await db.execute(stmt)
    return result.scalar() or 0


async def _active_users(db: AsyncSession) -> List[User]:
    """All active users (the input of both the stats and alerts scans)."""
    result = await db.execute(select(User).where(User.is_active == True))
    return result.scalars().all()


def _seconds_to_expiry(user: User, now: datetime) -> Optional[float]:
    """Seconds until expiry; negative once expired. Uses the full
    timedelta, not truncated ``.days``, so a user with hours left is
    not treated as already expired."""
    if not user.expire_date:
        return None
    return (user.expire_date - now).total_seconds()


def _days_to_expiry(user: User, now: datetime) -> Optional[int]:
    seconds = _seconds_to_expiry(user, now)
    if seconds is None:
        return None
    if seconds < 0:
        return -1
    return int(seconds // 86400)


def _is_near_expiry(user: User, now: datetime) -> bool:
    seconds = _seconds_to_expiry(user, now)
    return seconds is not None and 0 <= seconds <= NEAR_EXPIRY_DAYS * 86400


def _is_near_quota(user: User) -> bool:
    return user.max_traffic > 0 and user.traffic_percent >= NEAR_QUOTA_PERCENT


def _traffic_severity(traffic_percent: float) -> str:
    return "critical" if traffic_percent >= 95 else "warning"


def _expiry_severity(days_left: int) -> str:
    return "critical" if days_left <= 1 else "warning"


# ========== Endpoints ==========

@router.get("/stats", response_model=DashboardStats)
async def get_dashboard_stats(
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    آمار کلی داشبورد

    خلاصه وضعیت سیستم
    """
    # Users stats
    total_users = await _count_users(db)
    active_users = await _count_users(db, User.is_active == True)
    online_users = await _count_users(db, User.is_online == True)

    online_connections = await db.execute(
        select(func.sum(User.current_connections)).where(User.is_online == True)
    )
    online_connections = online_connections.scalar() or 0

    # Traffic stats
    total_traffic = await db.execute(select(func.sum(User.used_traffic)))
    total_traffic = total_traffic.scalar() or 0

    # Today's stats
    today = date.today()
    today_start = datetime.combine(today, datetime.min.time())

    today_logs = await db.execute(
        select(ConnectionLog).where(ConnectionLog.connected_at >= today_start)
    )
    today_logs = today_logs.scalars().all()
    today_traffic = sum(log.traffic_in + log.traffic_out for log in today_logs)
    today_connections = len(today_logs)

    # Users near limits
    all_users = await _active_users(db)

    near_expiry = 0
    near_quota = 0
    now = datetime.now()

    for user in all_users:
        # Check expiry (within 3 days)
        if _is_near_expiry(user, now):
            near_expiry += 1

        # Check quota (above 80%)
        if _is_near_quota(user):
            near_quota += 1

    return DashboardStats(
        total_users=total_users,
        active_users=active_users,
        online_users=online_users,
        online_connections=online_connections,
        today_traffic=today_traffic,
        total_traffic=total_traffic,
        today_connections=today_connections,
        near_expiry_users=near_expiry,
        near_quota_users=near_quota
    )


@router.get("/online-users", response_model=List[OnlineUser])
async def get_online_users(
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    لیست کاربران آنلاین — ocserv + VLESS.

    ocserv از occtl می‌آید؛ VLESS از دیتابیس (vless_enabled و is_online)
    که vless_online_task هر ۳۰ ثانیه از access log خروی به‌روز می‌کند
    و IP و last_seen زنده از همان لاگ خوانده می‌شود. کاربری که از هر دو
    راه وصل است ردیف جدا نمی‌گیرد؛ اطلاعات VLESS به ردیف ocserv او
    اضافه می‌شود. لاگ دسترسی شمارنده بایت هر کاربر ندارد، پس rx/tx
    برای VLESS صفر است (عدد ساخته نمی‌شود).
    """
    ocserv_list = await ocserv_service.get_online_users()
    merged = list(ocserv_list)
    by_username = {}
    for entry in merged:
        by_username.setdefault(entry.get("username"), entry)

    vless_map = await get_xray_online()

    result = await db.execute(
        select(User).where(User.vless_enabled == True, User.is_online == True)
    )
    vless_users = result.scalars().all()

    for user in vless_users:
        info = vless_map.get(user.username) or {}
        ips = info.get("ips") or []
        last_seen = info.get("last_seen") or ""
        label = "VLESS" + (f" ({', '.join(ips)})" if ips else "")
        existing = by_username.get(user.username)
        if existing is not None:
            # دوگانه (ocserv + VLESS): ردیف جدا نساز؛ اطلاعات VLESS را
            # به ردیف ocserv اضافه کن تا کاربر دوبار دیده نشود.
            agent = existing.get("user_agent") or ""
            existing["user_agent"] = f"{agent} + {label}" if agent else label
            if not existing.get("client_ip") and ips:
                existing["client_ip"] = ips[0]
        else:
            merged.append({
                "id": user.id,
                "username": user.username,
                "vpn_ip": "-",
                "client_ip": ips[0] if ips else "",
                "connected_at": last_seen,
                "user_agent": label,
                "rx": 0,
                "tx": 0,
            })

    return merged


@router.get("/live-traffic")
async def get_live_traffic(
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    ترافیک لحظه‌ای همه کاربران آنلاین
    با سرعت و اطلاعات اتصال
    """
    online_users = await ocserv_service.get_online_users()

    # Group by username
    user_data = {}
    for conn in online_users:
        username = conn.get('username')
        if username not in user_data:
            user_data[username] = {
                'username': username,
                'connections': [],
                'client_ips': []
            }
        user_data[username]['connections'].append(conn)
        if conn.get('client_ip'):
            user_data[username]['client_ips'].append(conn.get('client_ip'))

    # VLESS-only users have no ocserv session, so without this they are
    # invisible here — same merge as get_online_users. Their rx/tx and
    # speeds stay 0: the Xray access log carries no byte counters, and
    # ocserv_service.get_user_traffic returns zeros for them below.
    vless_map = await get_xray_online()
    vless_result = await db.execute(
        select(User).where(User.vless_enabled == True, User.is_online == True)
    )
    for vuser in vless_result.scalars().all():
        info = vless_map.get(vuser.username) or {}
        ips = info.get("ips") or []
        if vuser.username in user_data:
            # Dual (ocserv + VLESS): no separate row, just merge the IPs.
            for ip in ips:
                if ip and ip not in user_data[vuser.username]['client_ips']:
                    user_data[vuser.username]['client_ips'].append(ip)
        else:
            user_data[vuser.username] = {
                'username': vuser.username,
                'connections': [
                    {
                        'connected_at': info.get("last_seen") or "",
                        'client_ip': ips[0] if ips else "",
                    }
                    for _ in range(info.get("connections") or 1)
                ],
                'client_ips': list(ips),
            }

    # One query for all online users (was one query per user).
    # User.username is unique, so the map lookup below is exactly the
    # old scalar_one_or_none() per username, including None for a
    # username with no DB row.
    users_by_name = {}
    if user_data:
        users_result = await db.execute(
            select(User).where(User.username.in_(list(user_data.keys())))
        )
        users_by_name = {u.username: u for u in users_result.scalars().all()}

    result = []
    for username, data in user_data.items():
        # Get traffic info
        traffic = await ocserv_service.get_user_traffic(username) or {}

        # Get speed from the traffic service's public cache accessor.
        last = traffic_service.get_last_traffic().get(username, {})
        rx_speed = last.get('rx_speed', 0) if last else 0
        tx_speed = last.get('tx_speed', 0) if last else 0

        # Get user from DB
        user = users_by_name.get(username)

        result.append({
            'username': username,
            'connections': len(data['connections']),
            'client_ips': list(set(data['client_ips'])),
            'rx_bytes': traffic.get('rx', 0),
            'tx_bytes': traffic.get('tx', 0),
            'rx_speed': rx_speed,
            'tx_speed': tx_speed,
            'total_used': user.used_traffic if user else 0,
            'max_traffic': user.max_traffic if user else 0,
            'connected_since': data['connections'][0].get('connected_at', '') if data['connections'] else ''
        })

    return result


@router.get("/server-status", response_model=ServerStatus)
async def get_server_status(
    current_admin: Admin = Depends(get_current_admin)
):
    """
    وضعیت سرور OCServ
    """
    status = await ocserv_service.get_status()

    return ServerStatus(
        online=status.get("online", False),
        status=status.get("status", "unknown"),
        uptime=status.get("uptime", ""),
        version=status.get("version", "")
    )


@router.get("/system-resources")
async def get_system_resources(
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    دریافت وضعیت فعلی منابع سرور و تاریخچه ۲۴ ساعته
    """
    # 1. Live Stats
    live = await monitor_service.get_latest_metrics()

    # 2. History Stats (last 24h, downsampled if too many)
    cutoff = datetime.utcnow() - timedelta(hours=24)
    result = await db.execute(
        select(SystemMetric)
        .where(SystemMetric.timestamp >= cutoff)
        .order_by(SystemMetric.timestamp.asc())
    )
    metrics = result.scalars().all()

    return {
        "live": live,
        "history": [m.to_dict() for m in metrics]
    }


@router.get("/traffic-chart", response_model=TrafficChartData)
async def get_traffic_chart(
    days: int = 7,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    داده نمودار ترافیک

    ترافیک ورودی و خروجی در چند روز گذشته
    """
    today = date.today()

    # The day list is built exactly as the old per-day loop iterated
    # it (range(days - 1, -1, -1)), including the degenerate case
    # days <= 0 -> no days (the range is empty then).
    day_offsets = list(range(days - 1, -1, -1))
    days_list = [today - timedelta(days=i) for i in day_offsets]

    labels = []
    traffic_in = []
    traffic_out = []
    if not days_list:
        return TrafficChartData(
            labels=labels,
            traffic_in=traffic_in,
            traffic_out=traffic_out
        )

    # One grouped query for the whole range (was one query per day).
    # Each log falls in exactly one day bucket either way: the old
    # per-day [day_start, day_end] windows are contiguous and cover
    # this same range, and func.date() buckets by the same naive
    # timestamp's calendar date. Days with no logs are absent from
    # the grouped result and filled with 0 below, as before.
    range_start = datetime.combine(min(days_list), datetime.min.time())
    range_end = datetime.combine(max(days_list), datetime.max.time())
    result = await db.execute(
        select(
            func.date(ConnectionLog.connected_at),
            func.coalesce(func.sum(ConnectionLog.traffic_in), 0),
            func.coalesce(func.sum(ConnectionLog.traffic_out), 0),
        ).where(
            ConnectionLog.connected_at >= range_start,
            ConnectionLog.connected_at <= range_end,
        ).group_by(func.date(ConnectionLog.connected_at))
    )
    by_day = {row[0]: (row[1], row[2]) for row in result.all()}

    for day in days_list:
        labels.append(day.strftime("%m/%d"))
        day_in, day_out = by_day.get(day.isoformat(), (0, 0))
        traffic_in.append(day_in)
        traffic_out.append(day_out)

    return TrafficChartData(
        labels=labels,
        traffic_in=traffic_in,
        traffic_out=traffic_out
    )


@router.get("/recent-connections")
async def get_recent_connections(
    limit: int = 10,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    آخرین اتصالات
    """
    result = await db.execute(
        select(ConnectionLog)
        .order_by(ConnectionLog.connected_at.desc())
        .limit(limit)
    )
    logs = result.scalars().all()

    return [log.to_dict() for log in logs]


@router.get("/alerts")
async def get_alerts(
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    هشدارها

    کاربران نزدیک به محدودیت
    """
    alerts = []
    now = datetime.now()

    users = await _active_users(db)

    for user in users:
        # Traffic warning
        if _is_near_quota(user):
            alerts.append({
                "type": "traffic",
                "severity": _traffic_severity(user.traffic_percent),
                "username": user.username,
                "message": f"حجم مصرفی {user.traffic_percent:.1f}%",
                "percent": user.traffic_percent
            })

        # Expiry warning
        days_left = _days_to_expiry(user, now)
        if days_left is not None:
            if _is_near_expiry(user, now):
                alerts.append({
                    "type": "expiry",
                    "severity": _expiry_severity(days_left),
                    "username": user.username,
                    "message": "امروز منقضی می‌شود" if days_left == 0 else f"{days_left} روز تا انقضا",
                    "days_left": days_left
                })
            elif days_left < 0:
                alerts.append({
                    "type": "expiry",
                    "severity": "critical",
                    "username": user.username,
                    "message": "منقضی شده",
                    "days_left": 0
                })

    return alerts


# ========== Blocked IPs Management ==========

@router.get("/blocked-ips")
async def get_blocked_ips(
    current_admin: Admin = Depends(get_current_admin)
):
    """
    لیست IP های بلاک شده
    """
    return quota_service.get_blocked_ips()


@router.post("/unblock-ip/{ip}")
async def unblock_ip(
    ip: str,
    current_admin: Admin = Depends(get_current_admin)
):
    """
    رفع بلاک IP
    """
    success = await quota_service.unblock_ip(ip)

    if success:
        return {"status": "success", "message": f"IP {ip} آنبلاک شد"}
    # Raise a real error status: the dashboard template treats any
    # non-thrown response as success, so a 200 + {"status": "error"}
    # body reported the unblock as done when it had failed.
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"خطا در آنبلاک IP {ip}",
    )
