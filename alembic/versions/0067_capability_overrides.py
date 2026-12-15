"""the owner's role x capability switches, stored next to the money-metric visibility of the same (tenant, role)

Adds the nullable JSON column `system.portal_metric_visibility.capability_overrides`, an object `{code: bool}`;
NULL means «defaults». `visible_codes` and the table name stay as they are: the previous release keeps reading the
migrated schema during a deploy. Downgrade drops the column; the switches are lost, the roles fall back to the
hard-coded defaults.

Revision ID: 0067_capability_overrides
Revises: 0066_kpi_group_history
"""

import sqlalchemy as sa
from alembic import op


revision = '0067_capability_overrides'
down_revision = '0066_kpi_group_history'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'portal_metric_visibility',
        sa.Column('capability_overrides', sa.JSON(), nullable=True),
        schema='system',
    )


def downgrade() -> None:
    op.drop_column('portal_metric_visibility', 'capability_overrides', schema='system')
