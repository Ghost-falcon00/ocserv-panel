#!/usr/bin/env python3
"""
xray-sync — همگام‌سازی کاربران VLESS و VMess (همراه اول) پنل با Xray (اجرا به‌عنوان root)

این اسکریپت را پنل (به‌عنوان botdev) با sudo صدا می‌زند؛ خودش روی هاست
به‌عنوان root اجرا می‌شود:
    sudo <panel-root>/bin/xray-sync

Panel root is self-located from this file (scripts/ is one level below
the panel root), so the script works wherever the repo is checked out;
PANEL_PATH in the environment still overrides it. (Previously the
default was the hardcoded "/home/botdev/ocserv-panel".)

کار اسکریپت:
  1. خواندن (username, vless_uuid) کاربران دارای vless_enabled=1
     و is_active=1 از SQLite پنل (فقط خواندنی، با retry برای قفل دیتابیس).
  2. بارگذاری /usr/local/etc/xray/config.json و جایگزینی لیست clients
     همه inbound های VLESS (بر اساس tag در vless_public.json) و همه
     inbound های VMess (بر اساس tag در vmess_public.json) با همان کاربران
     — با فرمت client مخصوص هر پروتکل.
  3. نوشتن کانفیگ جدید در فایل موقت، تست با `xray -test`، و فقط بعد
     از تست موفق: بکاپ کانفیگ قبلی (نگه‌داشتن ۳ نسخه آخر) + جایگزینی
     اتمیک (tmp + rename) + `systemctl restart xray`.

فیلد email هر client نام کاربر است؛ Xray همان را در access log
می‌نویسد و پنل از روی آن وضعیت آنلاین VLESS را می‌خواند
(scripts/xray-online.py) — پس در هر sync باید حفظ شود.

در هر خطا، با پیام واضح و کد خروج غیرصفر خارج می‌شود و کانفیگ خراب
هرگز جای کانفیگ سالم را نمی‌گیرد: پیش از جایگزینی با `xray -test`
تست می‌شود، و اگر ری‌استارت یا بررسی وضعیت بعد از جایگزینی شکست
بخورد، کانفیگ قبلی از بکاپ برگردانده و Xray دوباره ری‌استارت می‌شود.
هیچ کلید خصوصی یا رمزی اینجا نیست.
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# خروجی‌های VLESS از vless_public.json خوانده می‌شوند (تک‌منبع حقیقت)؛
# هر خروجی یک tag دارد که inbound متناظر در کانفیگ Xray را مشخص می‌کند.
# مقادیر خصوصی (کلید Reality) اینجا خوانده نمی‌شوند — فقط tag لازم است.
# خروجی‌های VMess (همراه اول) هم از vmess_public.json می‌آیند و همان
# کاربران را با فرمت client مخصوص VMess می‌گیرند.
def public_path(filename: str) -> Path:
    panel_path = os.environ.get("PANEL_PATH", str(PANEL_ROOT))
    return Path(panel_path) / "panel" / filename


def vless_public_path() -> Path:
    return public_path("vless_public.json")


def vmess_public_path() -> Path:
    return public_path("vmess_public.json")


def load_vless_tags() -> dict:
    """{tag: egress} از vless_public.json — تک‌منبع حقیقت خروجی‌ها."""
    path = vless_public_path()
    if not path.exists():
        raise FileNotFoundError(f"VLESS public params not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    inbounds = data.get("inbounds") or {}
    tags = {}
    for egress, inbound in inbounds.items():
        tag = (inbound or {}).get("tag")
        if tag:
            tags[tag] = egress
    if not tags:
        raise RuntimeError(f"no VLESS inbound tags in {path}")
    return tags


def load_vmess_tags() -> dict:
    """{tag: egress} از vmess_public.json — تک‌منبع حقیقت خروجی‌های همراه اول."""
    path = vmess_public_path()
    if not path.exists():
        raise FileNotFoundError(f"VMess public params not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    inbounds = data.get("inbounds") or {}
    tags = {}
    for egress, inbound in inbounds.items():
        tag = (inbound or {}).get("tag")
        if tag:
            tags[tag] = egress
    if not tags:
        raise RuntimeError(f"no VMess inbound tags in {path}")
    return tags

XRAY_CONFIG = Path("/usr/local/etc/xray/config.json")
XRAY_BIN = shutil.which("xray") or "/usr/local/bin/xray"
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
BACKUPS_TO_KEEP = 3

# Panel root, self-located from this file: scripts/ lives directly
# under the panel root. PANEL_PATH (environment) still wins.
PANEL_ROOT = Path(__file__).resolve().parent.parent


def _error(msg: str):
    """Print one error line (was the same print repeated ~8x in main)."""
    print(f"xray-sync: ERROR: {msg}", file=sys.stderr)


def panel_db_path() -> Path:
    panel_path = os.environ.get("PANEL_PATH", str(PANEL_ROOT))
    return Path(panel_path) / "panel" / "data" / "panel.db"


def load_vless_users(db_path: Path) -> list:
    """خواندن (username, vless_uuid) کاربران VLESS فعال از دیتابیس پنل (فقط خواندنی).

    فقط کاربرانی که هم vless_enabled=1 دارند و هم is_active=1 — کاربر
    غیرفعال‌شده (با دکمه فعال/غیرفعال یا هر مسیر دیگر) کلاینت Xray
    ندارد و نمی‌تواند وصل شود؛ فعال‌سازی دوباره با sync بعدی برمی‌گردد.
    """
    if not db_path.exists():
        raise FileNotFoundError(f"panel database not found: {db_path}")
    last_err = None
    for attempt in range(5):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
            try:
                rows = conn.execute(
                    "SELECT username, vless_uuid FROM users "
                    "WHERE vless_enabled = 1 AND vless_uuid IS NOT NULL "
                    "AND is_active = 1"
                ).fetchall()
            finally:
                conn.close()
            break
        except sqlite3.OperationalError as e:
            last_err = e
            time.sleep(0.5 * (attempt + 1))
    else:
        raise RuntimeError(f"could not read panel DB after retries: {last_err}")

    users = []
    seen_uuids = set()
    for username, value in rows:
        value = (value or "").strip()
        if UUID_RE.match(value) and value not in seen_uuids:
            seen_uuids.add(value)
            users.append(((username or "").strip(), value))
    return sorted(users, key=lambda item: item[1])


def prune_backups(config_dir: Path) -> None:
    """نگه‌داشتن فقط ۳ بکاپ آخر کانفیگ."""
    backups = sorted(config_dir.glob("config.json.bak.*"))
    for old in backups[:-BACKUPS_TO_KEEP]:
        try:
            old.unlink()
        except OSError:
            pass


def run(cmd: list, what: str) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        out = (result.stdout or "") + (result.stderr or "")
        raise RuntimeError(f"{what} failed (exit {result.returncode}): {out.strip()}")
    return (result.stdout or "").strip()


def main() -> int:
    try:
        users = load_vless_users(panel_db_path())
        vless_tags = load_vless_tags()
        vmess_tags = load_vmess_tags()
    except Exception as e:
        _error(str(e))
        return 1

    if not XRAY_CONFIG.exists():
        _error(f"Xray config not found: {XRAY_CONFIG}")
        return 1

    try:
        config = json.loads(XRAY_CONFIG.read_text(encoding="utf-8"))
    except Exception as e:
        _error(f"cannot parse {XRAY_CONFIG}: {e}")
        return 1

    inbounds = config.get("inbounds")
    if not isinstance(inbounds, list):
        _error("config has no inbounds list")
        return 1

    found = []
    found_vmess = []
    for inbound in inbounds:
        tag = inbound.get("tag")
        if tag in vless_tags:
            settings = inbound.setdefault("settings", {})
            # شکل هر client دقیقاً همان چیزی است که inbound ها دارند،
            # به‌علاوه email (نام کاربر): Xray آن را در access log
            # می‌نویسد و پنل از روی آن وضعیت آنلاین VLESS را می‌خواند.
            # بقیه فیلدهای inbound (realitySettings و ...) دست نخورده
            # می‌مانند.
            settings["clients"] = [
                {"id": u, "flow": "xtls-rprx-vision", "email": name}
                for name, u in users
            ]
            found.append(tag)
        elif tag in vmess_tags:
            # VMess فرمت client خودش را دارد: id + alterId + email
            # (نه flow). بقیه فیلدهای inbound (streamSettings و ...)
            # دست نخورده می‌مانند.
            settings = inbound.setdefault("settings", {})
            settings["clients"] = [
                {"id": u, "alterId": 0, "email": name}
                for name, u in users
            ]
            found_vmess.append(tag)

    missing = [t for t in vless_tags if t not in found]
    if missing:
        _error("VLESS inbounds missing from config: " + ", ".join(missing))
        return 1
    missing_vmess = [t for t in vmess_tags if t not in found_vmess]
    if missing_vmess:
        _error("VMess inbounds missing from config: " + ", ".join(missing_vmess))
        return 1

    # نوشتن کانفیگ جدید در فایل موقت و تست آن، پیش از جایگزینی.
    tmp_path = XRAY_CONFIG.with_suffix(".tmp.json")
    try:
        tmp_path.write_text(
            json.dumps(config, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        run([XRAY_BIN, "-test", "-config", str(tmp_path), "-format", "json"], "xray -test")
    except Exception as e:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        _error(str(e))
        return 1

    # تست موفق: بکاپ کانفیگ قبلی، جایگزینی اتمیک، ری‌استارت Xray.
    # اگر ری‌استارت یا بررسی وضعیت شکست بخورد، کانفیگ قبلی را از بکاپ
    # برمی‌گردانیم و Xray را دوباره ری‌استارت می‌کنیم — وگرنه کانفیگ
    # جدید (که Xray با آن بالا نیامده) سر جایش می‌ماند و Xray خاموش
    # است، با اینکه بکاپ سالم همان‌جا بود.
    backup = None
    replaced = False
    try:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = XRAY_CONFIG.with_name(f"config.json.bak.{stamp}")
        shutil.copy2(XRAY_CONFIG, backup)
        prune_backups(XRAY_CONFIG.parent)
        os.replace(tmp_path, XRAY_CONFIG)
        replaced = True
        run(["systemctl", "restart", "xray"], "systemctl restart xray")
        status = run(["systemctl", "is-active", "xray"], "systemctl is-active xray")
        if status != "active":
            raise RuntimeError(f"xray is not active after restart: {status}")
    except Exception as e:
        _error(str(e))
        if replaced and backup is not None:
            try:
                shutil.copy2(backup, XRAY_CONFIG)
                run(["systemctl", "restart", "xray"], "systemctl restart xray (rollback)")
                _error("rolled back to the previous config and restarted xray")
            except Exception as rollback_err:
                _error(f"rollback failed: {rollback_err}")
        return 1

    print(
        f"xray-sync: OK — {len(users)} user(s) synced to "
        f"{len(found)} VLESS inbound(s) + {len(found_vmess)} VMess inbound(s), "
        "xray restarted and active"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
