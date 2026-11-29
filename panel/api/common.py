"""
Shared helpers for API routers.

Only patterns with at least three call sites live here, so a router
stays readable on its own and the shared rule has exactly one home.
Router-specific helpers stay in their own router module.
"""

from typing import List, Optional

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.admin import Admin
from models.group import UserGroup
from models.user import User

USER_NOT_FOUND = "کاربر یافت نشد"
GROUP_NOT_FOUND = "گروه یافت نشد"


async def get_user_or_404(
    db: AsyncSession, user_id: int, *, with_group: bool = False
) -> User:
    """Load a user by id or raise the standard 404.

    ``with_group=True`` eager-loads ``User.group`` (the same
    ``selectinload`` every caller used to repeat inline).
    """
    stmt = select(User).where(User.id == user_id)
    if with_group:
        stmt = stmt.options(selectinload(User.group))
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND
        )
    return user


async def get_group_or_404(db: AsyncSession, group_id: int) -> UserGroup:
    """Load a group by id or raise the standard 404."""
    result = await db.execute(
        select(UserGroup).where(UserGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=GROUP_NOT_FOUND
        )
    return group


def require_superadmin(admin: Admin, detail: str = "دسترسی غیرمجاز") -> None:
    """Raise 403 unless ``admin`` is a superadmin.

    The detail differs per caller (auth vs. system), so it is a
    parameter — the rule (who is superadmin) is central, the message
    stays exactly as each endpoint had it.
    """
    if not admin.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=detail
        )


def ensure_success(success: bool, detail: str) -> None:
    """Raise 500 unless a service call reported success."""
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=detail
        )


def normalize_domains(domains: Optional[List[str]]) -> List[str]:
    """Strip + lowercase a domain list, dropping blank entries.

    The same three-step normalisation was copy-pasted in groups.py
    (create, update, add-blocked-domains).
    """
    return [d.strip().lower() for d in (domains or []) if d.strip()]
