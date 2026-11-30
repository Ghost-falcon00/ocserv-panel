"""
Quota Enforcement Service
سرویس اعمال محدودیت‌ها - با پشتیبانی از ریست خودکار
"""

import asyncio
import subprocess
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from models.database import async_session
from models.user import User
from services.ocserv import ocserv_service
from services import vless as vless_service
from services.xray_online import get_xray_online
from config import settings
from services._common import group_connections_by_username, validated_ip
import logging

logger = logging.getLogger(__name__)

# System binaries come from settings (config.py resolves them once
# via shutil.which); no per-module copies.
CMD_IPTABLES = settings.IPTABLES_PATH
CMD_SS = settings.SS_PATH

# One definition of the connection-limit enforcement constants, shared
# by the ocserv pass and the VLESS pass of check_connection_limits.
DEFAULT_BLOCK_SECONDS = 86400  # 1 day
# The ocserv TCP port comes from settings (config.py) — the single
# source of truth (live server: 4443). The iptables rules below are
# TCP-only, so only the TCP port is blocked here; the UDP/DTLS port
# needs no rule (a DTLS flow dies with its TCP control channel, and
# ss -K below kills the live TCP sessions).
OCSERV_BLOCK_PORTS = (settings.OCSERV_TCP_PORT,)
VLESS_BLOCK_PORTS = (8444, 8445, 8446)
DEFAULT_BLOCK_PORTS = OCSERV_BLOCK_PORTS
# Every port a block can ever use: the fallback when unblock_ip() has
# no in-memory record for an IP (e.g. after a restart).
ALL_BLOCK_PORTS = OCSERV_BLOCK_PORTS + VLESS_BLOCK_PORTS


def _newest_excess(items, max_allowed, key):
    """The excess items, newest first by ``key`` — one definition of
    "excess" for both connection-limit passes.

    Returns the ``len(items) - max_allowed`` newest items, in ascending
    ``key`` order (the order the ocserv pass has always disconnected
    in). The VLESS pass iterates the result reversed, which is the
    newest-first order it has always blocked in. Same set, same order,
    in both passes; only the shared selection logic moved here.
    """
    excess = len(items) - max_allowed
    if excess <= 0:
        return []
    return sorted(items, key=key)[-excess:]


