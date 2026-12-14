"""The PostgreSQL mode of the `async_session` fixture (TEST_ASYNC_DATABASE_URL): what makes the suite pass there."""
import os

import pytest
from sqlalchemy.exc import IntegrityError

from clock import utcnow
from conftest import ASYNC_FOREIGN_KEYS_VARIABLE, async_postgres_url
from models import Company, PortalAccount

pytestmark = pytest.mark.skipif(not async_postgres_url(), reason='TEST_ASYNC_DATABASE_URL is not set')


@pytest.mark.asyncio
async def test_a_generated_id_does_not_collide_with_an_explicit_one_inserted_before_it(async_session):
    async_session.add(PortalAccount(id=5, label='explicit', created_at=utcnow()))
    await async_session.flush()
    generated = PortalAccount(label='generated', created_at=utcnow())
    async_session.add(generated)

    await async_session.flush()

    assert generated.id == 6


@pytest.mark.asyncio
async def test_foreign_keys_are_checked_only_when_the_run_asks_for_them(async_session):
    async_session.add(Company(id=1, title='Without a group', group_id=99))

    if os.environ.get(ASYNC_FOREIGN_KEYS_VARIABLE) == '1':
        with pytest.raises(IntegrityError):
            await async_session.flush()
    else:
        await async_session.flush()
