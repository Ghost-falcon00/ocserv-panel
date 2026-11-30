"""
VLESS Service
سرویس ساخت لینک و مدیریت کاربران VLESS (Xray)

فقط مقادیر عمومی استفاده می‌شود (کلید عمومی Reality، shortId، SNI، پورت).
کلید خصوصی Reality هرگز در پنل نیست و فقط روی هاست (root) نگهداری می‌شود.
"""

import asyncio
import base64
import json
import logging
import os
import secrets
import string
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from config import settings
from services._common import run_sudo_shim

logger = logging.getLogger(__name__)

# پرچم هر خروجی برای نام کانفیگ — به‌جای اسم کشور، پرچم می‌آید.
# «direct» و «warp» کشور نیستند: direct سرور فرانسه است (🇫🇷) و warp
# خروجی Cloudflare است (☁️). نام کانفیگ کوتاه است: «{پرچم} {نام کاربر}»
# برای عادی و «{پرچم} {نام کاربر} MCI» برای همراه اول؛ نام برند پنل
# در نام کانفیگ‌ها نیست — نام صاحب اشتراک می‌آید.
EGRESS_FLAGS = {
    "direct": "🇫🇷",
    "warp": "☁️",
    "ca": "🇨🇦",
    "jp": "🇯🇵",
    "mx": "🇲🇽",
    "nl": "🇳🇱",
    "us": "🇺🇸",
    "sg": "🇸🇬",
}

# برچسب فارسی هر خروجی برای UI
EGRESS_LABELS_FA = {
    "direct": "مستقیم",
    "warp": "وارپ",
    "ca": "کانادا",
    "jp": "ژاپن",
    "mx": "مکزیک",
    "nl": "هلند",
    "us": "آمریکا",
    "sg": "سنگاپور",
}

# توضیح فارسی هر خروجی برای پورتال
EGRESS_DESCS_FA = {
    "direct": "خروجی مستقیم از سرور",
    "warp": "خروجی از طریق Cloudflare WARP",
    "ca": "خروجی از طریق Proton VPN (کانادا)",
    "jp": "خروجی از طریق Proton VPN (ژاپن)",
    "mx": "خروجی از طریق Proton VPN (مکزیک)",
    "nl": "خروجی از طریق Proton VPN (هلند)",
    "us": "خروجی از طریق Proton VPN (آمریکا)",
    "sg": "خروجی از طریق Proton VPN (سنگاپور)",
}

# ترتیب نمایش خروجی‌ها در UI و پورتال — تک‌منبع حقیقت برای ترتیب خروجی‌ها.
EGRESS_ORDER = ("direct", "warp", "ca", "jp", "mx", "nl", "us", "sg")

# مسیر shim همگام‌سازی Xray (روی هاست با sudo و به‌عنوان root اجرا می‌شود)
XRAY_SYNC_SHIM = os.path.join(settings.PANEL_PATH, "bin", "xray-sync")

# Timeout for the xray-sync shim call (was inline in run_xray_sync).
XRAY_SYNC_TIMEOUT_SECONDS = 30

# فایل مقادیر عمومی VLESS — روی هاست توسط ادمین ساخته می‌شود.
# اگر نباشد، VLESS «پیکربندی نشده» تلقی می‌شود و UI همان را نشان می‌دهد.
VLESS_PUBLIC_PATH = Path(__file__).parent.parent / "vless_public.json"

# فایل مقادیر عمومی VMess (همراه اول / آروان) — روی هاست توسط ادمین
# ساخته می‌شود. اگر نباشد، VMess «پیکربندی نشده» تلقی می‌شود.
VMESS_PUBLIC_PATH = Path(__file__).parent.parent / "vmess_public.json"

_params_cache: Optional[dict] = None
_vmess_params_cache: Optional[dict] = None


def config_name(egress: str, username: str = "", mci: bool = False) -> str:
    """نام نمایشی کوتاه کانفیگ: «{پرچم} {نام کاربر}» (+ « MCI» برای همراه اول)."""
    flag = EGRESS_FLAGS.get(egress, "")
    name = f"{flag} {username}".strip() if username else flag
    if mci:
        name = f"{name} MCI".strip()
    return name or egress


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


