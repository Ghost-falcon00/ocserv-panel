"""
Authentication API
API احراز هویت
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.database import get_db
from models.admin import Admin
from api.common import require_superadmin

router = APIRouter(prefix="/api/auth", tags=["Authentication"])

oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/api/auth/login", auto_error=False
)


# ========== Login Rate Limiting (in-memory) ==========
# Max 5 failed login attempts per IP within 15 minutes; after that the IP
# is locked out for 15 minutes. No new dependencies; state is per-process
# (it resets on restart, which is acceptable for this simple guard).
LOGIN_RATE_LIMIT_MAX_ATTEMPTS = 5
LOGIN_RATE_LIMIT_WINDOW = timedelta(minutes=15)
LOGIN_LOCKOUT_DURATION = timedelta(minutes=15)

# client IP -> {"failures": [datetime, ...], "locked_until": datetime | None}
_login_attempts: dict[str, dict] = {}


def _get_client_ip(request: Request) -> str:
    if request.client is not None:
        return request.client.host
    return "unknown"


def _check_login_rate_limit(request: Request) -> None:
    """Raise 429 if this IP is currently locked out from logging in."""
    ip = _get_client_ip(request)
    now = datetime.now(timezone.utc)
    state = _login_attempts.get(ip)
    if not state:
        return
    locked_until = state.get("locked_until")
    if locked_until is not None and now < locked_until:
        retry_after = int((locked_until - now).total_seconds())
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )


def _record_failed_login(request: Request) -> None:
    """Record a failed login; lock the IP out after too many failures.

    Raises 429 (with a Retry-After header) once the limit is hit, so the
    failed attempt that trips the limit already gets the lockout response.
    """
    ip = _get_client_ip(request)
    now = datetime.now(timezone.utc)
    state = _login_attempts.setdefault(ip, {"failures": [], "locked_until": None})
    window_start = now - LOGIN_RATE_LIMIT_WINDOW
    state["failures"] = [t for t in state["failures"] if t > window_start]
    state["failures"].append(now)
    if len(state["failures"]) >= LOGIN_RATE_LIMIT_MAX_ATTEMPTS:
        state["locked_until"] = now + LOGIN_LOCKOUT_DURATION
        state["failures"] = []
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Try again in 15 minutes.",
            headers={
                "Retry-After": str(int(LOGIN_LOCKOUT_DURATION.total_seconds()))
            },
        )


def _reset_login_attempts(request: Request) -> None:
    """Clear the failed-login counter for this IP after a successful login."""
    _login_attempts.pop(_get_client_ip(request), None)


# ========== Schemas ==========

class Token(BaseModel):
    access_token: str
    token_type: str
    expires_in: int


class AdminCreate(BaseModel):
    username: str
    # Same floor as install.sh (>= 12 chars); 72-byte cap because
    # passlib/bcrypt silently truncates longer passwords.
    password: str = Field(..., min_length=12, max_length=72)


class AdminResponse(BaseModel):
    id: int
    username: str
    is_active: bool
    is_superadmin: bool
    last_login: Optional[datetime]

    class Config:
        from_attributes = True


class ChangePasswordRequest(BaseModel):
    # Deliberately unvalidated: it is verified against the stored hash,
    # and a length rule here would lock out admins whose existing
    # password predates the >= 12 rule.
    current_password: str
    new_password: str = Field(..., min_length=12, max_length=72)


# ========== Helper Functions ==========
def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    """ایجاد توکن JWT"""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=15))
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded_jwt


async def get_current_admin(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db)
) -> Admin:
    """دریافت ادمین جاری از توکن"""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="توکن نامعتبر است",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # Token may come from the HttpOnly cookie (browser UI) or from the
    # Authorization: Bearer header (API clients). Cookie is the fallback
    # when no Bearer token is sent.
    if not token:
        token = request.cookies.get("access_token")
    if not token:
        raise credentials_exception

    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    result = await db.execute(
        select(Admin).where(Admin.username == username)
    )
    admin = result.scalar_one_or_none()

    if admin is None or not admin.is_active:
        raise credentials_exception

    return admin


# ========== Endpoints ==========

@router.post("/login", response_model=Token)
async def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    remember: bool = Form(False),
    db: AsyncSession = Depends(get_db)
):
    """
    ورود به پنل

    - **username**: نام کاربری
    - **password**: رمز عبور
    - **remember**: مرا به خاطر بسپار (توکن ۳۰ روزه به‌جای ۲۴ ساعته)
    """
    _check_login_rate_limit(request)

    result = await db.execute(
        select(Admin).where(Admin.username == form_data.username)
    )
    admin = result.scalar_one_or_none()

    if not admin or not admin.verify_password(form_data.password):
        _record_failed_login(request)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="نام کاربری یا رمز عبور اشتباه است",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not admin.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="حساب کاربری غیرفعال است"
        )

    # Successful login: clear this IP's failed-attempt counter.
    _reset_login_attempts(request)

    # Update last login
    admin.last_login = datetime.now()
    await db.commit()

    # Create token — "remember me" gets a 30-day token, otherwise 24 hours.
    expires_minutes = (
        settings.REMEMBER_ME_EXPIRE_MINUTES if remember
        else settings.ACCESS_TOKEN_EXPIRE_MINUTES
    )
    access_token_expires = timedelta(minutes=expires_minutes)
    access_token = create_access_token(
        data={"sub": admin.username},
        expires_delta=access_token_expires
    )

    response = {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": expires_minutes * 60
    }

    # Set cookie for server-side auth check on frontend pages
    json_response = JSONResponse(content=response)
    json_response.set_cookie(
        key="access_token",
        value=access_token,
        max_age=expires_minutes * 60,
        httponly=True,
        samesite="strict",
        # Only mark the cookie Secure on HTTPS. The panel may run over
        # plain HTTP, where a Secure cookie would never be sent back by
        # the browser and login would silently break.
        secure=(request.url.scheme == "https"),
    )
    return json_response


@router.post("/logout")
async def logout(request: Request):
    """
    خروج از پنل — پاک کردن کوکی توکن

    No token revocation exists in this codebase (a token stays valid
    until it expires), so this only clears the HttpOnly cookie
    server-side. The frontend logout() must call this endpoint: the
    cookie is HttpOnly, so JS cannot clear it itself.
    """
    response = JSONResponse(content={"message": "با موفقیت خارج شدید"})
    response.delete_cookie(
        key="access_token",
        path="/",
        httponly=True,
        samesite="strict",
        # Mirror login: the cookie is Secure only on HTTPS, and a
        # deletion Set-Cookie must carry the same Secure flag to
        # overwrite it.
        secure=(request.url.scheme == "https"),
    )
    return response


@router.get("/me", response_model=AdminResponse)
async def get_current_admin_info(
    current_admin: Admin = Depends(get_current_admin)
):
    """دریافت اطلاعات ادمین جاری"""
    return current_admin


@router.post("/change-password")
async def change_password(
    password_data: ChangePasswordRequest,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """تغییر رمز عبور ادمین"""
    if not current_admin.verify_password(password_data.current_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="رمز عبور فعلی اشتباه است"
        )

    current_admin.set_password(password_data.new_password)
    await db.commit()

    return {"message": "رمز عبور با موفقیت تغییر کرد"}


@router.post("/create-admin", response_model=AdminResponse)
async def create_admin(
    admin_data: AdminCreate,
    current_admin: Admin = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db)
):
    """ایجاد ادمین جدید (فقط سوپرادمین)"""
    require_superadmin(
        current_admin, detail="فقط سوپرادمین می‌تواند ادمین جدید بسازد"
    )

    # Check if username exists
    result = await db.execute(
        select(Admin).where(Admin.username == admin_data.username)
    )
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="این نام کاربری قبلاً استفاده شده"
        )

    new_admin = Admin(
        username=admin_data.username,
        password_hash=Admin.hash_password(admin_data.password)
    )
    db.add(new_admin)
    await db.commit()
    await db.refresh(new_admin)

    return new_admin