def _parse_first_seen(raw):
    """Parse one first_seen ISO timestamp (quota's VLESS pass).

    Unparseable / missing values sort as the oldest possible time, so
    they are never treated as "newest" — exactly as before.
    """
    if not raw:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class QuotaService:
    """
    سرویس اعمال محدودیت‌های حجم و زمان
    شامل:
    - بررسی دوره‌ای و قطع کاربران متخلف
    - ریست خودکار حجم بر اساس دوره
    - کنترل تعداد اتصال همزمان per-user
    """

    # Single source of truth (config.py); the connect hook reads the same file.
    BLOCKED_FILE = settings.BLOCKED_IPS_FILE

    def __init__(self):
        self._blocked_ips = {}  # IP -> {unblock_time, username, reason}
        # True once _blocked_ips has been reloaded from the blocked
        # file (first use — see _ensure_blocked_loaded).
        self._blocked_loaded = False

    # -- IP blocking (iptables + blocked file) -------------------------

    def _ensure_blocked_loaded(self):
        """Reload ``_blocked_ips`` from the blocked file, once.

        The file and the iptables DROP rules survive a panel restart
        but the in-memory dict and the scheduled unblock tasks do
        not. Without this the dashboard shows no blocked IPs, a
        re-block duplicates the file line and the iptables rule, and
        unblock_ip() falls back to the ocserv TCP port only. The file stores no
        expiry, so reloaded entries get the standard 24h window from
        now, all block ports (the original split is not stored
        either — deleting a rule that was never added is a silent
        no-op), and a fresh unblock task, exactly as a new block
        would. The file is only ever written by this service, so one
        load is enough.
        """
        if self._blocked_loaded:
            return
        self._blocked_loaded = True
        try:
            with open(self.BLOCKED_FILE, "r") as f:
                lines = f.readlines()
        except FileNotFoundError:
            return
        except OSError as e:
            logger.error(f"Error reading blocked IPs file: {e}")
            return
        now = datetime.now()
        for raw in lines:
            ip = validated_ip(raw.strip()) if raw.strip() else None
            if ip is None or ip in self._blocked_ips:
                continue
            self._blocked_ips[ip] = {
                "unblock_time": now + timedelta(seconds=DEFAULT_BLOCK_SECONDS),
                "blocked_at": now,
                "username": "",
                "reason": "restored",
                "ports": ALL_BLOCK_PORTS,
            }
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # No running loop (e.g. called from a sync context
                # outside the app): the entry still expires out of
                # the dict via get_blocked_ips; the unblock task is
                # skipped rather than crashing the caller.
                continue
            loop.create_task(self._unblock_ip_later(ip, DEFAULT_BLOCK_SECONDS))

    def _is_blocked(self, ip: str) -> bool:
        """True if ``ip`` is still inside its temporary block window."""
        self._ensure_blocked_loaded()
        existing = self._blocked_ips.get(ip)
        return (
            existing is not None
            and existing.get("unblock_time", datetime.min) > datetime.now()
        )

    def _iptables(self, action: str, ip: str, port: int):
        """One iptables invocation (was copy-pasted 3x: add in
        _temp_block_ip's two branches, delete in unblock_ip)."""
        subprocess.run(
            [CMD_IPTABLES, action, "INPUT", "-s", ip,
             "-p", "tcp", "--dport", str(port), "-j", "DROP"],
            check=False, stderr=subprocess.DEVNULL,
        )

    def _blocked_file_add(self, ip: str):
        # The file survives restarts while _blocked_ips does not, so
        # the IP may already be listed (reloaded on first use, or
        # written by another path); never write a duplicate line.
        try:
            with open(self.BLOCKED_FILE, "r") as f:
                if any(line.strip() == ip for line in f):
                    return
        except FileNotFoundError:
            pass
        with open(self.BLOCKED_FILE, "a") as f:
            f.write(f"{ip}\n")

    def _blocked_file_remove(self, ip: str):
        try:
            with open(self.BLOCKED_FILE, "r") as f:
                lines = f.readlines()
            with open(self.BLOCKED_FILE, "w") as f:
                for line in lines:
                    if line.strip() != ip:
                        f.write(line)
        except FileNotFoundError:
            pass

    def _blocked_ports(self, ip: str) -> tuple:
        """Ports recorded for ``ip``.

        No record (e.g. the panel restarted before the reload ran, or
        the line came from elsewhere): remove the DROP rules for
        every port a block can use, so a VLESS block's 8444/8445/8446
        rules are not left behind. Deleting a rule that was never
        added is a silent no-op.
        """
        if ip in self._blocked_ips:
            return tuple(self._blocked_ips[ip].get("ports", DEFAULT_BLOCK_PORTS)
                         or DEFAULT_BLOCK_PORTS)
        return ALL_BLOCK_PORTS

    async def _temp_block_ip(self, ip: str, username: str = "", seconds: int = DEFAULT_BLOCK_SECONDS, ports: tuple = OCSERV_BLOCK_PORTS):
        """
        بلاک موقت IP با فایل - برای OCServ connect-script
        پیشفرض: 1 روز (86400 ثانیه)
        ports: پورت‌های TCP که با iptables بلاک می‌شوند؛ پیشفرض (settings.OCSERV_TCP_PORT,)
        رفتار ocserv را دقیقاً حفظ می‌کند. برای VLESS از (8444, 8445, 8446)
        استفاده می‌شود تا اتصال‌های Xray هم قطع شوند.
        """
        try:
            # Validate before the IP reaches any file or command:
            # it comes from ocserv session data, not from us.
            ip = validated_ip(ip)
            if ip is None:
                return

            # اگر همین IP هنوز بلاک است، رول تکراری نمی‌سازیم. اگر
            # پورت‌های تازه‌ای خواسته شده‌اند (مثلاً اول برای VLESS
            # بلاک شده و حالا برای ocserv)، فقط همان پورت‌های جاافتاده
            # اضافه می‌شوند و رکورد به‌روز می‌شود؛ چون این یک تخلف
            # تازه است، پنجره بلاک هم تازه می‌شود و یک تسک آنبلاک تازه
            # برای پنجره تازه ساخته می‌شود (تسک قبلی با دیدن پنجره
            # فعال، کاری نمی‌کند). آنبلاک همه پورت‌ها را یکجا
            # برمی‌دارد.
            existing = self._blocked_ips.get(ip)
            if existing is not None and self._is_blocked(ip):
                stored_ports = tuple(existing.get("ports", DEFAULT_BLOCK_PORTS)
                                     or DEFAULT_BLOCK_PORTS)
                missing = [p for p in ports if p not in stored_ports]
                if not missing:
                    logger.info(f"IP {ip} is already blocked until {existing['unblock_time']}; skipping")
                    return
                for port in missing:
                    self._iptables("-I", ip, port)
                existing["ports"] = stored_ports + tuple(missing)
                # A merge is a fresh offence, not a leftover of the old
                # one: refresh the window so the newly added ports are
                # not lifted by the original block's unblock task
                # moments later. The old task wakes at the old time,
                # sees the window is still active and stands down
                # (see _unblock_ip_later); the new task below removes
                # all ports at once, as before.
                existing["unblock_time"] = max(
                    existing["unblock_time"],
                    datetime.now() + timedelta(seconds=seconds),
                )
                remaining = (existing["unblock_time"] - datetime.now()).total_seconds()
                asyncio.create_task(self._unblock_ip_later(ip, remaining))
                logger.info(f"IP {ip} already blocked; added ports {missing}")
                return

            # Add IP to blocked file (OCServ connect-script will check this)
            self._blocked_file_add(ip)

            # Also try iptables as backup (argument list, no shell;
            # stderr silenced and failure tolerated, as before with
            # "2>/dev/null || true").
            for port in ports:
                self._iptables("-I", ip, port)

            # Kill existing connections
            subprocess.run(
                [CMD_SS, "-K", "dst", ip],
                check=False, stderr=subprocess.DEVNULL,
            )

            logger.info(f"Blocked IP {ip} for {seconds} seconds (user: {username})")

            # Store block info
            self._blocked_ips[ip] = {
                "unblock_time": datetime.now() + timedelta(seconds=seconds),
                "blocked_at": datetime.now(),
                "username": username,
                "reason": "excess_connections",
                "ports": tuple(ports),
            }

            # Schedule unblock
            asyncio.create_task(self._unblock_ip_later(ip, seconds))

        except Exception as e:
            logger.error(f"Error blocking IP {ip}: {e}")

    async def _unblock_ip_later(self, ip: str, seconds: float):
        """رفع بلاک IP بعد از مدت مشخص"""
        await asyncio.sleep(seconds)
        # The block may have been merged into (see _temp_block_ip) and
        # its window refreshed since this task was scheduled; a stale
        # task must not lift a block whose window is still active.
        # The task scheduled for the refreshed window does the unblock.
        existing = self._blocked_ips.get(ip)
        if existing is not None and existing.get("unblock_time", datetime.min) > datetime.now():
            return
        await self.unblock_ip(ip)

    async def unblock_ip(self, ip: str) -> bool:
        """رفع بلاک IP - دستی یا خودکار"""
        try:
            ip = validated_ip(ip)
            if ip is None:
                return False

            # Reload first: without it a restart leaves the dict
            # empty and _blocked_ports falls back to the all-ports
            # default for an IP whose record is in fact in the file.
            self._ensure_blocked_loaded()

            # Remove IP from blocked file
            self._blocked_file_remove(ip)

            # Remove iptables rules as backup (argument list, no shell).
            # دقیقاً همان رول‌هایی حذف می‌شوند که موقع بلاک اضافه شده‌اند
            # (پورت‌ها در رکورد _blocked_ips ذخیره شده‌اند؛ اگر رکوردی
            # نباشد — مثلاً بعد از ری‌استارت — همه پورت‌ها حذف می‌شوند
            # تا رول VLESS جا نماند).
            for port in self._blocked_ports(ip):
                self._iptables("-D", ip, port)

            if ip in self._blocked_ips:
                del self._blocked_ips[ip]

            logger.info(f"Unblocked IP {ip}")
            return True
        except Exception as e:
            logger.error(f"Error unblocking IP {ip}: {e}")
            return False

    def get_blocked_ips(self) -> list:
        """دریافت لیست IP های بلاک شده"""
        self._ensure_blocked_loaded()
        result = []
        now = datetime.now()

        for ip, info in list(self._blocked_ips.items()):
            # Check if still blocked
            if info["unblock_time"] > now:
                remaining = (info["unblock_time"] - now).total_seconds()
                result.append({
                    "ip": ip,
                    "username": info.get("username", ""),
                    "blocked_at": info.get("blocked_at", now).isoformat(),
                    "unblock_time": info["unblock_time"].isoformat(),
                    "remaining_seconds": int(remaining),
                    "reason": info.get("reason", ""),
                    "ports": list(info.get("ports", DEFAULT_BLOCK_PORTS)),
                })
            else:
                # Expired, remove from dict
                del self._blocked_ips[ip]

        return result

    # -- Quota checks ---------------------------------------------------

    async def check_quotas(self):
        """بررسی محدودیت‌های تمام کاربران"""
        async with async_session() as session:
            try:
                # All users, not just active ones: an inactive user
                # whose traffic period rolled over must be re-activated
                # by the auto-reset branch below, and only then can the
                # sync put them back in the Xray inbounds. Inactive
                # users with no reset due are skipped, exactly as
                # before (they were never selected).
                result = await session.execute(select(User))
                users = result.scalars().all()

                # True when any user's active state changed in this
                # pass (deactivated for traffic/expiry, or re-activated
                # by the auto traffic reset) — the Xray sync runs once
                # at the end, after commit.
                sync_needed = False

                for user in users:
                    if not user.is_active and not user.needs_traffic_reset:
                        continue
                    was_active = user.is_active
                    # ═══════════════════════════════════════════════════════════
                    # بررسی ریست خودکار حجم
                    # ═══════════════════════════════════════════════════════════
                    if user.needs_traffic_reset:
                        user.reset_traffic()
                        logger.info(f"Auto-reset traffic for user {user.username}")
                        # اگر قبلاً غیرفعال شده بود، فعال کن
                        if not user.is_active:
                            user.is_active = True
                            await ocserv_service.unlock_user(user.username)

                    # ═══════════════════════════════════════════════════════════
                    # بررسی محدودیت‌ها
                    # ═══════════════════════════════════════════════════════════
                    should_disconnect = False
                    reason = ""

                    # Check traffic quota
                    if user.is_traffic_exceeded:
                        should_disconnect = True
                        reason = "traffic_exceeded"
                        user.is_active = False
                        logger.info(f"User {user.username} exceeded traffic quota")

                    # Check expiry date
                    elif user.is_expired:
                        should_disconnect = True
                        reason = "expired"
                        user.is_active = False
                        logger.info(f"User {user.username} account expired")

                    # Disconnect (if online) and lock in ocserv either
                    # way: an offline user whose account expired or ran
                    # out of traffic must be locked in ocpasswd too —
                    # on_connect.py never checks is_active/is_expired,
                    # so without the lock they would reconnect normally
                    # the next time they try.
                    if should_disconnect:
                        if user.is_online:
                            await ocserv_service.disconnect_user(user.username)
                            logger.info(f"Disconnected and locked user {user.username}: {reason}")
                        else:
                            logger.info(f"Locked offline user {user.username}: {reason}")
                        await ocserv_service.lock_user(user.username)

                    if user.is_active != was_active:
                        sync_needed = True

                await session.commit()

                # After commit, so the sync reads the new active
                # states. Best-effort: a failure never rolls the DB
                # change back.
                if sync_needed:
                    await vless_service.sync_xray_after_quota_change(
                        "quota/expiry change"
                    )

            except Exception as e:
                logger.error(f"Error checking quotas: {e}")
                await session.rollback()

    # -- Connection limits (ocserv + VLESS share one "excess" rule) ----

    async def _enforce_ocserv_limits(self, session, user_connections):
        """قطع اتصالات اضافی ocserv: جدیدترین سشن‌ها قطع و IPشان بلاک
        می‌شود. ``user_connections`` همان نقشه‌ی گروه‌بندی‌شده‌ی
        get_online_users است."""
        for username, connections in user_connections.items():
            result = await session.execute(
                select(User).where(User.username == username)
            )
            user = result.scalar_one_or_none()

            if user and len(connections) > user.max_connections:
                # Sort connections by ID (higher ID = newer connection);
                # _newest_excess returns the newest ones in ascending
                # order, so disconnects happen oldest-of-excess first,
                # exactly as before.
                connections_to_disconnect = _newest_excess(
                    connections, user.max_connections,
                    key=lambda x: x.get("id", 0),
                )
                excess_count = len(connections) - user.max_connections

                for conn in connections_to_disconnect:
                    conn_id = conn.get("id")
                    client_ip = conn.get("client_ip")

                    if conn_id:
                        # Disconnect only this specific session
                        success = await ocserv_service.disconnect_by_id(conn_id)
                        if success:
                            logger.info(f"Disconnected NEWEST session {conn_id} for {username}")

                            # Block the IP of this NEW connection for 1 day
                            if client_ip:
                                await self._temp_block_ip(client_ip, username, DEFAULT_BLOCK_SECONDS)

                logger.warning(
                    f"User {username} had {len(connections)} connections, "
                    f"max allowed is {user.max_connections}. Disconnected {excess_count} newest."
                )

    async def _enforce_vless_limits(self, session, user_connections):
        """
        VLESS: اجرای محدودیت تعداد اتصال — مثل ocserv.
        ocserv فقط سشن‌های خودش را می‌بیند؛ اتصال‌های VLESS از
        access log می‌آیند (xray_online). مجموع هر دو با سقف
        کاربر سنجیده می‌شود و IPهای جدیدتر VLESS بلاک می‌شوند.
        حلقه ocserv بالا اضافه ocserv را با شمارش ocserv قطع
        کرده است؛ اینجا اضافه باقی‌مانده از VLESS کم می‌شود.
        اکانت کاربر دست نمی‌خورد و سشن‌های ocserv هم در این
        پاس قطع نمی‌شوند.
        """
        try:
            vless_online = await get_xray_online()
        except Exception as e:
            logger.error(f"Error getting VLESS online status: {e}")
            vless_online = {}
        if not vless_online:
            return
        vless_users_result = await session.execute(
            select(User).where(User.vless_enabled == True)
        )
        for user in vless_users_result.scalars().all():
            try:
                info = vless_online.get(user.username)
                if not info:
                    continue
                vless_count = info.get("connections") or 0
                ocserv_count = len(user_connections.get(user.username, []))
                total = ocserv_count + vless_count
                if total <= user.max_connections:
                    continue
                first_seen = info.get("first_seen") or {}
                ips = info.get("ips") or []

                # جدیدترین IP اول — مثل ocserv که جدیدترین
                # سشن را قطع می‌کند. _newest_excess همان تعریف
                # «اضافه» را می‌دهد (مجموع − سقف، جدیدترین‌ها)؛
                # reversed همان ترتیب جدیدترین-اولِ قبلی را حفظ
                # می‌کند.
                excess_ips = _newest_excess(
                    ips, user.max_connections - ocserv_count,
                    key=lambda ip: _parse_first_seen(
                        first_seen.get(ip) if isinstance(first_seen, dict) else None
                    ),
                )
                blocked = 0
                for ip in reversed(excess_ips):
                    clean_ip = validated_ip(ip)
                    if clean_ip is None:
                        continue
                    if self._is_blocked(clean_ip):
                        continue
                    await self._temp_block_ip(
                        clean_ip, user.username, DEFAULT_BLOCK_SECONDS,
                        ports=VLESS_BLOCK_PORTS,
                    )
                    blocked += 1
                logger.warning(
                    f"User {user.username} had {total} connections, "
                    f"max allowed is {user.max_connections}. "
                    f"Blocked {blocked} newest VLESS IP(s)."
                )
            except Exception as e:
                logger.error(f"Error enforcing VLESS limit for {user.username}: {e}")

    async def check_connection_limits(self):
        """
        بررسی محدودیت تعداد اتصال همزمان هر کاربر
        قطع اتصالات اضافی
        """
        async with async_session() as session:
            try:
                # Get online users from OCServ
                online_users = await ocserv_service.get_online_users()

                # Group connections by username (shared helper; was
                # copy-pasted here and in traffic.update_user_traffic).
                user_connections = group_connections_by_username(online_users)

                await self._enforce_ocserv_limits(session, user_connections)
                await self._enforce_vless_limits(session, user_connections)

            except Exception as e:
                logger.error(f"Error checking connection limits: {e}")


# Singleton instance
quota_service = QuotaService()
