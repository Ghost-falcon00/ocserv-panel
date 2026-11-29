#!/usr/bin/env python3
"""ocserv disconnect hook: remove the user's firewall rules.

Shares its setup (self-located panel path, venv re-exec, logging)
with on_connect.py via ``scripts/panel_hook.py`` instead of
copy-pasting the boilerplate. Exit code is always 0: a disconnect
hook must never fail the disconnect, and the original swallowed all
errors silently — the only change is that errors are now logged to
``panel/logs/firewall.log`` instead of disappearing.
"""
import asyncio
import os
import sys
from pathlib import Path

# --- Shared hook setup (stdlib only; must run before any panel import) ---
sys.path.insert(0, str(Path(__file__).resolve().parent))
import panel_hook  # noqa: E402

panel_hook.ensure_venv()          # re-exec under <panel-root>/venv if needed
panel_hook.setup_panel_path()     # <panel-root>/panel onto sys.path
logger = panel_hook.setup_logging("ocserv-disconnect")

from services.firewall_service import FirewallService  # noqa: E402


async def main() -> int:
    """Remove firewall rules for the disconnecting VPN IP. Always 0."""
    vpn_ip = os.environ.get("IP_REMOTE")

    if not vpn_ip:
        logger.warning("on_disconnect: missing IP_REMOTE in environment.")
        return 0

    logger.info(f"Disconnect triggered: vpn_ip={vpn_ip}")
    await FirewallService.remove_user_rules(vpn_ip)
    logger.info("Firewall rules removed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception as e:
        logger.error(f"Fatal error in on_disconnect hook: {e}")
        sys.exit(0)
