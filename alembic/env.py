from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from database import migration_connect_args
from models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata
# `include_schemas`: without it every `system` table reads as missing. Server defaults are not compared: production
# keeps database-side defaults on a few timestamp and flag columns that the models set from Python, and autogenerate
# would propose dropping or adding them every time. Keep in step with scripts/check_schema_drift.py.
COMPARE_OPTIONS = {'compare_type': True, 'include_schemas': True, 'compare_server_default': False}


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        **COMPARE_OPTIONS,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=migration_connect_args(config.get_main_option("sqlalchemy.url")),
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            **COMPARE_OPTIONS,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
