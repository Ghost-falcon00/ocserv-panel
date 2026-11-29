"""
Content Blocking Service
سرویس مسدودسازی محتوا - Ad Blocker, Porn, Gambling
"""

import json
from config import settings
import aiohttp
import aiofiles
import os
import subprocess
from datetime import datetime
from typing import List, Dict, Optional
import logging

logger = logging.getLogger(__name__)


def _parse_blocklist_line(line: str) -> Optional[str]:
    """Parse one blocklist line into a domain, or None to skip it.

    Extracted from fetch_blocklist so the hosts-file format
    (``0.0.0.0 domain`` / ``127.0.0.1 domain``) and the plain-domain
    format live in one place. Rules are unchanged: comments/empty
    lines skipped, ``localhost`` skipped, plain domains need a dot.
    AdGuard-style rules (``||example.com^``) are reduced to the bare
    domain; filter-rule lines that are not plain domains at all —
    exception rules (``@@...``), rules with options (``$...``) and
    rules matching a path/regex (contain ``/``) — are skipped, so
    they can never land in the hosts file or a dnsmasq
    ``address=/.../`` line as garbage.
    """
    line = line.strip()
    if not line or line.startswith('#') or line.startswith('!'):
        return None
    # AdGuard/uBlock-style filter rules are not domains.
    if line.startswith('@@') or '$' in line or '/' in line:
        return None
    # AdGuard domain rule: ``||example.com^`` -> ``example.com``.
    if line.startswith('||'):
        line = line[2:].rstrip('^')
        if not line:
            return None
    elif line.endswith('^'):
        line = line[:-1]
    # Hosts file format (0.0.0.0 domain.com or 127.0.0.1 domain.com)
    if line.startswith('0.0.0.0') or line.startswith('127.0.0.1'):
        parts = line.split()
        if len(parts) >= 2:
            domain = parts[1].lower()
            if domain and domain != 'localhost':
                return domain
        return None
    # Plain domain format
    domain = line.split()[0].lower()
    if '.' in domain and not domain.startswith('!'):
        return domain
    return None


