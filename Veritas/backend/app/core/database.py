import logging
import socket
import time
from typing import AsyncGenerator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Global engine and sessionmaker instances
_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_pg_offline_until: float = 0.0


def _is_local_postgres_offline(db_url: str) -> bool:
    """Fast 50ms check (cached 30s) so local Windows runs never stall 2s per request on dead port 5432."""
    global _pg_offline_until
    if "postgresql" not in db_url or ("localhost" not in db_url and "127.0.0.1" not in db_url):
        return False
    now = time.time()
    if now < _pg_offline_until:
        return True
    try:
        with socket.create_connection(("127.0.0.1", 5432), timeout=0.05):
            return False
    except OSError:
        _pg_offline_until = now + 30.0
        return True


class _FastFailSession:
    """Zero-latency stub session used only when local Postgres is unreachable, triggering DevStore fallback in <1ms."""
    async def execute(self, *args, **kwargs):
        raise ConnectionRefusedError("Local PostgreSQL port 5432 is not running (fast-fail to DevStore).")

    async def commit(self):
        pass

    async def rollback(self):
        pass

    async def close(self):
        pass

    async def scalar(self, *args, **kwargs):
        raise ConnectionRefusedError("Local PostgreSQL port 5432 is not running (fast-fail to DevStore).")

    def add(self, *args, **kwargs):
        pass


def get_engine() -> AsyncEngine:
    """Initialize or return the cached async SQLAlchemy engine."""
    global _engine
    if _engine is None:
        settings = get_settings()
        connect_args = {}
        # SQLite async requires check_same_thread=False
        if settings.DATABASE_URL.startswith("sqlite"):
            connect_args["check_same_thread"] = False

        _engine = create_async_engine(
            settings.DATABASE_URL,
            echo=settings.DEBUG and not settings.ENVIRONMENT == "production",
            future=True,
            connect_args=connect_args,
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the async sessionmaker."""
    global _session_factory
    if _session_factory is None:
        engine = get_engine()
        _session_factory = async_sessionmaker(
            engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )
    return _session_factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency for providing an async database session per request."""
    settings = get_settings()
    if _is_local_postgres_offline(settings.DATABASE_URL):
        yield _FastFailSession()  # type: ignore[misc]
        return

    session_factory = get_session_factory()
    async with session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def check_database_connection() -> bool:
    """Execute a lightweight query to verify active database connectivity."""
    try:
        settings = get_settings()
        if _is_local_postgres_offline(settings.DATABASE_URL):
            return False
        engine = get_engine()
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.error(f"Database health check failed: {exc}")
        return False
