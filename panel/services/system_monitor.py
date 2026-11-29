"""
System Monitor Service
مانیتورینگ منابع سرور (CPU, RAM, Disk)
"""
import psutil
import logging
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import datetime, timedelta

from models.system_metric import SystemMetric

logger = logging.getLogger(__name__)

# Initialize CPU tracking so interval=None works accurately
psutil.cpu_percent(interval=None)


def _snapshot() -> dict:
    """One live reading of CPU/RAM/disk (shared by collect_metrics
    and get_latest_metrics, which previously read the same three
    psutil values with two copies of the calls). cpu_percent with
    interval=None is "since the last call" regardless of the
    intervening virtual_memory/disk_usage reads, so the values are
    the same as before.
    """
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage('/')
    return {
        "cpu_percent": psutil.cpu_percent(interval=None),
        "ram_percent": mem.percent,
        "ram_used": mem.used,
        "ram_total": mem.total,
        "disk_percent": disk.percent,
        "disk_used": disk.used,
        "disk_total": disk.total,
    }


class SystemMonitorService:
    async def collect_metrics(self, session: AsyncSession):
        """جمع‌آوری و ذخیره متریک‌های فعلی"""
        try:
            snap = _snapshot()

            metric = SystemMetric(
                cpu_percent=snap["cpu_percent"],
                ram_percent=snap["ram_percent"],
                disk_percent=snap["disk_percent"]
            )
            session.add(metric)

            # پاک کردن داده‌های قدیمی‌تر از ۲۴ ساعت برای جلوگیری از حجیم شدن دیتابیس
            cutoff = datetime.utcnow() - timedelta(hours=24)
            await session.execute(
                delete(SystemMetric).where(SystemMetric.timestamp < cutoff)
            )

            await session.commit()
        except Exception as e:
            logger.error(f"Error collecting system metrics: {e}")
            await session.rollback()

    async def get_latest_metrics(self) -> dict:
        """گرفتن وضعیت لحظه‌ای برای داشبورد (خارج از DB برای سرعت بیشتر)"""
        try:
            return _snapshot()
        except Exception as e:
            logger.error(f"Error reading live metrics: {e}")
            return {}

monitor_service = SystemMonitorService()
