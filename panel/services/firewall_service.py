"""
Firewall & DNS Service
سرویس مدیریت فایروال (IPTables) و میکرودی‌ان‌اس (DNSMasq) به تفکیک گروه

Command execution in this module has exactly two shapes, both helpers
below: :func:`_run` for a fire-and-forget system call and
:func:`_run_capture` for one whose output is read. No method builds its
own ``subprocess.run([...])`` call any more. Binary paths and the DNS
directory/port come from ``settings`` (config.py), not literals here.
"""

import asyncio
import logging
import shlex
import subprocess
from pathlib import Path

import aiohttp
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.group import UserGroup
from models.user import User
from services._common import validated_ip
from services.domain_scanner import DomainScanner
from services.ocserv import ocserv_service

logger = logging.getLogger(__name__)

# Binary paths — resolved once in config.py (kept as module aliases so
# existing ``from services.firewall_service import CMD_IPTABLES`` imports
# keep working).
CMD_SYSTEMCTL = settings.SYSTEMCTL_PATH
CMD_IPTABLES = settings.IPTABLES_PATH
CMD_IPSET = settings.IPSET_PATH
CMD_OCCTL = settings.OCCTL_PATH  # kept for import compat; see get_online_users

# System paths (single source: settings).
OCSERV_DNS_DIR = settings.OCSERV_DNS_DIR
DNSMASQ_BASE_PORT = settings.DNSMASQ_BASE_PORT

# Category Blocklists (Using Mirror for Iran Access)
CATEGORIES = {
    "porn": "https://ghproxy.net/https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/porn/hosts",
    "ads": "https://ghproxy.net/https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts",
    "gambling": "https://ghproxy.net/https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/gambling/hosts",
    "fakenews": "https://ghproxy.net/https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/fakenews/hosts"
}

# Well-known DoH (DNS-over-HTTPS) providers, blocked to prevent bypass.
DOH_IPS = [
    "8.8.8.8", "8.8.4.4", "1.1.1.1", "1.0.0.1", "9.9.9.9", "149.112.112.112",  # Google, CF, Quad9
    "208.67.222.222", "208.67.220.220", "208.67.222.123", "208.67.220.123",    # OpenDNS
    "94.140.14.14", "94.140.15.15", "94.140.14.15", "94.140.15.16",            # AdGuard
    "1.1.1.2", "1.0.0.2", "1.1.1.3", "1.0.0.3",                                # CF Families
    "76.76.2.0", "76.76.10.0"                                                  # ControlD
]


def _run(cmd: list, *, capture: bool = False) -> subprocess.CompletedProcess:
    """Run one system command as an argument list (never a shell).

    Failures are tolerated here, exactly as before (the old code passed
    no ``check=True`` and usually silenced stderr): callers that care
    about the result inspect ``returncode``/``stdout`` themselves.
    """
    kwargs = {"check": False}
    if capture:
        kwargs.update(capture_output=True, text=True)
    else:
        kwargs.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return subprocess.run(cmd, **kwargs)


def _systemctl(action: str, unit: str) -> None:
    """``systemctl <action> <unit>``, output silenced (as before)."""
    _run([CMD_SYSTEMCTL, action, unit])


def _iptables(*args: str) -> None:
    """One ``iptables`` invocation (insert/delete/list), silenced."""
    _run([CMD_IPTABLES, *args])


def _iptables_drop_with_log(vpn_ip: str, log_prefix: str, *match_args: str) -> None:
    """Insert a DROP rule for ``vpn_ip`` plus its rate-limited LOG twin.

    Call order is preserved deliberately: DROP is inserted first, then
    LOG, so LOG ends up ahead of DROP in the chain (``-I`` inserts at
    the top) — exactly as the original sequential ``subprocess.run``
    calls did.
    """
    _iptables("-I", "FORWARD", "-s", vpn_ip, *match_args, "-j", "DROP")
    _iptables(
        "-I", "FORWARD", "-s", vpn_ip, *match_args,
        "-m", "limit", "--limit", "2/sec", "-j", "LOG",
        "--log-prefix", log_prefix,
    )


def _strip_www(domain: str) -> str:
    """``www.example.com`` -> ``example.com`` (used in several places).

    Only a leading ``www.`` is stripped: the old ``str.replace``
    also mangled domains like ``mywww.site.com`` -> ``mysite.com``.
    """
    return domain.removeprefix("www.")


def _dpi_keyword(domain: str) -> str:
    """Core keyword for string-match DPI, e.g. ``instagram.com`` ->
    ``instagram`` (matches raw DNS packets, which carry no literal
    dots, and all subdomains). Falls back to the full domain when the
    keyword would be too short to be meaningful."""
    keyword = domain.split(".")[0] if "." in domain else domain
    return keyword if len(keyword) >= 3 else domain


