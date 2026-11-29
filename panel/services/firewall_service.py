"""
Firewall & DNS Service
سرویس مدیریت فایروال (IPTables) و میکرودی‌ان‌اس (DNSMasq) به تفکیک گروه
"""

import ipaddress
import os
import shlex
import aiohttp
import asyncio
import logging
import json
import subprocess
import shutil
from pathlib import Path
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from models.group import UserGroup
from models.user import User
from services.domain_scanner import DomainScanner

# Resolve absolute paths for system binaries to prevent FileNotFoundError in systemd services
CMD_SYSTEMCTL = shutil.which("systemctl") or "/bin/systemctl"
CMD_IPTABLES = shutil.which("iptables") or "/sbin/iptables"
CMD_OCCTL = shutil.which("occtl") or "/usr/bin/occtl"

logger = logging.getLogger(__name__)

# System paths
OCSERV_DNS_DIR = "/etc/ocserv/dns"
DNSMASQ_BASE_PORT = 53000

# Category Blocklists (Using Mirror for Iran Access)
CATEGORIES = {
    "porn": "https://ghproxy.net/https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/porn/hosts",
    "ads": "https://ghproxy.net/https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts",
    "gambling": "https://ghproxy.net/https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/gambling/hosts",
    "fakenews": "https://ghproxy.net/https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/fakenews/hosts"
}

