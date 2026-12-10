"""The PostgreSQL tests drop whole schemas, so the URL they get must be a local throwaway database."""
import pytest
from sqlalchemy.engine import make_url

import conftest
import test_postgres_integration
from conftest import ASYNC_DATABASE_URL_VARIABLE, assert_safe_test_database, async_postgres_url, postgres_engine


@pytest.mark.parametrize(
    'url',
    [
        'postgresql+psycopg2://postgres@127.0.0.1:5433/yclients_pg_test',
        'postgresql+psycopg2://postgres:pw@localhost/x_test',
        'postgresql+psycopg2://postgres@[::1]:5432/ci_test',
        'postgresql+asyncpg://postgres@127.0.0.1:5433/yclients_pg_test',
    ],
)
def test_a_local_database_ending_in_test_is_allowed(url):
    assert_safe_test_database(url)
    assert_safe_test_database(make_url(url))


@pytest.mark.parametrize(
    'url',
    [
        'postgresql+psycopg2://postgres@127.0.0.1:5433/yclients_db',
        'postgresql+psycopg2://postgres@127.0.0.1:5433/test_db_copy',
        'postgresql+psycopg2://postgres@127.0.0.1:5433/',
        'postgresql+psycopg2://postgres@db.example/yclients_pg_test',
        'postgresql+psycopg2://postgres@10.0.0.5/yclients_pg_test',
        'postgresql+psycopg2://postgres@127.0.0.1:5433/x_test?host=db.example',
        'postgresql+psycopg2://postgres@127.0.0.1:5433/x_test?dbname=yclients_db',
        'postgresql+psycopg2://postgres@/x_test?host=/tmp',
    ],
)
def test_anything_else_is_refused_before_a_schema_is_dropped(url):
    with pytest.raises(RuntimeError):
        assert_safe_test_database(url)


def test_the_configured_application_database_is_refused_whatever_its_name(monkeypatch):
    monkeypatch.setattr('config.DB_NAME', 'main_test')

    with pytest.raises(RuntimeError):
        assert_safe_test_database('postgresql+psycopg2://postgres@127.0.0.1:5433/main_test')


@pytest.mark.parametrize('bind', ['_bind_database_to_test_url', '_test_database_url'])
def test_the_postgres_tests_cannot_get_a_url_that_skips_the_check(monkeypatch, bind):
    monkeypatch.setattr(test_postgres_integration, 'TEST_DATABASE_URL', 'postgresql+psycopg2://u@db.example/foo_test')

    with pytest.raises(RuntimeError):
        getattr(test_postgres_integration, bind)()


@pytest.fixture
def never_connect(monkeypatch):
    """If the guard let a URL through, `postgres_engine` would go on to drop schemas there: fail before that."""
    def refuse(*args, **kwargs):
        raise AssertionError('a refused database URL must not be connected to')

    monkeypatch.setattr(conftest, 'create_async_engine', refuse)


@pytest.mark.parametrize(
    'url',
    [
        'postgresql+asyncpg://postgres@127.0.0.1:5433/yclients_db',
        'postgresql+asyncpg://postgres@db.example/yclients_pg_test',
        'postgresql+asyncpg://postgres@127.0.0.1:5433/x_test?host=db.example',
        'postgresql+asyncpg://postgres@127.0.0.1:5433/x_test?dbname=yclients_db',
        'postgresql+asyncpg://postgres@/x_test?host=/tmp',
    ],
)
@pytest.mark.asyncio
async def test_the_async_session_database_is_checked_before_a_schema_is_dropped(never_connect, url):
    with pytest.raises(RuntimeError):
        await postgres_engine(url)


@pytest.mark.asyncio
async def test_the_async_session_refuses_the_application_database_whatever_its_name(never_connect, monkeypatch):
    monkeypatch.setattr('config.DB_NAME', 'main_test')

    with pytest.raises(RuntimeError):
        await postgres_engine('postgresql+asyncpg://postgres@127.0.0.1:5433/main_test')


@pytest.mark.parametrize('value', [None, ''])
def test_without_the_variable_the_async_session_stays_off_postgres(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(ASYNC_DATABASE_URL_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(ASYNC_DATABASE_URL_VARIABLE, value)

    assert async_postgres_url() is None
