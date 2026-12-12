"""Provision portal accounts for all staff without login.

Prints ids and counts only: the log of a run may end up in a unit journal, and e-mails are personal data.
"""
from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from auth_service import email_is_deliverable
from config import DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER
from database import build_async_database_url
from portal_account_provision import provision_all_unlinked_staff


@asynccontextmanager
async def open_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(
        build_async_database_url(DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD), hide_parameters=True
    )
    try:
        async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as db:
            yield db
    finally:
        await engine.dispose()


async def main() -> int:
    # Before the database is even opened: accounts made here get no password, so the invite mail is their only way
    # in. The API refuses the same bulk creation for the same reason.
    if not email_is_deliverable():
        print('Bulk account creation needs e-mail delivery; nothing was created', file=sys.stderr)
        return 1

    async with open_session() as db:
        created, errors = await provision_all_unlinked_staff(db, allowed_company_ids=None)
        await db.commit()
    for item in created:
        print(f'created staff_id={item.staff_id} user_id={item.user_id}')
    # A skip reason can carry the taken e-mail address, so only the count is printed.
    print(f'Done. Created {len(created)} account(s), skipped {len(errors)}.')
    return 0


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
