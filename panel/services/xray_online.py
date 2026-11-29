"""
Xray Online Service
خواندن وضعیت آنلاین کاربران VLESS از access log خروی

اسکریپت root-side ‏(scripts/xray-online.py)‏ از طریق shim با sudo اجرا
می‌شود — همان الگوی scripts/xray-sync.py + bin/xray-sync. لاگ متعلق
به کاربر xray است (دایرکتوری 700) و botdev مستقیم به آن دسترسی ندارد.

در هر خطایی (shim نباشد، تایم‌اوت، خروجی غیر JSON) دیکشنری خالی
برمی‌گردد و هرگز exception بالا نمی‌آید تا scheduler و API با آن نمیرند.
"""

import asyncio
import json
import logging
import os

from config import settings

logger = logging.getLogger(__name__)

# مسیر shim همگام‌سازی وضعیت آنلاین (روی هاست با sudo و به‌عنوان root اجرا می‌شود)
XRAY_ONLINE_SHIM = os.path.join(settings.PANEL_PATH, "bin", "xray-online")

TIMEOUT_SECONDS = 10


async def get_xray_online() -> dict:
    """
    وضعیت آنلاین کاربران VLESS از access log خروی.

    خروجی: {"<username>": {"connections": int, "ips": [...], "last_seen": str,
             "first_seen": {"<ip>": "<ISO>"}}}
    در هر خطایی {} برمی‌گردد.
    """
    if not os.path.exists(XRAY_ONLINE_SHIM):
        logger.error("xray-online shim not found; VLESS online status unavailable")
        return {}
    try:
        process = await asyncio.create_subprocess_exec(
            "sudo", XRAY_ONLINE_SHIM,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            process.kill()
            logger.error("xray-online timed out after 10s")
            return {}
        if process.returncode != 0:
            err = stderr.decode("utf-8", errors="ignore").strip()
            logger.error(f"xray-online failed (rc={process.returncode}): {err}")
            return {}
        try:
            data = json.loads(stdout.decode("utf-8", errors="ignore").strip() or "{}")
        except Exception:
            logger.error("xray-online returned invalid JSON")
            return {}
        if not isinstance(data, dict):
            return {}
        # فقط ورودی‌های سالم نگه داشته می‌شوند.
        cleaned = {}
        for username, info in data.items():
            if not isinstance(username, str) or not isinstance(info, dict):
                continue
            conns = info.get("connections")
            ips = info.get("ips") or []
            if not isinstance(conns, int) or conns <= 0:
                continue
            first_seen = info.get("first_seen") or {}
            if not isinstance(first_seen, dict):
                first_seen = {}
            cleaned[username] = {
                "connections": conns,
                "ips": [str(ip) for ip in ips if ip],
                "last_seen": str(info.get("last_seen") or ""),
                # اولین دیده‌شدن هر IP — برای مرتب‌سازی جدیدترین‌ها در
                # اجرای محدودیت (quota)؛ فیلدهای قدیمی دست نخورده‌اند.
                "first_seen": {
                    str(k): str(v) for k, v in first_seen.items() if k and v
                },
            }
        return cleaned
    except Exception as e:
        logger.error(f"xray-online execution failed: {e}")
        return {}
