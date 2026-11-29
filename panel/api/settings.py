"""
Settings API
API تنظیمات OCServ
"""

import logging
from typing import Optional, List, Dict, Tuple

import aiofiles
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import get_db
from models.admin import Admin
from models.settings import SystemSettings, DEFAULT_SETTINGS
from services.ocserv import ocserv_service
from api.auth import get_current_admin

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/settings", tags=["Settings"])


# ========== Schemas ==========

class SettingItem(BaseModel):
    """یک تنظیم"""
    key: str
    value: str
    description: Optional[str] = None
    category: str = "general"


class SettingUpdate(BaseModel):
    """به‌روزرسانی تنظیم"""
    value: str


class SettingsList(BaseModel):
    """لیست تنظیمات"""
    settings: Dict[str, SettingItem]
    categories: List[str]


class ServerControlResponse(BaseModel):
    """پاسخ کنترل سرور"""
    success: bool
    message: str


# ========== Helpers ==========

def _item_from_default(key: str, data: dict) -> SettingItem:
    """Build a SettingItem from a DEFAULT_SETTINGS entry."""
    return SettingItem(
        key=key,
        value=data["value"],
        description=data["description"],
        category=data["category"]
    )


def _item_from_row(setting: SystemSettings) -> SettingItem:
    """Build a SettingItem from a SystemSettings DB row."""
    return SettingItem(
        key=setting.key,
        value=setting.value,
        description=setting.description,
        category=setting.category
    )


def _control_response(success: bool, ok_message: str, error_detail: str) -> ServerControlResponse:
    """The four server-control endpoints share this exact shape:
    success -> ServerControlResponse, failure -> 500."""
    if success:
        return ServerControlResponse(success=True, message=ok_message)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=error_detail
    )


def _replace_nth_config_line(lines: List[str], key: str, occurrence: int, value: str) -> Tuple[List[str], bool]:
    """Replace only the Nth line whose key token is ``key``.

    ocserv.conf repeats some keys (``dns`` appears four times in the
    installed config), and ``update_config`` rewrites EVERY matching
    line, so a setting that addresses one repeated line must go through
    here instead: only the ``occurrence``-th match (0-based) is
    replaced, every other line is kept byte-for-byte. Matching reuses
    ``ocserv_service._config_key_of``, so comment lines and keys that
    merely start with ``key`` never match. If the occurrence does not
    exist, the line is appended (same fallback as ``update_config``).

    Returns ``(new_lines, replaced)``; ``replaced`` is False only when
    the line was appended because the occurrence was missing.
    """
    count = 0
    replaced = False
    new_lines = []
    for line in lines:
        if ocserv_service._config_key_of(line) == key:
            if count == occurrence:
                new_lines.append(f"{key} = {value}\n")
                replaced = True
            else:
                new_lines.append(line)
            count += 1
        else:
            new_lines.append(line)
    if not replaced:
        new_lines.append(f"{key} = {value}\n")
    return new_lines, replaced


async def _update_config_occurrence(key: str, occurrence: int, value: str) -> bool:
    """Write ``value`` to only the Nth ``key`` line of ocserv.conf."""
    try:
        async with aiofiles.open(ocserv_service.config_file, 'r') as f:
            lines = await f.readlines()
        new_lines, _ = _replace_nth_config_line(lines, key, occurrence, value)
        async with aiofiles.open(ocserv_service.config_file, 'w') as f:
            await f.writelines(new_lines)
        return True
    except Exception as e:
        logger.error(f"Error updating config occurrence: {e}")
        return False


# ========== Endpoints ==========

