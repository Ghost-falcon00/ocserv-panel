"""
Groups API
API مدیریت گروه‌های کاربری
"""

from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import get_db
from models.admin import Admin
from models.group import UserGroup
from models.user import User
from api.auth import get_current_admin
from api.common import get_group_or_404, normalize_domains
from services.domain_scanner import DomainScanner
from services.firewall_service import FirewallService
from services.ocserv import ocserv_service

router = APIRouter(prefix="/api/groups", tags=["Groups"])


# ========== Schemas ==========

class GroupCreate(BaseModel):
    """ایجاد گروه"""
    name: str
    description: Optional[str] = None
    color: Optional[str] = "#6366f1"
    blocked_domains: Optional[List[str]] = []
    allowed_domains: Optional[List[str]] = []
    blocked_categories: Optional[List[str]] = []
    default_max_traffic: Optional[int] = 0
    default_expire_days: Optional[int] = 30
    default_max_connections: Optional[int] = 2
    default_reset_period_type: Optional[str] = "monthly"


class GroupUpdate(BaseModel):
    """ویرایش گروه"""
    name: Optional[str] = None
    description: Optional[str] = None
    color: Optional[str] = None
    blocked_domains: Optional[List[str]] = None
    allowed_domains: Optional[List[str]] = None
    blocked_categories: Optional[List[str]] = None
    default_max_traffic: Optional[int] = None
    default_expire_days: Optional[int] = None
    default_max_connections: Optional[int] = None
    default_reset_period_type: Optional[str] = None
    is_active: Optional[bool] = None


class GroupDomainAction(BaseModel):
    """اضافه/حذف دامنه"""
    domains: List[str]


class GroupAssignUsers(BaseModel):
    """انتساب کاربران به گروه"""
    user_ids: List[int]


# ========== Endpoints ==========

