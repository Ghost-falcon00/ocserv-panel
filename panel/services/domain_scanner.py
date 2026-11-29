import asyncio
import ipaddress
import json
import os
import socket
import subprocess
import logging
import shutil
from typing import Set
from sqlalchemy import select
from config import settings
from models.database import async_session
from models.group import UserGroup

# Use uvicorn's active logger so it appears in journalctl
logger = logging.getLogger("uvicorn.error")

CMD_IPSET = shutil.which("ipset") or "/sbin/ipset"

# Common proxy subdomains used by apps
COMMON_SUBDOMAINS = [
    "", "www", "api", "graph", "mqtt", "chat", "edge-chat", "edge",
    "b.i", "i", "scontent", "cdn", "m", "developer", "b-api", "b-graph", "ig"
]

# Associated CDNs for popular services to prevent media/video bypass
SMART_ALIASES = {
    "instagram": ["cdninstagram.com", "fbcdn.net", "instagram.fna.fbcdn.net"],
    "youtube": ["googlevideo.com", "ytimg.com", "ggpht.com"],
    "facebook": ["fbcdn.net", "fbsbx.com"],
    "twitter": ["twimg.com"],
    "twitch": ["ttvnw.net", "jtvnw.net"],
    "netflix": ["nflxvideo.net", "nflximg.net", "nflxext.com"],
    "tiktok": ["tiktokcdn.com", "byteoversea.com", "ibytedtos.com"]
}

# Explicit Subnet injections for Apps that don't use DNS (MTProto, etc.)
STATIC_SUBNETS = {
    "telegram": [
        "91.108.4.0/22",
        "149.154.160.0/20",
        "185.76.151.0/24",
        "91.108.8.0/22",
        "91.108.12.0/22",
        "91.108.56.0/22",
        "149.154.164.0/22",
        "149.154.168.0/22",
        "109.239.140.0/24",
        "2001:b28:f23d::/48",
        "2001:b28:f23f::/48",
        "2001:67c:4e8::/48"
    ]
}

# Harvest cache, anchored to the panel install directory via
# settings (settings.panel_path, the same pattern the rest of the
# codebase uses for panel paths) instead of the process working
# directory. It used to be the relative "harvested_ips.json", so the
# cache landed wherever uvicorn happened to be started from.
# NOTE: a harvest file created by an older release at the previous
# CWD-relative location is orphaned by this move — the cache is
# re-created at the anchored path on the next scan; no data is
# migrated, because the file is only a re-discoverable cache.
HARVEST_FILE = settings.panel_path / "harvested_ips.json"

# Subnet widths used when a single resolved IP is expanded into the
# block that is actually fed to ipset.
IPV4_EXPAND_PREFIX = 24
IPV6_EXPAND_PREFIX = 64


