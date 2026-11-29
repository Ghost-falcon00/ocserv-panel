"""
Traffic Monitoring Service
سرویس مانیتورینگ ترافیک
"""

from typing import Dict
from datetime import datetime, timedelta
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from models.user import User
from services.ocserv import ocserv_service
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

    def get_last_traffic(self) -> Dict[str, Dict[str, int]]:
        """Public read of the per-user rx/tx speed cache.

        api/dashboard.py::get_live_traffic used to read the private
        ``_last_traffic`` attribute directly; the cache stays the same.
        """
        return self._last_traffic

    async def _update_online_user(self, username, user, connections, vless_online):
        """One online (ocserv) user: first-connection/expiry bookkeeping,
        traffic delta + speed, immediate traffic-limit enforcement."""
        # کاربر دوگانه (ocserv + VLESS): تعداد اتصال، مجموع هر دو است.
        # بدون این جمع، این تسک (هر ۱۰ ثانیه) current_connections را
        # فقط با نشست‌های ocserv بازنویسی می‌کرد و وضعیت VLESS
        # را خراب می‌کرد.
        vless_n = 0
        if user.vless_enabled:
            vless_n = vless_online.get(username, {}).get("connections", 0) or 0
        user.current_connections = len(connections) + vless_n
        user.is_online = True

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
            return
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
                user.is_active = False
                user.is_online = False
                user.current_connections = 0
                logger.info(f"User {username} disconnected and locked - traffic exceeded")

        # Save current values for next check (including speed for API)
        self._last_traffic[username] = {
            'rx': current_rx,
            'tx': current_tx,
            'time': datetime.utcnow(),
            'rx_speed': speed_rx,
            'tx_speed': speed_tx
        }

    async def _mark_offline_users(self, session, online_users, vless_online):
        """Mark users offline who are in neither the ocserv list nor the
        VLESS online map. NOTE: _last_traffic pruning (in the caller)
        still keys off the ocserv list only — a VLESS-only user keeps
        their online flag here but loses their cached snapshot there,
        exactly as before."""
        online_usernames = [u['username'] for u in online_users]
        protected = set(online_usernames) | set(vless_online.keys())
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

            for username, connections in user_connections.items():
                # Get user from database
                result = await session.execute(
                    select(User).where(User.username == username)
                )
                user = result.scalar_one_or_none()

                if not user:
                    continue

                await self._update_online_user(
                    username, user, connections, vless_online
                )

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

        except Exception as e:
            logger.error(f"Error updating traffic: {e}")
            await session.rollback()


# Singleton instance
traffic_service = TrafficService()
