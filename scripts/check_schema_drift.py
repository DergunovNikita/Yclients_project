"""Compare the models with the schema of a migrated database and print every difference.

`bootstrap_db` and the PostgreSQL test database are built from the models, production from the migrations; nothing
else keeps the two in step. Point this at a LOCAL copy of production after `python migrate.py` (it only reads the
catalog, but production is not the place to run it):

    SCHEMA_DRIFT_DATABASE_URL=postgresql+psycopg2://user@127.0.0.1:5433/yclients_db python scripts/check_schema_drift.py

Exit code 1 when anything differs beyond ALLOWED. Not compared: server defaults (the database carries defaults on a
few timestamp and flag columns that the models set in Python), CHECK constraints and the names of unnamed UNIQUE
constraints.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from models import Base

URL_ENV = 'SCHEMA_DRIFT_DATABASE_URL'

# Differences accepted on purpose: a substring of the printed difference, with the reason next to it. Empty: the
# models and the migrated schema agree on foreign keys, unique constraints, index names and column types.
ALLOWED: tuple[str, ...] = ()


def _flatten(diffs) -> list[tuple]:
    flat: list[tuple] = []
    for diff in diffs:
        flat.extend(_flatten(diff) if isinstance(diff, list) else [diff])
    return flat


def describe(diff: tuple) -> str:
    """`add_fk: table(columns) name=… -> referred ondelete=…`; anything that is not a constraint or index as is."""
    op, item = diff[0], diff[1]
    table = getattr(item, 'table', None)
    if table is None:
        return str(diff)[:300]
    columns = ', '.join(column.name for column in item.columns)
    text = f'{op}: {table.fullname}({columns}) name={item.name}'
    if op.endswith('_fk'):
        text += f' -> {item.referred_table.fullname} ondelete={item.ondelete}'
    return text


def unexpected_differences(diffs, allowed: tuple[str, ...] = ALLOWED) -> list[str]:
    described = [describe(diff) for diff in _flatten(diffs)]
    return [text for text in described if not any(part in text for part in allowed)]


def schema_drift(engine: Engine) -> list[str]:
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={'compare_type': True, 'compare_server_default': False, 'include_schemas': True}
        )
        return unexpected_differences(compare_metadata(context, Base.metadata))


def main() -> int:
    url = os.environ.get(URL_ENV)
    if not url:
        print(f'Set {URL_ENV} to the database to compare with (a local copy of production, after migrate.py).')
        return 2
    engine = create_engine(url)
    try:
        drift = schema_drift(engine)
    finally:
        engine.dispose()
    for line in drift:
        print(line)
    print(f'{len(drift)} difference(s) between the models and the database')
    return 1 if drift else 0


if __name__ == '__main__':
    raise SystemExit(main())
