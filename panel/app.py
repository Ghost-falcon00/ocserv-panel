"""
Ghost Panel - FastAPI Application
اپلیکیشن اصلی پنل مدیریت VPN
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jose import JWTError, jwt
from sqlalchemy import select

from api import (
    auth_router,
    blocking_router,
    dashboard_router,
    groups_router,
    logs_router,
    routes_router,
    settings_router,
    system_router,
    users_router,
    vless_router
)
from config import settings
from models.admin import Admin
from models.database import async_session, init_db
from models.user import User
from services import vless as vless_service
from services.domain_scanner import DomainScanner
from services.logging_service import setup_logging
from services.ocserv import ocserv_service
from services.quota import quota_service
from services.system_monitor import monitor_service
from services.traffic import traffic_service
from services.xray_online import get_xray_online
from services.xray_stats import vless_traffic_accumulator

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

    همین تسک ترافیک VLESS را هم انباشت می‌کند: دلتای شمارنده‌های تجمعی
    stats API خروی به used_traffic و ردیف روزانه ConnectionLog اضافه
    می‌شود تا /stats و /traffic-chart برای VLESS واقعی شوند
    (services/xray_stats.py). انباشت هرگز exception بالا نمی‌آورد، پس
    خرابی stats وضعیت آنلاین را خراب نمی‌کند.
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
            # VLESS traffic: accumulate the stats-API deltas into
            # used_traffic + today's ConnectionLog row (never raises).
            await vless_traffic_accumulator.accumulate(session, online)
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


# (job, trigger kwargs, id) — one table instead of five near-identical
# scheduler.add_job(...) blocks in lifespan().
_SCHEDULED_JOBS = [
    (traffic_update_task, {"seconds": settings.TRAFFIC_CHECK_INTERVAL}, "traffic_update"),
    (quota_check_task, {"seconds": settings.QUOTA_CHECK_INTERVAL}, "quota_check"),
    (connection_limit_task, {"seconds": 30}, "connection_limit"),  # Check every 30 seconds
    (vless_online_task, {"seconds": 30}, "vless_online"),  # VLESS online status from the Xray access log
    (system_monitor_task, {"minutes": 5}, "system_monitor"),  # Collect metrics every 5 minutes
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events"""
    # Startup
    logger.info("Starting Ghost Panel...")

    # Initialize database
    await init_db()
    logger.info("Database initialized")

    # Check admin setup (warn only, never auto-create an admin)
    await check_admin_setup()

    # Start Dynamic IP Domain Scanner
    scanner_task = asyncio.create_task(DomainScanner.start_background_loop())

    # Start scheduler
    for job, trigger_kwargs, job_id in _SCHEDULED_JOBS:
        scheduler.add_job(job, "interval", **trigger_kwargs, id=job_id)
    scheduler.start()
    logger.info("Scheduler started")

    yield

    # Shutdown
    scanner_task.cancel()
    scheduler.shutdown()
    logger.info("Ghost Panel stopped")


# Create FastAPI app
app = FastAPI(
    title="Ghost Panel",
    description="پنل مدیریت VPN",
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

# Static files (paths derived from this file's location, not CWD)
_panel_dir = Path(__file__).resolve().parent
_static_path = _panel_dir / "static"
_static_path.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(_static_path)), name="static")

# Templates
_templates_path = _panel_dir / "templates"
_templates_path.mkdir(parents=True, exist_ok=True)
templates = Jinja2Templates(directory=str(_templates_path))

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


async def _render_page(request: Request, template_name: str):
    """Render an authenticated frontend page, or redirect to /login.

    All eight page routes below were the same three lines
    (auth check + TemplateResponse); they now share this helper, so a
    change to the auth gate can no longer drift out of sync on one page.
    """
    if not _verify_token_from_cookie(request):
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(template_name, {"request": request})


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
    return await _render_page(request, "dashboard.html")


@app.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    """صفحه مدیریت کاربران - نیاز به احراز هویت"""
    return await _render_page(request, "users.html")


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    """صفحه تنظیمات - نیاز به احراز هویت"""
    return await _render_page(request, "settings.html")


@app.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request):
    """صفحه لاگ‌ها - نیاز به احراز هویت"""
    return await _render_page(request, "logs.html")


@app.get("/system-logs", response_class=HTMLResponse)
async def system_logs_page(request: Request):
    """صفحه لاگ سیستم - نیاز به احراز هویت"""
    return await _render_page(request, "system_logs.html")


