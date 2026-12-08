"""Migration 0065 drops the write-only `portal_users.email_verification_sent_at` and can bring it back."""

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from helpers import load_migration


@pytest.fixture
def migration():
    return load_migration('0065_drop_verification_sent_at.py', 'migration_0065')


@pytest.fixture
def engine():
    engine = sa.create_engine('sqlite:///:memory:', poolclass=sa.pool.StaticPool)

    @sa.event.listens_for(engine, 'connect')
    def _attach_system_schema(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS system")

    with engine.begin() as conn:
        conn.execute(sa.text(
            'CREATE TABLE system.portal_users '
            '(id INTEGER PRIMARY KEY, email VARCHAR, email_verification_sent_at DATETIME)'
        ))
        conn.execute(sa.text("INSERT INTO system.portal_users VALUES (1, 'user@example.com', '2026-01-01 10:00:00')"))
    yield engine
    engine.dispose()


def _run(engine, fn):
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            fn()


def _columns(engine) -> set[str]:
    return {column['name'] for column in sa.inspect(engine).get_columns('portal_users', schema='system')}


def test_upgrade_drops_only_that_column_and_keeps_the_rows(migration, engine):
    _run(engine, migration.upgrade)

    assert _columns(engine) == {'id', 'email'}
    with engine.connect() as conn:
        assert conn.execute(sa.text('SELECT email FROM system.portal_users')).scalar_one() == 'user@example.com'


def test_downgrade_returns_the_column_nullable_and_empty(migration, engine):
    _run(engine, migration.upgrade)
    _run(engine, migration.downgrade)

    (column,) = [c for c in sa.inspect(engine).get_columns('portal_users', schema='system')
                 if c['name'] == 'email_verification_sent_at']
    assert column['nullable'] is True
    assert isinstance(column['type'], sa.DateTime)
    with engine.connect() as conn:
        assert conn.execute(sa.text('SELECT email_verification_sent_at FROM system.portal_users')).scalar_one() is None
