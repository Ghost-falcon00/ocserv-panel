#!/usr/bin/env python3
"""Shared setup for the ocserv hook scripts (stdlib only).

``on_connect.py`` and ``on_disconnect.py`` used to copy-paste the same
boilerplate: a hardcoded ``sys.path`` pointing at the install
directory, a hardcoded log path, and — in on_connect only — a
logging setup. That boilerplate is now here, once, and it
self-locates:

* Panel root = ``Path(__file__).resolve().parent.parent`` — the
  directory containing this ``scripts/`` directory. No env var, no
  hardcoded install path. The host diffs that rewrote the install
  path in the hooks become unnecessary.
* The panel venv = ``<panel-root>/venv``. See :func:`ensure_venv`.

This module imports only the standard library, so it can run under
the system python3 *before* the venv re-exec — it must never import
sqlalchemy, the panel, or anything installed only in the venv.
"""

import ipaddress
import logging
import os
import sys
from pathlib import Path

# Self-located paths (the whole point of this module).
SCRIPTS_DIR = Path(__file__).resolve().parent
PANEL_ROOT = SCRIPTS_DIR.parent
PANEL_DIR = PANEL_ROOT / "panel"
VENV_PYTHON = PANEL_ROOT / "venv" / "bin" / "python3"
LOG_FILE = PANEL_DIR / "logs" / "firewall.log"

# Fallback for the blocked-IPs file, used ONLY if the panel settings
# cannot be loaded at all (config.py is the single source of truth:
# ``settings.BLOCKED_IPS_FILE``; this literal mirrors its default).
DEFAULT_BLOCKED_IPS_FILE = Path("/etc/ocserv/blocked_ips.txt")

_LOG_FORMAT = "%(asctime)s %(levelname)s: %(message)s"


def ensure_venv() -> None:
    """Re-exec under the panel venv's interpreter if we are not in it.

    Why this exists: the system python3 on the host does NOT have
    sqlalchemy etc. installed — only the panel venv does. The old
    scripts solved that with a hardcoded shebang pointing at the
    venv python under the install directory, which is exactly why
    the host had to carry diffs for them. With this function:

    * ocserv invoking the script directly (shebang
      ``#!/usr/bin/env python3``, as update.sh writes it) re-execs
      into ``<panel-root>/venv/bin/python3`` here, before any panel
      import — so the hook keeps working on the host at any install
      path;
    * install.sh invoking it explicitly as
      ``<PANEL_DIR>/venv/bin/python3 <PANEL_DIR>/scripts/on_connect.py``
      is already the venv interpreter, so this is a no-op;
    * a checkout with no venv yet simply continues under the current
      interpreter (and fails loudly on the panel import, as before).

    ``os.execv`` replaces this process, so a successful re-exec cannot
    loop; the ``sys.executable`` check prevents a second one.
    """
    try:
        if VENV_PYTHON.is_file() and Path(sys.executable).resolve() != VENV_PYTHON.resolve():
            os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), *sys.argv])
    except Exception:
        # Re-exec is best-effort: if it fails, continue under the
        # current interpreter and let the panel import fail loudly
        # rather than silently allowing/blocking a connection.
        logging.getLogger(__name__).warning(
            "panel_hook: could not re-exec under %s; continuing with %s",
            VENV_PYTHON, sys.executable,
        )


def setup_panel_path() -> Path:
    """Put ``<panel-root>/panel`` at the front of ``sys.path``.

    Returns the panel directory. Idempotent.
    """
    panel_str = str(PANEL_DIR)
    if panel_str not in sys.path:
        sys.path.insert(0, panel_str)
    return PANEL_DIR


def setup_logging(name: str = "ocserv-hook") -> logging.Logger:
    """Logging for a hook: DEBUG to ``panel/logs/firewall.log``.

    This is the logging setup on_connect.py used to configure inline;
    on_disconnect.py had none at all (its errors were swallowed
    silently). Both hooks now share it.

    A failure to open the log file must never fail the hook itself:
    on_connect.py calls this at import time, outside the try: that
    guards main(), so an exception here would exit non-zero and ocserv
    would refuse the connection — the opposite of the hook's fail-open
    contract. On any logging-setup failure, fall back to stderr.
    """
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    try:
        logging.basicConfig(filename=str(LOG_FILE), level=logging.DEBUG, format=_LOG_FORMAT)
    except Exception:
        # Log file cannot be opened (read-only fs, bad perms, ...):
        # log to stderr instead so the hook keeps running.
        try:
            logging.basicConfig(stream=sys.stderr, level=logging.DEBUG, format=_LOG_FORMAT)
        except Exception:
            pass
    return logging.getLogger(name)


def load_settings():
    """Return the panel ``settings`` (imports ``config`` lazily).

    Must be called after :func:`setup_panel_path` — and after
    :func:`ensure_venv`, so the import runs under the venv interpreter.
    Raises like any other import failure if the panel cannot be loaded;
    callers that need a degraded fallback should catch it themselves.
    """
    from config import settings  # noqa: PLC0415  (deferred: needs sys.path + venv)

    return settings


def blocked_ips_file() -> Path:
    """The blocked-IPs file path, from settings, with a safe fallback.

    The quota service writes this file; the connect hook reads it.
    One constant, defined in config.py — this only falls back to the
    mirrored default if settings cannot be loaded, so a broken panel
    import never turns the hook into an open door *or* a dead one:
    the file is still consulted at its default location.
    """
    try:
        return Path(load_settings().BLOCKED_IPS_FILE)
    except Exception:
        return DEFAULT_BLOCKED_IPS_FILE


def client_ips_from_env() -> list:
    """Candidate *real* client IPs for this connection, in priority order.

    ocserv's ``IP_REMOTE`` is the VPN address assigned to the client
    (``192.168.100.x``) — that is what the firewall rules match on,
    and it is NOT what the quota service writes to the blocked file.
    The blocked file holds real public IPs (quota blocks the
    ``client_ip`` from the ocserv session / the VLESS source IP), so
    the check must look at the real-IP variables: ``IP_REAL`` first,
    then ``REMOTE_IP`` (the names check_blocked.sh used), with
    ``IP_REMOTE`` last as a safety net in case an ocserv build names
    them differently. Values are validated and de-duplicated; a VPN
    address can never match a blocked public IP in practice, so
    including it cannot cause a false rejection.
    """
    seen: list = []
    for name in ("IP_REAL", "REMOTE_IP", "IP_REMOTE"):
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            continue
        try:
            value = str(ipaddress.ip_address(raw))
        except ValueError:
            continue
        if value not in seen:
            seen.append(value)
    return seen


def is_ip_blocked(client_ip: str, blocked_file: Path | None = None) -> bool:
    """Exact-line membership test against the blocked-IPs file.

    Same semantics as the deleted ``scripts/check_blocked.sh``:
    missing file -> allow (``False``); a line equal to the IP ->
    blocked. Matching is on whole stripped lines in Python, never
    ``grep`` on an unescaped variable, so an IP cannot match a
    substring of another address.
    """
    path = blocked_file or blocked_ips_file()
    try:
        with open(path, "r", encoding="utf-8") as f:
            return any(line.strip() == client_ip for line in f)
    except FileNotFoundError:
        return False
    except OSError:
        # Unreadable file: fail open, exactly as check_blocked.sh did
        # when the file was absent — but the caller logs the situation.
        return False
