"""The PostgreSQL tests drop whole schemas, so the URL they get must be a local throwaway database."""
import pytest

from conftest import assert_safe_test_database


@pytest.mark.parametrize(
    'url',
    [
        'postgresql+psycopg2://postgres@127.0.0.1:5433/yclients_pg_test',
        'postgresql+psycopg2://postgres:pw@localhost/x_test',
        'postgresql+psycopg2://postgres@[::1]:5432/ci_test',
    ],
)
def test_a_local_database_ending_in_test_is_allowed(url):
    assert_safe_test_database(url)


@pytest.mark.parametrize(
    'url',
    [
        'postgresql+psycopg2://postgres@127.0.0.1:5433/yclients_db',
        'postgresql+psycopg2://postgres@127.0.0.1:5433/test_db_copy',
        'postgresql+psycopg2://postgres@127.0.0.1:5433/',
        'postgresql+psycopg2://postgres@db.example/yclients_pg_test',
        'postgresql+psycopg2://postgres@10.0.0.5/yclients_pg_test',
    ],
)
def test_anything_else_is_refused_before_a_schema_is_dropped(url):
    with pytest.raises(RuntimeError):
        assert_safe_test_database(url)


def test_the_configured_application_database_is_refused_whatever_its_name(monkeypatch):
    monkeypatch.setattr('config.DB_NAME', 'main_test')

    with pytest.raises(RuntimeError):
        assert_safe_test_database('postgresql+psycopg2://postgres@127.0.0.1:5433/main_test')