class DomainScanner:
    """
    Background worker that actively scans and resolves domains to IPv4/IPv6 addresses
    and continually feeds them into the Linux Kernel IPSet for each group.
    """
    _harvest_cache = {}
    _harvest_loaded = False

    @classmethod
    def get_harvest(cls):
        if not cls._harvest_loaded:
            if os.path.exists(HARVEST_FILE):
                try:
                    with open(HARVEST_FILE, "r") as f:
                        cls._harvest_cache = json.load(f)
                except Exception:
                    cls._harvest_cache = {}
            cls._harvest_loaded = True
        return cls._harvest_cache

    @classmethod
    def save_harvest(cls):
        try:
            with open(HARVEST_FILE, "w") as f:
                json.dump(cls._harvest_cache, f)
        except Exception as e:
            logger.error(f"Error saving harvested IPs: {e}")

    @staticmethod
    async def resolve_domain(domain: str) -> Set[str]:
        """Resolves a domain name to a set of IP addresses."""
        ips = set()
        # BUG FIX (see MANIFEST.md): asyncio.get_event_loop() is
        # deprecated and raises outside a running loop on newer
        # Pythons; inside this coroutine there is always a running
        # loop, so get_running_loop() is the correct call. Same
        # executor behaviour as before.
        loop = asyncio.get_running_loop()
        try:
            # getaddrinfo resolves both IPv4 and IPv6
            # We use thread executor to not block the async loop
            info = await loop.run_in_executor(None, socket.getaddrinfo, domain, None)
            for item in info:
                # item[4][0] contains the IP address
                ips.add(item[4][0])
        except Exception:
            pass  # Domain not found or offline
        return ips

    @classmethod
    async def _collect_group_ips(cls, group, log_discoveries: bool = False) -> Set[str]:
        """Resolve one group's blocked domains (+ aliases, static
        subnets, harvested IPs) into the set of IPs/subnets to feed to
        ipset.

        Was copy-pasted between scan_and_update and scan_group with
        only logging differences. The per-group harvest save that used
        to happen inside the per-domain loop now happens once per group
        (same persisted data, fewer writes). ``log_discoveries`` keeps
        the scheduled loop's "[Discovery]" log line; the single-group
        path never logged it.
        """
        target_ips = set()
        harvest_data = cls.get_harvest()
        has_new_harvest = False

        for root_domain in group.blocked_domains or []:
            # Clean the domain. Only a leading "www." is stripped:
            # str.replace("www.", "") also mangled domains like
            # "mywww.site.com" -> "mysite.com".
            clean_domain = root_domain.strip().removeprefix("www.")
            if not clean_domain:
                continue

            domains_to_scan = [clean_domain]
            for key, aliases in SMART_ALIASES.items():
                if key in clean_domain:
                    domains_to_scan.extend(aliases)

            # --- Subnet Injection for MTProto/Non-DNS apps ---
            for key, subnets in STATIC_SUBNETS.items():
                if key in clean_domain:
                    for static_sub in subnets:
                        target_ips.add(f"STATIC_SUBNET:{static_sub}")
            # ---------------------------------------------------

            for target_dom in set(domains_to_scan):
                for sub in COMMON_SUBDOMAINS:
                    target = f"{sub}.{target_dom}" if sub else target_dom
                    resolved = await cls.resolve_domain(target)

                    # Grab persistent memory IPs
                    if target in harvest_data:
                        target_ips.update(harvest_data[target])

                    if resolved:
                        if log_discoveries:
                            logger.info(f"DomainScanner: [Discovery] Found {target} -> {resolved}")
                        target_ips.update(resolved)

                        # Store new IPs to persistence
                        current_stored = set(harvest_data.get(target, []))
                        if not current_stored.issuperset(resolved):
                            harvest_data[target] = list(current_stored.union(resolved))
                            has_new_harvest = True

        if has_new_harvest:
            cls.save_harvest()
        return target_ips

    @classmethod
    async def scan_and_update(cls):
        """Main loop execution for full IP aggregation."""
        logger.info("DomainScanner: Starting scheduled IP extraction...")

        async with async_session() as db:
            result = await db.execute(select(UserGroup))
            groups = result.scalars().all()

            for group in groups:
                explicit_blocks = group.blocked_domains or []
                if not explicit_blocks:
                    await cls.sync_group_ipset(group.id, set())
                    continue

                target_ips = await cls._collect_group_ips(group, log_discoveries=True)

                if target_ips:
                    logger.info(f"DomainScanner: [Ban] Aggregated {len(target_ips)} Subnets for Group {group.name}.")

                # 2. Inject into IPSet
                await cls.sync_group_ipset(group.id, target_ips)

        logger.info("DomainScanner: Finished IP aggregation cycle.")

    @classmethod
    async def scan_group(cls, group: UserGroup):
        """Actively scans IPs for a single group, called upon group update."""
        try:
            explicit_blocks = group.blocked_domains or []
            if not explicit_blocks:
                logger.info(f"DomainScanner: No explicit blocks for group {group.name}")
                await cls.sync_group_ipset(group.id, set())
                return

            target_ips = await cls._collect_group_ips(group)

            if target_ips:
                await cls.sync_group_ipset(group.id, target_ips)
                logger.info(f"DomainScanner: Sync'd {len(target_ips)} IPs for group {group.name} instantly.")
            else:
                logger.warning(f"DomainScanner: Could not resolve ANY IPs for group {group.name} domains.")
        except Exception as e:
            logger.error(f"DomainScanner: ERROR in scan_group for {group.name}: {e}", exc_info=True)

    @classmethod
    def _ipset(cls, *args):
        """One ipset invocation, output silenced (was copy-pasted 8x)."""
        subprocess.run([CMD_IPSET, *args],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @classmethod
    def _ipset_add(cls, set_name: str, subnet: str, label: str):
        logger.info(f"DomainScanner: [Banning] Adding {label} to IPSet: {subnet}")
        cls._ipset("add", set_name, subnet, "-exist")

    @classmethod
    async def sync_group_ipset(cls, group_id: int, ips: Set[str]):
        """Creates/Updates the Linux IPSet with the scanned IPs (Expanded to Subnets)

        The new set is built under a temporary name and swapped into
        place atomically (``ipset swap``), so the live set is never
        flushed first: the old flush-then-refill cycle left the
        group's blocked IPs unblocked between the flush and the last
        add, and the background loop reran that cycle every 10 s.
        """
        # We use a new name to avoid conflict with old hash:ip sets
        set_name = f"ocserv_g_{group_id}_net"
        tmp_name = f"{set_name}_tmp"

        # 1. Build the replacement sets under temporary names. Any
        # stale temp set from an interrupted run is destroyed first
        # (failures are silenced by _ipset, as before).
        cls._ipset("destroy", tmp_name)
        cls._ipset("destroy", f"{tmp_name}_v6")
        cls._ipset("create", tmp_name, "hash:net")
        cls._ipset("create", f"{tmp_name}_v6", "hash:net", "family", "inet6")

        # 2. Add IPs as subnets to the temp sets (the live sets keep
        # serving the old content meanwhile)
        for ip in ips:
            try:
                # Direct Static Subnet injection (from Telegram etc)
                if ip.startswith("STATIC_SUBNET:"):
                    raw_subnet = ip.split(":", 1)[1]
                    if ":" in raw_subnet:  # IPv6 static
                        logger.info(f"DomainScanner: [Banning] Adding STATIC IPv6 Subnet: {raw_subnet}")
                        cls._ipset("add", f"{tmp_name}_v6", raw_subnet, "-exist")
                    else:  # IPv4 static
                        logger.info(f"DomainScanner: [Banning] Adding STATIC IPv4 Subnet: {raw_subnet}")
                        cls._ipset("add", tmp_name, raw_subnet, "-exist")
                    continue

                if ":" in ip:
                    # IPv6: Expand dynamically scanned IP to /64 subnet
                    net = ipaddress.ip_network(f"{ip}/{IPV6_EXPAND_PREFIX}", strict=False)
                    cls._ipset_add(f"{tmp_name}_v6", str(net), "IPv6 Subnet")
                else:
                    # IPv4: Expand to /24 subnet (blocks 256 localized servers at once properly mapping base net)
                    net = ipaddress.ip_network(f"{ip}/{IPV4_EXPAND_PREFIX}", strict=False)
                    cls._ipset_add(tmp_name, str(net), "IPv4 Subnet")
            except Exception as e:
                logger.error(f"DomainScanner: Error formatting subnet for {ip} - {e}")

        # 3. Atomically swap the fresh sets into place, then destroy
        # the old sets (which now carry the temp names). The live sets
        # must exist for the swap, so create them if this is the first
        # run. If the swap fails, the live sets are untouched and the
        # temp sets are cleaned up on the next run.
        cls._ipset("create", set_name, "hash:net", "-exist")
        cls._ipset("create", f"{set_name}_v6", "hash:net", "family", "inet6", "-exist")
        cls._ipset("swap", set_name, tmp_name)
        cls._ipset("swap", f"{set_name}_v6", f"{tmp_name}_v6")
        cls._ipset("destroy", tmp_name)
        cls._ipset("destroy", f"{tmp_name}_v6")

    @classmethod
    async def start_background_loop(cls, interval_seconds: int = 10):
        """Runs the scanner constantly (default: every 10 seconds)"""
        # Sleep initially to let the server startup cleanly
        await asyncio.sleep(10)
        while True:
            try:
                await cls.scan_and_update()
            except Exception as e:
                logger.error(f"DomainScanner encountered an error: {e}")
            await asyncio.sleep(interval_seconds)
