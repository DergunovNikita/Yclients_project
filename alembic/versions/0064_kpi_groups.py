"""KPI groups the tenant owner defines, their per-branch service membership and per-group plan percents

Adds `kpi_groups`, `kpi_group_services` and `plan_branch_group_settings`, and seeds them from what the code
reads today: every tenant with branches gets the four groups whose members used to be found by a title
substring (a frozen copy of those lists is below), and every (branch, service) pair is placed by the rule the
fact queries applied to a visit line: `coalesce(nullif(service_title, ''), catalog title)`, Python `lower()`.
A pair matching several groups goes to the one with the most units sold (printed to the migration log); a pair
matching none but labelled as extra in `service_labels` goes to a fifth group «Прочие доп. услуги», created for
a tenant only when someone lands in it; any other pair is stored as reviewed with no group (`group_id` NULL).
The saved `wax_pct` / `head_care_pct` / `face_care_pct` / `camouflage_pct` are copied per group and the four
columns are dropped. `service_labels` is dropped once it has been read: the flag of a group now carries its meaning.

Downgrade recreates `service_labels` in its 0056 shape and marks `is_extra` for every pair of the catalog that sits
in an active group counting as extra, restores the four percent columns from the group percents by group code, then
drops the three tables, and with them every group, membership and percent created since (lossy: which group a pair
was in is not kept, and percents of groups the owner added are lost).

Revision ID: 0064_kpi_groups
Revises: 0063_payment_daily_amounts
"""

from collections import defaultdict
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op


revision = '0064_kpi_groups'
down_revision = '0063_payment_daily_amounts'
branch_labels = None
depends_on = None

# Frozen copy of the substring lists of `dashboard_service` at the time of this migration, in group order.
SEEDED_GROUPS = (
    ('wax_qty', 'Воск', ('воск',)),
    ('camouflage_qty', 'Камуфляж', ('камуфляж',)),
    ('face_care_qty', 'Уход лицо', (
        'spa volcano',
        'спа volcano',
        'black mask',
        'спа для лица',
        'для лица',
        'уход за кожей лица',
        'уход за бородой и кожей лица',
        'кожей лица',
    )),
    ('head_care_qty', 'Уход голова', (
        'пилинг',
        'компл. мойка',
        'комплексное мытье головы',
        'комплексное мытьё головы',
        'мытье головы',
        'мытьё головы',
        'уход за гол',
        'уход за кожей головы',
        'кожей головы',
    )),
)
PCT_COLUMN_BY_CODE = {
    'wax_qty': 'wax_pct',
    'camouflage_qty': 'camouflage_pct',
    'face_care_qty': 'face_care_pct',
    'head_care_qty': 'head_care_pct',
}
OTHER_EXTRA_TITLE = 'Прочие доп. услуги'


def _matching_codes(title: str) -> set[str]:
    haystack = title.lower()
    return {code for code, _, parts in SEEDED_GROUPS if any(part in haystack for part in parts)}


