"""the call log of the «Клиенты» lists: one row per outcome an administrator marks after calling a client

Adds `system.client_call_marks`. A mark names the person the way the client statuses do (network, a stand-in for a
branch outside any network, phone or card), the outcome, the day it returns the client to the list and what the
server knew about the person at that moment. Nothing is seeded: the log starts empty.

Downgrade drops the table and every mark with it.

Revision ID: 0069_client_call_marks
Revises: 0068_yclients_app_token
"""

import sqlalchemy as sa
from alembic import op


revision = '0069_client_call_marks'
down_revision = '0068_yclients_app_token'
branch_labels = None
depends_on = None

TABLE = 'client_call_marks'
SCHEMA = 'system'


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('portal_account_id', sa.Integer(), nullable=True),
        sa.Column('solo_branch_id', sa.Integer(), nullable=False),
        sa.Column('person_key', sa.String(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('outcome', sa.String(length=16), nullable=False),
        sa.Column('return_on', sa.Date(), nullable=True),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('visit_days', sa.Integer(), nullable=False),
        sa.Column('days_since', sa.Integer(), nullable=False),
        sa.Column('rhythm_days', sa.Integer(), nullable=True),
        sa.Column('last_visit', sa.Date(), nullable=False),
        sa.Column('marked_at', sa.DateTime(), nullable=False),
        sa.Column('mark_day', sa.Date(), nullable=False),
        sa.Column('author_user_id', sa.Integer(), nullable=True),
        sa.Column('author_name', sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(['portal_account_id'], ['system.portal_accounts.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['company_id'], ['public.companies.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['author_user_id'], ['system.portal_users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        schema=SCHEMA,
    )
    op.create_index(
        'ix_client_call_marks_account_last_visit', TABLE, ['portal_account_id', 'last_visit'], schema=SCHEMA
    )
    op.create_index('ix_client_call_marks_company_day', TABLE, ['company_id', 'mark_day'], schema=SCHEMA)
    op.create_index('ix_client_call_marks_author_user_id', TABLE, ['author_user_id'], schema=SCHEMA)


def downgrade() -> None:
    op.drop_table(TABLE, schema=SCHEMA)
