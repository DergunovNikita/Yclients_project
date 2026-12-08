import os
import secrets
from datetime import timedelta

# Before anything imports config: APP_ENV now fails CLOSED, so any value outside
# NON_PRODUCTION_ENV_NAMES — including unset — is treated as production and
# validate_production_config() raises at import time. A clone with no .env would otherwise
# abort at collection, before a single test runs. setdefault, so an explicitly set APP_ENV
# (CI, or a test that deliberately exercises the production path) still wins.
os.environ.setdefault('APP_ENV', 'test')

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import clock
from clock import utcnow
from models import (
    Appointment,
    Client,
    Comment,
    Company,
    FinancialTransaction,
    GoodCatalog,
    GoodCategoryCatalog,
    GoodTransaction,
    Group,
    KpiGroup,
    KpiGroupService,
    ManualFactMetric,
    ManualPaymentAmount,
    ManualPaymentDailyAmount,
    PlanBranchGroupSetting,
    PlanBranchSetting,
    PlanMetric,
    PlanStaffInput,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalEmailToken,
    PortalMetricVisibility,
    PortalRefreshToken,
    PortalUser,
    PortalUserBranch,
    ReportUsageEvent,
    SyncJob,
    SyncJobEvent,
    SyncRun,
    YClientsCredential,
    YClientsCredentialCompany,
    ServiceCatalog,
    ServiceCategoryCatalog,
    Staff,
    StaffPositionMonth,
    StaffSchedule,
    AccountCatalog,
    SyncSourceState,
    Transaction,
    Base,
)


PUBLIC_TABLES = [
    Group.__table__,
    Company.__table__,
    ServiceCategoryCatalog.__table__,
    ServiceCatalog.__table__,
    KpiGroup.__table__,
    KpiGroupService.__table__,
    Staff.__table__,
    StaffPositionMonth.__table__,
    Client.__table__,
    AccountCatalog.__table__,
    GoodCategoryCatalog.__table__,
    GoodCatalog.__table__,
    Appointment.__table__,
    Transaction.__table__,
    FinancialTransaction.__table__,
    SyncSourceState.__table__,
    GoodTransaction.__table__,
    Comment.__table__,
    StaffSchedule.__table__,
    PlanMetric.__table__,
    PlanBranchSetting.__table__,
    PlanBranchGroupSetting.__table__,
    PlanStaffInput.__table__,
    ManualFactMetric.__table__,
    ManualPaymentAmount.__table__,
    ManualPaymentDailyAmount.__table__,
]


_LOCAL_DATABASE_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def assert_safe_test_database(url) -> None:
    """Refuse a TEST_DATABASE_URL that is not a local throwaway database.

    The PostgreSQL tests drop the `public` and `system` schemas, so every test that reads
    TEST_DATABASE_URL must get its URL through here before it connects.
    """
    from config import DB_NAME

    parsed = make_url(url)
    if not parsed.host:
        raise RuntimeError('TEST_DATABASE_URL must name a host (use 127.0.0.1); refusing to drop schemas')
    if parsed.host not in _LOCAL_DATABASE_HOSTS:
        raise RuntimeError(f'TEST_DATABASE_URL host {parsed.host!r} is not local; refusing to drop schemas')
    if parsed.query:
        # libpq/asyncpg let ?host= / ?dbname= override the components checked here.
        raise RuntimeError('TEST_DATABASE_URL must not carry query parameters; refusing to drop schemas')
    database = parsed.database or ''
    if not database.endswith('_test'):
        raise RuntimeError(f'TEST_DATABASE_URL database {database!r} must end with "_test"; refusing to drop schemas')
    if database == DB_NAME:
        raise RuntimeError(f'TEST_DATABASE_URL points at the application database {database!r}')


@pytest.fixture(autouse=True)
def isolate_api_auth(monkeypatch):
    """Keep tests independent from local .env API tokens."""
    import api
    import auth_deps

    monkeypatch.setattr(api, 'API_KEY', '', raising=False)
    monkeypatch.setattr(api, 'SYNC_API_TOKEN', '')
    monkeypatch.setattr(auth_deps, 'API_KEY', '')
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', False)


@pytest.fixture
def freeze_now(monkeypatch):
    """Freeze the dashboard clock: `freeze(datetime)`, or `freeze(callable)` for a ticking clock.

    Not autouse: modules that import `utcnow` by name (auth, sync, audit) keep the real clock on purpose.
    """
    def freeze(moment):
        monkeypatch.setattr(clock, 'utcnow', moment if callable(moment) else (lambda: moment))
    return freeze


@pytest.fixture(autouse=True)
def never_write_usage_events_to_the_configured_database(monkeypatch):
    """`import api` initialises the engine from .env, so a route test with a signed-in principal would write
    its usage event to that real database (and did, into the local copy of production). The writer logs a
    warning and drops the event; tests that look at usage events point the factory at their own database."""
    import report_usage

    def refuse():
        raise RuntimeError('tests must not write to the configured database')

    monkeypatch.setattr(report_usage, 'get_async_session_factory', refuse)


@pytest_asyncio.fixture
async def async_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as conn:
        await conn.execute(__import__('sqlalchemy').text("ATTACH DATABASE ':memory:' AS system"))
        await conn.run_sync(Base.metadata.create_all, tables=PUBLIC_TABLES + [
            PortalAccount.__table__,
            PortalBranch.__table__,
            PortalUser.__table__,
            PortalUserBranch.__table__,
            PortalMetricVisibility.__table__,
            PortalEmailToken.__table__,
            PortalRefreshToken.__table__,
            YClientsCredential.__table__,
            YClientsCredentialCompany.__table__,
            SyncRun.__table__,
            SyncJob.__table__,
            PortalAuditEvent.__table__,
            SyncJobEvent.__table__,
            ReportUsageEvent.__table__,
        ])
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def drop_dependency_overrides():
    """A test that dies before its own cleanup would leave its overrides on the shared app for every later test."""
    import api

    yield
    api.app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(async_session):
    """API client whose database dependency is this test's `async_session`; overrides are dropped after the test."""
    import api

    async def override_db():
        yield async_session

    api.app.dependency_overrides[api.get_async_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=api.app), base_url='http://test') as http:
        yield http


def new_session_row(user_id: int, *, session_id: int | None = None) -> PortalRefreshToken:
    """A live refresh-session row; access tokens are only valid while their session row is."""
    now = utcnow()
    return PortalRefreshToken(
        id=session_id,
        user_id=user_id,
        token_hash=secrets.token_hex(32),
        expires_at=now + timedelta(days=7),
        last_used_at=now,
        created_at=now,
    )


async def issue_access_token(db: AsyncSession, user_id: int, role: str, token_version: int = 0) -> str:
    """Persist a real session for the user and return an access token bound to it, as login does."""
    from auth_service import create_access_token

    row = new_session_row(user_id)
    db.add(row)
    await db.flush()
    session_id = row.id
    await db.commit()
    return create_access_token(user_id, role, token_version, session_id)
