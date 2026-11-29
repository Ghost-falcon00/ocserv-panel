"""
VLESS Service
سرویس ساخت لینک و مدیریت کاربران VLESS (Xray)

فقط مقادیر عمومی استفاده می‌شود (کلید عمومی Reality، shortId، SNI، پورت).
کلید خصوصی Reality هرگز در پنل نیست و فقط روی هاست (root) نگهداری می‌شود.
"""

import asyncio
import json
import logging
import os
import secrets
import string
import urllib.parse
import uuid
from pathlib import Path
from typing import Optional

from config import settings

logger = logging.getLogger(__name__)

# نام‌های نمایشی در لینک vless:// (هر خروجی یک نام جدا دارد)
EGRESS_NAMES = {
    "direct": "GHOST-VLESS-DIRECT",
    "warp": "GHOST-VLESS-WARP",
    "proton": "GHOST-VLESS-PROTON",
}

# برچسب فارسی هر خروجی برای UI
EGRESS_LABELS_FA = {
    "direct": "مستقیم",
    "warp": "وارپ",
    "proton": "پروتون",
}

# ترتیب نمایش خروجی‌ها در UI و پورتال
EGRESS_ORDER = ("direct", "warp", "proton")

# مسیر shim همگام‌سازی Xray (روی هاست با sudo و به‌عنوان root اجرا می‌شود)
XRAY_SYNC_SHIM = os.path.join(settings.PANEL_PATH, "bin", "xray-sync")

# فایل مقادیر عمومی VLESS — روی هاست توسط ادمین ساخته می‌شود.
# اگر نباشد، VLESS «پیکربندی نشده» تلقی می‌شود و UI همان را نشان می‌دهد.
VLESS_PUBLIC_PATH = Path(__file__).parent.parent / "vless_public.json"

_params_cache: Optional[dict] = None


def generate_uuid() -> str:
    """ساخت UUID تازه برای کاربر VLESS"""
    return str(uuid.uuid4())


def generate_config_token(length: int = 32) -> str:
    """ساخت توکن غیرقابل حدس برای لینک عمومی پورتال"""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def load_public_params(force_reload: bool = False) -> Optional[dict]:
    """
    خواندن مقادیر عمومی VLESS از vless_public.json.
    اگر فایل نباشد یا ناقص باشد، None برمی‌گرداند (VLESS پیکربندی نشده).
    """
    global _params_cache
    if _params_cache is not None and not force_reload:
        return _params_cache
    try:
        if not VLESS_PUBLIC_PATH.exists():
            return None
        data = json.loads(VLESS_PUBLIC_PATH.read_text(encoding="utf-8"))
        inbounds = data.get("inbounds") or {}
        if not data.get("endpoint") or not inbounds:
            return None
        _params_cache = data
        return data
    except Exception as e:
        logger.error(f"Failed to load VLESS public params: {e}")
        return None


def is_configured() -> bool:
    """آیا مقادیر عمومی VLESS موجود است؟"""
    return load_public_params() is not None


def build_vless_link(user_uuid: str, egress: str) -> Optional[str]:
    """ساخت لینک vless:// برای یک کاربر و یک خروجی مشخص."""
    params = load_public_params()
    if params is None:
        return None
    inbound = (params.get("inbounds") or {}).get(egress)
    if not inbound or not inbound.get("publicKey"):
        return None
    name = EGRESS_NAMES.get(egress, f"GHOST-VLESS-{egress.upper()}")
    query = {
        "encryption": "none",
        "flow": params.get("flow", "xtls-rprx-vision"),
        "security": "reality",
        "sni": params.get("sni", "www.microsoft.com"),
        "fp": params.get("fp", "chrome"),
        "pbk": inbound["publicKey"],
        "sid": inbound.get("shortId", ""),
        "type": "tcp",
    }
    qs = urllib.parse.urlencode(query)
    return (
        f"vless://{user_uuid}@{params['endpoint']}:{inbound['port']}"
        f"?{qs}#{urllib.parse.quote(name)}"
    )


def build_all_links(user_uuid: str) -> dict:
    """هر سه لینک خروجی برای یک کاربر (فقط خروجی‌های پیکربندی‌شده)."""
    links = {}
    for egress in EGRESS_ORDER:
        link = build_vless_link(user_uuid, egress)
        if link:
            links[egress] = link
    return links


def make_qr_png(link: str) -> bytes:
    """ساخت QR کد PNG از یک لینک (بایت‌های PNG برمی‌گرداند)."""
    import io

    import qrcode

    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(link)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_qr_data_url(link: str) -> str:
    """QR کد به‌صورت data URL (برای نمایش مستقیم در HTML)."""
    import base64

    return "data:image/png;base64," + base64.b64encode(make_qr_png(link)).decode("ascii")


async def run_xray_sync() -> tuple:
    """
    اجرای اسکریپت همگام‌سازی Xray با sudo (به‌عنوان root روی هاست).

    خودِ همگام‌سازی (خواندن DB، بازنویسی config.json، تست و ری‌استارت)
    در scripts/xray-sync.py انجام می‌شود؛ اینجا فقط آن را صدا می‌زند.
    اگر shim وجود نداشته باشد، sync ناموفق تلقی می‌شود (نه اینکه نادیده
    گرفته شود) تا ادمین متوجه شود Xray به‌روز نشده است.
    """
    if not os.path.exists(XRAY_SYNC_SHIM):
        msg = (
            "xray-sync shim not found; VLESS changes were saved in the DB "
            "but not applied to Xray"
        )
        logger.error(msg)
        return False, msg
    try:
        process = await asyncio.create_subprocess_exec(
            "sudo", XRAY_SYNC_SHIM,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        except asyncio.TimeoutError:
            process.kill()
            return False, "xray-sync timed out after 30s"
        out = stdout.decode("utf-8", errors="ignore").strip()
        err = stderr.decode("utf-8", errors="ignore").strip()
        if process.returncode == 0:
            logger.info(f"xray-sync OK: {out}")
            return True, out or "Xray synced"
        logger.error(f"xray-sync failed (rc={process.returncode}): {err or out}")
        return False, err or out or f"xray-sync failed (exit {process.returncode})"
    except Exception as e:
        logger.error(f"xray-sync execution failed: {e}")
        return False, str(e)
