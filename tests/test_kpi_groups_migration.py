"""Migration 0064 creates the KPI group tables and seeds them from the title rules and labels the code used to read."""

from datetime import date, datetime

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import insert, select, text

from helpers import load_migration
from models import (
    Appointment,
    Company,
    Group,
    PortalAccount,
    ServiceCatalog,
    Transaction,
)

# The migration (already shipped, so not editable) binds dates and datetimes into raw SQL, which Python 3.12's
# sqlite3 adapters report as deprecated. The warning names the adapter, not this module: the ini filter cannot match it.
pytestmark = pytest.mark.filterwarnings('ignore:The default (date|datetime) adapter:DeprecationWarning')

NOW = datetime(2025, 1, 1)
PRE_TABLES = [
    Group.__table__, Company.__table__, PortalAccount.__table__, ServiceCatalog.__table__,
    Appointment.__table__, Transaction.__table__,
]


@pytest.fixture
def migration():
    return load_migration('0064_kpi_groups.py', 'migration_0064')


@pytest.fixture
def conn():
    engine = sa.create_engine('sqlite+pysqlite:///:memory:', poolclass=sa.pool.StaticPool)
    with engine.begin() as connection:
        connection.execute(text("ATTACH DATABASE ':memory:' AS system"))
        for table in PRE_TABLES:
            table.create(connection)
        # The shape before this migration: the four group percents are columns.
        connection.execute(text(
            'CREATE TABLE plan_branch_settings (id INTEGER PRIMARY KEY, period_start DATE NOT NULL, '
            'period_end DATE NOT NULL, company_id INTEGER NOT NULL, wax_pct FLOAT, head_care_pct FLOAT, '
            'face_care_pct FLOAT, camouflage_pct FLOAT, cosmo_pct FLOAT, opz_pct FLOAT, cosmo_price FLOAT, '
            'updated_at DATETIME NOT NULL)'
        ))
        connection.execute(text(
            'CREATE TABLE service_labels (service_id INTEGER NOT NULL, company_id INTEGER NOT NULL, '
            'is_extra BOOLEAN NOT NULL DEFAULT 0, source VARCHAR, updated_at DATETIME NOT NULL, '
            'PRIMARY KEY (service_id, company_id))'
        ))
        connection.execute(insert(PortalAccount), [
            {'id': 1, 'label': 'Tenant 1', 'is_demo': False, 'created_at': NOW},
            {'id': 2, 'label': 'Tenant 2', 'is_demo': False, 'created_at': NOW},
            {'id': 3, 'label': 'No branches', 'is_demo': False, 'created_at': NOW},
            {'id': -1, 'label': 'Demo', 'is_demo': True, 'created_at': NOW},
        ])
        connection.execute(insert(Group), [{'id': 1, 'title': 'G'}])
        connection.execute(insert(Company), [
            {'id': 1, 'portal_account_id': 1, 'title': 'A', 'group_id': 1},
            {'id': 2, 'portal_account_id': 2, 'title': 'B', 'group_id': 1},
            {'id': -5, 'portal_account_id': -1, 'title': 'Demo branch', 'group_id': 1},
        ])
        yield connection
    engine.dispose()


def _catalog(conn, company_id, service_id, title):
    conn.execute(insert(ServiceCatalog).values(
        company_id=company_id, service_id=service_id, title=title, updated_at=NOW,
    ))


def _label(conn, company_id, service_id, is_extra):
    conn.execute(text(
        'INSERT INTO service_labels (company_id, service_id, is_extra, updated_at) '
        'VALUES (:company_id, :service_id, :is_extra, :now)'
    ), {'company_id': company_id, 'service_id': service_id, 'is_extra': is_extra, 'now': NOW})


def _sold(conn, appointment_id, company_id, service_id, title, amount):
    if not conn.execute(select(Appointment.id).where(Appointment.id == appointment_id)).first():
        conn.execute(insert(Appointment).values(id=appointment_id, company_id=company_id, date=date(2025, 1, 10)))
    conn.execute(insert(Transaction).values(
        appointment_id=appointment_id, company_id=company_id, service_id=service_id, service_title=title,
        amount=amount,
    ))


def _setting(conn, **values):
    columns = ', '.join(values)
    placeholders = ', '.join(':' + key for key in values)
    conn.execute(text(f'INSERT INTO plan_branch_settings ({columns}) VALUES ({placeholders})'), values)


def _upgrade(migration, conn):
    with Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()


