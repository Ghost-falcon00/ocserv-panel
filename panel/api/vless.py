"""
VLESS API
API مدیریت VLESS کاربران (Xray) — فقط ادمین
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import get_db
from models.user import User
from api.auth import get_current_admin
from models.admin import Admin
from services import vless as vless_service

router = APIRouter(prefix="/api/users", tags=["VLESS"])

VALID_EGRESS = ("direct", "warp", "proton")


class VlessToggle(BaseModel):
    """فعال/غیرفعال کردن VLESS برای کاربر"""
    enabled: bool


async def _get_user_or_404(user_id: int, db: AsyncSession) -> User:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="کاربر یافت نشد"
        )
    return user


def _portal_url(request: Request, user: User) -> str | None:
    """لینک عمومی پورتال کاربر (host-agnostic — از همان هاستی که پنل روی آن است)."""
    if not user.config_token:
        return None
    return str(request.base_url).rstrip("/") + f"/c/{user.config_token}"


def _vless_payload(request: Request, user: User, sync: dict | None = None) -> dict:
    """پاسخ استاندارد وضعیت VLESS یک کاربر."""
    links = (
        vless_service.build_all_links(user.vless_uuid)
        if user.vless_uuid else {}
    )
    payload = {
        "user_id": user.id,
        "username": user.username,
        "vless_enabled": bool(user.vless_enabled),
        "vless_uuid": user.vless_uuid,
        "config_token": user.config_token,
        "portal_url": _portal_url(request, user),
        "configured": vless_service.is_configured(),
        "links": links,
        # QR data URLs ride along so POST responses (toggle/regenerate)
        # render the same section as GET without an extra round-trip.
        "qr": {
            egress: vless_service.make_qr_data_url(link)
            for egress, link in links.items()
        },
    }
    if sync is not None:
        payload["vless_sync"] = sync
    return payload


async def _sync_xray() -> dict:
    """اجرای همگام‌سازی Xray و برگرداندن وضعیت آن برای پاسخ API."""
    ok, message = await vless_service.run_xray_sync()
    return {"ok": ok, "message": message}


@router.get("/{user_id}/vless")
async def get_user_vless(
    user_id: int,
    request: Request,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """دریافت لینک‌های VLESS کاربر (هر سه خروجی + لینک پورتال + QR)."""
    user = await _get_user_or_404(user_id, db)
    return _vless_payload(request, user)


@router.post("/{user_id}/vless")
async def set_user_vless(
    user_id: int,
    toggle: VlessToggle,
    request: Request,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """
    فعال/غیرفعال کردن VLESS برای کاربر.

    فعال‌سازی: اگر UUID نداشت ساخته می‌شود (+ توکن پورتال اگر نداشت)،
    بعد Xray همگام می‌شود. غیرفعال‌سازی: کاربر از Xray حذف می‌شود
    (UUID در دیتابیس می‌ماند تا فعال‌سازی دوباره فوری باشد).
    """
    user = await _get_user_or_404(user_id, db)
    changed = False

    if toggle.enabled:
        if not user.vless_uuid:
            user.vless_uuid = vless_service.generate_uuid()
            changed = True
        if not user.config_token:
            user.config_token = vless_service.generate_config_token()
            changed = True
        if not user.vless_enabled:
            user.vless_enabled = True
            changed = True
    else:
        if user.vless_enabled:
            user.vless_enabled = False
            changed = True

    if not changed:
        return _vless_payload(request, user)

    await db.commit()
    await db.refresh(user)
    sync = await _sync_xray()
    return _vless_payload(request, user, sync=sync)


@router.post("/{user_id}/vless/regenerate")
async def regenerate_user_vless(
    user_id: int,
    request: Request,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """ساخت UUID تازه برای کاربر VLESS (+ همگام‌سازی Xray)."""
    user = await _get_user_or_404(user_id, db)
    user.vless_uuid = vless_service.generate_uuid()
    if not user.config_token:
        user.config_token = vless_service.generate_config_token()
    await db.commit()
    await db.refresh(user)
    sync = await _sync_xray()
    return _vless_payload(request, user, sync=sync)


@router.post("/{user_id}/vless/regenerate-token")
async def regenerate_user_token(
    user_id: int,
    request: Request,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """ساخت توکن تازه برای لینک عمومی پورتال کاربر (لینک قبلی باطل می‌شود)."""
    user = await _get_user_or_404(user_id, db)
    user.config_token = vless_service.generate_config_token()
    await db.commit()
    await db.refresh(user)
    return _vless_payload(request, user)


@router.get("/{user_id}/vless-qr")
async def get_user_vless_qr(
    user_id: int,
    egress: str = Query("direct", description="خروجی: direct / warp / proton"),
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """QR کد PNG لینک VLESS یک خروجی مشخص."""
    if egress not in VALID_EGRESS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="خروجی نامعتبر است (direct / warp / proton)"
        )
    user = await _get_user_or_404(user_id, db)
    if not user.vless_uuid:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="کاربر VLESS ندارد"
        )
    link = vless_service.build_vless_link(user.vless_uuid, egress)
    if not link:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="VLESS پیکربندی نشده است"
        )
    png = vless_service.make_qr_png(link)
    return Response(content=png, media_type="image/png")
