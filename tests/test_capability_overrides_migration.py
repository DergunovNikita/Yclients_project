"""Migration 0067 adds the nullable `capability_overrides` column next to `visible_codes` and can remove it."""

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from helpers import load_migration


@pytest.fixture
def migration():
    return load_migration('0067_capability_overrides.py', 'migration_0067')


@pytest.fixture
def engine():
    engine = sa.create_engine('sqlite:///:memory:', poolclass=sa.pool.StaticPool)

    @sa.event.listens_for(engine, 'connect')
    def _attach_system_schema(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS system")

    with engine.begin() as conn:
        conn.execute(sa.text(
            'CREATE TABLE system.portal_metric_visibility '
            '(id INTEGER PRIMARY KEY, portal_account_id INTEGER, role VARCHAR, visible_codes JSON NOT NULL)'
        ))
        conn.execute(sa.text(
            "INSERT INTO system.portal_metric_visibility VALUES (1, 1, 'manager', '[\"revenue\"]')"
        ))
    yield engine
    engine.dispose()


def _run(engine, fn):
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            fn()


def _columns(engine) -> dict[str, dict]:
    return {c['name']: c for c in sa.inspect(engine).get_columns('portal_metric_visibility', schema='system')}


def test_upgrade_adds_a_nullable_column_and_old_rows_read_as_defaults(migration, engine):
    _run(engine, migration.upgrade)

    assert _columns(engine)['capability_overrides']['nullable'] is True
    with engine.connect() as conn:
        row = conn.execute(sa.text('SELECT visible_codes, capability_overrides FROM system.portal_metric_visibility'))
        assert row.one() == ('["revenue"]', None)


def test_downgrade_drops_only_that_column_and_keeps_visible_codes(migration, engine):
    _run(engine, migration.upgrade)
    _run(engine, migration.downgrade)

    assert 'capability_overrides' not in _columns(engine)
    with engine.connect() as conn:
        assert conn.execute(sa.text('SELECT visible_codes FROM system.portal_metric_visibility')).scalar_one() == (
            '["revenue"]'
        )