def _groups(conn):
    return {
        (tenant, code): (title, extra, active, order, gid)
        for gid, tenant, code, title, extra, active, order in conn.execute(text(
            'SELECT id, portal_account_id, code, title, counts_as_extra, is_active, sort_order FROM kpi_groups'
        ))
    }


def _members(conn):
    codes = {gid: code for gid, code in conn.execute(text('SELECT id, code FROM kpi_groups'))}
    return {
        (company_id, service_id): codes.get(group_id)
        for company_id, service_id, group_id in conn.execute(
            text('SELECT company_id, service_id, group_id FROM kpi_group_services')
        )
    }


def test_every_tenant_with_branches_gets_the_four_groups_and_others_get_nothing(migration, conn):
    _upgrade(migration, conn)

    groups = _groups(conn)
    for tenant in (1, 2, -1):
        assert [
            (code, groups[(tenant, code)][0], groups[(tenant, code)][3])
            for code in ('wax_qty', 'camouflage_qty', 'face_care_qty', 'head_care_qty')
        ] == [('wax_qty', 'Воск', 1), ('camouflage_qty', 'Камуфляж', 2), ('face_care_qty', 'Уход лицо', 3),
              ('head_care_qty', 'Уход голова', 4)]
        assert all(groups[(tenant, code)][1:3] == (1, 1) for code in ('wax_qty', 'head_care_qty'))
    assert not [key for key in groups if key[0] == 3]
    assert len(groups) == 12


def test_a_single_match_places_the_pair_and_a_pair_without_one_is_stored_as_reviewed_without_a_group(migration, conn):
    _catalog(conn, 1, 10, 'ВОСК для бровей')
    _catalog(conn, 1, 11, 'Стрижка')
    _catalog(conn, -5, 12, 'Камуфляж седины')

    _upgrade(migration, conn)

    assert _members(conn) == {(1, 10): 'wax_qty', (1, 11): None, (-5, 12): 'camouflage_qty'}


def test_a_pair_seen_only_in_visit_lines_is_placed_by_the_line_title_and_a_blank_title_falls_back_to_the_catalog(
    migration, conn,
):
    _sold(conn, 1, 1, 20, 'Уход за кожей головы', 2)  # no catalog row: an old service
    _catalog(conn, 1, 21, 'Black Mask')
    _sold(conn, 2, 1, 21, '', 1)
    _sold(conn, 3, 1, 22, None, 1)  # nothing to read a title from

    _upgrade(migration, conn)

    assert _members(conn) == {(1, 20): 'head_care_qty', (1, 21): 'face_care_qty', (1, 22): None}


def test_a_pair_matching_several_groups_goes_to_the_one_with_the_most_units_and_is_logged(migration, conn, capsys):
    _catalog(conn, 1, 30, 'Воск')
    _sold(conn, 1, 1, 30, 'Воск', 1)
    _sold(conn, 2, 1, 30, 'Камуфляж седины', 4)
    _catalog(conn, 1, 31, 'Воск и камуфляж')  # no sales: the tie goes to the earlier group

    _upgrade(migration, conn)

    assert _members(conn)[(1, 30)] == 'camouflage_qty'
    assert _members(conn)[(1, 31)] == 'wax_qty'
    log = capsys.readouterr().out
    assert 'branch 1 service 30' in log and 'placed in camouflage_qty' in log


def test_a_labelled_extra_outside_the_four_groups_makes_the_fifth_group_only_where_needed(migration, conn):
    _catalog(conn, 1, 40, 'Химзавивка')
    _catalog(conn, 1, 41, 'Стрижка')
    _catalog(conn, 2, 42, 'Тонирование')
    _catalog(conn, 1, 43, 'Воск')
    _label(conn, 1, 40, True)
    _label(conn, 1, 41, False)
    _label(conn, 1, 43, True)  # matched by title: stays in wax

    _upgrade(migration, conn)

    groups = _groups(conn)
    other = [key for key in groups if key[0] == 1 and key[1] not in (
        'wax_qty', 'camouflage_qty', 'face_care_qty', 'head_care_qty',
    )]
    assert len(other) == 1 and other[0][1] == f'kpi_{groups[other[0]][4]}'
    assert groups[other[0]][:4] == ('Прочие доп. услуги', 1, 1, 5)
    assert not [key for key in groups if key[0] == 2 and key[1].startswith('kpi_')]
    members = _members(conn)
    assert members[(1, 40)] == other[0][1]
    assert members[(1, 41)] is None and members[(2, 42)] is None and members[(1, 43)] == 'wax_qty'


