"""add by-day Yandex Pay amounts per staff row

From 2026-12-01 administrators enter their own Yandex Pay per day (`manual_payment_daily_amounts`); the monthly
branch totals of earlier months stay in `manual_payment_amounts`, untouched.

Revision ID: 0063_payment_daily_amounts
Revises: 0062_portal_mirror_source
"""

import sqlalchemy as sa
from alembic import op


revision = '0063_payment_daily_amounts'
down_revision = '0062_portal_mirror_source'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'manual_payment_daily_amounts',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('staff_id', sa.Integer(), nullable=False),
        sa.Column('method_code', sa.String(length=32), nullable=False),
        sa.Column('amount', sa.Numeric(14, 2), nullable=False),
        sa.Column('source', sa.String(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('updated_by_user_id', sa.Integer(), nullable=True),
        sa.CheckConstraint('amount >= 0', name='ck_manual_payment_daily_amount_non_negative'),
        sa.ForeignKeyConstraint(['company_id'], ['public.companies.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['staff_id'], ['public.staff.id']),
        sa.PrimaryKeyConstraint('id'),
        schema='public',
    )
    op.create_index(
        'ix_manual_payment_daily_amounts_company_id', 'manual_payment_daily_amounts', ['company_id'], schema='public'
    )
    op.create_index(
        'ix_manual_payment_daily_amounts_staff_id', 'manual_payment_daily_amounts', ['staff_id'], schema='public'
    )
    op.create_index(
        'uq_manual_payment_daily_day_company_staff_method',
        'manual_payment_daily_amounts',
        ['day', 'company_id', 'staff_id', 'method_code'],
        unique=True,
        schema='public',
    )


def downgrade() -> None:
    op.drop_table('manual_payment_daily_amounts', schema='public')
