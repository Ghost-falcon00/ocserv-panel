#!/usr/bin/env python3
"""ocserv connect hook: reject blocked IPs, then apply group firewall rules.

Runs on every ocserv connection, in this order:

1. Blocked-IP check (folded in from the deleted
   ``scripts/check_blocked.sh`` — see MANIFEST.md for why that script
   had to die: install.sh wrote ``connect-script`` twice and the last
   value won, so check_blocked.sh never ran). If the connecting
   client's real IP is in the blocked file, exit 1 and ocserv refuses
   the connection. A missing/unreadable blocked file means "allow",
   exactly as check_blocked.sh behaved.
2. Group firewall rules for the user (unchanged behaviour).

Exit codes are the contract with ocserv: 0 = allow, non-zero = refuse.
Anything that is NOT an explicit blocked match must exit 0 (fail open,
as the original did): a hook that crashes must not lock every user out.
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
logger = panel_hook.setup_logging("ocserv-connect")

from sqlalchemy import select  # noqa: E402

from models.database import async_session  # noqa: E402
from models.group import UserGroup  # noqa: E402
from models.user import User  # noqa: E402
from services.firewall_service import FirewallService  # noqa: E402


async def main() -> int:
    """Run the hook. Returns the process exit code (0 = allow, 1 = refuse)."""
    username = os.environ.get("USERNAME")
    vpn_ip = os.environ.get("IP_REMOTE")

    # --- 1. Blocked-IP check (before any DB/firewall work) ---
    # The blocked file holds REAL client IPs (quota blocks client_ip),
    # so check the real-IP candidates, not the assigned VPN address.
    for client_ip in panel_hook.client_ips_from_env():
        if panel_hook.is_ip_blocked(client_ip):
            logger.error(
                "BLOCKED connection from %s (user: %s)",
                client_ip, username or "unknown",
            )
            return 1

    # --- 2. Group firewall rules (unchanged) ---
    logger.info(f"Connect triggered: User={username}, vpn_ip={vpn_ip}")

    if not username or not vpn_ip:
        logger.error("Missing USERNAME or IP_REMOTE in environment.")
        return 0

    async with async_session() as session:
        user_result = await session.execute(select(User).where(User.username == username))
        user = user_result.scalar_one_or_none()

        if not user or not user.group_id:
            logger.info(f"User {username} not found or has no group.")
            return 0

        group_result = await session.execute(select(UserGroup).where(UserGroup.id == user.group_id))
        group = group_result.scalar_one_or_none()

        if not group:
            logger.info(f"Group {user.group_id} not found.")
            return 0

        logger.info(f"Applying firewall rules for {username} (IP: {vpn_ip}, Group: {group.name})")
        await FirewallService.apply_user_rules(user, group, vpn_ip)
        logger.info("Firewall rules applied.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception as e:
        # Fail open, as the original did: a hook crash must not refuse
        # every connection. (A blocked IP returns 1 from main() above;
        # that path never reaches this handler.)
        logger.error(f"Fatal error in on_connect hook: {e}")
        sys.exit(0)
