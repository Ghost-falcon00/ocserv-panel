#!/usr/bin/env python3
"""
xray-online — خواندن وضعیت آنلاین کاربران VLESS از access log خروی (اجرا به‌عنوان root)

این اسکریپت را پنل (به‌عنوان botdev) با sudo صدا می‌زند؛ خودش روی هاست
به‌عنوان root اجرا می‌شود:
    sudo <panel-root>/bin/xray-online

نکته استقرار: shim ‏bin/xray-online‏ و ورودی sudoers آن در ریپو نیستند؛
موقع دیپلوی روی هاست ساخته می‌شوند (دقیقاً مثل bin/xray-sync):
    bin/xray-online -> exec sudo /usr/bin/python3 <panel-root>/scripts/xray-online.py "$@"
    /etc/sudoers.d/ocserv-panel: botdev ALL=(ALL) NOPASSWD: <panel-root>/bin/xray-online

چرا access log؟ آمار داخلی Xray (stats API) در این نسخه کار نمی‌کند
(inbound مخصوص API به‌جای سرویس API به outbound آزادی می‌رود)، پس
تنها مرجع درست برای «کی آنلاین است» لاگ دسترسی است.

فرمت هر خط VLESS در لاگ:
    2026/11/29 16:57:43.197959 from 5.202.26.38:27595 accepted tcp:149.154.175.56:443 [vless-reality-warp -> warp-out] email: ghost
بخش `email: <username>` فقط روی خط‌های VLESS می‌آید (xray-sync آن را
در client هر کاربر می‌نویسد)؛ خط‌های بدون email ترافیک کاربر نیستند
و نادیده گرفته می‌شوند.

خروجی: یک آبجکت JSON روی stdout:
    {"ghost": {"connections": 1, "ips": ["5.202.26.38"], "last_seen": "2026-11-29T16:57:43+00:00", "first_seen": {"5.202.26.38": "2026-11-29T16:57:40+00:00"}}}
کاربر آنلاین است اگر حداقل یک خط در ۹۰ ثانیه اخیر داشته باشد؛ تعداد
اتصال = تعداد IP مبدأ یکتا در همان پنجره. ساعت لاگ محلی سرور است (UTC).
`first_seen` اولین خط هر IP در پنجره است تا اجرای محدودیت (quota)
بتواند جدیدترین IP را تشخیص دهد و بلاک کند.

بدون آرگومان، بدون نوشتن، بدون دسترسی به دیتابیس. اگر لاگ نباشد یا
خالی باشد یا هر خطایی رخ دهد، `{}` چاپ می‌شود و خروج ۰ است (پنل در
هر خطایی `{}` می‌فهمد و هرگز exception بالا نمی‌آید).
"""

import json
import os
import re
import sys
from collections import deque
import ipaddress
from datetime import datetime, timedelta, timezone

ACCESS_LOG = os.environ.get(
    "XRAY_ACCESS_LOG", "/var/log/xray/access.log"
)
# پنجره آنلاین بودن (ثانیه) و تعداد خط‌های انتهای لاگ که خوانده می‌شود.
# ۳۰۰۰ خط در ترافیک بالا کمتر از پنجره ۹۰ ثانیه را پوشش می‌داد و
# کاربران آنلاین جا می‌ماندند؛ ۲۰۰۰۰ خط هنوز خواندنی محدود و ارزان
# است (چند مگابایت) و پنجره را در عمل کامل می‌کند.
WINDOW_SECONDS = int(os.environ.get("XRAY_ONLINE_WINDOW_SECONDS", "90"))
TAIL_LINES = int(os.environ.get("XRAY_ONLINE_TAIL_LINES", "20000"))

# timestamp + مبدأ (IP:port) + email کاربر در انتهای خط.
# مبدأ IPv6 به‌صورت [ip]:port می‌آید؛ براکت‌ها موقع استخراج حذف می‌شوند.
LINE_RE = re.compile(
    r"^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2})(?:\.\d+)?\s+from\s+(\S+)\s+accepted\b.*\bemail:\s*(\S+)\s*$"
)


def parse_source_ip(raw: str) -> str:
    """جدا کردن IP از «IP:port» (برای IPv6 براکت‌دار هم کار می‌کند).

    خط‌های UDP روی VLESS مبدأ را به‌صورت «tcp:<ip>:<port>» می‌نویسند —
    پیشوند transport را حذف می‌کنیم. فقط یک IP واقعی برگردانده می‌شود؛
    در غیر این صورت رشته خالی (خط نادیده گرفته می‌شود).

    ترتیب مهم است: پیشوند باید پیش از جدا کردن host و port حذف شود،
    وگرنه برای IPv6 براکت‌دار («tcp:[2001:db8::1]:443») اول rsplit
    براکت بسته را می‌خورد و «[2001:db8::1» باقی می‌ماند که IP معتبری
    نیست.
    """
    raw = raw.strip()
    for prefix in ("tcp:", "udp:"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    host = raw.rsplit(":", 1)[0].strip("[]")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return ""


def collect() -> dict:
    """خواندن انتهای لاگ و ساخت نقشه وضعیت آنلاین کاربران VLESS."""
    try:
        with open(ACCESS_LOG, "r", encoding="utf-8", errors="ignore") as f:
            lines = deque(f, TAIL_LINES)
    except (FileNotFoundError, OSError):
        return {}

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=WINDOW_SECONDS)

    users = {}
    for line in lines:
        match = LINE_RE.match(line.rstrip("\n"))
        if not match:
            continue
        ts_raw, src_raw, username = match.groups()
        try:
            ts = datetime.strptime(ts_raw, "%Y/%m/%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            continue
        if ts < cutoff:
            continue
        ip = parse_source_ip(src_raw)
        if not ip:
            continue
        entry = users.setdefault(
            username, {"ips": set(), "last_seen": ts, "first_seen": {}}
        )
        entry["ips"].add(ip)
        # اولین خط هر IP در پنجره = قدیمی‌ترین دیده‌شدنش؛ اجرای محدودیت
        # جدیدترین IP را از همین نقشه پیدا می‌کند.
        if ip not in entry["first_seen"] or ts < entry["first_seen"][ip]:
            entry["first_seen"][ip] = ts
        if ts > entry["last_seen"]:
            entry["last_seen"] = ts

    return {
        username: {
            "connections": len(info["ips"]),
            "ips": sorted(info["ips"]),
            "last_seen": info["last_seen"].isoformat(),
            "first_seen": {
                ip: ts.isoformat()
                for ip, ts in sorted(info["first_seen"].items())
            },
        }
        for username, info in sorted(users.items())
    }


def main() -> int:
    try:
        print(json.dumps(collect(), ensure_ascii=False))
    except Exception:
        # هر خطای غیرمنتظره هم `{}` می‌دهد، نه traceback و نه خروج غیرصفر.
        print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
