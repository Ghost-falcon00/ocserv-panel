"""
Traffic Monitoring Service
سرویس مانیتورینگ ترافیک
"""

from typing import Dict
from datetime import datetime, timedelta
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from models.user import User
from models.connection_log import ConnectionLog
from services.ocserv import ocserv_service
from services import vless as vless_service
from services.xray_online import get_xray_online
from services._common import file_logger, group_connections_by_username
import logging
from config import settings

logger = logging.getLogger(__name__)

# Dedicated file loggers. The RotatingFileHandler setup (10 MiB / 3
# backups, "[asctime] message") used to be copy-pasted here and again
# in services/logging_service.py::setup_logging; it now lives in
# services/_common.py. Logger names, files and formats are unchanged.
LOG_DIR = settings.log_dir
LOG_DIR.mkdir(parents=True, exist_ok=True)

traffic_logger = file_logger("traffic_file", LOG_DIR / "traffic.log", "[%(asctime)s] %(message)s")
connection_logger = file_logger("connections_file", LOG_DIR / "connections.log", "[%(asctime)s] %(message)s")


def _format_bytes(bytes_val: int) -> str:
    """Format bytes to human readable"""
    for unit in ['B', 'KB', 'MB', 'GB']:
        if bytes_val < 1024:
            return f"{bytes_val:.1f}{unit}"
        bytes_val /= 1024
    return f"{bytes_val:.1f}TB"


def _parse_connected_at(raw):
    """Parse one ocserv ``connected_at`` string, or None.

    get_online_users() builds it as "<date> <time>" (usually ISO
    "2026-11-29 22:15:30"). Unparseable values return None and the
    caller falls back to the first-seen time.
    """
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).strip())
    except ValueError:
        pass
    try:
        parsed = datetime.strptime(str(raw).strip(), "%b %d %H:%M:%S")
        return parsed.replace(year=datetime.utcnow().year)
    except ValueError:
        return None


def _format_speed(bytes_per_sec: float) -> str:
    """Format speed to human readable"""
    for unit in ['B/s', 'KB/s', 'MB/s', 'GB/s']:
        if bytes_per_sec < 1024:
            return f"{bytes_per_sec:.1f}{unit}"
        bytes_per_sec /= 1024
    return f"{bytes_per_sec:.1f}TB/s"


