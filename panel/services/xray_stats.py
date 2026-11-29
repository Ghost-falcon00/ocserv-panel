"""
Xray Stats Service
خواندن ترافیک تجمعی کاربران VLESS از stats API خروی + انباشت دلتا

دو بخش:

1. سرویس خواندن (get_xray_stats): اسکریپت root-side ‏(scripts/xray-stats.py)
   از طریق shim با sudo اجرا می‌شود — همان الگوی
   scripts/xray-online.py + bin/xray-online. در هر خطایی دیکشنری خالی
   برمی‌گردد و هرگز exception بالا نمی‌آید.

2. انباشت‌کننده (VlessTrafficAccumulator): هر ۳۰ ثانیه (از
   vless_online_task در app.py) شمارنده‌های تجمعی را می‌خواند، دلتا را
   نسبت به خواندن قبلی حساب می‌کند و به User.used_traffic و ردیف
   روزانه ConnectionLog کاربر اضافه می‌کند تا /stats و /traffic-chart
   برای VLESS واقعی شوند. شمارنده‌ها با ری‌استارت Xray صفر می‌شوند؛
   اگر شمارنده کم شد، دلتای منفی اضافه نمی‌شود و baseline تازه گرفته
   می‌شود. بایت‌های ocserv (از occtl) و VLESS (از API) دو جریان جدا
   هستند، پس جمع هر دو برای کاربر دوگانه درست است و هیچ بایتی دو بار
   شمرده نمی‌شود.
"""

import asyncio
import json
import logging
import os
from datetime import date, datetime

from sqlalchemy import select

from config import settings
from models.connection_log import ConnectionLog
from models.user import User
from services._common import run_sudo_shim

logger = logging.getLogger(__name__)

# مسیر shim آمار VLESS (روی هاست با sudo و به‌عنوان root اجرا می‌شود)
XRAY_STATS_SHIM = os.path.join(settings.PANEL_PATH, "bin", "xray-stats")

TIMEOUT_SECONDS = 10

# user_agent ردیف‌های VLESS در ConnectionLog — همان برچسبی که
# api/dashboard.py برای ردیف VLESS می‌سازد. ردیف ocserv user_agent
# واقعی کلاینت را دارد؛ این مقدار ثابت، ردیف VLESS را از آن جدا می‌کند.
VLESS_LOG_USER_AGENT = "VLESS"


def _clean_stats(data) -> dict:
    """Keep only well-formed entries from the shim's JSON output.

    Extracted from get_xray_stats so the validation rules (dict,
    non-negative int ``uplink``/``downlink``) are a named unit.
    """
    if not isinstance(data, dict):
        return {}
    cleaned = {}
    for username, info in data.items():
        if not isinstance(username, str) or not username:
            continue
        if not isinstance(info, dict):
            continue
        uplink = info.get("uplink")
        downlink = info.get("downlink")
        if not isinstance(uplink, int) or uplink < 0:
            continue
        if not isinstance(downlink, int) or downlink < 0:
            continue
        cleaned[username] = {"uplink": uplink, "downlink": downlink}
    return cleaned


