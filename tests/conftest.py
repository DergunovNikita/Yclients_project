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

import bcrypt
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Integer, event, text
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateIndex, CreateTable

import clock
from clock import utcnow
from models import (
    Appointment,
    Client,
    ClientCallHoldout,
    ClientCallMark,
    Comment,
    Company,
    FinancialTransaction,
    GoodCatalog,
    GoodCategoryCatalog,
    GoodTransaction,
    Group,
    KpiGroup,
    KpiGroupPeriod,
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

# The production cost (12 rounds, about 0.2 s a hash) proves nothing in a test, so hash with bcrypt's minimum. This has
# to run before anything imports `auth_service`, which hashes a password at import: keep it out of the imports above.
_production_gensalt = bcrypt.gensalt
bcrypt.gensalt = lambda rounds=4, prefix=b'2b': _production_gensalt(4, prefix)


PUBLIC_TABLES = [
    Group.__table__,
    Company.__table__,
    ServiceCategoryCatalog.__table__,
    ServiceCatalog.__table__,
    KpiGroup.__table__,
    KpiGroupPeriod.__table__,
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

ASYNC_DATABASE_URL_VARIABLE = 'TEST_ASYNC_DATABASE_URL'
SYNC_DATABASE_URL_VARIABLE = 'TEST_DATABASE_URL'
POSTGRES_ONLY_MARKER = 'postgres_only'
ASYNC_FOREIGN_KEYS_VARIABLE = 'TEST_ASYNC_PG_FK'
# Leads every statement `realign_sequences` sends, so a test that counts the SQL of the code under test can skip them.
REALIGN_SEQUENCES_MARKER = '/* realign_sequences */'


def assert_safe_test_database(url, variable: str = 'TEST_DATABASE_URL') -> None:
    """Refuse a test database URL that is not a local throwaway database.

    The PostgreSQL tests drop the `public` and `system` schemas, so every test that reads a database URL
    from the environment (`variable` names it in the message) must get it through here before it connects.
    """
    from config import DB_NAME

    parsed = make_url(url)
    if not parsed.host:
        raise RuntimeError(f'{variable} must name a host (use 127.0.0.1); refusing to drop schemas')
    if parsed.host not in _LOCAL_DATABASE_HOSTS:
        raise RuntimeError(f'{variable} host {parsed.host!r} is not local; refusing to drop schemas')
    if parsed.query:
        # libpq/asyncpg let ?host= / ?dbname= override the components checked here.
        raise RuntimeError(f'{variable} must not carry query parameters; refusing to drop schemas')
    database = parsed.database or ''
    if not database.endswith('_test'):
        raise RuntimeError(f'{variable} database {database!r} must end with "_test"; refusing to drop schemas')
    if database == DB_NAME:
        raise RuntimeError(f'{variable} points at the application database {database!r}')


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
def forget_group_lives_of_earlier_tests():
    """`kpi_helpers` remembers each group's life so a membership can copy its state; a test must not inherit one."""
    from kpi_helpers import forget_group_lives

    forget_group_lives()


@pytest.fixture(autouse=True)
def never_write_usage_events_to_the_configured_database(monkeypatch):
    """`import api` initialises the engine from .env, so a route test with a signed-in principal would write
    its usage event to that real database (and did, into the local copy of production). The writer logs a
    warning and drops the event; tests that look at usage events point the factory at their own database."""
    import report_usage

    def refuse():
        raise RuntimeError('tests must not write to the configured database')

    monkeypatch.setattr(report_usage, 'get_async_session_factory', refuse)


ASYNC_SESSION_TABLES = PUBLIC_TABLES + [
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
    ClientCallMark.__table__,
    ClientCallHoldout.__table__,
]


def _sqlite_schema_script() -> str:
    """The DDL of `create_all` as one script: every test builds the schema, and this is ten times cheaper to run."""
    dialect = sqlite.dialect()
    tables = [table for table in Base.metadata.sorted_tables if table in ASYNC_SESSION_TABLES]
    ddl = [element for table in tables for element in (CreateTable(table), *map(CreateIndex, table.indexes))]
    return ''.join(f'{element.compile(dialect=dialect)};\n' for element in ddl)


SQLITE_SCHEMA_SCRIPT = _sqlite_schema_script()


def async_postgres_url() -> str | None:
    """The database `async_session` runs on instead of in-memory SQLite, when the environment names one."""
    return os.environ.get(ASYNC_DATABASE_URL_VARIABLE) or None


def postgres_only_url() -> tuple[str, str] | None:
    """Database of a `postgres_only` test and the variable naming it: the whole-suite one, else the integration one."""
    url = async_postgres_url()
    if url:
        return url, ASYNC_DATABASE_URL_VARIABLE
    url = os.environ.get(SYNC_DATABASE_URL_VARIABLE)
    if not url:
        return None
    asyncpg_url = make_url(url).set(drivername='postgresql+asyncpg')
    return asyncpg_url.render_as_string(hide_password=False), SYNC_DATABASE_URL_VARIABLE


async def postgres_engine(url: str, variable: str = ASYNC_DATABASE_URL_VARIABLE) -> AsyncEngine:
    """An engine on a freshly built PostgreSQL schema; DROPS the `public` and `system` schemas of `url`.

    Foreign keys are off unless TEST_ASYNC_PG_FK=1: most tests insert rows (`Company(group_id=1)` without
    a `Group`) that production would reject, and SQLite never checked them. `session_replication_role=replica`
    on every connection skips the FK triggers while the constraints stay in the schema.
    """
    assert_safe_test_database(url, variable)
    foreign_keys = os.environ.get(ASYNC_FOREIGN_KEYS_VARIABLE) == '1'
    server_settings = {} if foreign_keys else {'session_replication_role': 'replica'}
    engine = create_async_engine(url, connect_args={'server_settings': server_settings})
    async with engine.begin() as conn:
        for statement in (
            'DROP SCHEMA IF EXISTS public CASCADE',
            'CREATE SCHEMA public',
            'DROP SCHEMA IF EXISTS system CASCADE',
            'CREATE SCHEMA system',
        ):
            await conn.execute(text(statement))
        await conn.run_sync(Base.metadata.create_all, tables=ASYNC_SESSION_TABLES)
    return engine


def realign_sequences(session, flush_context) -> None:
    """After a flush, move each touched table's id sequence past the largest id in it.

    Tests insert rows with explicit ids; SQLite hands the next one out as max+1, PostgreSQL's sequence does not
    know about them and would give 1 again.
    """
    connection = session.connection()
    preparer = connection.dialect.identifier_preparer
    for table in {instance.__table__ for instance in session.new}:
        key = list(table.primary_key.columns)
        if len(key) != 1 or not isinstance(key[0].type, Integer):
            continue
        name = preparer.format_table(table)
        connection.execute(text(
            f"{REALIGN_SEQUENCES_MARKER} SELECT setval(sequence, GREATEST(top, 1), top >= 1) FROM ("
            f"SELECT pg_get_serial_sequence('{name}', '{key[0].name}') AS sequence, "
            f"(SELECT max({preparer.quote(key[0].name)}) FROM {name}) AS top"
            f") AS ids WHERE sequence IS NOT NULL"
        ))


@pytest_asyncio.fixture
async def async_session(request) -> AsyncGenerator[AsyncSession, None]:
    """In-memory SQLite, or PostgreSQL when TEST_ASYNC_DATABASE_URL names a throwaway database (see AGENTS.md).

    A test marked `postgres_only` reaches SQL that SQLite cannot run: it gets PostgreSQL from either variable, and
    without one it is skipped — except in CI, where a skip would quietly take the coverage away.
    """
    if request.node.get_closest_marker(POSTGRES_ONLY_MARKER):
        named = postgres_only_url()
        if named is None:
            reason = f'{SYNC_DATABASE_URL_VARIABLE} is not set: this test runs on PostgreSQL only'
            if os.environ.get('CI'):
                pytest.fail(reason)
            pytest.skip(reason)
        postgres_url, variable = named
    else:
        postgres_url, variable = async_postgres_url(), ASYNC_DATABASE_URL_VARIABLE
    if postgres_url:
        engine = await postgres_engine(postgres_url, variable)
    else:
        engine = create_async_engine('sqlite+aiosqlite:///:memory:')
        async with engine.begin() as conn:
            await conn.execute(text("ATTACH DATABASE ':memory:' AS system"))
            raw = await conn.get_raw_connection()
            await raw.driver_connection.executescript(SQLITE_SCHEMA_SCRIPT)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        if postgres_url:
            event.listen(session.sync_session, 'after_flush', realign_sequences)
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def drop_dependency_overrides():
    """A test that dies before its own cleanup would leave its overrides on the shared app for every later test."""
    import api

    yield
    api.app.dependency_overrides.clear()


def session_override(session):
    """Stand-in for `get_async_db` that serves the test's own session the way production serves a request's.

    Production closes the request's session, so whatever a route flushed but did not commit is gone; rolling the
    shared session back after each request makes a dropped `commit()` fail the test that reads the result back.
    One blind spot: a savepoint (`begin_nested`) that is a route's first write starts the transaction on pysqlite, so
    its RELEASE commits what the route never committed; such a route needs its own read-back against PostgreSQL.
    """

    async def override_db():
        try:
            yield session
        finally:
            await session.rollback()

    return override_db


@pytest_asyncio.fixture
async def client(async_session):
    """API client whose database dependency is this test's `async_session`; overrides are dropped after the test."""
    import api

    api.app.dependency_overrides[api.get_async_db] = session_override(async_session)
    async with AsyncClient(transport=ASGITransport(app=api.app), base_url='http://test') as http:
        yield http


@pytest_asyncio.fixture
async def auth_db(async_session, monkeypatch):
    """One tenant with two branches, an owner, a manager and a branch admin; the `test_auth_*` modules build on it."""
    import auth_admin_routes
    import auth_routes
    from helpers import cached_password_hash

    # Mail goes out from a background task on its own session; point it at the same in-memory database.
    monkeypatch.setattr(
        auth_routes, 'get_async_session_factory', lambda: async_sessionmaker(async_session.bind, expire_on_commit=False)
    )
    # The test environment has no SMTP, so mail would be console-only; most tests are about accounts, not mail.
    monkeypatch.setattr(auth_admin_routes, 'email_is_deliverable', lambda: True)
    async_session.add(Group(id=1, external_id=1, title='G1'))
    async_session.add(Company(id=1, external_id=1, title='Branch 1', group_id=1))
    async_session.add(Company(id=2, external_id=2, title='Branch 2', group_id=1))
    async_session.add(PortalAccount(id=1, label='Default tenant', created_at=utcnow()))
    async_session.add(PortalBranch(portal_account_id=1, company_id=1))
    async_session.add(PortalBranch(portal_account_id=1, company_id=2))
    await async_session.flush()

    admin = PortalUser(
        id=1,
        portal_account_id=1,
        email='admin@example.com',
        password_hash=cached_password_hash('Admin12345!'),
        full_name='Admin',
        role='owner',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    manager = PortalUser(
        id=2,
        portal_account_id=1,
        email='manager@example.com',
        password_hash=cached_password_hash('Manager12345!'),
        full_name='Manager',
        role='manager',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    async_session.add_all([admin, manager])
    async_session.add(PortalUserBranch(user_id=2, company_id=1))
    branch_admin = PortalUser(
        id=3,
        portal_account_id=1,
        email='branch@example.com',
        password_hash=cached_password_hash('Branch12345!'),
        full_name='Branch Admin',
        role='branch_admin',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    async_session.add(branch_admin)
    async_session.add(PortalUserBranch(user_id=3, company_id=1))
    await async_session.commit()
    return async_session


@pytest_asyncio.fixture
async def two_tenants(auth_db):
    """`auth_db` plus a second tenant with one branch of its own and a platform admin."""
    from auth_service import hash_password

    auth_db.add(Company(id=3, external_id=3, title='Other tenant branch', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Tenant B', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(
        PortalUser(
            id=53,
            portal_account_id=None,
            email='platform.tenancy@example.com',
            password_hash=hash_password('Platform12345!'),
            full_name='Platform Admin',
            role='platform_admin',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    await auth_db.commit()
    return auth_db


@pytest.fixture(autouse=True)
def _reset_demo_login_limiter():
    """Auth rate limiters are module-global; isolate them per test."""
    import auth_rate_limit

    auth_rate_limit._auth_rate_limit_hits.clear()
    auth_rate_limit._demo_login_hits.clear()
    auth_rate_limit._connect_request_hits.clear()
    yield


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