class TrafficService:
    """
    سرویس مانیتورینگ ترافیک کاربران
    به‌روزرسانی دوره‌ای ترافیک مصرفی
    """

    def __init__(self):
        # Last ocserv rx/tx snapshot per user (also read by
        # api/dashboard.py::get_live_traffic for live speeds — the
        # attribute name is part of that call site, keep it).
        self._last_traffic: Dict[str, Dict[str, int]] = {}
        # Open ConnectionLog row id per username, for the connection
        # period currently in progress (see _open/_close_connection_log).
        self._open_logs: Dict[str, int] = {}

    def get_last_traffic(self) -> Dict[str, Dict[str, int]]:
        """Public read of the per-user rx/tx speed cache.

        api/dashboard.py::get_live_traffic used to read the private
        ``_last_traffic`` attribute directly; the cache stays the same.
        """
        return self._last_traffic

    async def _open_connection_log(self, session, user, connections):
        """Create the ConnectionLog row for a user first seen online.

        One row per ocserv connection period; the dashboard's
        today-traffic / today-connections / traffic-chart /
        recent-connections queries (and api/logs.py) all read these
        rows — they have been permanently zero since the old writer
        was deleted. connected_at comes from the ocserv session when
        it parses, else the first-seen time.
        """
        conn = connections[0] if connections else {}
        log = ConnectionLog(
            user_id=user.id,
            username=user.username,
            client_ip=conn.get("client_ip"),
            vpn_ip=conn.get("vpn_ip"),
            user_agent=conn.get("user_agent"),
            connected_at=_parse_connected_at(conn.get("connected_at"))
            or datetime.utcnow(),
        )
        session.add(log)
        await session.flush()  # assigns log.id for _open_logs
        self._open_logs[user.username] = log.id
        return log

    async def _close_connection_log(self, session, username, traffic_in,
                                    traffic_out, reason=None):
        """Fill in the open ConnectionLog row when a user goes offline.

        duration_seconds is a computed property on the model
        (disconnected_at - connected_at), so only disconnected_at and
        the traffic counters are written here. traffic_in/out are the
        session totals (the last occtl snapshot, cumulative across
        the user's sessions). No open row (e.g. the row was deleted
        by log cleanup meanwhile) is a silent no-op.
        """
        log_id = self._open_logs.pop(username, None)
        if log_id is None:
            return
        result = await session.execute(
            select(ConnectionLog).where(ConnectionLog.id == log_id)
        )
        log = result.scalar_one_or_none()
        if log is None:
            return
        log.disconnected_at = datetime.utcnow()
        log.traffic_in = traffic_in or 0
        log.traffic_out = traffic_out or 0
        if reason:
            log.disconnect_reason = reason

    async def _update_online_user(self, session, username, user, connections, vless_online):
        """One online (ocserv) user: first-connection/expiry bookkeeping,
        traffic delta + speed, immediate traffic-limit enforcement.

        Returns True when this pass newly deactivated the user (active
        -> inactive on traffic-exceeded), so the caller can sync Xray
        once after commit. A user who was already inactive returns
        False — re-syncing on every poll would restart Xray every
        10 seconds for a user who is already blocked.
        """
        # کاربر دوگانه (ocserv + VLESS): تعداد اتصال، مجموع هر دو است.
        # بدون این جمع، این تسک (هر ۱۰ ثانیه) current_connections را
        # فقط با نشست‌های ocserv بازنویسی می‌کرد و وضعیت VLESS
        # را خراب می‌کرد.
        vless_n = 0
        if user.vless_enabled:
            vless_n = vless_online.get(username, {}).get("connections", 0) or 0
        user.current_connections = len(connections) + vless_n
        user.is_online = True

        # First sight of this connection period: open its log row.
        if username not in self._open_logs:
            await self._open_connection_log(session, user, connections)

        # ═══════════════════════════════════════════════════════════
        # اولین اتصال: محاسبه تاریخ انقضا
        # ═══════════════════════════════════════════════════════════
        if not user.first_connection:
            user.first_connection = datetime.utcnow()
            user.last_connection = datetime.utcnow()

            # Log first connection
            client_ip = connections[0].get('client_ip', 'unknown') if connections else 'unknown'
            connection_logger.info(f"CONNECT | USER:{username} | IP:{client_ip} | TYPE:first_connection")

            # Calculate expire_date based on expire_days
            if user.expire_days and user.expire_days > 0:
                user.expire_date = user.first_connection + timedelta(days=user.expire_days)
                logger.info(f"User {username} first connection - expires: {user.expire_date}")
        else:
            # Log regular connection
            for conn in connections:
                client_ip = conn.get('client_ip', 'unknown')
                conn_id = conn.get('id', 'unknown')
                connection_logger.info(f"ACTIVE | USER:{username} | IP:{client_ip} | ID:{conn_id}")

        # Get detailed traffic for this user
        traffic = await ocserv_service.get_user_traffic(username)
        if traffic is None:
            # Transient occtl failure: skip this cycle entirely. The
            # previous snapshot must NOT be overwritten with zeros —
            # the next successful cycle would then count the whole
            # session's traffic-so-far a second time. The user's
            # online flag / connection count above are already set
            # from the (successful) show-users read.
            logger.warning(f"Skipping traffic update for {username}: occtl read failed")
            return False
        current_rx = traffic['rx']
        current_tx = traffic['tx']

        # Check if we have previous data for this user
        last = self._last_traffic.get(username)

        if last and 'rx' in last:
            # Calculate delta from last check
            delta_rx = max(0, current_rx - last['rx'])
            delta_tx = max(0, current_tx - last['tx'])
            delta_total = delta_rx + delta_tx

            # Calculate speed (bytes per second)
            time_diff = (datetime.utcnow() - last.get('time', datetime.utcnow())).total_seconds()
            if time_diff > 1:  # At least 1 second
                speed_rx = delta_rx / time_diff
                speed_tx = delta_tx / time_diff
            else:
                speed_rx = last.get('rx_speed', 0)
                speed_tx = last.get('tx_speed', 0)
        else:
            # First check for this user - no speed calc yet
            delta_rx = delta_tx = delta_total = 0
            speed_rx = speed_tx = 0

        # Log to traffic file
        traffic_logger.info(
            f"USER:{username} | CONN:{user.current_connections} | "
            f"RX:{_format_bytes(delta_rx)} ({_format_speed(speed_rx)}) | "
            f"TX:{_format_bytes(delta_tx)} ({_format_speed(speed_tx)}) | "
            f"TOTAL:{_format_bytes(user.used_traffic)}"
        )

        # True only when this pass newly deactivates the user
        # (active -> inactive on traffic-exceeded); the caller syncs
        # Xray once after commit in that case.
        newly_deactivated = False

        if delta_total > 0:
            # Update user's used_traffic
            user.used_traffic += delta_total

            logger.debug(f"Traffic {username}: +{delta_total} bytes, total: {user.used_traffic}")

            # ═══════════════════════════════════════════════════════════
            # فوری: چک محدودیت و قطع کاربر اگه رد کرده
            # ═══════════════════════════════════════════════════════════
            if user.max_traffic > 0 and user.used_traffic >= user.max_traffic:
                logger.warning(f"User {username} EXCEEDED traffic limit! Disconnecting...")
                connection_logger.info(f"BLOCKED | USER:{username} | REASON:traffic_exceeded | LIMIT:{_format_bytes(user.max_traffic)}")
                await ocserv_service.disconnect_user(username)
                await ocserv_service.lock_user(username)
                # Only a fresh active -> inactive transition needs an
                # Xray sync; an already-inactive user over quota must
                # not restart Xray on every poll.
                newly_deactivated = user.is_active
                user.is_active = False
                user.is_online = False
                user.current_connections = 0
                # Close the connection log now: the bulk offline pass
                # below no longer sees this user as online (the flag
                # above is already flushed), so it would never close it.
                await self._close_connection_log(
                    session, username, current_rx, current_tx,
                    reason="traffic_exceeded",
                )
                logger.info(f"User {username} disconnected and locked - traffic exceeded")

        # Save current values for next check (including speed for API)
        self._last_traffic[username] = {
            'rx': current_rx,
            'tx': current_tx,
            'time': datetime.utcnow(),
            'rx_speed': speed_rx,
            'tx_speed': speed_tx
        }
        return newly_deactivated

    async def _mark_offline_users(self, session, online_users, vless_online):
        """Mark users offline who are in neither the ocserv list nor the
        VLESS online map. NOTE: _last_traffic pruning (in the caller)
        still keys off the ocserv list only — a VLESS-only user keeps
        their online flag here but loses their cached snapshot there,
        exactly as before."""
        online_usernames = [u['username'] for u in online_users]
        protected = set(online_usernames) | set(vless_online.keys())
        # Finalize the ConnectionLog rows of users dropping offline
        # before the bulk update clears their online flag — the last
        # occtl snapshot is the connection period's traffic total.
        stmt = select(User).where(User.is_online == True)
        if protected:
            stmt = stmt.where(User.username.notin_(list(protected)))
        droppers = (await session.execute(stmt)).scalars().all()
        for dropper in droppers:
            snap = self._last_traffic.get(dropper.username) or {}
            await self._close_connection_log(
                session, dropper.username,
                snap.get("rx", 0), snap.get("tx", 0),
            )
        stmt = update(User).where(User.is_online == True)
        if protected:
            stmt = stmt.where(User.username.notin_(list(protected)))
        stmt = stmt.values(
            is_online=False, current_connections=0,
            last_connection=datetime.utcnow()
        )
        await session.execute(stmt)
        return online_usernames

    async def update_user_traffic(self, session: AsyncSession):
        """به‌روزرسانی ترافیک تمام کاربران آنلاین و اعمال فوری محدودیت‌ها"""
        try:
            online_users = await ocserv_service.get_online_users()

            # وضعیت آنلاین VLESS از access log خروی (در هر خطایی {} است
            # و منطق ocserv دقیقاً مثل قبل کار می‌کند).
            vless_online = await get_xray_online()

            # Group by username to count connections (shared helper;
            # was copy-pasted here and in quota.check_connection_limits).
            user_connections = group_connections_by_username(online_users)

            # True when any user was newly deactivated in this pass;
            # the Xray sync runs once after commit, below.
            sync_needed = False

            for username, connections in user_connections.items():
                # Get user from database
                result = await session.execute(
                    select(User).where(User.username == username)
                )
                user = result.scalar_one_or_none()

                if not user:
                    continue

                if await self._update_online_user(
                    session, username, user, connections, vless_online
                ):
                    sync_needed = True

            # Mark offline users — اما کاربرانی که فقط از VLESS وصل‌اند
            # (در لیست ocserv نیستند) آفلاین نمی‌شوند؛ وضعیتشان را
            # vless_online_task نگه می‌دارد. بدون این استثنا، این تسک
            # (هر ۱۰ ثانیه) کاربر VLESS را حداکثر ۱۰ ثانیه بعد از هر
            # به‌روزرسانی vless_online_task دوباره آفلاین می‌کرد و
            # داشبورد بین ۰ و ۱ چشمک می‌زد.
            online_usernames = await self._mark_offline_users(
                session, online_users, vless_online
            )

            # Remove offline users from tracking
            self._last_traffic = {
                k: v for k, v in self._last_traffic.items()
                if k in online_usernames
            }

            await session.commit()

            # The deactivation is committed now, so the sync reads the
            # new is_active=False and drops the user from the Xray
            # inbounds. (Running it before the commit would read the
            # old state and re-add the user.) Best-effort: a failure
            # never rolls the DB change back.
            if sync_needed:
                await vless_service.sync_xray_after_quota_change(
                    "traffic limit exceeded"
                )

        except Exception as e:
            logger.error(f"Error updating traffic: {e}")
            await session.rollback()


# Singleton instance
traffic_service = TrafficService()
