"""
OCServ Panel - FastAPI Application
اپلیکیشن اصلی پنل مدیریت OCServ
"""

import os
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from jose import JWTError, jwt

from config import settings
from models.database import init_db, async_session
from models.admin import Admin
from services.traffic import traffic_service
from services.quota import quota_service
from services.system_monitor import monitor_service
from services.ocserv import ocserv_service
from services.xray_online import get_xray_online
from services.domain_scanner import DomainScanner
from api import (
    auth_router,
    users_router,
    settings_router,
    logs_router,
    dashboard_router,
    blocking_router,
    routes_router,
    groups_router,
    system_router,
    vless_router
)
from services.logging_service import setup_logging

# Configure logging with file rotation
setup_logging()
logger = logging.getLogger(__name__)


# Scheduler for background tasks
scheduler = AsyncIOScheduler()


async def traffic_update_task():
    """Task to update traffic periodically"""
    async with async_session() as session:
        await traffic_service.update_user_traffic(session)


async def quota_check_task():
    """Task to check quotas periodically"""
    await quota_service.check_quotas()


async def connection_limit_task():
    """Task to check per-user connection limits"""
    await quota_service.check_connection_limits()


async def vless_online_task():
    """
    به‌روزرسانی وضعیت آنلاین کاربران VLESS از access log خروی.

    وضعیت ocserv را خراب نمی‌کند: برای کاربری که همزمان از هر دو راه
    وصل است، current_connections = نشست‌های ocserv + اتصالات VLESS.
    کاربرانی که vless_enabled ندارند دست نمی‌خورند؛ کاربری که فقط از
    VLESS وصل است هم first_connection و expire_date اش مثل ocserv
    محاسبه می‌شود تا انقضای مبتنی بر اولین اتصال برای او هم کار کند.
    """
    try:
        online = await get_xray_online()

        ocserv_users = await ocserv_service.get_online_users()
        ocserv_counts = {}
        for conn in ocserv_users:
            username = conn.get("username")
            if username:
                ocserv_counts[username] = ocserv_counts.get(username, 0) + 1

        async with async_session() as session:
            from sqlalchemy import select
            from models.user import User

            result = await session.execute(
                select(User).where(User.vless_enabled == True)
            )
            users = result.scalars().all()
            now = datetime.utcnow()
            for user in users:
                v = online.get(user.username)
                vless_n = v.get("connections", 0) if v else 0
                total = ocserv_counts.get(user.username, 0) + vless_n
                user.current_connections = total
                user.is_online = total > 0
                if v:
                    user.last_connection = now
                    if not user.first_connection:
                        user.first_connection = now
                        if user.expire_days and user.expire_days > 0:
                            user.expire_date = now + timedelta(days=user.expire_days)
            await session.commit()
    except Exception as e:
        logger.error(f"Error updating VLESS online status: {e}")


async def system_monitor_task():
    """Task to collect system resources"""
    async with async_session() as session:
        await monitor_service.collect_metrics(session)

