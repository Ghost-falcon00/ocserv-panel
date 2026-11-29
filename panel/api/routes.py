"""
Routes API
مدیریت روت‌های VPN
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import List, Literal, Optional
import aiofiles
import ipaddress
import re
from api.auth import get_current_admin
from config import settings
from services.ocserv import ocserv_service

router = APIRouter(prefix="/api/routes", tags=["routes"])


# ═══════════════════════════════════════════════════════════
# Models
# ═══════════════════════════════════════════════════════════

class RouteItem(BaseModel):
    network: str  # مثال: 192.168.1.0/24 یا 192.168.1.0
    netmask: Optional[str] = None  # مثال: 255.255.255.0
    # Only the two values the code actually uses ("route" goes to the
    # routes list, "no-route" to the no-routes list). Anything else is
    # rejected by pydantic with a 422 before it can reach the config.
    type: Literal["route", "no-route"] = "route"  # route یا no-route


# ═══════════════════════════════════════════════════════════
# Helper Functions
# ═══════════════════════════════════════════════════════════

# ocserv config path — single source of truth is settings (config.py).
OCSERV_CONFIG = settings.OCSERV_CONFIG_PATH

# Note shown on every successful route write (add / remove / bulk).
ROUTE_RESTART_NOTE = "برای اعمال تغییرات، سرور را restart کنید"


async def read_current_routes() -> dict:
    """خواندن روت‌های فعلی از کانفیگ"""
    routes = []
    no_routes = []

    try:
        async with aiofiles.open(OCSERV_CONFIG, 'r') as f:
            content = await f.read()

            for line in content.split('\n'):
                line = line.strip()

                if line.startswith('route = '):
                    value = line.replace('route = ', '').strip()
                    routes.append(parse_route(value, "route"))

                elif line.startswith('no-route = '):
                    value = line.replace('no-route = ', '').strip()
                    no_routes.append(parse_route(value, "no-route"))

    except FileNotFoundError:
        pass

    return {"routes": routes, "no_routes": no_routes}


def parse_route(value: str, route_type: str) -> dict:
    """پارس کردن یک خط روت"""
    # Format: network/mask or network/netmask
    parts = value.strip().split('/')
    network = parts[0].strip()

    netmask = None
    if len(parts) > 1:
        netmask = parts[1].strip() or None

    return {
        "network": network,
        "netmask": netmask,
        "type": route_type
    }


def format_route(route: dict) -> str:
    """فرمت کردن روت برای کانفیگ"""
    network = str(route.get("network", "")).strip()
    netmask = route.get("netmask")
    netmask = str(netmask).strip() if netmask is not None else ""
    # A newline or any other control character in either part would
    # let a value break out of its own line in ocserv.conf, so refuse
    # it here instead of writing it.
    for part in (network, netmask):
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in part):
            raise ValueError("control characters are not allowed in a route")
    if netmask:
        return f"{network}/{netmask}"
    return network


async def update_config_routes(routes: list, no_routes: list) -> bool:
    """بروزرسانی روت‌ها در کانفیگ"""
    # Defense in depth: validate and normalize EVERYTHING before the
    # config file is touched, so no caller -- endpoint, preset or
    # future code -- can write an unvalidated or newline-bearing value
    # into ocserv.conf.
    def _clean(route_list: list) -> List[str]:
        cleaned = []
        for route in route_list:
            try:
                formatted = format_route(route)
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid network: control characters are not allowed",
                )
            if not validate_network(formatted):
                raise HTTPException(
                    status_code=400, detail=f"Invalid network: {formatted}"
                )
            cleaned.append(formatted)
        return cleaned

    clean_routes = _clean(routes)
    clean_no_routes = _clean(no_routes)

    try:
        async with aiofiles.open(OCSERV_CONFIG, 'r') as f:
            lines = (await f.read()).split('\n')

        # حذف روت‌های قبلی
        new_lines = [
            line for line in lines
            if not line.strip().startswith('route = ')
            and not line.strip().startswith('no-route = ')
        ]

        # اضافه کردن روت‌های جدید
        new_lines.append('')
        new_lines.append('# Routes')
        for formatted in clean_routes:
            new_lines.append(f"route = {formatted}")

        new_lines.append('')
        new_lines.append('# No-Routes (bypass VPN)')
        for formatted in clean_no_routes:
            new_lines.append(f"no-route = {formatted}")

        async with aiofiles.open(OCSERV_CONFIG, 'w') as f:
            await f.write('\n'.join(new_lines))

        return True

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def validate_network(network: str) -> bool:
    """اعتبارسنجی آدرس شبکه

    Accepts only: a bare IPv4 address, an IPv4 CIDR (``/0``-``/32``)
    or an IPv4 address with a dotted netmask, plus the ocserv
    keyword ``default``. Anything with a newline or any other control
    character is rejected outright. The old regexes accepted
    ``999.999.999.999`` and ``/99``; ``ipaddress`` rejects both.
    """
    if not isinstance(network, str) or not network:
        return False

    # Newline, carriage return, NUL and every other control character:
    # reject before any parsing, so no such byte can ever reach the
    # config file (e.g. "10.0.0.0/24\nroute = 0.0.0.0/0").
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in network):
        return False

    value = network.strip()
    if not value:
        return False

    if value == 'default':
        return True

    # Only digits, dots and one slash may appear; this fullmatch also
    # keeps out IPv6 (not supported by these routes), spaces, quotes
    # and any other smuggled syntax.
    if not re.fullmatch(r"[0-9./]+", value):
        return False

    try:
        # strict=False allows a host address with a prefix
        # ("192.168.1.5/24"); it raises ValueError for out-of-range
        # octets (999.999.999.999), out-of-range prefixes (/99) and
        # malformed masks -- all of which the old regexes let through.
        ipaddress.ip_network(value, strict=False)
    except ValueError:
        return False

    return True


def _normalize_route_item(route: RouteItem) -> dict:
    """Strip a RouteItem and validate it; ValueError carries the network.

    add_route and update_all_routes both did this strip + validate
    inline, with different 400 messages — the callers still own their
    own message, this only owns the shared strip/validate step.
    """
    network = route.network.strip()
    netmask = route.netmask.strip() if route.netmask else None
    if not validate_network(f"{network}/{netmask}" if netmask else network):
        raise ValueError(network)
    return {"network": network, "netmask": netmask, "type": route.type}


def _route_response(message: str) -> dict:
    """Standard success payload for a route write (add/remove/bulk)."""
    return {
        "success": True,
        "message": message,
        "note": ROUTE_RESTART_NOTE,
    }


# ═══════════════════════════════════════════════════════════
# Endpoints
# ═══════════════════════════════════════════════════════════

@router.get("")
async def get_routes(admin = Depends(get_current_admin)):
    """دریافت لیست تمام روت‌ها"""
    routes_data = await read_current_routes()
    return routes_data


@router.post("/route")
async def add_route(
    route: RouteItem,
    admin = Depends(get_current_admin)
):
    """اضافه کردن روت جدید"""
    # Normalize (strip) before validating and storing, so surrounding
    # whitespace can never reach the config file.
    try:
        new_route = _normalize_route_item(route)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid network format")

    current = await read_current_routes()

    if route.type == "route":
        current["routes"].append(new_route)
    else:
        current["no_routes"].append(new_route)

    await update_config_routes(current["routes"], current["no_routes"])

    return _route_response(f"روت {new_route['network']} اضافه شد")


@router.delete("/route")
async def remove_route(
    network: str,
    route_type: Literal["route", "no-route"] = "route",
    admin = Depends(get_current_admin)
):
    """حذف یک روت"""
    network = network.strip()
    # Match the FULL route (network + netmask): the caller passes the
    # route exactly as listed, e.g. "192.168.1.0/24" or
    # "192.168.1.0/255.255.255.0" — those two entries share a network
    # but are different routes and must not both be deleted. A bare
    # network with no mask only matches a bare entry. parse_route is
    # the same parser read_current_routes uses, so the comparison is
    # against the stored form.
    target = parse_route(network, route_type)
    current = await read_current_routes()

    def _is_target(r: dict) -> bool:
        return r["network"] == target["network"] and r["netmask"] == target["netmask"]

    if route_type == "route":
        current["routes"] = [r for r in current["routes"] if not _is_target(r)]
    else:
        current["no_routes"] = [r for r in current["no_routes"] if not _is_target(r)]

    await update_config_routes(current["routes"], current["no_routes"])

    return _route_response(f"روت {network} حذف شد")


@router.put("/bulk")
async def update_all_routes(
    routes: List[RouteItem],
    admin = Depends(get_current_admin)
):
    """بروزرسانی تمام روت‌ها یکجا"""
    route_list = []
    no_route_list = []

    for r in routes:
        try:
            route_dict = _normalize_route_item(r)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"Invalid network: {e}")

        if r.type == "route":
            route_list.append(route_dict)
        else:
            no_route_list.append(route_dict)

    await update_config_routes(route_list, no_route_list)

    return _route_response(
        f"تعداد {len(route_list)} route و {len(no_route_list)} no-route ذخیره شد"
    )


@router.post("/apply")
async def apply_route_changes(admin = Depends(get_current_admin)):
    """اعمال تغییرات روت‌ها با restart سرور"""
    success = await ocserv_service.restart_service()

    if success:
        return {
            "success": True,
            "message": "تغییرات اعمال شد و سرور restart شد"
        }
    else:
        raise HTTPException(status_code=500, detail="Failed to restart server")


# ═══════════════════════════════════════════════════════════
# Iranian Routes Presets
# ═══════════════════════════════════════════════════════════

IRAN_IP_RANGES = [
    "2.144.0.0/255.254.0.0",
    "5.22.0.0/255.255.0.0",
    "5.23.0.0/255.255.0.0",
    "5.52.0.0/255.252.0.0",
    "5.56.0.0/255.248.0.0",
    "5.74.0.0/255.254.0.0",
    "5.106.0.0/255.255.0.0",
    "5.112.0.0/255.248.0.0",
    "5.120.0.0/255.248.0.0",
    "5.144.0.0/255.240.0.0",
    "5.160.0.0/255.224.0.0",
    "5.190.0.0/255.254.0.0",
    "5.198.0.0/255.254.0.0",
    "5.200.0.0/255.248.0.0",
    "31.2.0.0/255.254.0.0",
    "31.7.64.0/255.255.192.0",
    "31.14.0.0/255.254.0.0",
    "31.24.0.0/255.248.0.0",
    "31.40.0.0/255.248.0.0",
    "31.56.0.0/255.248.0.0",
    "31.130.0.0/255.254.0.0",
    "31.170.0.0/255.254.0.0",
    "31.193.192.0/255.255.192.0",
    "37.9.0.0/255.255.0.0",
    "37.32.0.0/255.224.0.0",
    "37.63.0.0/255.255.0.0",
    "37.75.0.0/255.255.0.0",
    "37.98.0.0/255.254.0.0",
    "37.114.0.0/255.254.0.0",
    "37.129.0.0/255.255.0.0",
    "37.143.0.0/255.255.0.0",
    "37.152.0.0/255.248.0.0",
    "37.191.0.0/255.255.0.0",
    "37.202.0.0/255.254.0.0",
    "37.228.0.0/255.252.0.0",
    "37.235.0.0/255.255.0.0",
]


@router.post("/preset/iran")
async def apply_iran_preset(admin = Depends(get_current_admin)):
    """اعمال پریست IP های ایران (bypass VPN)"""
    current = await read_current_routes()

    # اضافه کردن IP های ایران به no-route
    for ip_range in IRAN_IP_RANGES:
        parts = ip_range.split('/')
        new_route = {
            "network": parts[0],
            "netmask": parts[1] if len(parts) > 1 else None,
            "type": "no-route"
        }

        # چک وجود نداشتن
        exists = any(
            r["network"] == parts[0]
            for r in current["no_routes"]
        )
        if not exists:
            current["no_routes"].append(new_route)

    await update_config_routes(current["routes"], current["no_routes"])

    return {
        "success": True,
        "message": f"تعداد {len(IRAN_IP_RANGES)} IP رنج ایرانی اضافه شد",
        "note": "این IP ها از VPN bypass میشن برای سرعت بالاتر سایت‌های داخلی"
    }
