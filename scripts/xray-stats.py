#!/usr/bin/env python3
"""
xray-stats — خواندن ترافیک تجمعی کاربران VLESS از stats API خروی (اجرا به‌عنوان root)

این اسکریپت را پنل (به‌عنوان botdev) با sudo صدا می‌زند؛ خودش روی هاست
به‌عنوان root اجرا می‌شود:
    sudo <panel-root>/bin/xray-stats

نکته استقرار: shim ‏bin/xray-stats‏ و ورودی sudoers آن در ریپو نیستند؛
موقع دیپلوی روی هاست ساخته می‌شوند (دقیقاً مثل bin/xray-online):
    bin/xray-stats -> exec sudo /usr/bin/python3 <panel-root>/scripts/xray-stats.py "$@"
    /etc/sudoers.d/ghost-panel: botdev ALL=(ALL) NOPASSWD: <panel-root>/bin/xray-stats

چرا stats API؟ access log شمارنده بایت ندارد (داشبورد برای VLESS صفر
نشان می‌داد)؛ stats API شمارنده تجمعی uplink/downlink هر کاربر را
می‌دهد. شمارنده‌ها از زمان شروع Xray جمع می‌شوند و با ری‌استارت Xray
صفر می‌شوند — پنل دلتا را از روی دو خواندن متوالی حساب می‌کند و اگر
شمارنده کم شد (ری‌استارت)، دوباره baseline می‌گیرد و دلتای منفی اضافه
نمی‌کند (services/xray_stats.py).

خروجی: یک آبجکت JSON روی stdout:
    {"ghost": {"uplink": 34492, "downlink": 67964}}
uplink = بایت فرستاده‌شده از کاربر (آپلود)، downlink = بایت دریافتی
کاربر (دانلود) — همان جهت occtl (traffic_in=RX=uplink،
traffic_out=TX=downlink).

بدون آرگومان، بدون نوشتن، بدون دسترسی به دیتابیس. اگر Xray در دسترس
نباشد یا خروجی قابل پارس نباشد یا هر خطایی رخ دهد، `{}` چاپ می‌شود و
خروج ۰ است (پنل در هر خطایی `{}` می‌فهمد و هرگز exception بالا نمی‌آید).
"""

import json
import os
import shutil
import subprocess
import sys

XRAY_BIN = os.environ.get("XRAY_BIN", shutil.which("xray") or "/usr/local/bin/xray")
API_SERVER = os.environ.get("XRAY_API_SERVER", "127.0.0.1:10085")
PATTERN = os.environ.get("XRAY_STATS_PATTERN", "user>>>")
TIMEOUT_SECONDS = int(os.environ.get("XRAY_STATS_TIMEOUT", "10"))


def _to_int(value):
    """عدد صحیح از value (عدد یا رشته عددی)؛ در غیر این صورت None."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def collect() -> dict:
    """پرس‌وجو از stats API و ساخت نقشه ترافیک تجمعی کاربران."""
    try:
        result = subprocess.run(
            [XRAY_BIN, "api", "statsquery", f"--server={API_SERVER}", PATTERN],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    try:
        data = json.loads(result.stdout or "{}")
    except (ValueError, TypeError):
        return {}
    stats = data.get("stat") if isinstance(data, dict) else None
    if not isinstance(stats, list):
        return {}
    users = {}
    for entry in stats:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or ""
        value = _to_int(entry.get("value"))
        if value is None or value < 0:
            continue
        parts = str(name).split(">>>")
        # user>>><username>>>traffic>>><uplink|downlink>
        if len(parts) != 4 or parts[0] != "user" or parts[2] != "traffic":
            continue
        username, direction = parts[1], parts[3]
        if direction not in ("uplink", "downlink") or not username:
            continue
        users.setdefault(username, {"uplink": 0, "downlink": 0})
        users[username][direction] = value
    return users


def main() -> int:
    try:
        print(json.dumps(collect(), ensure_ascii=False))
    except Exception:
        # هر خطای غیرمنتظره هم `{}` می‌دهد، نه traceback و نه خروج غیرصفر.
        print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