@app.get("/rules", response_class=HTMLResponse)
async def rules_page(request: Request):
    """صفحه قوانین و بلاک‌لیست - نیاز به احراز هویت"""
    return await _render_page(request, "rules.html")


@app.get("/groups", response_class=HTMLResponse)
async def groups_page(request: Request):
    """صفحه گروه‌ها - نیاز به احراز هویت"""
    return await _render_page(request, "groups.html")


@app.get("/c/{config_token}", response_class=HTMLResponse)
async def config_portal(request: Request, config_token: str):
    """
    پورتال عمومی کانفیگ کاربر — بدون لاگین، فقط با توکن غیرقابل حدس.

    Host-agnostic است: هم از panel.darbedarbot.ir/c/... و هم از
    assets.darbedarbot.ir/c/... (پروکسی nginx به همین uvicorn) سرو می‌شود.
    توکن ناشناخته 404 می‌دهد؛ هیچ اطلاعات دیگری از کاربر نمایش داده نمی‌شود.
    """
    async with async_session() as session:
        result = await session.execute(
            select(User).where(User.config_token == config_token)
        )
        user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="لینک یافت نشد")

    links = (
        vless_service.build_all_links(user.vless_uuid, user.username)
        if user.vless_enabled and user.vless_uuid else {}
    )
    qr = {
        egress: vless_service.make_qr_data_url(link)
        for egress, link in links.items()
    }
    vmess_links = (
        vless_service.build_all_vmess_links(user.vless_uuid, user.username)
        if user.vless_enabled and user.vless_uuid else {}
    )
    vmess_qr = {
        egress: vless_service.make_qr_data_url(link)
        for egress, link in vmess_links.items()
    }
    subscription_url = str(request.base_url).rstrip("/") + f"/sub/{user.config_token}"
    return templates.TemplateResponse("portal.html", {
        "request": request,
        "username": user.username,
        "configured": vless_service.is_configured(),
        "links": links,
        "qr": qr,
        "vmess_links": vmess_links,
        "vmess_qr": vmess_qr,
        "vmess_configured": vless_service.is_vmess_configured(),
        "flags": vless_service.EGRESS_FLAGS,
        "labels": vless_service.EGRESS_LABELS_FA,
        "descs": vless_service.EGRESS_DESCS_FA,
        "order": vless_service.EGRESS_ORDER,
        "subscription_url": subscription_url,
        "subscription_qr": vless_service.make_qr_data_url(subscription_url),
        "quota": vless_service.quota_summary(user),
    })


@app.get("/sub/{config_token}", response_class=PlainTextResponse)
async def config_subscription(request: Request, config_token: str):
    """
    لینک سابسکریپشن عمومی کاربر — بدون لاگین، فقط با توکن غیرقابل حدس.

    بدنه: همه لینک‌های کاربر، هر کدام در یک خط، به‌صورت base64
    (فرمت استاندارد سابسکریپشن کلاینت‌های V2Ray) — اول ۸ لینک عادی
    VLESS، بعد ۸ لینک همراه اول (VMess از پشت CDN آروان).
    هدر Subscription-Userinfo حجم مصرف‌شده (آپلود/دانلود)، سقف حجم و
    تاریخ انقضا را می‌دهد تا کلاینت نمایشش دهد.

    Host-agnostic است: هم از panel.darbedarbot.ir/sub/... و هم از
    assets.darbedarbot.ir/sub/... (پروکسی nginx به همین uvicorn) سرو می‌شود.
    توکن ناشناخته 404 می‌دهد. کاربری که VLESS ندارد یا غیرفعال است،
    بدنه خالی (200) برمی‌گرداند — نه خطا — ولی هدر userinfo با مقادیر
    واقعی‌اش همچنان فرستاده می‌شود تا کلاینت سقف و انقضا را ببیند.
    """
    async with async_session() as session:
        result = await session.execute(
            select(User).where(User.config_token == config_token)
        )
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="لینک یافت نشد")
        upload, download, total, expire = await vless_service.get_userinfo_values(
            session, user
        )

    userinfo = vless_service.subscription_userinfo_header(upload, download, total, expire)
    if not user.vless_enabled or not user.vless_uuid:
        return PlainTextResponse(
            content="",
            headers={"Subscription-Userinfo": userinfo},
        )
    body = vless_service.build_subscription(user.vless_uuid, user.username)
    return PlainTextResponse(
        content=body or "",
        headers={"Subscription-Userinfo": userinfo},
    )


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
