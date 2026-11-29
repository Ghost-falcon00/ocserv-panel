"""
OCServ Service
سرویس ارتباط با OCServ - کنترل سرور و کاربران
"""

import asyncio
import logging
import re
from typing import Any, Dict, List

import aiofiles

from config import settings

logger = logging.getLogger(__name__)


class OCServService:
    """
    سرویس ارتباط با OCServ
    کنترل سرور، مدیریت کاربران، و دریافت آمار

    Every external command goes through :meth:`_run_command`; every
    boolean-returning command goes through :meth:`_run_ok`. No method
    builds its own subprocess call or its own try/except/log boilerplate.
    Binary paths are read from ``settings`` on each access (not snapshotted
    in ``__init__``), so an env/.env override actually takes effect.
    """

    @property
    def occtl(self) -> str:
        return settings.OCCTL_PATH

    @property
    def ocpasswd(self) -> str:
        return settings.OCPASSWD_PATH

    @property
    def passwd_file(self) -> str:
        return settings.OCSERV_PASSWD_PATH

    @property
    def config_file(self) -> str:
        return settings.OCSERV_CONFIG_PATH

    @property
    def systemctl(self) -> str:
        return settings.SYSTEMCTL_PATH

    async def _run_command(
        self, cmd: List[str], stdin_data: bytes | None = None
    ) -> tuple[int, str, str]:
        """اجرای دستور و برگرداندن نتیجه"""
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await process.communicate(input=stdin_data)
            return (
                process.returncode,
                stdout.decode('utf-8', errors='ignore'),
                stderr.decode('utf-8', errors='ignore')
            )
        except Exception as e:
            logger.error(f"Command execution failed: {e}")
            return (-1, "", str(e))

    async def _run_ok(self, cmd: List[str], action: str, target: str = "") -> bool:
        """Run a command whose only result is success/failure.

        ``action``/``target`` exist only for the log line, e.g.
        ``_run_ok(cmd, "locking user", username)``. Callers no longer
        repeat the try/except + ``returncode == 0`` pattern.
        """
        try:
            returncode, _, stderr = await self._run_command(cmd)
            if returncode == 0:
                return True
            logger.error(f"Failed {action} {target}: {stderr}".rstrip())
            return False
        except Exception as e:
            logger.error(f"Error {action} {target}: {e}")
            return False

    # ========== مدیریت کاربران ==========

    async def add_user(self, username: str, password: str) -> bool:
        """
        افزودن کاربر جدید به OCServ
        از ocpasswd برای مدیریت فایل رمز عبور استفاده می‌کند
        """
        # -c flag is always required to specify password file path
        cmd = [self.ocpasswd, "-c", self.passwd_file, username]
        # Use stdin to pass password (more reliable than echo)
        password_input = f"{password}\n{password}\n".encode()
        try:
            returncode, _, stderr = await self._run_command(cmd, stdin_data=password_input)
            if returncode == 0:
                logger.info(f"User {username} added successfully")
                return True
            logger.error(f"Failed to add user {username}: {stderr}")
            return False
        except Exception as e:
            logger.error(f"Error adding user {username}: {e}")
            return False

    async def delete_user(self, username: str) -> bool:
        """حذف کاربر از OCServ"""
        # -c flag is required to specify password file path
        ok = await self._run_ok(
            [self.ocpasswd, "-c", self.passwd_file, "-d", username],
            "deleting user", username,
        )
        if ok:
            logger.info(f"User {username} deleted successfully")
        return ok

    async def update_password(self, username: str, new_password: str) -> bool:
        """تغییر رمز عبور کاربر

        ocpasswd updates an existing entry in place, so changing a
        password is the same command as adding the user — no delete
        first. (The old delete-then-add stranded the user with no
        ocserv account at all when the re-add failed.)
        """
        return await self.add_user(username, new_password)

    async def lock_user(self, username: str) -> bool:
        """قفل کردن کاربر (غیرفعال کردن)"""
        return await self._run_ok(
            [self.ocpasswd, "-c", self.passwd_file, "-l", username],
            "locking user", username,
        )

    async def unlock_user(self, username: str) -> bool:
        """باز کردن قفل کاربر (فعال کردن)"""
        return await self._run_ok(
            [self.ocpasswd, "-c", self.passwd_file, "-u", username],
            "unlocking user", username,
        )

    # ========== کاربران آنلاین ==========

    async def get_online_users(self) -> List[Dict[str, Any]]:
        """
        دریافت لیست کاربران آنلاین
        پارس کردن خروجی occtl show users
        """
        try:
            returncode, stdout, _ = await self._run_command(
                [self.occtl, "show", "users"]
            )

            if returncode != 0:
                return []

            users = []
            lines = stdout.strip().split('\n')

            # Skip header line
            for line in lines[1:]:
                if not line.strip():
                    continue

                parts = line.split()
                if len(parts) >= 7:
                    user = {
                        "id": int(parts[0]) if parts[0].isdigit() else 0,
                        "username": parts[1],
                        "vpn_ip": parts[2],
                        "client_ip": parts[3],
                        "connected_at": parts[4] + " " + parts[5] if len(parts) > 5 else parts[4],
                        "user_agent": " ".join(parts[6:]) if len(parts) > 6 else "",
                        "rx": 0,  # Will be updated by traffic stats
                        "tx": 0
                    }
                    users.append(user)

            return users
        except Exception as e:
            logger.error(f"Error getting online users: {e}")
            return []

    async def disconnect_user(self, username: str) -> bool:
        """قطع اتصال کاربر"""
        return await self._run_ok(
            [self.occtl, "disconnect", "user", username],
            "disconnecting user", username,
        )

    async def disconnect_by_id(self, session_id: int) -> bool:
        """قطع اتصال با شناسه نشست"""
        return await self._run_ok(
            [self.occtl, "disconnect", "id", str(session_id)],
            "disconnecting session", str(session_id),
        )

    # ========== آمار و وضعیت ==========

    async def get_status(self) -> Dict[str, Any]:
        """دریافت وضعیت سرور"""
        try:
            returncode, stdout, _ = await self._run_command(
                [self.occtl, "show", "status"]
            )

            if returncode != 0:
                return {"status": "error", "online": False}

            status = {
                "status": "running",
                "online": True,
                "raw": stdout
            }

            # Parse status output
            for line in stdout.split('\n'):
                if ':' in line:
                    key, value = line.split(':', 1)
                    key = key.strip().lower().replace(' ', '_')
                    status[key] = value.strip()

            return status
        except Exception as e:
            logger.error(f"Error getting status: {e}")
            return {"status": "error", "online": False, "error": str(e)}

    async def get_user_traffic(self, username: str) -> Dict[str, int] | None:
        """دریافت ترافیک یک کاربر خاص

        Returns None when the occtl read fails (non-zero exit or
        exception) instead of {"rx": 0, "tx": 0}: a zero snapshot is
        indistinguishable from a real one, and the traffic service
        would overwrite its last snapshot with zeros and then count
        the whole session's traffic a second time on the next
        successful cycle. Callers must treat None as "skip this
        cycle". A user with genuinely no traffic still returns
        {"rx": 0, "tx": 0} (occtl succeeds, no RX: line).
        """
        try:
            returncode, stdout, _ = await self._run_command(
                [self.occtl, "show", "user", username]
            )

            if returncode != 0:
                return None

            rx, tx = 0, 0

            # Format: "        RX: 57634326 (57.6 MB)   TX: 4155174941 (4.2 GB)"
            # Must match line that STARTS with RX: (after whitespace), not "Average bandwidth RX:"
            # `occtl show user` prints one block (with its own RX:/TX:
            # line) per session and max-same-clients is 4, so sum
            # across ALL RX: lines instead of stopping at the first.
            for line in stdout.split('\n'):
                line = line.strip()

                # Match line that starts with "RX:" (the main traffic line)
                # This line has format: "RX: 12345 (12.3 KB)   TX: 67890 (67.8 KB)"
                if line.startswith('RX:'):
                    # Extract RX value
                    rx_match = re.search(r'^RX:\s*(\d+)', line)
                    if rx_match:
                        rx += int(rx_match.group(1))

                    # Extract TX value from same line
                    tx_match = re.search(r'TX:\s*(\d+)', line)
                    if tx_match:
                        tx += int(tx_match.group(1))

            logger.debug(f"Traffic for {username}: RX={rx}, TX={tx}")
            return {"rx": rx, "tx": tx}
        except Exception as e:
            logger.error(f"Error getting traffic for {username}: {e}")
            return None

    # ========== مدیریت سرور ==========

    async def reload_config(self) -> bool:
        """بارگذاری مجدد تنظیمات"""
        return await self._run_ok(
            [self.occtl, "reload"], "reloading config",
        )

    async def restart_service(self) -> bool:
        """راه‌اندازی مجدد سرویس"""
        return await self._run_ok(
            [self.systemctl, "restart", "ocserv"], "restarting service",
        )

    async def stop_service(self) -> bool:
        """توقف سرویس"""
        return await self._run_ok(
            [self.systemctl, "stop", "ocserv"], "stopping service",
        )

    async def start_service(self) -> bool:
        """شروع سرویس"""
        return await self._run_ok(
            [self.systemctl, "start", "ocserv"], "starting service",
        )

    # ========== تنظیمات ==========

    @staticmethod
    def _config_key_of(line: str) -> str | None:
        """Key token of one ocserv.conf line, or None.

        The key is the first token — up to the first space, tab or
        ``=`` — and it only counts when a separator follows, so a key
        only ever matches its own line: ``max-clients`` never matches
        ``max-clients-per-user``, and comment/blank lines never match.
        (The old ``startswith(key + ' ') or startswith(key + '=')``
        check also silently missed tab-separated lines like
        ``max-clients\\t= 100``, leaving a stale value behind.) A bare
        flag directive with no separator (e.g. ``predictable-ips``)
        has no key here, exactly as before.
        """
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            return None
        for i, ch in enumerate(stripped):
            if ch in " \t=":
                return stripped[:i]
        return None

    async def get_config(self) -> Dict[str, str]:
        """خواندن تنظیمات OCServ - ساپورت هر دو فرمت key=value و key = value"""
        config = {}
        try:
            async with aiofiles.open(self.config_file, 'r') as f:
                async for line in f:
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    # OCServ uses 'key = value' format (with spaces)
                    if '=' in line:
                        key, value = line.split('=', 1)
                        config[key.strip()] = value.strip()
                    elif ' ' in line:
                        # Some settings use space without = (rare)
                        parts = line.split(None, 1)
                        if len(parts) == 2:
                            config[parts[0].strip()] = parts[1].strip()
        except Exception as e:
            logger.error(f"Error reading config: {e}")
        return config

    async def update_config(self, key: str, value: str) -> bool:
        """به‌روزرسانی یک تنظیم در فایل کانفیگ"""
        try:
            async with aiofiles.open(self.config_file, 'r') as f:
                lines = await f.readlines()

            updated = False
            new_lines = []

            for line in lines:
                if self._config_key_of(line) == key:
                    new_lines.append(f"{key} = {value}\n")
                    updated = True
                else:
                    new_lines.append(line)

            if not updated:
                new_lines.append(f"{key} = {value}\n")

            async with aiofiles.open(self.config_file, 'w') as f:
                await f.writelines(new_lines)

            return True
        except Exception as e:
            logger.error(f"Error updating config: {e}")
            return False


# Singleton instance
ocserv_service = OCServService()