class BlockingService:
    """
    سرویس مسدودسازی محتوا
    - Ad Blocker
    - بلاک سایت‌های پورن
    - بلاک سایت‌های قمار
    - بلاک سایت‌های مخرب
    """

    # ═══════════════════════════════════════════════════════════
    # منابع بلاک‌لیست از GitHub (بروز و رایگان)
    # ═══════════════════════════════════════════════════════════
    # NOTE: the per-category "enabled" flag used to live here as a
    # literal False per category, but nothing ever read it — the
    # settings file (loaded by load_settings) is the only source of
    # truth for enabled/disabled, and get_status reads it from there.
    # The dead keys were removed; see MANIFEST.md.
    BLOCKLIST_SOURCES = {
        "ads": {
            "name": "Ad Blocker",
            "description": "بلاک تبلیغات و ترکرها",
            "sources": [
                "https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts",
                "https://raw.githubusercontent.com/AdguardTeam/AdguardFilters/master/EnglishFilter/sections/adservers.txt",
                "https://raw.githubusercontent.com/anudeepND/blacklist/master/adservers.txt",
            ],
        },
        "porn": {
            "name": "Porn Blocker",
            "description": "بلاک سایت‌های پورنوگرافی",
            "sources": [
                "https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/porn-only/hosts",
                "https://raw.githubusercontent.com/Sinfonietta/hostfiles/master/pornography-hosts",
            ],
        },
        "gambling": {
            "name": "Gambling Blocker",
            "description": "بلاک سایت‌های قمار و شرط‌بندی",
            "sources": [
                "https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/gambling-only/hosts",
                "https://raw.githubusercontent.com/Sinfonietta/hostfiles/master/gambling-hosts",
            ],
        },
        "malware": {
            "name": "Malware Blocker",
            "description": "بلاک سایت‌های مخرب و فیشینگ",
            "sources": [
                "https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/fakenews-gambling-porn/hosts",
                "https://raw.githubusercontent.com/mitchellkrogza/Phishing.Database/master/phishing-domains-ACTIVE.txt",
            ],
        },
        "social": {
            "name": "Social Media Blocker",
            "description": "بلاک شبکه‌های اجتماعی (اختیاری)",
            "sources": [
                "https://raw.githubusercontent.com/StevenBlack/hosts/master/alternates/social-only/hosts",
            ],
        },
    }

    HOSTS_FILE = "/etc/ocserv/blocked-hosts.txt"
    DNSMASQ_CONFIG = "/etc/dnsmasq.d/ocserv-block.conf"
    # Settings file under the panel root (config.py is the single source
    # for the install path; /etc paths above are system paths, not install paths).
    SETTINGS_FILE = str(settings.panel_path / "panel" / "data" / "blocking_settings.json")

    # The settings-file keys that hold user-editable domain lists.
    CUSTOM_DOMAINS_KEY = "custom_domains"
    WHITELIST_KEY = "whitelist"

    def __init__(self):
        self.blocked_domains: set = set()
        self.settings: Dict = {}
        # True when the last load_settings() call failed (corrupt /
        # unreadable settings file). While set, save_settings() refuses
        # to overwrite the on-disk file and update_blocklists()
        # refuses to rebuild, so a corrupt file can never be clobbered
        # with in-memory state that was never loaded from it.
        self._settings_load_failed: bool = False

    async def load_settings(self) -> Dict:
        """بارگذاری تنظیمات از فایل"""
        try:
            if os.path.exists(self.SETTINGS_FILE):
                async with aiofiles.open(self.SETTINGS_FILE, 'r') as f:
                    content = await f.read()
                    loaded = json.loads(content)
                if not isinstance(loaded, dict):
                    raise ValueError("blocking settings file is not a JSON object")
                self.settings = loaded
            else:
                self.settings = {
                    "ads": False,
                    "porn": False,
                    "gambling": False,
                    "malware": False,
                    "social": False,
                    "custom_domains": [],
                    "whitelist": [],
                    "last_update": None,
                }
            self._settings_load_failed = False
            return self.settings
        except Exception as e:
            logger.error(f"Error loading blocking settings: {e}")
            # Preserve the previous in-memory settings instead of
            # returning {}: the old {} return let the next save
            # overwrite the settings file with an empty dict, losing
            # custom domains / whitelist stored in it.
            self._settings_load_failed = True
            return self.settings

    async def save_settings(self) -> bool:
        """ذخیره تنظیمات"""
        try:
            if self._settings_load_failed and os.path.exists(self.SETTINGS_FILE):
                # The settings file could not be read, so the
                # in-memory settings were never loaded from it;
                # writing them now would destroy whatever custom
                # domains / whitelist the file still holds.
                logger.error(
                    "Refusing to overwrite blocking settings file after a failed load"
                )
                return False
            os.makedirs(os.path.dirname(self.SETTINGS_FILE), exist_ok=True)
            async with aiofiles.open(self.SETTINGS_FILE, 'w') as f:
                await f.write(json.dumps(self.settings, indent=2, default=str))
            return True
        except Exception as e:
            logger.error(f"Error saving blocking settings: {e}")
            return False

    async def toggle_category(self, category: str, enabled: bool) -> bool:
        """فعال/غیرفعال کردن یک دسته"""
        await self.load_settings()

        if category not in self.BLOCKLIST_SOURCES:
            return False

        self.settings[category] = enabled
        await self.save_settings()

        # بروزرسانی بلاک‌لیست
        await self.update_blocklists()

        logger.info(f"Blocking category '{category}' {'enabled' if enabled else 'disabled'}")
        return True

    async def _modify_domain_list(self, key: str, domain: str, add: bool) -> bool:
        """Shared add/remove for the custom-domains and whitelist lists.

        Was three near-identical methods (add_custom_domain,
        remove_custom_domain, add_whitelist): load settings, normalize
        the domain, append/remove if (not) present, save, rebuild the
        blocklists. Same sequence and same return values in all three.
        """
        await self.load_settings()

        if key not in self.settings:
            self.settings[key] = []

        domain = domain.lower().strip()
        domains = self.settings[key]
        if add:
            if domain and domain not in domains:
                domains.append(domain)
                await self.save_settings()
                await self.update_blocklists()
                return True
            return False
        if domain in domains:
            domains.remove(domain)
            await self.save_settings()
            await self.update_blocklists()
            return True
        return False

    async def add_custom_domain(self, domain: str) -> bool:
        """اضافه کردن دامنه سفارشی به بلاک‌لیست"""
        return await self._modify_domain_list(self.CUSTOM_DOMAINS_KEY, domain, True)

    async def remove_custom_domain(self, domain: str) -> bool:
        """حذف دامنه سفارشی"""
        return await self._modify_domain_list(self.CUSTOM_DOMAINS_KEY, domain, False)

    async def add_whitelist(self, domain: str) -> bool:
        """اضافه کردن دامنه به لیست سفید (استثنا)"""
        return await self._modify_domain_list(self.WHITELIST_KEY, domain, True)

    async def remove_whitelist(self, domain: str) -> bool:
        """حذف دامنه از لیست سفید (استثنا)"""
        return await self._modify_domain_list(self.WHITELIST_KEY, domain, False)

    async def fetch_blocklist(self, url: str) -> Optional[set]:
        """دانلود بلاک‌لیست از یک URL

        Returns None when the fetch fails (network error, non-200
        status) so the caller can tell a failed source apart from a
        source that legitimately yielded no domains; an empty set is
        only returned for a successful fetch.
        """
        domains = set()

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=30) as response:
                    if response.status == 200:
                        content = await response.text()

                        for line in content.split('\n'):
                            domain = _parse_blocklist_line(line)
                            if domain:
                                domains.add(domain)

                        return domains
                    logger.error(
                        f"Error fetching blocklist from {url}: HTTP {response.status}"
                    )
                    return None

        except Exception as e:
            logger.error(f"Error fetching blocklist from {url}: {e}")
            return None

    async def update_blocklists(self) -> bool:
        """بروزرسانی تمام بلاک‌لیست‌ها"""
        await self.load_settings()

        if self._settings_load_failed:
            # Settings could not be read, so the in-memory settings
            # are stale/empty; rebuilding from them would drop custom
            # domains and whitelist entries from the hosts/dnsmasq
            # files. Keep the previous list untouched.
            logger.error(
                "Not rebuilding blocklists: blocking settings failed to load, "
                "keeping previous list"
            )
            return False

        all_domains = set()
        failed_sources = []

        # جمع‌آوری دامنه‌ها از منابع فعال
        for category, info in self.BLOCKLIST_SOURCES.items():
            if self.settings.get(category, False):
                logger.info(f"Fetching blocklist: {category}")
                for source_url in info["sources"]:
                    domains = await self.fetch_blocklist(source_url)
                    if domains is None:
                        # A failed fetch must not wipe the domains that
                        # source contributed to the previous list.
                        failed_sources.append(source_url)
                        continue
                    all_domains.update(domains)
                    logger.info(f"  - Got {len(domains)} domains from {source_url}")

        if failed_sources:
            # Rebuild aborted: keep the previous blocked_domains and
            # the hosts/dnsmasq files exactly as they are. A partial
            # rebuild from only the successful sources would silently
            # drop every domain the failed sources used to provide.
            logger.warning(
                "Not rebuilding blocklists: %d source(s) failed (%s); "
                "keeping previous %d domains",
                len(failed_sources), ", ".join(failed_sources),
                len(self.blocked_domains),
            )
            return False

        # اضافه کردن دامنه‌های سفارشی
        custom = self.settings.get("custom_domains", [])
        all_domains.update(custom)

        # حذف دامنه‌های لیست سفید
        whitelist = set(self.settings.get("whitelist", []))
        all_domains -= whitelist

        self.blocked_domains = all_domains

        # ذخیره در فایل
        await self._write_hosts_file()
        await self._write_dnsmasq_config()

        self.settings["last_update"] = datetime.now().isoformat()
        self.settings["total_blocked"] = len(all_domains)
        await self.save_settings()

        logger.info(f"Updated blocklists: {len(all_domains)} domains blocked")
        return True

    async def _write_domains_file(self, path: str, header_lines: list, line_for_domain):
        """Shared writer for the two domain files (hosts + dnsmasq).

        Was two methods with the same makedirs / open / header /
        sorted-domains loop; only the per-domain line differed.
        """
        os.makedirs(os.path.dirname(path), exist_ok=True)
        async with aiofiles.open(path, 'w') as f:
            for header in header_lines:
                await f.write(header)
            for domain in sorted(self.blocked_domains):
                await f.write(line_for_domain(domain))

    async def _write_hosts_file(self):
        """نوشتن فایل hosts برای بلاک"""
        try:
            await self._write_domains_file(
                self.HOSTS_FILE,
                ["# OCServ Panel - Blocked Hosts\n",
                 f"# Updated: {datetime.now().isoformat()}\n",
                 f"# Total: {len(self.blocked_domains)} domains\n\n"],
                lambda domain: f"0.0.0.0 {domain}\n",
            )
            logger.info(f"Wrote {len(self.blocked_domains)} domains to hosts file")

        except Exception as e:
            logger.error(f"Error writing hosts file: {e}")

    async def _write_dnsmasq_config(self):
        """نوشتن کانفیگ dnsmasq برای بلاک DNS"""
        try:
            await self._write_domains_file(
                self.DNSMASQ_CONFIG,
                ["# OCServ Panel - DNS Blocklist\n",
                 f"# Updated: {datetime.now().isoformat()}\n\n"],
                lambda domain: f"address=/{domain}/\n",
            )

            # Reload dnsmasq if running (was os.system("systemctl reload
            # dnsmasq 2>/dev/null || true"); same effect — failures
            # tolerated, output silenced — via argv, no shell).
            subprocess.run(
                ["systemctl", "reload", "dnsmasq"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                check=False,
            )

            logger.info("Updated dnsmasq config")

        except Exception as e:
            logger.error(f"Error writing dnsmasq config: {e}")

    async def get_status(self) -> Dict:
        """دریافت وضعیت بلاک‌ها"""
        await self.load_settings()

        categories = {}
        for cat, info in self.BLOCKLIST_SOURCES.items():
            categories[cat] = {
                "name": info["name"],
                "description": info["description"],
                "enabled": self.settings.get(cat, False),
            }

        return {
            "categories": categories,
            "total_blocked": self.settings.get("total_blocked", 0),
            "custom_domains": self.settings.get("custom_domains", []),
            "whitelist": self.settings.get("whitelist", []),
            "last_update": self.settings.get("last_update"),
        }

    async def ensure_blocked_loaded(self) -> bool:
        """Load the in-memory blocklist from the on-disk hosts file
        when it is empty (e.g. right after a restart), without
        downloading anything.

        This is what a read-only search should call instead of
        update_blocklists(): a search must not trigger a multi-source
        download, and must not risk wiping the list when a source is
        unreachable. Returns True when the in-memory set is non-empty
        afterwards.
        """
        if self.blocked_domains:
            return True
        try:
            if not os.path.exists(self.HOSTS_FILE):
                return False
            domains = set()
            async with aiofiles.open(self.HOSTS_FILE, 'r') as f:
                content = await f.read()
            for line in content.split('\n'):
                domain = _parse_blocklist_line(line)
                if domain:
                    domains.add(domain)
            if not domains:
                return False
            self.blocked_domains = domains
            return True
        except Exception as e:
            logger.error(f"Error loading blocked domains from disk: {e}")
            return False

    async def search_blocked(self, query: str) -> List[str]:
        """جستجو در دامنه‌های بلاک شده"""
        if not self.blocked_domains:
            # Load from disk, not from a network rebuild: search is
            # read-only and must never download (or wipe) the list.
            await self.ensure_blocked_loaded()
        query = query.lower()
        results = [d for d in self.blocked_domains if query in d]
        return results[:100]  # حداکثر 100 نتیجه


# Singleton instance
blocking_service = BlockingService()
