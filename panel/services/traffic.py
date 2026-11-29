"""
Traffic Monitoring Service
سرویس مانیتورینگ ترافیک
"""

import asyncio
from typing import Dict, Optional
from datetime import datetime
from pathlib import Path
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from models.database import async_session
from models.user import User
from models.connection_log import ConnectionLog
from services.ocserv import ocserv_service
from services.xray_online import get_xray_online
import logging
from logging.handlers import RotatingFileHandler
from config import settings

logger = logging.getLogger(__name__)

# Setup dedicated traffic logger
LOG_DIR = settings.log_dir
LOG_DIR.mkdir(parents=True, exist_ok=True)

traffic_logger = logging.getLogger("traffic_file")
traffic_logger.setLevel(logging.INFO)
traffic_handler = RotatingFileHandler(
    LOG_DIR / "traffic.log",
    maxBytes=10*1024*1024,
    backupCount=3,
    encoding="utf-8"
)
traffic_handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s"))
traffic_logger.addHandler(traffic_handler)

connection_logger = logging.getLogger("connections_file")
connection_logger.setLevel(logging.INFO)
conn_handler = RotatingFileHandler(
    LOG_DIR / "connections.log",
    maxBytes=10*1024*1024,
    backupCount=3,
    encoding="utf-8"
)
conn_handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s"))
connection_logger.addHandler(conn_handler)


class TrafficService:
    """
    سرویس مانیتورینگ ترافیک کاربران
    به‌روزرسانی دوره‌ای ترافیک مصرفی
    """
    
    def __init__(self):
        self._last_traffic: Dict[str, Dict[str, int]] = {}
        self._running = False
    
    def _format_bytes(self, bytes_val: int) -> str:
        """Format bytes to human readable"""
        for unit in ['B', 'KB', 'MB', 'GB']:
            if bytes_val < 1024:
                return f"{bytes_val:.1f}{unit}"
            bytes_val /= 1024
        return f"{bytes_val:.1f}TB"
    
    def _format_speed(self, bytes_per_sec: float) -> str:
        """Format speed to human readable"""
        for unit in ['B/s', 'KB/s', 'MB/s', 'GB/s']:
            if bytes_per_sec < 1024:
                return f"{bytes_per_sec:.1f}{unit}"
            bytes_per_sec /= 1024
        return f"{bytes_per_sec:.1f}TB/s"
    
    async def update_user_traffic(self, session: AsyncSession):
        """به‌روزرسانی ترافیک تمام کاربران آنلاین و اعمال فوری محدودیت‌ها"""
        try:
            online_users = await ocserv_service.get_online_users()

            # وضعیت آنلاین VLESS از access log خروی (در هر خطایی {} است
            # و منطق ocserv دقیقاً مثل قبل کار می‌کند).
            vless_online = await get_xray_online()

            # Group by username to count connections
            user_connections = {}
            for conn in online_users:
                username = conn.get('username')
                if username not in user_connections:
                    user_connections[username] = []
                user_connections[username].append(conn)

            for username, connections in user_connections.items():
                # Get user from database
                result = await session.execute(
                    select(User).where(User.username == username)
                )
                user = result.scalar_one_or_none()

                if not user:
                    continue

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
                    from datetime import timedelta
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
                    f"RX:{self._format_bytes(delta_rx)} ({self._format_speed(speed_rx)}) | "
                    f"TX:{self._format_bytes(delta_tx)} ({self._format_speed(speed_tx)}) | "
                    f"TOTAL:{self._format_bytes(user.used_traffic)}"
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
                        connection_logger.info(f"BLOCKED | USER:{username} | REASON:traffic_exceeded | LIMIT:{self._format_bytes(user.max_traffic)}")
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
            
            # Mark offline users — اما کاربرانی که فقط از VLESS وصل‌اند
            # (در لیست ocserv نیستند) آفلاین نمی‌شوند؛ وضعیتشان را
            # vless_online_task نگه می‌دارد. بدون این استثنا، این تسک
            # (هر ۱۰ ثانیه) کاربر VLESS را حداکثر ۱۰ ثانیه بعد از هر
            # به‌روزرسانی vless_online_task دوباره آفلاین می‌کرد و
            # داشبورد بین ۰ و ۱ چشمک می‌زد.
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
            
            # Remove offline users from tracking
            self._last_traffic = {
                k: v for k, v in self._last_traffic.items() 
                if k in online_usernames
            }
            
            await session.commit()
            
        except Exception as e:
            logger.error(f"Error updating traffic: {e}")
            await session.rollback()
    
    async def log_connection(
        self,
        session: AsyncSession,
        username: str,
        client_ip: str,
        vpn_ip: str,
        user_agent: str = ""
    ):
        """ثبت لاگ اتصال جدید"""
        try:
            # Get user ID
            result = await session.execute(
                select(User).where(User.username == username)
            )
            user = result.scalar_one_or_none()
            
            if not user:
                logger.warning(f"Unknown user connected: {username}")
                return
            
            # Create connection log
            log = ConnectionLog(
                user_id=user.id,
                username=username,
                client_ip=client_ip,
                vpn_ip=vpn_ip,
                user_agent=user_agent,
                connected_at=datetime.utcnow()
            )
            session.add(log)
            
            # Update user stats
            user.last_connection = datetime.utcnow()
            user.total_connections += 1
            user.is_online = True
            user.current_connections += 1
            
            await session.commit()
            logger.info(f"Logged connection for {username} from {client_ip}")
            
        except Exception as e:
            logger.error(f"Error logging connection: {e}")
            await session.rollback()
    
    async def log_disconnection(
        self,
        session: AsyncSession,
        username: str,
        reason: str = "",
        traffic_in: int = 0,
        traffic_out: int = 0
    ):
        """ثبت لاگ قطع اتصال"""
        try:
            # Find the active connection log
            result = await session.execute(
                select(ConnectionLog)
                .where(ConnectionLog.username == username)
                .where(ConnectionLog.disconnected_at == None)
                .order_by(ConnectionLog.connected_at.desc())
            )
            log = result.scalar_one_or_none()
            
            if log:
                log.disconnected_at = datetime.utcnow()
                log.disconnect_reason = reason
                log.traffic_in = traffic_in
                log.traffic_out = traffic_out
            
            # Update user online status
            stmt = (
                update(User)
                .where(User.username == username)
                .values(
                    current_connections=User.current_connections - 1,
                    is_online=False,
                    last_connection=datetime.utcnow()
                )
            )
            await session.execute(stmt)
            
            await session.commit()
            logger.info(f"Logged disconnection for {username}: {reason}")
            
        except Exception as e:
            logger.error(f"Error logging disconnection: {e}")
            await session.rollback()
    
    async def get_daily_traffic(self, session: AsyncSession) -> Dict[str, int]:
        """دریافت ترافیک امروز"""
        from datetime import date
        today = date.today()
        
        result = await session.execute(
            select(ConnectionLog)
            .where(ConnectionLog.connected_at >= datetime.combine(today, datetime.min.time()))
        )
        logs = result.scalars().all()
        
        total_in = sum(log.traffic_in for log in logs)
        total_out = sum(log.traffic_out for log in logs)
        
        return {"in": total_in, "out": total_out, "total": total_in + total_out}


# Singleton instance
traffic_service = TrafficService()
