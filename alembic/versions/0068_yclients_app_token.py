"""a YClients credential can hold an application token (JWT) instead of a partner token and a login

YClients switches the old partner tokens off on 2027-01-25; from then on a credential is one application token.
Adds the nullable `system.yclients_credentials.app_token_encrypted` and `app_token_expires_at`, and lets the three
secrets of the old scheme be NULL, so a credential can be created with the token alone. Nothing is rewritten: the
existing rows keep their secrets and keep working the old way until a token is saved for them, and the previous
release reads the migrated schema unchanged during a deploy.

Downgrade drops the two columns — every stored application token with them, and YClients shows a token only once —
and makes the old three NOT NULL again; a credential that has only a token gets empty strings there: the old code
cannot run it either way, and it shows up as «needs re-authentication». After 2027-01-25 the old scheme no longer
works, so a downgrade then stops the sync until the tokens are issued again.

Revision ID: 0068_yclients_app_token
Revises: 0067_capability_overrides
"""

import sqlalchemy as sa
from alembic import op


revision = '0068_yclients_app_token'
down_revision = '0067_capability_overrides'
branch_labels = None
depends_on = None

TABLE = 'yclients_credentials'
SCHEMA = 'system'
LOGIN_SECRETS = ('partner_token_encrypted', 'login_encrypted', 'password_encrypted')


def upgrade() -> None:
    op.add_column(TABLE, sa.Column('app_token_encrypted', sa.Text(), nullable=True), schema=SCHEMA)
    op.add_column(TABLE, sa.Column('app_token_expires_at', sa.DateTime(), nullable=True), schema=SCHEMA)
    for column in LOGIN_SECRETS:
        op.alter_column(TABLE, column, existing_type=sa.Text(), nullable=True, schema=SCHEMA)


def downgrade() -> None:
    credentials = sa.table(TABLE, *(sa.column(name, sa.Text()) for name in LOGIN_SECRETS), schema=SCHEMA)
    for column in LOGIN_SECRETS:
        op.execute(credentials.update().where(credentials.c[column].is_(None)).values({column: ''}))
        op.alter_column(TABLE, column, existing_type=sa.Text(), nullable=False, schema=SCHEMA)
    op.drop_column(TABLE, 'app_token_expires_at', schema=SCHEMA)
    op.drop_column(TABLE, 'app_token_encrypted', schema=SCHEMA)
