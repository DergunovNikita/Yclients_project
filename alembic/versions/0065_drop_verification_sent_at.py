"""drop `portal_users.email_verification_sent_at`, written by the verification mail and read by nothing

The resend cooldown works on `password_reset_sent_at` alone; this column was added next to it by `0024` and never
used. Downgrade puts it back as a nullable column; its values are not restored (nothing read them).

Revision ID: 0065_drop_verification_sent_at
Revises: 0064_kpi_groups
"""

import sqlalchemy as sa
from alembic import op


revision = '0065_drop_verification_sent_at'
down_revision = '0064_kpi_groups'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column('portal_users', 'email_verification_sent_at', schema='system')


def downgrade() -> None:
    op.add_column(
        'portal_users',
        sa.Column('email_verification_sent_at', sa.DateTime(), nullable=True),
        schema='system',
    )