@router.get("", response_model=SettingsList)
async def get_settings(
    category: Optional[str] = None,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    دریافت تنظیمات

    با توضیحات فارسی برای هر تنظیم
    """
    result = await db.execute(select(SystemSettings))
    db_settings = result.scalars().all()

    # Merge with defaults
    settings = {}
    categories = set()

    # Add defaults first
    for key, data in DEFAULT_SETTINGS.items():
        if category and data["category"] != category:
            continue
        settings[key] = _item_from_default(key, data)
        categories.add(data["category"])

    # Override with database values
    for setting in db_settings:
        if category and setting.category != category:
            continue
        settings[setting.key] = _item_from_row(setting)
        categories.add(setting.category)

    return {
        "settings": settings,
        "categories": sorted(list(categories))
    }


@router.get("/{key}", response_model=SettingItem)
async def get_setting(
    key: str,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """دریافت یک تنظیم خاص"""
    result = await db.execute(
        select(SystemSettings).where(SystemSettings.key == key)
    )
    setting = result.scalar_one_or_none()

    if setting:
        return _item_from_row(setting)

    # Check defaults
    if key in DEFAULT_SETTINGS:
        return _item_from_default(key, DEFAULT_SETTINGS[key])

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="تنظیم یافت نشد"
    )


@router.put("/{key}", response_model=SettingItem)
async def update_setting(
    key: str,
    setting_data: SettingUpdate,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    به‌روزرسانی تنظیم

    تنظیم در دیتابیس و فایل کانفیگ OCServ اعمال می‌شود
    """
    # Get or create setting in database
    result = await db.execute(
        select(SystemSettings).where(SystemSettings.key == key)
    )
    setting = result.scalar_one_or_none()

    default = DEFAULT_SETTINGS.get(key, {
        "description": "",
        "category": "general"
    })

    if setting:
        setting.value = setting_data.value
    else:
        setting = SystemSettings(
            key=key,
            value=setting_data.value,
            description=default.get("description", ""),
            category=default.get("category", "general")
        )
        db.add(setting)

    await db.commit()

    # Update OCServ config file using the correct config_key.
    # A setting with config_occurrence addresses one repeated line
    # (dns1/dns2 share the "dns" key): only that occurrence is
    # rewritten, the other dns lines are left untouched.
    config_key = default.get("config_key", key)
    if config_key:
        occurrence = default.get("config_occurrence")
        if occurrence is not None:
            success = await _update_config_occurrence(config_key, occurrence, setting_data.value)
        else:
            success = await ocserv_service.update_config(config_key, setting_data.value)
        if not success:
            # The DB row is saved, but the OCServ config file was NOT
            # updated: report the failure instead of returning success
            # with a stale config, so the caller can retry or fix the
            # config file instead of believing the setting applied.
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="تنظیم در دیتابیس ذخیره شد اما نوشتن در فایل کانفیگ OCServ ناموفق بود",
            )

    return _item_from_row(setting)


@router.post("/apply", response_model=ServerControlResponse)
async def apply_settings(
    current_admin: Admin = Depends(get_current_admin)
):
    """
    اعمال تنظیمات

    بارگذاری مجدد تنظیمات OCServ
    """
    success = await ocserv_service.reload_config()
    return _control_response(
        success,
        "تنظیمات با موفقیت اعمال شد",
        "خطا در اعمال تنظیمات"
    )


@router.post("/server/restart", response_model=ServerControlResponse)
async def restart_server(
    current_admin: Admin = Depends(get_current_admin)
):
    """راه‌اندازی مجدد OCServ"""
    success = await ocserv_service.restart_service()
    return _control_response(
        success,
        "سرور با موفقیت راه‌اندازی مجدد شد",
        "خطا در راه‌اندازی مجدد سرور"
    )


@router.post("/server/stop", response_model=ServerControlResponse)
async def stop_server(
    current_admin: Admin = Depends(get_current_admin)
):
    """توقف OCServ"""
    success = await ocserv_service.stop_service()
    return _control_response(
        success,
        "سرور متوقف شد",
        "خطا در توقف سرور"
    )


@router.post("/server/start", response_model=ServerControlResponse)
async def start_server(
    current_admin: Admin = Depends(get_current_admin)
):
    """شروع OCServ"""
    success = await ocserv_service.start_service()
    return _control_response(
        success,
        "سرور شروع به کار کرد",
        "خطا در شروع سرور"
    )


@router.get("/server/config")
async def get_ocserv_config(
    current_admin: Admin = Depends(get_current_admin)
):
    """دریافت تنظیمات فایل کانفیگ OCServ"""
    config = await ocserv_service.get_config()
    return {"config": config}

