"""
Logging Service
سرویس لاگ‌گیری مرکزی
"""

import logging
import subprocess
from pathlib import Path
from config import settings
from services._common import rotating_file_handler, MAX_LOG_BYTES as MAX_BYTES, LOG_BACKUP_COUNT as BACKUP_COUNT

# Log directory - use the correct path from settings
LOG_DIR = settings.log_dir
LOG_DIR.mkdir(parents=True, exist_ok=True)

# Log message formats (unchanged).
_PANEL_FORMAT = "[%(asctime)s] %(levelname)s - %(name)s - %(message)s"
_SIMPLE_FORMAT = "[%(asctime)s] %(message)s"

# setup_logging() is idempotent now (see below); the handler it built
# is kept so repeat calls return the same object.
_panel_handler = None
_logging_configured = False


def setup_logging():
    """تنظیم لاگ‌گیری برای کل سیستم

    BUG FIX (see MANIFEST.md): this used to attach a fresh set of
    handlers on every call, so a second call (e.g. a reload) doubled
    every log line. It now configures once and returns the same panel
    handler on repeat calls. The handlers themselves — files,
    formats, rotation (10 MiB / 3 backups, via services._common) and
    the logger names they attach to — are unchanged.
    """
    global _panel_handler, _logging_configured
    if _logging_configured:
        return _panel_handler

    # Panel log
    panel_handler = rotating_file_handler(
        LOG_DIR / "panel.log", _PANEL_FORMAT,
        max_bytes=MAX_BYTES, backup_count=BACKUP_COUNT,
    )

    # Traffic log
    traffic_handler = rotating_file_handler(
        LOG_DIR / "traffic.log", _SIMPLE_FORMAT,
        max_bytes=MAX_BYTES, backup_count=BACKUP_COUNT,
    )

    # Connection log
    connection_handler = rotating_file_handler(
        LOG_DIR / "connections.log", _SIMPLE_FORMAT,
        max_bytes=MAX_BYTES, backup_count=BACKUP_COUNT,
    )

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(panel_handler)

    # Configure specific loggers
    # NOTE (audit finding, left as-is): the traffic handler attaches
    # to logger "services.traffic", but services/traffic.py writes its
    # traffic lines via a separate "traffic_file" logger with its own
    # handler (see services/_common.file_logger). Likewise the
    # connection handler attaches to "connections" while traffic.py
    # writes via "connections_file". The files and contents are the
    # same either way; renaming loggers would change which logger
    # receives what, so the names are deliberately untouched.
    logging.getLogger("services.traffic").addHandler(traffic_handler)
    logging.getLogger("services.quota").addHandler(panel_handler)
    logging.getLogger("connections").addHandler(connection_handler)

    # Reduce noise from external libraries
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    _panel_handler = panel_handler
    _logging_configured = True
    return panel_handler


class LogReader:
    """خواندن لاگ‌ها"""

    @staticmethod
    def read_panel_logs(lines: int = 100) -> list:
        """خواندن لاگ پنل"""
        return LogReader._read_log_file(LOG_DIR / "panel.log", lines)

    @staticmethod
    def read_traffic_logs(lines: int = 100) -> list:
        """خواندن لاگ ترافیک"""
        return LogReader._read_log_file(LOG_DIR / "traffic.log", lines)

    @staticmethod
    def read_connection_logs(lines: int = 100) -> list:
        """خواندن لاگ اتصالات"""
        return LogReader._read_log_file(LOG_DIR / "connections.log", lines)

    @staticmethod
    def read_ocserv_logs(lines: int = 100) -> list:
        """خواندن لاگ OCServ از journalctl"""
        try:
            # Use full path to journalctl
            result = subprocess.run(
                ["/usr/bin/journalctl", "-u", "ocserv", "-n", str(lines), "--no-pager", "-o", "short"],
                capture_output=True,
                text=True,
                timeout=5
            )
            if result.stdout:
                return result.stdout.strip().split("\n")
            elif result.stderr:
                return [f"journalctl stderr: {result.stderr}"]
            return ["هیچ لاگی یافت نشد"]
        except FileNotFoundError:
            # Try reading from syslog instead
            try:
                result = subprocess.run(
                    ["grep", "ocserv", "/var/log/syslog"],
                    capture_output=True,
                    text=True,
                    timeout=5
                )
                if result.stdout:
                    lines_list = result.stdout.strip().split("\n")
                    return lines_list[-lines:]
            except Exception:
                pass
            return ["journalctl در دسترس نیست - لاگ OCServ قابل خواندن نیست"]
        except Exception as e:
            return [f"Error reading OCServ logs: {e}"]

    @staticmethod
    def _read_log_file(file_path: Path, lines: int) -> list:
        """خواندن آخرین خطوط از فایل لاگ"""
        try:
            if not file_path.exists():
                return []

            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                # Read last N lines efficiently
                all_lines = f.readlines()
                return [line.strip() for line in all_lines[-lines:]]
        except Exception as e:
            return [f"Error reading log: {e}"]

    @staticmethod
    def get_log_stats() -> dict:
        """آمار فایل‌های لاگ"""
        stats = {}
        for log_file in LOG_DIR.glob("*.log*"):
            size = log_file.stat().st_size
            stats[log_file.name] = {
                "size": size,
                "size_mb": round(size / (1024 * 1024), 2)
            }
        return stats


# Initialize log reader
log_reader = LogReader()