def test_the_saved_plan_percents_are_copied_per_group_of_the_branchs_tenant(migration, conn):
    month = {'period_start': date(2025, 1, 1), 'period_end': date(2025, 1, 31), 'updated_at': NOW}
    _setting(conn, **month, company_id=1, wax_pct=0.25, head_care_pct=0.1, cosmo_pct=0.5)
    _setting(conn, **month, company_id=2, camouflage_pct=0.05)

    _upgrade(migration, conn)

    copied = {
        (company_id, code, pct)
        for company_id, code, pct in conn.execute(text(
            'SELECT s.company_id, g.code, s.pct FROM plan_branch_group_settings s '
            'JOIN kpi_groups g ON g.id = s.group_id'
        ))
    }
    assert copied == {(1, 'wax_qty', 0.25), (1, 'head_care_qty', 0.1), (2, 'camouflage_qty', 0.05)}
    assert conn.execute(text('SELECT count(*) FROM plan_branch_settings WHERE cosmo_pct = 0.5')).scalar_one() == 1


def test_upgrade_drops_service_labels_once_they_are_read(migration, conn):
    _upgrade(migration, conn)

    assert 'service_labels' not in sa.inspect(conn).get_table_names()


def test_downgrade_drops_the_new_tables_and_restores_labels_for_catalog_pairs_in_active_extra_groups(migration, conn):
    _catalog(conn, 1, 10, 'Воск')  # wax: active, counts as extra
    _catalog(conn, 1, 11, 'Камуфляж')  # its group stops counting as extra
    _catalog(conn, 1, 12, 'Спа volcano')  # its group is archived
    _catalog(conn, 1, 13, 'Стрижка')  # reviewed without a group
    _sold(conn, 1, 1, 14, 'Воск', 1)  # a pair without a catalog row cannot have a label
    _upgrade(migration, conn)
    conn.execute(text("UPDATE kpi_groups SET counts_as_extra = 0 WHERE code = 'camouflage_qty'"))
    conn.execute(text("UPDATE kpi_groups SET is_active = 0 WHERE code = 'face_care_qty'"))

    with Operations.context(MigrationContext.configure(conn)):
        migration.downgrade()

    tables = set(sa.inspect(conn).get_table_names())
    assert not tables & {'kpi_groups', 'kpi_group_services', 'plan_branch_group_settings'}
    assert conn.execute(text('SELECT company_id, service_id, is_extra FROM service_labels')).all() == [(1, 10, 1)]
    inspector = sa.inspect(conn)
    assert inspector.get_pk_constraint('service_labels')['constrained_columns'] == ['service_id', 'company_id']
    assert {tuple(fk['constrained_columns']) for fk in inspector.get_foreign_keys('service_labels')} == {
        ('company_id',), ('company_id', 'service_id'),
    }
    assert {index['name'] for index in inspector.get_indexes('service_labels')} == {
        'ix_service_labels_company_id', 'ix_service_labels_is_extra',
    }


def test_upgrade_drops_the_four_percent_columns_and_downgrade_restores_them_from_the_groups(migration, conn):
    month = {'period_start': date(2025, 1, 1), 'period_end': date(2025, 1, 31), 'updated_at': NOW}
    _setting(conn, **month, company_id=1, wax_pct=0.25, head_care_pct=0.1, cosmo_pct=0.5)
    _setting(conn, **month, company_id=2, camouflage_pct=0.05)
    _upgrade(migration, conn)

    columns = {column['name'] for column in sa.inspect(conn).get_columns('plan_branch_settings')}
    assert not columns & {'wax_pct', 'head_care_pct', 'face_care_pct', 'camouflage_pct'}
    assert {'cosmo_pct', 'opz_pct', 'cosmo_price'} <= columns
    # Edited after the upgrade: the downgrade reads the group percents, not what the columns held before.
    conn.execute(text(
        "UPDATE plan_branch_group_settings SET pct = 0.3 WHERE company_id = 1 AND group_id = "
        "(SELECT id FROM kpi_groups WHERE portal_account_id = 1 AND code = 'wax_qty')"
    ))

    with Operations.context(MigrationContext.configure(conn)):
        migration.downgrade()

    restored = conn.execute(text(
        'SELECT company_id, wax_pct, head_care_pct, face_care_pct, camouflage_pct, cosmo_pct '
        'FROM plan_branch_settings ORDER BY company_id'
    )).all()
    assert restored == [(1, 0.3, 0.1, None, None, 0.5), (2, None, None, None, 0.05, None)]
