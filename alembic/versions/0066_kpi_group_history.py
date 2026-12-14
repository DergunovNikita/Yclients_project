"""history of KPI-group definitions: a closed month keeps the groups, flags and services it was counted with

Until now a group's «counts as extra» flag, its archive state and the group of a service were single values, so
changing one rewrote the extra-service figures (plan and fact) of every past month. This adds the validity dates that
make them versions:

- `kpi_group_periods(group_id, valid_from, valid_to, counts_as_extra, is_active)` — one row per stretch of a group's
  life, seeded with one row per existing group that has always held (`valid_from` 1970-01-01, `valid_to` 9999-01-01);
- `kpi_group_services` gets `valid_from` / `valid_to` and the primary key `(company_id, service_id, valid_from)`; every
  existing row becomes a stretch that has always held;
- `kpi_group_services` also gets `group_period_from`, the `valid_from` of the `kpi_group_periods` row of its group that
  the stretch lies in (NULL when the stretch has no group): a fact query joins the group's period by EQUALITY on that
  pointer, so the only date range against the visit stays the membership's own. A stretch never straddles a boundary
  of its group's periods; on upgrade that holds by construction, because every membership is one stretch from
  1970-01-01 and every group is one period from 1970-01-01, so the pointer is 1970-01-01 for every grouped stretch.
  From then on `kpi_group_admin` splits a stretch whenever its group's state changes.

Nothing a report shows changes on upgrade: every period still sees today's definition. From now on an edit closes the
current stretch at the first day of the current month and opens a new one there.

Upgrade ends with `ANALYZE` of the two tables: the planner has no statistics for the new columns, and a table this
small is never picked up by autovacuum.

Downgrade keeps only the stretch in force now (valid to 9999-01-01) of each service, drops the pointer and
`kpi_group_periods` (lossy: the history is gone, and past months read today's definition again, as before this
migration).

Revision ID: 0066_kpi_group_history
Revises: 0065_drop_verification_sent_at
"""

import sqlalchemy as sa
from alembic import op


revision = '0066_kpi_group_history'
down_revision = '0065_drop_verification_sent_at'
branch_labels = None
depends_on = None

HISTORY_START = '1970-01-01'
OPEN_END = '9999-01-01'


def upgrade() -> None:
    op.create_table(
        'kpi_group_periods',
        sa.Column('group_id', sa.Integer(), nullable=False),
        sa.Column('valid_from', sa.Date(), nullable=False),
        sa.Column('valid_to', sa.Date(), nullable=False, server_default=OPEN_END),
        sa.Column('counts_as_extra', sa.Boolean(), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(['group_id'], ['kpi_groups.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('group_id', 'valid_from'),
    )
    op.execute(
        sa.text(
            'INSERT INTO kpi_group_periods (group_id, valid_from, valid_to, counts_as_extra, is_active) '
            f"SELECT id, DATE '{HISTORY_START}', DATE '{OPEN_END}', counts_as_extra, is_active FROM kpi_groups"
        )
    )

    op.add_column(
        'kpi_group_services',
        sa.Column('valid_from', sa.Date(), nullable=False, server_default=HISTORY_START),
    )
    op.add_column(
        'kpi_group_services',
        sa.Column('valid_to', sa.Date(), nullable=False, server_default=OPEN_END),
    )
    op.drop_constraint('kpi_group_services_pkey', 'kpi_group_services', type_='primary')
    op.create_primary_key('kpi_group_services_pkey', 'kpi_group_services', ['company_id', 'service_id', 'valid_from'])

    op.add_column('kpi_group_services', sa.Column('group_period_from', sa.Date(), nullable=True))
    op.execute(
        sa.text(
            f"UPDATE kpi_group_services SET group_period_from = DATE '{HISTORY_START}' WHERE group_id IS NOT NULL"
        )
    )

    # The new columns and the new table have no statistics, and a table of nine rows never crosses autovacuum's analyze
    # threshold: without these the planner's plans for the fact link are guesses (measured: 171 ms -> over a minute).
    op.execute(sa.text('ANALYZE kpi_group_periods'))
    op.execute(sa.text('ANALYZE kpi_group_services'))


def downgrade() -> None:
    op.execute(sa.text(f"DELETE FROM kpi_group_services WHERE valid_to <> DATE '{OPEN_END}'"))
    op.drop_column('kpi_group_services', 'group_period_from')
    op.drop_constraint('kpi_group_services_pkey', 'kpi_group_services', type_='primary')
    op.create_primary_key('kpi_group_services_pkey', 'kpi_group_services', ['company_id', 'service_id'])
    op.drop_column('kpi_group_services', 'valid_to')
    op.drop_column('kpi_group_services', 'valid_from')
    op.drop_table('kpi_group_periods')