async def _fetch_stats_raw() -> dict | None:
    """خواندن شمارنده‌های تجمعی از shim؛ None یعنی «این دوره را رد کن».

    None با {} فرق دارد: {} یعنی API جواب داده و هیچ کاربری ترافیک
    ندارد؛ None یعنی shim/API در دسترس نیست و snapshot قبلی باید حفظ
    شود — اگر snapshot با {} (یا صفر) بازنویسی شود، خواندن موفق بعدی
    کل شمارنده تجمعی را یک بار دیگر به‌عنوان دلتا می‌شمارد. همان
    قرارداد None در services/ocserv.py::get_user_traffic.
    """
    if not os.path.exists(XRAY_STATS_SHIM):
        logger.error("xray-stats shim not found; VLESS traffic unavailable")
        return None
    try:
        try:
            returncode, stdout, stderr = await run_sudo_shim(
                XRAY_STATS_SHIM, TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            logger.error("xray-stats timed out after 10s")
            return None
        if returncode != 0:
            logger.error(f"xray-stats failed (rc={returncode}): {stderr}")
            return None
        try:
            data = json.loads(stdout or "{}")
        except Exception:
            logger.error("xray-stats returned invalid JSON")
            return None
        return _clean_stats(data)
    except Exception as e:
        logger.error(f"xray-stats execution failed: {e}")
        return None


async def get_xray_stats() -> dict:
    """ترافیک تجمعی کاربران VLESS از stats API خروی.

    خروجی: {"<username>": {"uplink": int, "downlink": int}}
    در هر خطایی {} برمی‌گردد.
    """
    return await _fetch_stats_raw() or {}


class VlessTrafficAccumulator:
    """
    انباشت دلتای ترافیک VLESS در used_traffic و ردیف روزانه ConnectionLog.

    یک ردیف ConnectionLog برای هر کاربر در هر روز (user_agent="VLESS")
    باز می‌شود و دلتای هر دوره به traffic_in/traffic_out آن اضافه
    می‌شود؛ پس today_traffic و نمودار ترافیک، ترافیک هر روز را به همان
    روز نسبت می‌دهند حتی اگر اتصال کاربر از نیمه‌شب هم بگذرد. ردیف وقتی
    بسته می‌شود که کاربر دو دوره متوالی در نقشه آنلاین access log دیده
    نشود و در همان دوره ترافیکی هم نداشته باشد (یک خواندن ناموفق/خالی
    به‌تنهایی ردیف را نمی‌بندد).
    """

    def __init__(self):
        # Last stats-API snapshot per user (also read by
        # api/dashboard.py for live speeds — the attribute name is part
        # of that call site, keep it).
        self._last_stats = {}
        # Open VLESS ConnectionLog row id per (username, date) — one
        # row per user per day.
        self._daily_logs = {}
        # Consecutive polls a user with an open row was absent from the
        # access-log online map.
        self._offline_polls = {}

    def get_last_stats(self) -> dict:
        """Public read of the per-user stats + speed cache.

        api/dashboard.py reads this for live VLESS speeds, the same way
        it reads traffic_service.get_last_traffic() for ocserv speeds.
        """
        return self._last_stats

    async def _today_log(self, session, user, today, today_start, online_map):
        """Find or create today's VLESS ConnectionLog row for a user.

        One open row per user: an already-open row is reused (and its
        client IP backfilled when the access log has since seen it),
        never a second one. A row created while the access log had no
        IP for the user yet keeps client_ip empty only until the IP is
        known — so "—" in recent connections means genuinely unknown,
        not a row that was created too early. An open row from a
        previous day (connected across midnight, or a stale row the
        in-memory rollover never saw, e.g. after a panel restart) is
        closed first, so today's row is the only open one.
        """
        key = (user.username, today.isoformat())
        info = online_map.get(user.username) or {}
        ips = info.get("ips") or []
        new_ip = ips[0] if ips else None

        def _backfill_ip(log):
            if new_ip and not log.client_ip:
                log.client_ip = new_ip

        log_id = self._daily_logs.get(key)
        if log_id is not None:
            result = await session.execute(
                select(ConnectionLog).where(ConnectionLog.id == log_id)
            )
            log = result.scalar_one_or_none()
            if log is not None and log.disconnected_at is None:
                _backfill_ip(log)
                return log
            # Row was closed/deleted meanwhile; fall through and
            # find-or-create a fresh one.
            self._daily_logs.pop(key, None)

        # Survive a panel restart: reuse an open VLESS row if one
        # already exists (the in-memory cache is empty after a
        # restart). The search is deliberately not restricted to
        # today: an open row from a previous day would otherwise be
        # missed and a second open row created next to it. Every
        # other open row is closed, so at most one stays open.
        result = await session.execute(
            select(ConnectionLog).where(
                ConnectionLog.username == user.username,
                ConnectionLog.user_agent == VLESS_LOG_USER_AGENT,
                ConnectionLog.disconnected_at.is_(None),
            ).order_by(ConnectionLog.connected_at.desc())
        )
        open_rows = result.scalars().all()
        reuse = None
        for row in open_rows:
            if (reuse is None and row.connected_at is not None
                    and row.connected_at >= today_start):
                reuse = row
            else:
                # Previous-day row (rollover), or a second open row
                # from today (a duplicate left by an older build):
                # close it so only one stays open.
                row.disconnected_at = datetime.utcnow()
        if reuse is not None:
            self._daily_logs[key] = reuse.id
            _backfill_ip(reuse)
            return reuse

        log = ConnectionLog(
            user_id=user.id,
            username=user.username,
            client_ip=new_ip,
            vpn_ip="-",
            user_agent=VLESS_LOG_USER_AGENT,
            connected_at=datetime.utcnow(),
        )
        session.add(log)
        await session.flush()  # assigns log.id for _daily_logs
        self._daily_logs[key] = log.id
        return log

    async def _close_log(self, session, log_id):
        """Set disconnected_at on an open VLESS row (silent no-op if gone)."""
        if log_id is None:
            return
        try:
            result = await session.execute(
                select(ConnectionLog).where(ConnectionLog.id == log_id)
            )
            log = result.scalar_one_or_none()
            if log is not None and log.disconnected_at is None:
                log.disconnected_at = datetime.utcnow()
        except Exception as e:
            logger.error(f"Failed to close VLESS log {log_id}: {e}")

    async def accumulate(self, session, online_map):
        """یک دوره انباشت: خواندن شمارنده‌ها، محاسبه دلتا، افزودن به DB.

        هرگز exception بالا نمی‌آید تا vless_online_task (وضعیت آنلاین)
        با آن نمیرد؛ خطاها لاگ می‌شوند. commit با caller است.
        """
        try:
            stats = await _fetch_stats_raw()
        except Exception as e:
            logger.error(f"VLESS traffic accumulation failed: {e}")
            return
        if stats is None:
            # Stats API / shim unavailable: skip this cycle entirely.
            # The previous snapshot must NOT be dropped — the next
            # successful cycle would then count the whole cumulative
            # counter a second time. Same rule as traffic.py's occtl
            # None contract.
            return
        try:
            await self._accumulate(session, stats, online_map or {})
        except Exception as e:
            logger.error(f"VLESS traffic accumulation failed: {e}")

    async def _accumulate(self, session, stats, online_map):
        now = datetime.utcnow()
        today = date.today()
        today_start = datetime.combine(today, datetime.min.time())

        result = await session.execute(
            select(User).where(User.vless_enabled == True)
        )
        users_by_name = {u.username: u for u in result.scalars().all()}

        deltas = {}
        for username, cur in stats.items():
            user = users_by_name.get(username)
            if user is None:
                # Stats for a username the panel does not know (deleted
                # user, or a client left in Xray after VLESS was
                # disabled): never accumulate, and drop any stale
                # snapshot so a later re-add starts clean.
                self._last_stats.pop(username, None)
                continue
            last = self._last_stats.get(username)
            if last is None:
                # First sight (or first sight after an Xray restart):
                # baseline only, no delta — the bytes between the
                # restart and this poll are lost (at most one 30 s
                # window), the same trade-off traffic.py makes for
                # ocserv's first snapshot.
                delta_up = delta_down = 0
                up_speed = down_speed = 0.0
            else:
                # A counter that DECREASED means Xray restarted (the
                # counters reset to zero): never add a negative delta,
                # just re-baseline from the new counter.
                delta_up = cur["uplink"] - last["uplink"]
                if delta_up < 0:
                    delta_up = 0
                delta_down = cur["downlink"] - last["downlink"]
                if delta_down < 0:
                    delta_down = 0
                dt = (now - last["time"]).total_seconds()
                if dt > 1:
                    up_speed = delta_up / dt
                    down_speed = delta_down / dt
                else:
                    up_speed = last.get("up_speed", 0.0)
                    down_speed = last.get("down_speed", 0.0)
            self._last_stats[username] = {
                "uplink": cur["uplink"],
                "downlink": cur["downlink"],
                "time": now,
                "up_speed": up_speed,
                "down_speed": down_speed,
            }
            deltas[username] = delta_up + delta_down
            if deltas[username] > 0:
                try:
                    user.used_traffic += deltas[username]
                    log = await self._today_log(
                        session, user, today, today_start, online_map
                    )
                    # traffic_in/out follow the ocserv convention:
                    # traffic_in = server-received (uplink = upload),
                    # traffic_out = server-sent (downlink = download).
                    log.traffic_in += delta_up
                    log.traffic_out += delta_down
                except Exception as e:
                    logger.error(f"VLESS traffic update failed for {username}: {e}")

        # Users gone from the stats map (Xray restart, or removed from
        # the config): drop their snapshot so a return starts clean.
        for username in list(self._last_stats):
            if username not in stats:
                self._last_stats.pop(username, None)

        # Close today's open VLESS rows for users no longer seen in the
        # access log — but only after two consecutive absent polls with
        # no traffic, so one failed/empty log read never fragments the
        # day's row. A user still moving bytes is active even if the
        # log is lagging (delta > 0 keeps the row open).
        for key in list(self._daily_logs):
            username, day = key
            if day != today.isoformat():
                # Day rolled over: close the stale row and forget it.
                await self._close_log(session, self._daily_logs.pop(key))
                self._offline_polls.pop(username, None)
                continue
            if username in online_map:
                self._offline_polls[username] = 0
                continue
            count = self._offline_polls.get(username, 0) + 1
            self._offline_polls[username] = count
            if count >= 2 and deltas.get(username, 0) == 0:
                await self._close_log(session, self._daily_logs.pop(key))
                self._offline_polls.pop(username, None)


# Singleton instance
vless_traffic_accumulator = VlessTrafficAccumulator()
