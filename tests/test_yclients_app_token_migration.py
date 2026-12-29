"""Migration 0068 on PostgreSQL: the token columns come and go, the login secrets become optional and mandatory again.

SQLite cannot drop NOT NULL in place, so the migration is run where production runs it. Lives until the migration is
applied in production (AGENTS.md, «Migrations»).
"""

import importlib.util
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from conftest import assert_safe_test_database

TEST_DATABASE_URL = os.getenv('TEST_DATABASE_URL')

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason='TEST_DATABASE_URL is not set')

MIGRATION = Path(__file__).resolve().parents[1] / 'alembic' / 'versions' / '0068_yclients_app_token.py'
LOGIN_SECRETS = ('partner_token_encrypted', 'login_encrypted', 'password_encrypted')


@pytest.fixture
def migration():
    spec = importlib.util.spec_from_file_location('migration_0068', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def engine():
    """The credentials table as 0067 left it (the columns the migration touches), with one credential on a login."""
    assert_safe_test_database(TEST_DATABASE_URL)
    engine = sa.create_engine(TEST_DATABASE_URL)
    with engine.begin() as conn:
        conn.execute(sa.text('DROP SCHEMA IF EXISTS system CASCADE'))
        conn.execute(sa.text('CREATE SCHEMA system'))
        conn.execute(sa.text(
            'CREATE TABLE system.yclients_credentials (id INTEGER PRIMARY KEY, title VARCHAR NOT NULL, '
            'partner_token_encrypted TEXT NOT NULL, login_encrypted TEXT NOT NULL, password_encrypted TEXT NOT NULL)'
        ))
        conn.execute(sa.text("INSERT INTO system.yclients_credentials VALUES (1, 'On a login', 'p', 'l', 'pw')"))
    try:
        yield engine
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DROP SCHEMA IF EXISTS system CASCADE'))
        engine.dispose()


def _run(engine, step) -> None:
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            step()


def _nullable(engine) -> dict[str, bool]:
    columns = sa.inspect(engine).get_columns('yclients_credentials', schema='system')
    return {column['name']: column['nullable'] for column in columns}


def _rows(engine) -> list[tuple]:
    with engine.connect() as conn:
        return [tuple(row) for row in conn.execute(sa.text(
            'SELECT id, partner_token_encrypted, login_encrypted, password_encrypted '
            'FROM system.yclients_credentials ORDER BY id'
        ))]


def test_upgrade_lets_a_credential_hold_a_token_alone_and_leaves_the_login_ones_as_they_were(migration, engine):
    _run(engine, migration.upgrade)

    nullable = _nullable(engine)
    assert {name: nullable[name] for name in (*LOGIN_SECRETS, 'app_token_encrypted', 'app_token_expires_at')} == {
        'partner_token_encrypted': True, 'login_encrypted': True, 'password_encrypted': True,
        'app_token_encrypted': True, 'app_token_expires_at': True,
    }
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO system.yclients_credentials (id, title, app_token_encrypted) VALUES (2, 'On a token', 't')"
        ))
    assert _rows(engine) == [(1, 'p', 'l', 'pw'), (2, None, None, None)]


def test_downgrade_restores_the_old_table_even_with_a_token_only_credential_in_it(migration, engine):
    """The rollback of a release must not fail on NOT NULL because someone has already saved a token."""
    _run(engine, migration.upgrade)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO system.yclients_credentials (id, title, app_token_encrypted) VALUES (2, 'On a token', 't')"
        ))

    _run(engine, migration.downgrade)

    nullable = _nullable(engine)
    assert sorted(nullable) == ['id', 'login_encrypted', 'partner_token_encrypted', 'password_encrypted', 'title']
    assert [nullable[name] for name in LOGIN_SECRETS] == [False, False, False]
    assert _rows(engine) == [(1, 'p', 'l', 'pw'), (2, '', '', '')]