def egress_tags() -> dict:
    """tag هر خروجی در Xray (از vless_public.json)؛ خالی اگر پیکربندی نشده باشد."""
    params = load_public_params()
    if params is None:
        return {}
    tags = {}
    for egress, inbound in (params.get("inbounds") or {}).items():
        tag = (inbound or {}).get("tag")
        if tag:
            tags[egress] = tag
    return tags


def load_vmess_params(force_reload: bool = False) -> Optional[dict]:
    """
    خواندن مقادیر عمومی VMess (همراه اول / آروان) از vmess_public.json.
    اگر فایل نباشد یا ناقص باشد، None برمی‌گرداند (VMess پیکربندی نشده).
    """
    global _vmess_params_cache
    if _vmess_params_cache is not None and not force_reload:
        return _vmess_params_cache
    try:
        if not VMESS_PUBLIC_PATH.exists():
            return None
        data = json.loads(VMESS_PUBLIC_PATH.read_text(encoding="utf-8"))
        inbounds = data.get("inbounds") or {}
        if not data.get("domain") or not inbounds:
            return None
        _vmess_params_cache = data
        return data
    except Exception as e:
        logger.error(f"Failed to load VMess public params: {e}")
        return None


def is_vmess_configured() -> bool:
    """آیا مقادیر عمومی VMess (همراه اول) موجود است؟"""
    return load_vmess_params() is not None


def vmess_egress_tags() -> dict:
    """tag هر خروجی VMess در Xray (از vmess_public.json)؛ خالی اگر پیکربندی نشده باشد."""
    params = load_vmess_params()
    if params is None:
        return {}
    tags = {}
    for egress, inbound in (params.get("inbounds") or {}).items():
        tag = (inbound or {}).get("tag")
        if tag:
            tags[egress] = tag
    return tags


def build_vless_link(user_uuid: str, egress: str, username: str = "") -> Optional[str]:
    """ساخت لینک vless:// برای یک کاربر و یک خروجی مشخص."""
    params = load_public_params()
    if params is None:
        return None
    inbound = (params.get("inbounds") or {}).get(egress)
    if not inbound or not inbound.get("publicKey"):
        return None
    name = config_name(egress, username)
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


def build_all_links(user_uuid: str, username: str = "") -> dict:
    """همه لینک‌های خروجی برای یک کاربر (فقط خروجی‌های پیکربندی‌شده، به ترتیب EGRESS_ORDER)."""
    links = {}
    for egress in EGRESS_ORDER:
        link = build_vless_link(user_uuid, egress, username)
        if link:
            links[egress] = link
    return links


def build_vmess_link(user_uuid: str, egress: str, username: str = "") -> Optional[str]:
    """
    ساخت لینک vmess:// (همراه اول / آروان) برای یک کاربر و یک خروجی مشخص.

    VMess روی WebSocket از پشت CDN آروان می‌آید (دامنه assets، پورت ۴۴۳،
    TLS)؛ UUID همان vless_uuid کاربر است — ستون تازه‌ای لازم نیست.
    """
    params = load_vmess_params()
    if params is None:
        return None
    inbound = (params.get("inbounds") or {}).get(egress)
    if not inbound or not inbound.get("path"):
        return None
    name = config_name(egress, username, mci=True)
    domain = params["domain"]
    payload = {
        "v": "2",
        "ps": name,
        "add": domain,
        "port": str(params.get("port", 443)),
        "id": user_uuid,
        "aid": "0",
        "scy": "auto",
        "net": "ws",
        "type": "none",
        "host": domain,
        "path": inbound["path"],
        "tls": "tls",
        "sni": domain,
    }
    encoded = base64.b64encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return f"vmess://{encoded}"


def build_all_vmess_links(user_uuid: str, username: str = "") -> dict:
    """همه لینک‌های VMess (همراه اول) برای یک کاربر، به ترتیب EGRESS_ORDER."""
    links = {}
    for egress in EGRESS_ORDER:
        link = build_vmess_link(user_uuid, egress, username)
        if link:
            links[egress] = link
    return links