@router.get("")
async def list_groups(
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """لیست تمام گروه‌ها"""
    result = await db.execute(
        select(UserGroup).order_by(UserGroup.created_at.desc())
    )
    groups = result.scalars().all()

    return {
        "groups": [g.to_dict(include_counts=True) for g in groups],
        "total": len(groups)
    }


@router.get("/{group_id}")
async def get_group(
    group_id: int,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """دریافت اطلاعات یک گروه"""
    group = await get_group_or_404(db, group_id)

    # Get users in this group
    users_result = await db.execute(
        select(User).where(User.group_id == group_id)
    )
    users = users_result.scalars().all()

    return group.to_dict(users=[
        {
            "id": u.id,
            "username": u.username,
            "is_active": u.is_active,
            "is_online": u.is_online
        }
        for u in users
    ])


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_group(
    group_data: GroupCreate,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """ایجاد گروه جدید"""
    # Check duplicate name
    existing = await db.execute(
        select(UserGroup).where(UserGroup.name == group_data.name)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="گروهی با این نام وجود دارد"
        )

    # Normalize domains (lowercase, strip whitespace)
    blocked = normalize_domains(group_data.blocked_domains)
    allowed = normalize_domains(group_data.allowed_domains)
    categories = normalize_domains(group_data.blocked_categories)

    group = UserGroup(
        name=group_data.name,
        description=group_data.description,
        color=group_data.color or "#6366f1",
        blocked_domains=blocked,
        allowed_domains=allowed,
        blocked_categories=categories,
        default_max_traffic=group_data.default_max_traffic,
        default_expire_days=group_data.default_expire_days,
        default_max_connections=group_data.default_max_connections,
        default_reset_period_type=group_data.default_reset_period_type,
    )
    db.add(group)
    await db.commit()
    await db.refresh(group)

    # Apply domain blocks
    if blocked or categories:
        await FirewallService.sync_group(group.id, db)

    return {"message": "گروه ایجاد شد", "id": group.id}


@router.put("/{group_id}")
async def update_group(
    group_id: int,
    group_data: GroupUpdate,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """ویرایش گروه"""
    group = await get_group_or_404(db, group_id)

    # Update fields
    update_data = group_data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        if field in ("blocked_domains", "allowed_domains", "blocked_categories") and value is not None:
            value = normalize_domains(value)
        setattr(group, field, value)

    await db.commit()

    # Apply firewall rules dynamically
    if any(k in update_data for k in ("blocked_domains", "blocked_categories")):
        # We will write the firewall sync function next
        await FirewallService.sync_group(group.id, db)

    return {"message": "گروه ویرایش شد"}


@router.delete("/{group_id}")
async def delete_group(
    group_id: int,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """حذف گروه"""
    group = await get_group_or_404(db, group_id)

    # Remove group assignment from users
    users_result = await db.execute(
        select(User).where(User.group_id == group_id)
    )
    users = users_result.scalars().all()
    member_usernames = {user.username for user in users}
    for user in users:
        user.group_id = None

    # Tear down the group's firewall/DNS leftovers before the row is
    # gone. DomainScanner only ever iterates groups still in the DB, so
    # nothing would clean these up afterwards: the per-group dnsmasq
    # unit (Restart=always) would keep serving the deleted group's
    # config, and its ipset would never be flushed. setup_group_dns
    # with empty block lists only unlinks the conf/hosts files and
    # stops the unit, so it is reused here with the lists cleared in
    # memory (the row is deleted below, never saved).
    group.blocked_domains = []
    group.blocked_categories = []
    await FirewallService.setup_group_dns(group)

    await db.delete(group)
    await db.commit()

    # Online members: drop their FORWARD rules, then disconnect them so
    # a reconnect re-authenticates with no group rules at all.
    online_users = await FirewallService.get_online_users()
    for online in online_users:
        if online["username"] in member_usernames:
            if online.get("vpn_ip"):
                await FirewallService.remove_user_rules(online["vpn_ip"])
            await ocserv_service.disconnect_user(online["username"])

    # Flush the group's ipsets (v4 + v6). Nothing re-populates them
    # once the group is gone from the DB.
    await DomainScanner.sync_group_ipset(group_id, set())

    return {"message": "گروه حذف شد"}


@router.post("/{group_id}/assign")
async def assign_users(
    group_id: int,
    data: GroupAssignUsers,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """انتساب کاربران به گروه"""
    # Verify group exists
    group = await get_group_or_404(db, group_id)

    # Update users. The (username, is_online, previous group) of every
    # user whose group actually changes is captured before the commit
    # (ORM objects expire on commit).
    changed = []
    assigned = 0
    for user_id in data.user_ids:
        user_result = await db.execute(
            select(User).where(User.id == user_id)
        )
        user = user_result.scalar_one_or_none()
        if user:
            if user.group_id != group_id:
                changed.append((user.username, user.is_online, user.group_id))
            user.group_id = group_id
            assigned += 1

    await db.commit()

    # Apply firewall rules for the new group (and re-apply the previous
    # groups' rules for the members left behind), then disconnect the
    # moved online users so they re-authenticate under the new group's
    # rules — the same disconnect the user-update path does on a group
    # change. Without this a moved user keeps the old group's
    # iptables/DNS rules until their next reconnect.
    affected_groups = {group_id}
    for _username, _is_online, old_group_id in changed:
        if old_group_id is not None:
            affected_groups.add(old_group_id)
    for affected_id in affected_groups:
        await FirewallService.sync_group(affected_id, db)
    for username, is_online, _old_group_id in changed:
        if is_online:
            await ocserv_service.disconnect_user(username)

    return {"message": f"{assigned} کاربر به گروه {group.name} اضافه شدند"}


@router.post("/{group_id}/unassign")
async def unassign_users(
    group_id: int,
    data: GroupAssignUsers,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """حذف کاربران از گروه"""
    # Verify group exists (same as assign_users)
    await get_group_or_404(db, group_id)

    # (username, is_online) of every user actually removed, captured
    # before the commit (ORM objects expire on commit).
    changed = []
    for user_id in data.user_ids:
        user_result = await db.execute(
            select(User).where(User.id == user_id, User.group_id == group_id)
        )
        user = user_result.scalar_one_or_none()
        if user:
            changed.append((user.username, user.is_online))
            user.group_id = None

    await db.commit()

    # Re-apply the group's rules for the members left behind, then
    # disconnect the removed online users so they re-authenticate with
    # no group rules — the same disconnect the user-update path does
    # on a group change.
    await FirewallService.sync_group(group_id, db)
    for username, is_online in changed:
        if is_online:
            await ocserv_service.disconnect_user(username)

    return {"message": "کاربران از گروه خارج شدند"}


@router.post("/{group_id}/domains/block")
async def add_blocked_domains(
    group_id: int,
    data: GroupDomainAction,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """اضافه کردن دامنه به لیست بلاک شده"""
    group = await get_group_or_404(db, group_id)

    current = group.blocked_domains or []
    new_domains = normalize_domains(data.domains)
    # Avoid duplicates
    merged = list(set(current + new_domains))
    group.blocked_domains = merged
    await db.commit()

    await FirewallService.sync_group(group.id, db)
    return {"message": f"{len(new_domains)} دامنه بلاک شد", "total": len(merged)}


@router.delete("/{group_id}/domains/block")
async def remove_blocked_domains(
    group_id: int,
    data: GroupDomainAction,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """حذف دامنه از لیست بلاک شده"""
    group = await get_group_or_404(db, group_id)

    current = group.blocked_domains or []
    remove_set = {d.strip().lower() for d in data.domains}
    group.blocked_domains = [d for d in current if d not in remove_set]
    await db.commit()

    await FirewallService.sync_group(group.id, db)
    return {"message": "دامنه‌ها حذف شدند"}