async def check_admin_setup():
    """Warn about a missing admin or a still-active legacy default password.

    The panel never creates an admin account on its own: if no admin
    exists, an admin must be created through install.sh (the official
    setup path). Generating a random password and printing it into a
    persistent log would risk leaking it, and a well-known default
    password must never be created or logged.

    If an account named "admin" still uses the legacy default password,
    a clear warning is logged (the password itself is never logged).
    The check uses verify_password() against the stored hash, never a
    plaintext comparison.
    """
    async with async_session() as session:
        from sqlalchemy import select
        result = await session.execute(select(Admin).limit(1))
        existing = result.scalar()
        if not existing:
            logger.warning(
                "No admin account exists. Create an admin via install.sh "
                "before using the panel."
            )
            return

        result = await session.execute(
            select(Admin).where(Admin.username == "admin")
        )
        admin_user = result.scalar_one_or_none()
        # Legacy default password: check-only value, used solely to detect
        # installs that never rotated it. Never logged, never used to
        # create an account.
        if admin_user is not None and admin_user.verify_password("admin"):
            logger.warning(
                "SECURITY WARNING: the 'admin' account is still using the "
                "legacy default password. Change it immediately."
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events"""
    # Startup
    logger.info("Starting OCServ Panel...")

    # Initialize database
    await init_db()
    logger.info("Database initialized")

    # Check admin setup (warn only, never auto-create an admin)
    await check_admin_setup()

    # Start Dynamic IP Domain Scanner
    scanner_task = asyncio.create_task(DomainScanner.start_background_loop())

    # Start scheduler
    scheduler.add_job(
        traffic_update_task,
        'interval',
        seconds=settings.TRAFFIC_CHECK_INTERVAL,
        id='traffic_update'
    )
    scheduler.add_job(
        quota_check_task,
        'interval',
        seconds=settings.QUOTA_CHECK_INTERVAL,
        id='quota_check'
    )
    scheduler.add_job(
        connection_limit_task,
        'interval',
        seconds=30,  # Check every 30 seconds
        id='connection_limit'
    )
    scheduler.add_job(
        vless_online_task,
        'interval',
        seconds=30,  # VLESS online status from the Xray access log
        id='vless_online'
    )
    scheduler.add_job(
        system_monitor_task,
        'interval',
        minutes=5,  # Collect metrics every 5 minutes
        id='system_monitor'
    )
    scheduler.start()
    logger.info("Scheduler started")

    yield

    # Shutdown
    scanner_task.cancel()
    scheduler.shutdown()
    logger.info("OCServ Panel stopped")


# Create FastAPI app
app = FastAPI(
    title="OCServ Panel",
    description="پنل مدیریت OCServ VPN",
    version="1.0.0",
    lifespan=lifespan
)

# CORS middleware - restricted to same origin only
# No external origins allowed for security
app.add_middleware(
    CORSMiddleware,
    allow_origins=[],  # No external origins
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Static files
static_path = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(static_path, exist_ok=True)
app.mount("/static", StaticFiles(directory=static_path), name="static")

# Templates
templates_path = os.path.join(os.path.dirname(__file__), "templates")
os.makedirs(templates_path, exist_ok=True)
templates = Jinja2Templates(directory=templates_path)

# Include routers
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(settings_router)
app.include_router(logs_router)
app.include_router(dashboard_router)
app.include_router(blocking_router)
app.include_router(routes_router)
app.include_router(groups_router)
app.include_router(system_router)
app.include_router(vless_router)


# ========== Server-side Auth Helper ==========
def _verify_token_from_cookie(request: Request) -> bool:
    """بررسی توکن JWT از کوکی یا هدر Authorization"""
    token = request.cookies.get("access_token")
    if not token:
        # Also check Authorization header (for API compatibility)
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
    if not token:
        return False
    try:
        jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        return True
    except (JWTError, Exception):
        return False


# ========== Frontend Routes ==========

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """صفحه اصلی - ریدایرکت به داشبورد"""
    return RedirectResponse(url="/dashboard")


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """صفحه ورود"""
    return templates.TemplateResponse("login.html", {"request": request})


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(request: Request):
    """صفحه داشبورد - نیاز به احراز هویت"""
    if not _verify_token_from_cookie(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse("dashboard.html", {"request": request})


@app.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    """صفحه مدیریت کاربران - نیاز به احراز هویت"""
    if not _verify_token_from_cookie(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse("users.html", {"request": request})


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    """صفحه تنظیمات - نیاز به احراز هویت"""
    if not _verify_token_from_cookie(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse("settings.html", {"request": request})


@app.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request):
    """صفحه لاگ‌ها - نیاز به احراز هویت"""
    if not _verify_token_from_cookie(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse("logs.html", {"request": request})


@app.get("/system-logs", response_class=HTMLResponse)
async def system_logs_page(request: Request):
    """صفحه لاگ سیستم - نیاز به احراز هویت"""
    if not _verify_token_from_cookie(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse("system_logs.html", {"request": request})


@app.get("/rules", response_class=HTMLResponse)
async def rules_page(request: Request):
    """صفحه قوانین و بلاک‌لیست - نیاز به احراز هویت"""
    if not _verify_token_from_cookie(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse("rules.html", {"request": request})


@app.get("/groups", response_class=HTMLResponse)
async def groups_page(request: Request):
    """صفحه گروه‌ها - نیاز به احراز هویت"""
    if not _verify_token_from_cookie(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse("groups.html", {"request": request})


@app.get("/c/{config_token}", response_class=HTMLResponse)
async def config_portal(request: Request, config_token: str):
    """
    پورتال عمومی کانفیگ کاربر — بدون لاگین، فقط با توکن غیرقابل حدس.

    Host-agnostic است: هم از panel.darbedarbot.ir/c/... و هم از
    assets.darbedarbot.ir/c/... (پروکسی nginx به همین uvicorn) سرو می‌شود.
    توکن ناشناخته 404 می‌دهد؛ هیچ اطلاعات دیگری از کاربر نمایش داده نمی‌شود.
    """
    from sqlalchemy import select

    from models.user import User
    from services import vless as vless_service

    async with async_session() as session:
        result = await session.execute(
            select(User).where(User.config_token == config_token)
        )
        user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="لینک یافت نشد")

    links = (
        vless_service.build_all_links(user.vless_uuid)
        if user.vless_enabled and user.vless_uuid else {}
    )
    qr = {
        egress: vless_service.make_qr_data_url(link)
        for egress, link in links.items()
    }
    return templates.TemplateResponse("portal.html", {
        "request": request,
        "username": user.username,
        "configured": vless_service.is_configured(),
        "links": links,
        "qr": qr,
        "labels": vless_service.EGRESS_LABELS_FA,
        "order": vless_service.EGRESS_ORDER,
    })


# ========== Health Check ==========

@app.get("/health")
async def health_check():
    """بررسی سلامت سرویس"""
    return {"status": "healthy", "version": settings.APP_VERSION}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app:app",
        host=settings.PANEL_HOST,
        port=settings.PANEL_PORT,
        reload=settings.DEBUG
    )