def _upstream_dns(categories) -> list:
    """Upstream DNS servers for a group, by its blocked categories.

    Default is the fastest public resolvers; porn/malware switches to
    Cloudflare Family and ads switches to AdGuard (ads wins when both
    are set) — the same precedence the original inline code had.
    """
    upstream_dns = ["1.1.1.1", "8.8.8.8"]
    if "porn" in categories or "malware" in categories:
        upstream_dns = ["1.1.1.3", "1.0.0.3"]
    if "ads" in categories:
        upstream_dns = ["94.140.14.14", "94.140.15.15"]
    return upstream_dns


class FirewallService:

    @staticmethod
    async def get_online_users(group_id=None):
        """دریافت کاربران آنلاین و آی‌پی آن‌ها از طریق occtl.

        Delegates to :class:`services.ocserv.OCServService` instead of
        running its own second ``occtl show users`` (this time with
        ``-o json``) and parsing it a second time. The text-parsed
        rows carry the same ``username``/``vpn_ip`` this method ever
        returned. ``group_id`` is accepted for call compatibility and
        ignored, as before (filtering by group happens in
        :meth:`sync_group`).
        """
        try:
            return [
                {"username": u["username"], "vpn_ip": u["vpn_ip"]}
                for u in await ocserv_service.get_online_users()
            ]
        except Exception as e:
            logger.error(f"Failed to get online online users: {e}")
            return []

    @classmethod
    async def _fetch_category_domains(cls, category: str) -> set:
        """Download one blocklist category; on any failure return empty
        (the old code logged and carried on with whatever it had)."""
        url = CATEGORIES.get(category)
        if not url:
            return set()
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=10) as resp:
                    if resp.status != 200:
                        return set()
                    domains = set()
                    for line in (await resp.text()).split("\n"):
                        line = line.strip()
                        if line.startswith("0.0.0.0"):
                            parts = line.split()
                            if len(parts) >= 2 and parts[1] != "0.0.0.0":
                                domains.add(parts[1])
                    return domains
        except Exception as e:
            logger.error(f"Failed to fetch {category}: {e}")
            return set()

    @classmethod
    async def setup_group_dns(cls, group: UserGroup):
        """راه‌اندازی میکرو-دی‌ان‌اس برای دسته بندی‌های گروه"""
        categories = group.blocked_categories or []
        explicit_blocks = group.blocked_domains or []

        dns_dir = Path(OCSERV_DNS_DIR)
        dns_dir.mkdir(parents=True, exist_ok=True)
        conf_file = dns_dir / f"group_{group.id}.conf"
        hosts_file = dns_dir / f"group_{group.id}.hosts"

        # Determine if we even need custom DNS
        if not categories and not explicit_blocks:
            # Cleanup if they turned it off
            conf_file.unlink(missing_ok=True)
            hosts_file.unlink(missing_ok=True)
            _systemctl("stop", f"ocserv-dns@{group.id}")
            return

        # Download blocklists for categories
        domains = set()
        for cat in categories:
            domains |= await cls._fetch_category_domains(cat)

        # Add Explicitly Blocked Domains from user interface
        for domain in explicit_blocks:
            domains.add(domain)
            domains.add(_strip_www(domain))

        # Write hosts file (Fast resolving)
        # We ONLY write 0.0.0.0 for downloaded category domains.
        # Explicitly blocked domains are NOT written here so they can
        # be traced via IPSet (Transparent Harvesting): if an app gets
        # 0.0.0.0 it instantly detects blocking and activates bypass;
        # if it gets the true IP, DNSMasq silently harvests that IP
        # into the IPTables IPSet to drop the connection.
        # An explicit block covers both its own spelling and its
        # www-stripped form: the loop above adds both to `domains`,
        # so the filter must exclude both, or the stripped form of an
        # explicit ``www.example.com`` leaks into the hosts file as
        # ``0.0.0.0 example.com`` — the exact outcome transparent
        # harvesting exists to avoid.
        explicit_set = set(explicit_blocks)
        explicit_bases = {_strip_www(d) for d in explicit_blocks}
        hosts_file.write_text(
            "".join(
                f"0.0.0.0 {domain}\n"
                for domain in sorted(domains)
                if domain not in explicit_set
                and _strip_www(domain) not in explicit_bases
            ),
            encoding="utf-8",
        )

        # Write additional conf (for wildcard blocks & IPSet auto-population)
        ipset_v4 = f"ocserv_g_{group.id}_net"
        ipset_v6 = f"ocserv_g_{group.id}_net_v6"
        lines = [
            f"# Group {group.name} DNS Config\n",
            # --- Force Disable Secure DNS (DoH) in Browsers (Canary Injection) ---
            # These trigger NXDOMAIN in the browser, forcing them to surrender DoH
            "server=/use-application-dns.net/\n",  # Firefox Canary
            "server=/mask.icloud.com/\n",          # Apple Private Relay
            "server=/mask-h2.icloud.com/\n",       # Apple Private Relay
        ]
        for server in _upstream_dns(categories):
            lines.append(f"server={server}\n")
        # Auto-populate the groups explicit IPSet from DNSmasq
        for domain in explicit_blocks:
            base = _strip_www(domain)
            lines.append(f"ipset=/.{base}/{ipset_v4},{ipset_v6}\n")
        conf_file.write_text("".join(lines), encoding="utf-8")

        # Restart the dns service for this group
        _systemctl("restart", f"ocserv-dns@{group.id}")

    @classmethod
    async def sync_group(cls, group_id: int, db: AsyncSession):
        """همگام‌سازی فایروال تمام کاربران یک گروه"""
        result = await db.execute(select(UserGroup).where(UserGroup.id == group_id))
        group = result.scalar_one_or_none()
        if not group:
            return

        # 1. Setup DNS daemon for categories
        await cls.setup_group_dns(group)

        # 1.5 Sync Dynamic IPs for this group aggressively
        asyncio.create_task(DomainScanner.scan_group(group))

        # 2. Re-apply iptables for all ONLINE users in this group
        online_users = await cls.get_online_users()

        for u in online_users:
            username = u['username']
            vpn_ip = u['vpn_ip']
            if not vpn_ip:
                continue

            # Check if user is in this group
            user_result = await db.execute(select(User).where(User.username == username))
            user = user_result.scalar_one_or_none()

            if user and user.group_id == group.id:
                # First remove old rules
                await cls.remove_user_rules(vpn_ip)
                # Then apply new rules
                await cls.apply_user_rules(user, group, vpn_ip)

    @staticmethod
    async def apply_user_rules(user: User, group: UserGroup, vpn_ip: str):
        """اعمال قوانین فایروال برای یک کاربر خاص"""
        # Validate first, like remove_user_rules does: an untrusted /
        # malformed value must never reach a command line. (Previously
        # apply_user_rules trusted its argument; the only behavioural
        # change is that a bogus IP now creates no rules at all.)
        ip_str = validated_ip(vpn_ip)
        if ip_str is None:
            return
        vpn_ip = ip_str

        # 1. IPSet based block (Matches any dynamically scanned IP or DNSmasq intercepted IP)
        # Using hash:net now for Subnet Level Aggressive Blocking
        ipset_v4 = f"ocserv_g_{group.id}_net"
        ipset_v6 = f"ocserv_g_{group.id}_net_v6"

        # Ensure the ipsets exist (avoids iptables failing if scanner hasn't run yet)
        _run([CMD_IPSET, "create", ipset_v4, "hash:net", "-exist"])
        _run([CMD_IPSET, "create", ipset_v6, "hash:net", "family", "inet6", "-exist"])

        # Block Subnets in the IPSet
        _iptables_drop_with_log(
            vpn_ip, "FW_IPSET_DROP: ",
            "-m", "set", "--match-set", ipset_v4, "dst",
        )
        # (Assuming IPv6 isn't heavily used in OCServ yet, but if it is, ip6tables should be used)

        # 1.5. Explicit domain string matches (Legacy DPI fallback)
        blocked_domains = group.blocked_domains or []
        categories = group.blocked_categories or []

        # If any user in this group has explicitly blocked domains or categories, we categorically DROP ALL QUIC (UDP 443).
        # This forces the apps to fallback to TCP 443 where Server Name Indication (SNI) is sent unencrypted
        # allowing our string-matching DPI to flawlessly intercept "instagram", etc., AND breaking QUIC-based DoH.
        if blocked_domains or categories:
            _iptables_drop_with_log(
                vpn_ip, "FW_QUIC_DROP: ",
                "-p", "udp", "--dport", "443",
            )

        for domain in blocked_domains:
            keyword = _dpi_keyword(domain)

            # Block DNS (UDP 53)
            _iptables(
                "-I", "FORWARD", "-s", vpn_ip, "-p", "udp", "--dport", "53",
                "-m", "string", "--string", keyword, "--algo", "bm", "-j", "DROP",
            )
            # Block HTTPS (TCP 443) -> Kills SNI (this now catches everything due to QUIC drop above)
            _iptables_drop_with_log(
                vpn_ip, "FW_DPI_DROP: ",
                "-p", "tcp", "--dport", "443",
                "-m", "string", "--string", keyword, "--algo", "bm",
            )
            # Block HTTP (TCP 80)
            _iptables(
                "-I", "FORWARD", "-s", vpn_ip, "-p", "tcp", "--dport", "80",
                "-m", "string", "--string", keyword, "--algo", "bm", "-j", "DROP",
            )

        # 2. DNS Interception (Categorical & Exact Domains)
        if categories or blocked_domains:
            port = DNSMASQ_BASE_PORT + group.id
            _iptables(
                "-t", "nat", "-I", "PREROUTING", "-s", vpn_ip, "-p", "udp",
                "--dport", "53", "-j", "REDIRECT", "--to-ports", str(port),
            )
            _iptables(
                "-t", "nat", "-I", "PREROUTING", "-s", vpn_ip, "-p", "tcp",
                "--dport", "53", "-j", "REDIRECT", "--to-ports", str(port),
            )
            # Block well-known DoH (DNS-over-HTTPS) providers to prevent bypass
            for dip in DOH_IPS:
                _iptables(
                    "-I", "FORWARD", "-s", vpn_ip, "-d", dip, "-p", "tcp",
                    "--dport", "443", "-j", "DROP",
                )
                _iptables(
                    "-I", "FORWARD", "-s", vpn_ip, "-d", dip, "-p", "udp",
                    "--dport", "443", "-j", "DROP",
                )
        else:
            # Force them to use our global DNS (prevent bypass using DoH/Custom DNS)
            _iptables(
                "-t", "nat", "-I", "PREROUTING", "-s", vpn_ip, "-p", "udp",
                "--dport", "53", "-j", "REDIRECT", "--to-ports", "53",
            )

    # Maximum number of delete attempts per chain. iptables -S is
    # re-read after every delete, so the loop always terminates:
    # either no matching rule is left, or this cap is hit.
    _REMOVE_RULES_MAX_ITERATIONS = 100

    @staticmethod
    def _find_rule_for_ip(lines, ip_str: str):
        """Return the token list of the first ``-A`` rule whose ``-s``
        value is exactly ``ip_str`` (or ``ip_str/32``), else None.

        Matching is done on parsed tokens in Python, never with grep
        or shell string matching, so an IP can never match a substring
        of another address and can never be interpreted by a shell.
        """
        for line in lines:
            # shlex (not str.split) so quoted values such as
            # --log-prefix "FW_IPSET_DROP: " stay a single argument
            # when the rule is replayed as a -D delete.
            try:
                tokens = shlex.split(line)
            except ValueError:
                continue
            if len(tokens) < 2 or tokens[0] != "-A":
                continue
            for i, tok in enumerate(tokens):
                if tok == "-s" and i + 1 < len(tokens):
                    if tokens[i + 1] in (ip_str, f"{ip_str}/32"):
                        return tokens
                    break
        return None

    @staticmethod
    async def remove_user_rules(vpn_ip: str):
        """حذف تمامی رول‌های مربوط به کاربر آی‌پی"""
        # Validate first: an untrusted/malformed value must never reach
        # any command line, and must not be able to turn the listing
        # into a substring match on other users' rules.
        ip_str = validated_ip(vpn_ip)
        if ip_str is None:
            return

        # (table args for the listing, table args for the delete)
        # The delete command is the listed rule with "-A" swapped for
        # "-D", executed as an argument list -- no shell involved.
        chains = (
            (["-t", "nat", "-S", "PREROUTING"], ["-t", "nat"]),
            (["-S", "FORWARD"], []),
        )
        for list_args, delete_prefix in chains:
            for _ in range(FirewallService._REMOVE_RULES_MAX_ITERATIONS):
                r = _run([CMD_IPTABLES, *list_args], capture=True)
                if r.returncode != 0:
                    logger.error(
                        "remove_user_rules: iptables %s failed: %s",
                        " ".join(list_args), r.stderr.strip(),
                    )
                    break
                tokens = FirewallService._find_rule_for_ip(
                    r.stdout.splitlines(), ip_str
                )
                if tokens is None:
                    break  # No matching rule left in this chain.
                del_tokens = ["-D", *tokens[1:]]
                _run([CMD_IPTABLES, *delete_prefix, *del_tokens])
            else:
                logger.warning(
                    "remove_user_rules: stopped after %d iterations "
                    "for %s; matching rules may remain",
                    FirewallService._REMOVE_RULES_MAX_ITERATIONS, ip_str,
                )
