"""
OCServ Panel Configuration
تنظیمات پنل مدیریت OCServ

Single source of truth for every path the panel uses — and for the
OCServ protocol ports. No other panel module may hardcode a filesystem
path that is defined here, or an OCServ port: services read them from
``settings``, and the standalone scripts under ``scripts/`` self-locate
from ``__file__`` (see ``scripts/panel_hook.py``).
"""

import os
import secrets
import shutil
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# This file lives in <panel-root>/panel/, so the panel root is the
# parent directory — computed from __file__, never a literal path.
# A fresh checkout, the default install path, a home-directory install
# and any other install location all self-locate this way.
BASE_DIR = Path(__file__).resolve().parent
PANEL_ROOT = BASE_DIR.parent


def _default_panel_path() -> str:
    """Default panel root: the directory containing this ``panel/`` dir."""
    return str(PANEL_ROOT)


def _which(name: str, fallback: str) -> str:
    """Absolute path of a system binary (``shutil.which`` or fallback).

    Resolving once, here, replaces the per-module ``shutil.which(...) or
    "<literal>"`` copies that used to live in firewall_service.py,
    quota.py and ocserv.py.
    """
    return shutil.which(name) or fallback


def _ensure_secret_key() -> str:
    """
    SECRET_KEY را از .env می‌خواند.
    اگر وجود نداشت، یکبار تولید و در .env ذخیره می‌کند.
    اینطوری بعد از restart، توکن‌های قبلی معتبر می‌مونن.
    """
    env_path = BASE_DIR / ".env"

    if env_path.exists():
        # .env holds secrets: make sure only the owner can read it.
        # Failure to tighten permissions must not break normal startup.
        try:
            os.chmod(env_path, 0o600)
        except Exception:
            pass
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped.startswith("SECRET_KEY="):
                    value = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                    if value:
                        return value
        except Exception:
            pass

    # Generate new key and persist to .env
    key = secrets.token_urlsafe(32)
    try:
        env_path.parent.mkdir(parents=True, exist_ok=True)
        with open(env_path, "a", encoding="utf-8") as f:
            f.write(f"\nSECRET_KEY={key}\n")
        # Restrict the newly written .env to the owner only.
        try:
            os.chmod(env_path, 0o600)
        except Exception:
            pass
    except Exception:
        pass  # In worst case, will generate a new key next restart

    return key


class Settings(BaseSettings):
    # Application
    APP_NAME: str = "OCServ Panel"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False

    # Paths - computed default (self-locating); overridable via env.
    DATABASE_PATH: str = str(BASE_DIR / "data" / "panel.db")

    # Security - persistent across restarts
    SECRET_KEY: str = Field(default_factory=_ensure_secret_key)
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24 hours
    REMEMBER_ME_EXPIRE_MINUTES: int = 60 * 24 * 30  # 30 days

    # OCServ paths
    OCSERV_CONFIG_PATH: str = "/etc/ocserv/ocserv.conf"
    OCSERV_PASSWD_PATH: str = "/etc/ocserv/ocpasswd"
    OCCTL_PATH: str = Field(default_factory=lambda: _which("occtl", "/usr/bin/occtl"))
    OCPASSWD_PATH: str = Field(default_factory=lambda: _which("ocpasswd", "/usr/bin/ocpasswd"))

    # OCServ protocol ports — THE single source of truth for the
    # ocserv TCP/UDP listener ports (live server: both 4443).
    # Every ocserv-port use reads these: quota.py's block ports and
    # the settings catalogue defaults in models/settings.py.
    # Never spell out an ocserv port as a literal elsewhere.
    # (The web/HTTPS port 443 is a different port — nginx terminates
    # TLS on 443; it is NOT this setting.)
    OCSERV_TCP_PORT: int = 4443
    OCSERV_UDP_PORT: int = 4443

    # System binaries used by the services (resolved once, here).
    SYSTEMCTL_PATH: str = Field(default_factory=lambda: _which("systemctl", "/bin/systemctl"))
    IPTABLES_PATH: str = Field(default_factory=lambda: _which("iptables", "/sbin/iptables"))
    IPSET_PATH: str = Field(default_factory=lambda: _which("ipset", "/sbin/ipset"))
    SS_PATH: str = Field(default_factory=lambda: _which("ss", "/usr/bin/ss"))

    # Panel settings
    PANEL_PORT: int = 8443
    PANEL_HOST: str = "0.0.0.0"
    # THE one panel-root setting. Default self-locates from __file__;
    # env PANEL_PATH (e.g. in panel/.env on the host) overrides it.
    # Nothing else in the panel may spell out the install directory.
    PANEL_PATH: str = Field(default_factory=_default_panel_path)

    # Blocked-IP file shared by the quota service (writer) and the
    # ocserv connect hook (reader). Defined ONCE, here: quota.py's
    # ``BLOCKED_FILE`` and check_blocked.sh's ``BLOCKED_FILE`` were
    # two more copies of this same literal. (quota.py is outside
    # Area 1; it should import this instead of its own literal.)
    BLOCKED_IPS_FILE: str = "/etc/ocserv/blocked_ips.txt"

    # Per-group DNS (firewall_service): one directory, one port base.
    OCSERV_DNS_DIR: str = "/etc/ocserv/dns"
    DNSMASQ_BASE_PORT: int = 53000

    # Domain and Admin (set by installer)
    DOMAIN: str = ""
    ADMIN_USER: str = ""

    # Traffic monitoring interval (seconds) - shorter for real-time accuracy
    TRAFFIC_CHECK_INTERVAL: int = 10  # Check traffic every 10 seconds
    QUOTA_CHECK_INTERVAL: int = 10    # Check quotas every 10 seconds

    model_config = SettingsConfigDict(
        # Absolute path: the old relative ".env" only worked when the
        # process happened to start with CWD == panel/.
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore"  # Ignore extra fields in .env
    )

    @property
    def base_dir(self) -> Path:
        return BASE_DIR

    @property
    def panel_path(self) -> Path:
        return Path(self.PANEL_PATH)

    @property
    def database_path(self) -> Path:
        return Path(self.DATABASE_PATH)

    @property
    def blocked_ips_file(self) -> Path:
        return Path(self.BLOCKED_IPS_FILE)

    @property
    def ocserv_dns_dir(self) -> Path:
        return Path(self.OCSERV_DNS_DIR)

    @property
    def log_dir(self) -> Path:
        """مسیر صحیح دایرکتوری لاگ‌ها"""
        return BASE_DIR / "logs"


settings = Settings()