def _create_tables() -> None:
    op.create_table(
        'kpi_groups',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('portal_account_id', sa.Integer(), nullable=False),
        sa.Column('code', sa.String(), nullable=False),
        sa.Column('title', sa.String(), nullable=False),
        sa.Column('counts_as_extra', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('sort_order', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['portal_account_id'], ['system.portal_accounts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('uq_kpi_groups_account_code', 'kpi_groups', ['portal_account_id', 'code'], unique=True)

    op.create_table(
        'kpi_group_services',
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('service_id', sa.Integer(), nullable=False),
        sa.Column('group_id', sa.Integer(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['group_id'], ['kpi_groups.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('company_id', 'service_id'),
    )
    op.create_index('ix_kpi_group_services_group_id', 'kpi_group_services', ['group_id'])

    op.create_table(
        'plan_branch_group_settings',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('period_start', sa.Date(), nullable=False),
        sa.Column('period_end', sa.Date(), nullable=False),
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('group_id', sa.Integer(), nullable=False),
        sa.Column('pct', sa.Float(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['group_id'], ['kpi_groups.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_plan_branch_group_settings_company_id', 'plan_branch_group_settings', ['company_id'])
    op.create_index('ix_plan_branch_group_settings_group_id', 'plan_branch_group_settings', ['group_id'])
    op.create_index(
        'uq_plan_branch_group_setting_period_company_group',
        'plan_branch_group_settings',
        ['period_start', 'period_end', 'company_id', 'group_id'],
        unique=True,
    )


def _insert_group(bind, now, tenant_id: int, code: str, title: str, sort_order: int) -> int:
    bind.execute(
        sa.text(
            'INSERT INTO kpi_groups (portal_account_id, code, title, counts_as_extra, is_active, sort_order, '
            'created_at, updated_at) VALUES (:tenant, :code, :title, true, true, :sort_order, :now, :now)'
        ),
        {'tenant': tenant_id, 'code': code, 'title': title, 'sort_order': sort_order, 'now': now},
    )
    return bind.execute(
        sa.text('SELECT id FROM kpi_groups WHERE portal_account_id = :tenant AND code = :code'),
        {'tenant': tenant_id, 'code': code},
    ).scalar_one()


def _pair_facts(bind):
    """Per (branch, service): its titles and the units sold under each line title."""
    titles: dict[tuple[int, int], set[str]] = defaultdict(set)
    units: dict[tuple[int, int], dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for company_id, service_id, title in bind.execute(
        sa.text('SELECT company_id, service_id, title FROM service_catalog')
    ):
        titles[(company_id, service_id)].add(title or '')
    catalog_titles = {key: next(iter(value)) for key, value in titles.items()}
    rows = bind.execute(sa.text(
        'SELECT a.company_id, t.service_id, t.service_title, COALESCE(SUM(t.amount), 0) '
        'FROM transactions t JOIN appointments a ON a.id = t.appointment_id '
        'WHERE t.service_id IS NOT NULL AND a.company_id IS NOT NULL '
        'GROUP BY a.company_id, t.service_id, t.service_title'
    ))
    for company_id, service_id, own_title, amount in rows:
        key = (company_id, service_id)
        titles.setdefault(key, set())
        if own_title:
            titles[key].add(own_title)
        line_title = own_title or catalog_titles.get(key, '')
        units[key][line_title] += float(amount or 0)
    return titles, units


def _seed(bind) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    tenant_by_company = dict(bind.execute(
        sa.text('SELECT id, portal_account_id FROM companies WHERE portal_account_id IS NOT NULL')
    ).all())
    if not tenant_by_company:
        return
    group_ids: dict[tuple[int, str], int] = {}
    for tenant_id in sorted(set(tenant_by_company.values())):
        for order, (code, title, _) in enumerate(SEEDED_GROUPS, start=1):
            group_ids[(tenant_id, code)] = _insert_group(bind, now, tenant_id, code, title, order)

    labelled_extra = {
        (company_id, service_id)
        for company_id, service_id in bind.execute(
            sa.text('SELECT company_id, service_id FROM service_labels WHERE is_extra')
        )
    }
    titles, units = _pair_facts(bind)
    other_group_ids: dict[int, int] = {}
    rows = []
    for key in sorted(titles):
        company_id, service_id = key
        tenant_id = tenant_by_company.get(company_id)
        if tenant_id is None:
            continue
        matched = set().union(*(_matching_codes(title) for title in titles[key])) if titles[key] else set()
        group_id = None
        if len(matched) == 1:
            group_id = group_ids[(tenant_id, next(iter(matched)))]
        elif matched:
            sold = {
                code: sum(amount for title, amount in units[key].items() if code in _matching_codes(title))
                for code in matched
            }
            order = [code for code, _, _ in SEEDED_GROUPS]
            winner = max(sorted(matched, key=order.index), key=lambda code: sold[code])
            group_id = group_ids[(tenant_id, winner)]
            print(
                f'kpi_groups: branch {company_id} service {service_id} matches {sorted(matched)}, '
                f'placed in {winner} (units {sold})'
            )
        elif key in labelled_extra:
            if tenant_id not in other_group_ids:
                created = _insert_group(bind, now, tenant_id, 'kpi_pending', OTHER_EXTRA_TITLE, len(SEEDED_GROUPS) + 1)
                bind.execute(
                    sa.text('UPDATE kpi_groups SET code = :code WHERE id = :id'),
                    {'code': f'kpi_{created}', 'id': created},
                )
                other_group_ids[tenant_id] = created
            group_id = other_group_ids[tenant_id]
        rows.append({'company_id': company_id, 'service_id': service_id, 'group_id': group_id, 'now': now})
    if rows:
        bind.execute(
            sa.text(
                'INSERT INTO kpi_group_services (company_id, service_id, group_id, updated_at) '
                'VALUES (:company_id, :service_id, :group_id, :now)'
            ),
            rows,
        )

    for code, column in PCT_COLUMN_BY_CODE.items():
        bind.execute(sa.text(
            'INSERT INTO plan_branch_group_settings (period_start, period_end, company_id, group_id, pct, updated_at) '
            f'SELECT s.period_start, s.period_end, s.company_id, g.id, s.{column}, s.updated_at '
            'FROM plan_branch_settings s JOIN companies c ON c.id = s.company_id '
            'JOIN kpi_groups g ON g.portal_account_id = c.portal_account_id AND g.code = :code '
            f'WHERE s.{column} IS NOT NULL'
        ), {'code': code})


def upgrade() -> None:
    _create_tables()
    if not op.get_context().as_sql:
        _seed(op.get_bind())
    for column in PCT_COLUMN_BY_CODE.values():
        op.drop_column('plan_branch_settings', column)
    op.drop_table('service_labels')


def _restore_service_labels() -> None:
    op.create_table(
        'service_labels',
        sa.Column('service_id', sa.Integer(), nullable=False),
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('is_extra', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('source', sa.String(), nullable=True, server_default='google_sheet'),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.PrimaryKeyConstraint('service_id', 'company_id', name='service_labels_pkey'),
        sa.ForeignKeyConstraint(['company_id'], ['companies.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['company_id', 'service_id'],
            ['service_catalog.company_id', 'service_catalog.service_id'],
            name='service_labels_company_id_service_id_fkey',
            ondelete='CASCADE',
        ),
    )
    op.create_index('ix_service_labels_company_id', 'service_labels', ['company_id'])
    op.create_index('ix_service_labels_is_extra', 'service_labels', ['is_extra'])
    op.execute(
        "INSERT INTO service_labels (service_id, company_id, is_extra, source, updated_at) "
        "SELECT m.service_id, m.company_id, true, 'dashboard', m.updated_at "
        'FROM kpi_group_services m '
        'JOIN service_catalog c ON c.company_id = m.company_id AND c.service_id = m.service_id '
        'JOIN kpi_groups g ON g.id = m.group_id '
        'WHERE g.is_active AND g.counts_as_extra'
    )


def _restore_pct_columns() -> None:
    for column in PCT_COLUMN_BY_CODE.values():
        op.add_column('plan_branch_settings', sa.Column(column, sa.Float(), nullable=True))
    if op.get_context().as_sql:
        return
    for code, column in PCT_COLUMN_BY_CODE.items():
        op.get_bind().execute(sa.text(
            f'UPDATE plan_branch_settings SET {column} = ('
            'SELECT g.pct FROM plan_branch_group_settings g '
            'JOIN kpi_groups k ON k.id = g.group_id AND k.code = :code '
            'JOIN companies c ON c.id = plan_branch_settings.company_id '
            'AND c.portal_account_id = k.portal_account_id '
            'WHERE g.period_start = plan_branch_settings.period_start '
            'AND g.period_end = plan_branch_settings.period_end '
            'AND g.company_id = plan_branch_settings.company_id)'
        ), {'code': code})


def downgrade() -> None:
    _restore_service_labels()
    _restore_pct_columns()
    op.drop_table('plan_branch_group_settings')
    op.drop_table('kpi_group_services')
    op.drop_table('kpi_groups')
