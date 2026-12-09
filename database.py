"""
Database helpers for PostgreSQL connectivity and migrations.

Sync engine (psycopg2) is used by ETL pipeline / worker.
Async engine (asyncpg) is used by FastAPI endpoints.
"""
from collections.abc import AsyncGenerator
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker


def _build_url(drivername: str, host: str, port: int, name: str, user: str, password: str = '') -> str:
    return URL.create(
        drivername,
        username=user,
        password=password or None,
        host=host,
        port=int(port),
        database=name,
    ).render_as_string(hide_password=False)


def build_database_url(host: str, port: int, name: str, user: str, password: str = '') -> str:
    return _build_url('postgresql+psycopg2', host, port, name, user, password)


def build_async_database_url(host: str, port: int, name: str, user: str, password: str = '') -> str:
    return _build_url('postgresql+asyncpg', host, port, name, user, password)


def alembic_config_value(value: str) -> str:
    """Escape percent signs for Alembic's ConfigParser-backed settings."""
    return value.replace('%', '%%')


# A migration's DDL queues behind any transaction touching the table (a running sync, a long
# report) and every later query on that table queues behind the DDL. Bounding the wait turns
# "the deploy hangs and freezes the dashboard" into a failed migration that rolls back and retries.
MIGRATION_LOCK_TIMEOUT_MS = 30_000


def migration_connect_args(database_url: str) -> dict:
    """Connection options for the migration engine; only PostgreSQL has a `lock_timeout`."""
    if not database_url.startswith('postgresql'):
        return {}
    return {'options': f'-c lock_timeout={MIGRATION_LOCK_TIMEOUT_MS}'}


def quote_identifier(dialect, value: str) -> str:
    """Validate and quote an identifier for raw DDL (views, TRUNCATE, CREATE SCHEMA).

    Raises:
        ValueError: if the identifier is not a plain alphanumeric/underscore name.
    """
    if not value.replace('_', '').isalnum() or not value[0].isalpha():
        raise ValueError(f'Unsafe SQL identifier: {value!r}')
    return dialect.identifier_preparer.quote(value)


class Database:
    """Sync connection wrapper — used by ETL pipeline and worker."""

    def __init__(self, host: str, port: int, name: str, user: str, password: str = ''):
        self.database_url = build_database_url(host, port, name, user, password)
        self.engine = create_engine(
            self.database_url,
            pool_pre_ping=True,
            pool_recycle=300,
            hide_parameters=True,
        )
        self.SessionLocal = sessionmaker(bind=self.engine)

    def get_db(self) -> Session:
        return self.SessionLocal()

    def test_connection(self) -> bool:
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            print("Connection to database successful")
            return True
        except SQLAlchemyError as exc:
            print(f"Database connection error: {exc}")
            return False


# --- Sync engine (ETL / worker) ---

def init_database(host: str, port: int, name: str, user: str, password: str = '') -> Database:
    """Build a new sync Database. Each call creates an engine and pool, so long-lived callers hold on to one."""
    return Database(host, port, name, user, password)


# --- Async singleton (FastAPI) ---

_async_session_factory: async_sessionmaker[AsyncSession] | None = None
API_STATEMENT_TIMEOUT_MS = 170_000


def init_async_database(host: str, port: int, name: str, user: str, password: str = '') -> None:
    global _async_session_factory
    url = build_async_database_url(host, port, name, user, password)
    # JIT is off: dashboard plans reach cost estimates in the millions (nested correlated EXISTS), so PostgreSQL
    # LLVM-compiles them for far longer than they execute. Only the API sees such plans; the ETL engine keeps JIT.
    #
    # Pool vs Postgres max_connections=100: the sync worker takes ~30 worst case (two engines of 15), ad hoc
    # psql/migrations 10, so this engine gets 30 (15 + 15 overflow); the other ~30 stay free on purpose (status
    # lookup 1-2, reserved slots, headroom). uvicorn runs one process: this pool is the app's whole ceiling.
    # pool_timeout=10 makes a cheap call (/auth/me) fail fast instead of queueing behind slow reports.
    #
    # statement_timeout sits just above nginx's proxy_read_timeout (150 s): Starlette does not cancel a handler on
    # client disconnect, so an abandoned slow report would hold its pooled connection and ~30 of them starve
    # /auth/me. API engine only: the ETL engine legitimately runs multi-minute statements.
    #
    # plan_cache_mode=force_custom_plan is load-bearing: asyncpg caches a prepared statement per connection and
    # PostgreSQL may switch to a generic plan on the 6th execution; it cannot see the parameter values (branch
    # scope, date window) these queries depend on, is ~3x slower, and the connection never recovers. Do not remove
    # without re-measuring the 6th consecutive request. Same family as the jit note above.
    engine = create_async_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=300,
        hide_parameters=True,
        pool_size=15,
        max_overflow=15,
        pool_timeout=10,
        connect_args={
            'server_settings': {
                'jit': 'off',
                'plan_cache_mode': 'force_custom_plan',
                'statement_timeout': str(API_STATEMENT_TIMEOUT_MS),
            },
        },
    )
    _async_session_factory = async_sessionmaker(engine, expire_on_commit=False)


def get_async_session_factory() -> async_sessionmaker[AsyncSession]:
    """Session factory for work that must outlive or stay apart from the request session."""
    if _async_session_factory is None:
        raise RuntimeError("Async database not initialized. Call init_async_database() first.")
    return _async_session_factory


async def get_async_db() -> AsyncGenerator[AsyncSession, None]:
    if _async_session_factory is None:
        raise RuntimeError("Async database not initialized. Call init_async_database() first.")
    async with _async_session_factory() as session:
        yield session


# --- Migrations ---

def run_migrations(database_url: str) -> None:
    config = Config(str(Path(__file__).resolve().parent / 'alembic.ini'))
    config.set_main_option('script_location', str(Path(__file__).resolve().parent / 'alembic'))
    config.set_main_option('sqlalchemy.url', alembic_config_value(database_url))
    command.upgrade(config, 'head')
