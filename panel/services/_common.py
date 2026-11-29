"""
Shared private helpers for Area 2 services.

Created by the Area 2 audit to remove duplication that lived in two or
more service files at once (see MANIFEST.md). Nothing here is a public
API: every name is imported only by panel/services/*.py in this area.
Behaviour of each helper is the code that used to be copy-pasted in the
callers, moved verbatim — same arguments, same return shapes, same
timeouts and log-file settings.
"""

import asyncio
import ipaddress
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Log rotation used by every file logger in the panel (was the same
# literal 10 MiB / 3 backups in traffic.py and logging_service.py).
MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 3


def rotating_file_handler(path, fmt, max_bytes=MAX_LOG_BYTES,
                          backup_count=LOG_BACKUP_COUNT):
    """One RotatingFileHandler with the panel-wide rotation settings."""
    handler = RotatingFileHandler(
        Path(path),
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(fmt))
    return handler


def file_logger(name, path, fmt):
    """A logger that writes only to ``path`` (panel-wide rotation).

    Adds the handler once, so re-importing a module does not stack a
    second handler onto the same logger and duplicate every line.
    """
    log = logging.getLogger(name)
    log.setLevel(logging.INFO)
    if not log.handlers:
        log.addHandler(rotating_file_handler(path, fmt))
    return log


async def run_sudo_shim(shim, timeout):
    """Run a root-side shim via sudo and return ``(rc, stdout, stderr)``.

    Shared by services/vless.py (xray-sync, 30 s) and
    services/xray_online.py (xray-online, 10 s), which previously had
    identical create_subprocess_exec / wait_for / kill-on-timeout
    blocks. Stdout/stderr are decoded and stripped exactly as before.
    On timeout the process is killed (as before) and
    asyncio.TimeoutError propagates so each caller can keep its own
    error message and return shape.
    """
    process = await asyncio.create_subprocess_exec(
        "sudo", shim,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=timeout
        )
    except asyncio.TimeoutError:
        process.kill()
        raise
    return (
        process.returncode,
        stdout.decode("utf-8", errors="ignore").strip(),
        stderr.decode("utf-8", errors="ignore").strip(),
    )


def validated_ip(ip) -> str | None:
    """Return the normalized IP string, or None (with a log line) if
    the value is not a valid IPv4/IPv6 address. Callers must not run
    any command -- or write the value anywhere -- when this is None.

    Was an identical copy in quota.py and firewall_service.py; now the
    single definition. (The warning now logs under services._common
    instead of the caller's module — same message, same content.)
    """
    try:
        return str(ipaddress.ip_address(str(ip).strip()))
    except ValueError:
        logging.getLogger(__name__).warning("Refusing to act on invalid IP %r", ip)
        return None


def group_connections_by_username(connections):
    """Group ocserv session dicts by their ``username`` key.

    Was the same 5-line loop in quota.check_connection_limits and
    traffic.update_user_traffic (and, in app.py's vless_online_task,
    which is not an Area 2 file and is left alone).
    """
    grouped = {}
    for conn in connections:
        username = conn.get("username")
        if username not in grouped:
            grouped[username] = []
        grouped[username].append(conn)
    return grouped