class FirewallService:

    @staticmethod
    async def get_online_users(group_id=None):
        """دریافت کاربران آنلاین و آی‌پی آن‌ها از طریق occtl"""
        try:
            proc = await asyncio.create_subprocess_exec(
                CMD_OCCTL, "show", "users", "-o", "json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                logger.error(f"occtl error: {stderr.decode()}")
                return []
            
            output = stdout.decode().strip()
            if not output:
                return []
                
            users = json.loads(output)
            
            result = []
            for u in users:
                # Groupname in ocserv might be group ID if we set it up, but usually we just use the API DB
                result.append({
                    "username": u.get("Username"),
                    "vpn_ip": u.get("VPN-IPv4") or u.get("VPN-IP"),
                })
            return result
        except BaseException as e:
            logger.error(f"Failed to get online online users: {e}")
            return []

    @classmethod
    async def setup_group_dns(cls, group: UserGroup):
        """راه‌اندازی میکرو-دی‌ان‌اس برای دسته بندی‌های گروه"""
        categories = group.blocked_categories or []
        explicit_blocks = group.blocked_domains or []
        
        # Ensure dir exists
        os.makedirs(OCSERV_DNS_DIR, exist_ok=True)
        conf_file = f"{OCSERV_DNS_DIR}/group_{group.id}.conf"
        hosts_file = f"{OCSERV_DNS_DIR}/group_{group.id}.hosts"
        
        # Determine if we even need custom DNS
        if not categories and not explicit_blocks:
            # Cleanup if they turned it off
            if os.path.exists(conf_file): os.remove(conf_file)
            if os.path.exists(hosts_file): os.remove(hosts_file)
            subprocess.run([CMD_SYSTEMCTL, "stop", f"ocserv-dns@{group.id}"])
            return
            
        # Download blocklists for categories
        domains = set()
        for cat in categories:
            url = CATEGORIES.get(cat)
            if not url: continue
            
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, timeout=10) as resp:
                        if resp.status == 200:
                            content = await resp.text()
                            for line in content.split('\n'):
                                line = line.strip()
                                if line.startswith("0.0.0.0"):
                                    parts = line.split()
                                    if len(parts) >= 2 and parts[1] != "0.0.0.0":
                                        domains.add(parts[1])
            except Exception as e:
                logger.error(f"Failed to fetch {cat}: {e}")
        
        # Add Explicitly Blocked Domains from user interface
        for domain in explicit_blocks:
            # Block the domain itself
            domains.add(domain)
            # And add wildcard conf structure for the domain in dnsmasq
            try:
                base_domain = domain.replace('www.', '')
                domains.add(base_domain)
            except Exception:
                pass
        
        # Write hosts file (Fast resolving)
        with open(hosts_file, "w") as f:
            # We ONLY write 0.0.0.0 for explicitly blocked domains in the hosts file.
            # (Transparent Harvest handles the IPSet part, but hosts handles the immediate DNS drop if we want it)
            # Actually, to align with Transparent Harvesting, we SHOULD NOT use 0.0.0.0 for user domains anymore!
            # So we only write the downloaded Category domains here which are basically infinite lists of 
            # 0.0.0.0 sinks.
            for domain in domains:
                # If domain is in explicit_blocks, skip writing it to 0.0.0.0 so we can trace it via IPSet
                if domain not in explicit_blocks:
                    f.write(f"0.0.0.0 {domain}\n")
                
        # Write additional conf (for wildcard blocks & IPSet auto-population)
        with open(conf_file, "w") as f:
            f.write(f"# Group {group.name} DNS Config\n")
            
            # --- Force Disable Secure DNS (DoH) in Browsers (Canary Injection) ---
            # These trigger NXDOMAIN in the browser, forcing them to surrender DoH
            f.write("server=/use-application-dns.net/\n") # Firefox Canary
            f.write("server=/mask.icloud.com/\n")         # Apple Private Relay
            f.write("server=/mask-h2.icloud.com/\n")      # Apple Private Relay

            
            # --- Dynamic Upstream DNS for Categories ---
            # Default DNS for normal queries (fastest)
            upstream_dns = ["1.1.1.1", "8.8.8.8"]
            categories = group.blocked_categories or []
            if "porn" in categories or "malware" in categories:
                # Cloudflare Family (Malware & Porn Blocking)
                upstream_dns = ["1.1.1.3", "1.0.0.3"]
            if "ads" in categories:
                # AdGuard DNS (Ads, Tracker, Malware blocking) - Overrides CF if both checked
                upstream_dns = ["94.140.14.14", "94.140.15.15"]
                
            for server in upstream_dns:    
                f.write(f"server={server}\n")
            # ---------------------------------------------
            
            # Auto-populate the groups explicit IPSet from DNSmasq
            # TRANSPARENT HARVESTING MODE:
            # We no longer spoof 0.0.0.0. We let DNSMasq resolve the true IP.
            # Why? Because if an App gets 0.0.0.0, it instantly detects blocking and activates bypass.
            # If it gets the true IP, it wastes time trying to connect to it, while DNSMasq
            # has silently harvested that IP and injected it into the IPTables IPSet to drop the connection!
            ipset_v4 = f"ocserv_g_{group.id}_net"
            ipset_v6 = f"ocserv_g_{group.id}_net_v6"
            for domain in explicit_blocks:
                base = domain.replace('www.', '')
                f.write(f"ipset=/.{base}/{ipset_v4},{ipset_v6}\n")
            
        # Restart the dns service for this group
        subprocess.run([CMD_SYSTEMCTL, "restart", f"ocserv-dns@{group.id}"], 
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @classmethod
    async def sync_group(cls, group_id: int, db: AsyncSession):
        """همگام‌سازی فایروال تمام کاربران یک گروه"""
        result = await db.execute(select(UserGroup).where(UserGroup.id == group_id))
        group = result.scalar_one_or_none()
        if not group: return
        
        # 1. Setup DNS daemon for categories
        await cls.setup_group_dns(group)
        
        # 1.5 Sync Dynamic IPs for this group aggressively
        asyncio.create_task(DomainScanner.scan_group(group))
        
        # 2. Re-apply iptables for all ONLINE users in this group
        online_users = await cls.get_online_users()
        
        for u in online_users:
            username = u['username']
            vpn_ip = u['vpn_ip']
            if not vpn_ip: continue
            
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
        import subprocess
        
        # 1. IPSet based block (Matches any dynamically scanned IP or DNSmasq intercepted IP)
        # Using hash:net now for Subnet Level Aggressive Blocking
        ipset_v4 = f"ocserv_g_{group.id}_net"
        ipset_v6 = f"ocserv_g_{group.id}_net_v6"
        CMD_IPSET = shutil.which("ipset") or "/sbin/ipset"
        
        # Ensure the ipsets exist (avoids iptables failing if scanner hasn't run yet)
        subprocess.run([CMD_IPSET, "create", ipset_v4, "hash:net", "-exist"])
        subprocess.run([CMD_IPSET, "create", ipset_v6, "hash:net", "family", "inet6", "-exist"])
        
        # Block Subnets in the IPSet
        subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-m", "set", "--match-set", ipset_v4, "dst", "-j", "DROP"])
        subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-m", "set", "--match-set", ipset_v4, "dst", "-m", "limit", "--limit", "2/sec", "-j", "LOG", "--log-prefix", "FW_IPSET_DROP: "])
        # (Assuming IPv6 isn't heavily used in OCServ yet, but if it is, ip6tables should be used)
        
        # 1.5. Explicit domain string matches (Legacy DPI fallback)
        blocked_domains = group.blocked_domains or []
        
        # If any user in this group has explicitly blocked domains or categories, we categorically DROP ALL QUIC (UDP 443).
        # This forces the apps to fallback to TCP 443 where Server Name Indication (SNI) is sent unencrypted
        # allowing our string-matching DPI to flawlessly intercept "instagram", etc., AND breaking QUIC-based DoH.
        categories = group.blocked_categories or []
        if blocked_domains or categories:
            # Drop all QUIC traffic for evasion-prevention
            subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-p", "udp", "--dport", "443", "-j", "DROP"])
            subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-p", "udp", "--dport", "443", "-m", "limit", "--limit", "2/sec", "-j", "LOG", "--log-prefix", "FW_QUIC_DROP: "])
            
        for domain in blocked_domains:
            # Extract core keyword for DPI (e.g. "instagram.com" -> "instagram")
            # to match raw DNS packets (which don't use literal dots) and all subdomains efficiently.
            keyword = domain.split('.')[0] if '.' in domain else domain
            if len(keyword) < 3: 
                keyword = domain # Fallback if too short
                
            # Block DNS (UDP 53)
            subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-p", "udp", "--dport", "53", 
                            "-m", "string", "--string", keyword, "--algo", "bm", "-j", "DROP"])
            # Block HTTPS (TCP 443) -> Kills SNI (this now catches everything due to QUIC drop above)
            subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-p", "tcp", "--dport", "443", 
                            "-m", "string", "--string", keyword, "--algo", "bm", "-j", "DROP"])
            subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-p", "tcp", "--dport", "443", 
                            "-m", "string", "--string", keyword, "--algo", "bm", "-m", "limit", "--limit", "2/sec", "-j", "LOG", "--log-prefix", "FW_DPI_DROP: "])
            # Block HTTP (TCP 80)
            subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-p", "tcp", "--dport", "80", 
                            "-m", "string", "--string", keyword, "--algo", "bm", "-j", "DROP"])

        # 2. DNS Interception (Categorical & Exact Domains)
        categories = group.blocked_categories or []
        domains = group.blocked_domains or []
        
        if categories or domains:
            port = DNSMASQ_BASE_PORT + group.id
            subprocess.run([CMD_IPTABLES, "-t", "nat", "-I", "PREROUTING", "-s", vpn_ip, "-p", "udp", 
                            "--dport", "53", "-j", "REDIRECT", "--to-ports", str(port)])
            subprocess.run([CMD_IPTABLES, "-t", "nat", "-I", "PREROUTING", "-s", vpn_ip, "-p", "tcp", 
                            "--dport", "53", "-j", "REDIRECT", "--to-ports", str(port)])
            # Block well-known DoH (DNS-over-HTTPS) providers to prevent bypass
            doh_ips = [
                "8.8.8.8", "8.8.4.4", "1.1.1.1", "1.0.0.1", "9.9.9.9", "149.112.112.112", # Google, CF, Quad9
                "208.67.222.222", "208.67.220.220", "208.67.222.123", "208.67.220.123",   # OpenDNS
                "94.140.14.14", "94.140.15.15", "94.140.14.15", "94.140.15.16",           # AdGuard
                "1.1.1.2", "1.0.0.2", "1.1.1.3", "1.0.0.3",                               # CF Families
                "76.76.2.0", "76.76.10.0"                                                 # ControlD
            ]
            for dip in doh_ips:
                subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-d", dip, "-p", "tcp", "--dport", "443", "-j", "DROP"])
                subprocess.run([CMD_IPTABLES, "-I", "FORWARD", "-s", vpn_ip, "-d", dip, "-p", "udp", "--dport", "443", "-j", "DROP"])
        else:
            # Force them to use our global DNS (prevent bypass using DoH/Custom DNS)
            subprocess.run([CMD_IPTABLES, "-t", "nat", "-I", "PREROUTING", "-s", vpn_ip, "-p", "udp", 
                            "--dport", "53", "-j", "REDIRECT", "--to-ports", "53"])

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
        try:
            ip = ipaddress.ip_address(str(vpn_ip).strip())
        except ValueError:
            logger.warning(
                "remove_user_rules: invalid VPN IP %r; skipping", vpn_ip
            )
            return
        ip_str = str(ip)

        # (table args for the listing, table args for the delete)
        # The delete command is the listed rule with "-A" swapped for
        # "-D", executed as an argument list -- no shell involved.
        chains = (
            (["-t", "nat", "-S", "PREROUTING"], ["-t", "nat"]),
            (["-S", "FORWARD"], []),
        )
        for list_args, delete_prefix in chains:
            for _ in range(FirewallService._REMOVE_RULES_MAX_ITERATIONS):
                r = subprocess.run(
                    [CMD_IPTABLES, *list_args],
                    capture_output=True, text=True,
                )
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
                subprocess.run(
                    [CMD_IPTABLES, *delete_prefix, *del_tokens]
                )
            else:
                logger.warning(
                    "remove_user_rules: stopped after %d iterations "
                    "for %s; matching rules may remain",
                    FirewallService._REMOVE_RULES_MAX_ITERATIONS, ip_str,
                )
