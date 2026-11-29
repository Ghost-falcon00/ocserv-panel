"""
Quota Enforcement Service
سرویس اعمال محدودیت‌ها - با پشتیبانی از ریست خودکار
"""

import asyncio
import ipaddress
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from models.database import async_session
from models.user import User
from services.ocserv import ocserv_service
from services.xray_online import get_xray_online
import logging

logger = logging.getLogger(__name__)

# Resolve absolute paths for system binaries to prevent FileNotFoundError
# in systemd services (same pattern as FirewallService).
CMD_IPTABLES = shutil.which("iptables") or "/sbin/iptables"
CMD_SS = shutil.which("ss") or "/usr/bin/ss"


def _validated_ip(ip) -> str | None:
    """Return the normalized IP string, or None (with a log line) if
    the value is not a valid IPv4/IPv6 address. Callers must not run
    any command -- or write the value anywhere -- when this is None.
    """
    try:
        return str(ipaddress.ip_address(str(ip).strip()))
    except ValueError:
        logger.warning("Refusing to act on invalid IP %r", ip)
        return None


class QuotaService:
    """
    سرویس اعمال محدودیت‌های حجم و زمان
    شامل:
    - بررسی دوره‌ای و قطع کاربران متخلف
    - ریست خودکار حجم بر اساس دوره
    - کنترل تعداد اتصال همزمان per-user
    """
    
    BLOCKED_FILE = "/etc/ocserv/blocked_ips.txt"
    
    def __init__(self):
        self._blocked_ips = {}  # IP -> {unblock_time, username, reason}
    
    async def _temp_block_ip(self, ip: str, username: str = "", seconds: int = 86400, ports: tuple = (443,)):
        """
        بلاک موقت IP با فایل - برای OCServ connect-script
        پیشفرض: 1 روز (86400 ثانیه)
        ports: پورت‌های TCP که با iptables بلاک می‌شوند؛ پیشفرض (443,)
        رفتار ocserv را دقیقاً حفظ می‌کند. برای VLESS از (8444, 8445, 8446)
        استفاده می‌شود تا اتصال‌های Xray هم قطع شوند.
        """
        try:
            # Validate before the IP reaches any file or command:
            # it comes from ocserv session data, not from us.
            ip = _validated_ip(ip)
            if ip is None:
                return

            # اگر همین IP هنوز بلاک است، رول تکراری نمی‌سازیم و تسک
            # آنبلاک تکراری هم نمی‌سازیم. اگر پورت‌های تازه‌ای خواسته
            # شده‌اند (مثلاً اول برای ocserv بلاک شده و حالا برای VLESS)،
            # فقط همان پورت‌های جاافتاده اضافه می‌شوند و رکورد به‌روز
            # می‌شود؛ آنبلاک همان یک تسک قبلی همه‌شان را برمی‌دارد.
            existing = self._blocked_ips.get(ip)
            if existing is not None and existing.get("unblock_time", datetime.min) > datetime.now():
                stored_ports = tuple(existing.get("ports", (443,)) or (443,))
                missing = [p for p in ports if p not in stored_ports]
                if not missing:
                    logger.info(f"IP {ip} is already blocked until {existing['unblock_time']}; skipping")
                    return
                for port in missing:
                    subprocess.run(
                        [CMD_IPTABLES, "-I", "INPUT", "-s", ip,
                         "-p", "tcp", "--dport", str(port), "-j", "DROP"],
                        check=False, stderr=subprocess.DEVNULL,
                    )
                existing["ports"] = stored_ports + tuple(missing)
                logger.info(f"IP {ip} already blocked; added ports {missing}")
                return

            # Add IP to blocked file (OCServ connect-script will check this)
            with open(self.BLOCKED_FILE, "a") as f:
                f.write(f"{ip}\n")

            # Also try iptables as backup (argument list, no shell;
            # stderr silenced and failure tolerated, as before with
            # "2>/dev/null || true").
            for port in ports:
                subprocess.run(
                    [CMD_IPTABLES, "-I", "INPUT", "-s", ip,
                     "-p", "tcp", "--dport", str(port), "-j", "DROP"],
                    check=False, stderr=subprocess.DEVNULL,
                )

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
    
    async def _unblock_ip_later(self, ip: str, seconds: int):
        """رفع بلاک IP بعد از مدت مشخص"""
        await asyncio.sleep(seconds)
        await self.unblock_ip(ip)
    
    async def _unlock_user_later(self, username: str, seconds: int):
        """آنلاک کاربر بعد از مدت مشخص"""
        await asyncio.sleep(seconds)
        try:
            await ocserv_service.unlock_user(username)
            logger.info(f"Auto-unlocked user {username} after {seconds} seconds")
        except Exception as e:
            logger.error(f"Error unlocking user {username}: {e}")
    
    async def unblock_ip(self, ip: str) -> bool:
        """رفع بلاک IP - دستی یا خودکار"""
        try:
            ip = _validated_ip(ip)
            if ip is None:
                return False

            # Remove IP from blocked file
            try:
                with open(self.BLOCKED_FILE, "r") as f:
                    lines = f.readlines()
                with open(self.BLOCKED_FILE, "w") as f:
                    for line in lines:
                        if line.strip() != ip:
                            f.write(line)
            except FileNotFoundError:
                pass

            # Remove iptables rules as backup (argument list, no shell).
            # دقیقاً همان رول‌هایی حذف می‌شوند که موقع بلاک اضافه شده‌اند
            # (پورت‌ها در رکورد _blocked_ips ذخیره شده‌اند؛ اگر رکوردی
            # نباشد، رفتار قدیمی — فقط 443 — حفظ می‌شود).
            ports = (443,)
            if ip in self._blocked_ips:
                ports = tuple(self._blocked_ips[ip].get("ports", (443,)) or (443,))
            for port in ports:
                subprocess.run(
                    [CMD_IPTABLES, "-D", "INPUT", "-s", ip,
                     "-p", "tcp", "--dport", str(port), "-j", "DROP"],
                    check=False, stderr=subprocess.DEVNULL,
                )
            
            if ip in self._blocked_ips:
                del self._blocked_ips[ip]
            
            logger.info(f"Unblocked IP {ip}")
            return True
        except Exception as e:
            logger.error(f"Error unblocking IP {ip}: {e}")
            return False
    
    def get_blocked_ips(self) -> list:
        """دریافت لیست IP های بلاک شده"""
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
                    "ports": list(info.get("ports", (443,))),
                })
            else:
                # Expired, remove from dict
                del self._blocked_ips[ip]
        
        return result
    
    async def check_quotas(self):
        """بررسی محدودیت‌های تمام کاربران"""
        async with async_session() as session:
            try:
                # Get all active users
                result = await session.execute(
                    select(User).where(User.is_active == True)
                )
                users = result.scalars().all()
                
                now = datetime.now()
                
                for user in users:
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
                    
                    # Disconnect if needed
                    if should_disconnect and user.is_online:
                        await ocserv_service.disconnect_user(user.username)
                        await ocserv_service.lock_user(user.username)
                        logger.info(f"Disconnected and locked user {user.username}: {reason}")
                
                await session.commit()
                
            except Exception as e:
                logger.error(f"Error checking quotas: {e}")
                await session.rollback()
    
    async def check_connection_limits(self):
        """
        بررسی محدودیت تعداد اتصال همزمان هر کاربر
        قطع اتصالات اضافی
        """
        async with async_session() as session:
            try:
                # Get online users from OCServ
                online_users = await ocserv_service.get_online_users()
                
                # Group connections by username
                user_connections = {}
                for conn in online_users:
                    username = conn.get("username")
                    if username not in user_connections:
                        user_connections[username] = []
                    user_connections[username].append(conn)
                
                # Check each user's connection count
                for username, connections in user_connections.items():
                    result = await session.execute(
                        select(User).where(User.username == username)
                    )
                    user = result.scalar_one_or_none()
                    
                    if user and len(connections) > user.max_connections:
                        # Sort connections by ID (higher ID = newer connection)
                        sorted_connections = sorted(connections, key=lambda x: x.get("id", 0))
                        
                        # قطع اتصالات جدید (آخرین‌ها) - نه قدیمی‌ها
                        excess_count = len(connections) - user.max_connections
                        # Take the LAST (newest) connections to disconnect
                        connections_to_disconnect = sorted_connections[-excess_count:]
                        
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
                                        await self._temp_block_ip(client_ip, username, 86400)
                        
                        logger.warning(
                            f"User {username} had {len(connections)} connections, "
                            f"max allowed is {user.max_connections}. Disconnected {excess_count} newest."
                        )

                # ═══════════════════════════════════════════════════════
                # VLESS: اجرای محدودیت تعداد اتصال — مثل ocserv
                # ═══════════════════════════════════════════════════════
                # ocserv فقط سشن‌های خودش را می‌بیند؛ اتصال‌های VLESS از
                # access log می‌آیند (xray_online). مجموع هر دو با سقف
                # کاربر سنجیده می‌شود و IPهای جدیدتر VLESS بلاک می‌شوند.
                # حلقه ocserv بالا اضافه ocserv را با شمارش ocserv قطع
                # کرده است؛ اینجا اضافه باقی‌مانده از VLESS کم می‌شود.
                # اکانت کاربر دست نمی‌خورد و سشن‌های ocserv هم در این
                # پاس قطع نمی‌شوند.
                try:
                    vless_online = await get_xray_online()
                except Exception as e:
                    logger.error(f"Error getting VLESS online status: {e}")
                    vless_online = {}
                if vless_online:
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
                            excess = total - user.max_connections
                            first_seen = info.get("first_seen") or {}
                            ips = info.get("ips") or []

                            def _first_seen_ts(ip: str) -> datetime:
                                raw = first_seen.get(ip) if isinstance(first_seen, dict) else None
                                if not raw:
                                    return datetime.min.replace(tzinfo=timezone.utc)
                                try:
                                    parsed = datetime.fromisoformat(str(raw))
                                except ValueError:
                                    return datetime.min.replace(tzinfo=timezone.utc)
                                if parsed.tzinfo is None:
                                    parsed = parsed.replace(tzinfo=timezone.utc)
                                return parsed

                            # جدیدترین IP اول — مثل ocserv که جدیدترین
                            # سشن را قطع می‌کند.
                            newest_first = sorted(ips, key=_first_seen_ts, reverse=True)
                            blocked = 0
                            for ip in newest_first[:excess]:
                                clean_ip = _validated_ip(ip)
                                if clean_ip is None:
                                    continue
                                existing = self._blocked_ips.get(clean_ip)
                                if existing is not None and existing.get("unblock_time", datetime.min) > datetime.now():
                                    continue
                                await self._temp_block_ip(
                                    clean_ip, user.username, 86400,
                                    ports=(8444, 8445, 8446),
                                )
                                blocked += 1
                            logger.warning(
                                f"User {user.username} had {total} connections, "
                                f"max allowed is {user.max_connections}. "
                                f"Blocked {blocked} newest VLESS IP(s)."
                            )
                        except Exception as e:
                            logger.error(f"Error enforcing VLESS limit for {user.username}: {e}")
                
            except Exception as e:
                logger.error(f"Error checking connection limits: {e}")
    
    async def reset_user_quota(
        self, 
        session: AsyncSession, 
        user_id: int, 
        new_traffic: int = None
    ) -> bool:
        """
        ریست کردن حجم کاربر
        new_traffic: حجم جدید (bytes) - None = حفظ محدودیت فعلی
        """
        try:
            result = await session.execute(
                select(User).where(User.id == user_id)
            )
            user = result.scalar_one_or_none()
            
            if not user:
                return False
            
            # استفاده از متد مدل
            user.reset_traffic()
            
            if new_traffic is not None:
                user.max_traffic = new_traffic
            
            user.is_active = True
            
            # Unlock in OCServ
            await ocserv_service.unlock_user(user.username)
            
            await session.commit()
            logger.info(f"Reset quota for user {user.username}")
            return True
            
        except Exception as e:
            logger.error(f"Error resetting quota: {e}")
            await session.rollback()
            return False
    
    async def extend_user_expiry(
        self, 
        session: AsyncSession, 
        user_id: int, 
        days: int = None,
        new_expire_date: datetime = None
    ) -> bool:
        """
        تمدید تاریخ انقضای کاربر
        days: تعداد روز اضافه
        new_expire_date: تاریخ جدید (اگر days نباشد)
        """
        try:
            result = await session.execute(
                select(User).where(User.id == user_id)
            )
            user = result.scalar_one_or_none()
            
            if not user:
                return False
            
            if days:
                user.extend_days(days)
            elif new_expire_date:
                user.expire_date = new_expire_date
            
            user.is_active = True
            
            # Unlock in OCServ
            await ocserv_service.unlock_user(user.username)
            
            await session.commit()
            logger.info(f"Extended expiry for user {user.username}")
            return True
            
        except Exception as e:
            logger.error(f"Error extending expiry: {e}")
            await session.rollback()
            return False
    
    async def get_users_near_limit(
        self, 
        session: AsyncSession, 
        traffic_threshold: float = 0.8,
        days_threshold: int = 3
    ) -> list:
        """
        دریافت کاربرانی که به محدودیت نزدیک هستند
        traffic_threshold: آستانه حجم (0.8 = 80%)
        days_threshold: آستانه روز تا انقضا
        """
        try:
            result = await session.execute(
                select(User).where(User.is_active == True)
            )
            users = result.scalars().all()
            
            alerts = []
            
            for user in users:
                # Check traffic
                if user.max_traffic > 0:
                    percent = user.used_traffic / user.max_traffic
                    if percent >= traffic_threshold:
                        alerts.append({
                            "username": user.username,
                            "user_id": user.id,
                            "type": "traffic",
                            "severity": "critical" if percent >= 0.95 else "warning",
                            "message": f"ترافیک: {percent*100:.1f}% مصرف شده",
                            "percent": percent * 100
                        })
                
                # Check expiry
                if user.expire_date:
                    days_left = (user.expire_date - datetime.now()).days
                    if 0 < days_left <= days_threshold:
                        alerts.append({
                            "username": user.username,
                            "user_id": user.id,
                            "type": "expiry",
                            "severity": "critical" if days_left <= 1 else "warning",
                            "message": f"انقضا: {days_left} روز باقی‌مانده",
                            "days_left": days_left
                        })
            
            return alerts
            
        except Exception as e:
            logger.error(f"Error getting users near limit: {e}")
            return []
    
    async def get_quota_stats(self, session: AsyncSession) -> dict:
        """آمار کلی محدودیت‌ها"""
        try:
            result = await session.execute(select(User))
            users = result.scalars().all()
            
            total = len(users)
            expired = sum(1 for u in users if u.is_expired)
            traffic_exceeded = sum(1 for u in users if u.is_traffic_exceeded)
            active = sum(1 for u in users if u.can_connect)
            online = sum(1 for u in users if u.is_online)
            
            return {
                "total_users": total,
                "active_users": active,
                "online_users": online,
                "expired_users": expired,
                "traffic_exceeded_users": traffic_exceeded,
                "inactive_users": total - active
            }
            
        except Exception as e:
            logger.error(f"Error getting quota stats: {e}")
            return {}


# Singleton instance
quota_service = QuotaService()
