"""the «каждый пятый без звонка» switch of the «Клиенты» lists: the days a network kept it on

Adds `system.client_call_holdouts`: one row per stretch of days the switch of a network was on (`started_on`, and
`ended_on` once it was turned off). Who is left without a call is not stored: it is worked out from the person,
their latest visit and `started_on`. Nothing is seeded: the switch is off for every network until its owner turns
it on.

Downgrade drops the table: every network is back to «off» and the days it was on are forgotten.

Revision ID: 0070_client_call_holdouts
Revises: 0069_client_call_marks
"""

import sqlalchemy as sa
from alembic import op


revision = '0070_client_call_holdouts'
down_revision = '0069_client_call_marks'
branch_labels = None
depends_on = None

TABLE = 'client_call_holdouts'
SCHEMA = 'system'


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('portal_account_id', sa.Integer(), nullable=False),
        sa.Column('started_on', sa.Date(), nullable=False),
        sa.Column('ended_on', sa.Date(), nullable=True),
        sa.Column('started_at', sa.DateTime(), nullable=False),
        sa.Column('ended_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['portal_account_id'], ['system.portal_accounts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        schema=SCHEMA,
    )
    op.create_index('ix_client_call_holdouts_portal_account_id', TABLE, ['portal_account_id'], schema=SCHEMA)


def downgrade() -> None:
    op.drop_table(TABLE, schema=SCHEMA)