def build_subscription(user_uuid: str, username: str = "") -> Optional[str]:
    """
    بدنه لینک سابسکریپشن: همه لینک‌های کاربر، هر کدام در یک خط،
    به‌صورت base64 (فرمت استاندارد سابسکریپشن کلاینت‌های V2Ray).
    اول ۸ لینک عادی VLESS، بعد ۸ لینک همراه اول (VMess) — هر دو به
    ترتیب EGRESS_ORDER. اگر لینکی ساخته نشد، None برمی‌گردد.
    """
    vless_links = build_all_links(user_uuid, username)
    vmess_links = build_all_vmess_links(user_uuid, username)
    lines = [
        vless_links[egress] for egress in EGRESS_ORDER if egress in vless_links
    ] + [
        vmess_links[egress] for egress in EGRESS_ORDER if egress in vmess_links
    ]
    if not lines:
        return None
    body = "\n".join(lines) + "\n"
    return base64.b64encode(body.encode("utf-8")).decode("ascii")


def format_bytes(num) -> str:
    """قالب‌بندی بایت به B/KB/MB/GB/TB (دو رقم اعشار، بدون صفر اضافی)."""
    value = float(max(0, int(num or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            text = f"{value:.2f}".rstrip("0").rstrip(".")
            return f"{text} {unit}"
        value /= 1024
    return f"{value:.2f} TB"


def format_remaining_time(delta) -> str:
    """قالب‌بندی زمان باقی‌مانده تا انقضا (روز/ساعت/دقیقه)."""
    total_seconds = int(delta.total_seconds())
    if total_seconds <= 0:
        return "منقضی شده"
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    if days > 0:
        return f"{days} روز" + (f" و {hours} ساعت" if hours else "")
    if hours > 0:
        minutes = rem // 60
        return f"{hours} ساعت" + (f" و {minutes} دقیقه" if minutes else "")
    return f"{max(1, rem // 60)} دقیقه"


def quota_summary(user) -> dict:
    """
    خلاصه حجم و زمان باقی‌مانده کاربر برای نمایش در پورتال و پنل.
    فقط از فیلدهای موجود User استفاده می‌شود (max_traffic، used_traffic،
    expire_date)؛ هیچ تغییری در دیتابیس نمی‌دهد.
    """
    remaining = user.traffic_remaining  # -1 یعنی نامحدود
    if remaining is None or remaining < 0:
        remaining_bytes = None
        remaining_text = "نامحدود"
    else:
        remaining_bytes = int(remaining)
        remaining_text = format_bytes(remaining_bytes)

    if user.expire_date is None:
        expire_text = "بدون انقضا"
        expired = False
        days_remaining = -1
    else:
        expired = bool(user.is_expired)
        days_remaining = user.days_remaining
        if expired:
            expire_text = "منقضی شده"
        else:
            expire_text = format_remaining_time(user.expire_date - datetime.now())

    return {
        "remaining_bytes": remaining_bytes,
        "remaining_text": remaining_text,
        "unlimited": remaining_bytes is None,
        "expire_text": expire_text,
        "expired": expired,
        "days_remaining": days_remaining,
        "used_traffic": int(user.used_traffic or 0),
        "max_traffic": int(user.max_traffic or 0),
    }


async def get_userinfo_values(session, user) -> tuple:
    """
    مقادیر هدر Subscription-Userinfo برای یک کاربر:
    (upload, download, total, expire).

    تفکیک آپلود/دانلود از مجموع ردیف‌های ConnectionLog می‌آید
    (traffic_in = آپلود کاربر، traffic_out = دانلود کاربر — همان قراردادی
    که داشبورد در /stats استفاده می‌کند). اگر هیچ ردیف لاگی نباشد ولی
    used_traffic بزرگ‌تر از صفر باشد، همه used_traffic به‌عنوان دانلود
    گزارش می‌شود و آپلود صفر است (fallback).

    total همان max_traffic است (0 یعنی نامحدود) و expire تاریخ انقضا به‌صورت
    Unix timestamp است (0 یعنی بدون انقضا). تاریخ ذخیره‌شده naive و به وقت
    سرور (UTC) است، پس برای timestamp به‌عنوان UTC خوانده می‌شود.
    """
    from sqlalchemy import func, select

    from models.connection_log import ConnectionLog

    result = await session.execute(
        select(
            func.coalesce(func.sum(ConnectionLog.traffic_in), 0),
            func.coalesce(func.sum(ConnectionLog.traffic_out), 0),
        ).where(ConnectionLog.user_id == user.id)
    )
    up, down = result.one()
    up, down = int(up or 0), int(down or 0)
    if up == 0 and down == 0 and (user.used_traffic or 0) > 0:
        down = int(user.used_traffic)

    total = int(user.max_traffic or 0)
    expire = 0
    if user.expire_date is not None:
        expire = int(user.expire_date.replace(tzinfo=timezone.utc).timestamp())
    return up, down, total, expire


def subscription_userinfo_header(upload: int, download: int, total: int, expire: int) -> str:
    """ساخت مقدار هدر Subscription-Userinfo."""
    return (
        f"upload={int(upload)}; download={int(download)}; "
        f"total={int(total)}; expire={int(expire)}"
    )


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
    return "data:image/png;base64," + base64.b64encode(make_qr_png(link)).decode("ascii")


async def run_xray_sync() -> tuple:
    """
    اجرای اسکریپت همگام‌سازی Xray با sudo (به‌عنوان root روی هاست).

    خودِ همگام‌سازی (خواندن DB، بازنویسی config.json، تست و ری‌استارت)
    در scripts/xray-sync.py انجام می‌شود؛ اینجا فقط آن را صدا می‌زند.
    اگر shim وجود نداشته باشد، sync ناموفق تلقی می‌شود (نه اینکه نادیده
    گرفته شود) تا ادمین متوجه شود Xray به‌روز نشده است.

    The subprocess/timeout plumbing now lives in services._common
    (shared with services/xray_online.py); messages and return
    shapes are unchanged.
    """
    if not os.path.exists(XRAY_SYNC_SHIM):
        msg = (
            "xray-sync shim not found; VLESS changes were saved in the DB "
            "but not applied to Xray"
        )
        logger.error(msg)
        return False, msg
    try:
        try:
            returncode, out, err = await run_sudo_shim(
                XRAY_SYNC_SHIM, XRAY_SYNC_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            return False, "xray-sync timed out after 30s"
        if returncode == 0:
            logger.info(f"xray-sync OK: {out}")
            return True, out or "Xray synced"
        logger.error(f"xray-sync failed (rc={returncode}): {err or out}")
        return False, err or out or f"xray-sync failed (exit {returncode})"
    except Exception as e:
        logger.error(f"xray-sync execution failed: {e}")
        return False, str(e)


async def sync_xray_after_quota_change(reason: str) -> None:
    """Best-effort Xray sync after a quota-driven active-state change.

    Called by the traffic poller (services/traffic.py) and the
    periodic quota check (services/quota.py) after they commit a
    deactivation (traffic-exceeded / expired) or a re-activation
    (auto traffic reset). The sync is what actually removes a
    deactivated user's UUID from the VLESS + VMess inbounds — the
    DB flag alone does not block them, Xray only checks its client
    lists.

    Best-effort by design: the DB change is already committed when
    this runs, so a sync failure must not roll it back or crash the
    caller. The DB change stands and the next enforcement pass
    retries the sync.
    """
    try:
        ok, message = await run_xray_sync()
    except Exception as e:
        logger.warning(
            f"xray-sync error after quota change ({reason}): {e} — "
            "DB change stands; sync will be retried next pass"
        )
        return
    if ok:
        logger.info(f"xray-sync OK after quota change ({reason}): {message}")
    else:
        logger.warning(
            f"xray-sync FAILED after quota change ({reason}): {message} — "
            "DB change stands; sync will be retried next pass"
        )
