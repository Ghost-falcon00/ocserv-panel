"""
Database Configuration
تنظیمات دیتابیس - SQLite با async support
"""

from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from config import settings


class Base(DeclarativeBase):
    """Base class for all models"""
    pass


# Ensure data directory exists (path comes from settings, not a literal).
db_path: Path = settings.database_path
db_path.parent.mkdir(parents=True, exist_ok=True)

# Create async engine
engine = create_async_engine(
    f"sqlite+aiosqlite:///{db_path}",
    echo=settings.DEBUG,
    future=True
)

# Session factory
async_session = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False
)


async def get_db():
    """Dependency for getting database session"""
    async with async_session() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def migrate_vless_columns(conn):
    """
    افزودن ستون‌های VLESS به جدول users در صورت نبودن.

    پنل Alembic ندارد، پس مهاجرت سبک در استارت‌آپ انجام می‌شود:
    اول PRAGMA table_info خوانده می‌شود و فقط ستون‌های غایب اضافه
    می‌شوند؛ روی دیتابیس تازه create_all خودش ستون‌ها را می‌سازد.
    """
    from sqlalchemy import text

    result = await conn.execute(text("PRAGMA table_info(users)"))
    existing = {row[1] for row in result.fetchall()}
    alterations = {
        "vless_uuid": "ALTER TABLE users ADD COLUMN vless_uuid VARCHAR(36)",
        "vless_enabled": "ALTER TABLE users ADD COLUMN vless_enabled BOOLEAN DEFAULT 0",
        "config_token": "ALTER TABLE users ADD COLUMN config_token VARCHAR(32)",
    }
    for column, ddl in alterations.items():
        if column not in existing:
            await conn.execute(text(ddl))
    # یکتایی UUID و توکن روی دیتابیس‌های قدیمی هم تضمین شود
    # (در SQLite چند NULL در ایندکس یکتا مجاز است).
    await conn.execute(
        text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_vless_uuid "
             "ON users (vless_uuid)")
    )
    await conn.execute(
        text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_config_token "
             "ON users (config_token)")
    )


async def init_db():
    """Initialize database tables"""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await migrate_vless_columns(conn)
