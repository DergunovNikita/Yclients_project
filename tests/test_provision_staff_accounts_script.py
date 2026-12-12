"""`scripts/provision_staff_accounts.py`: the API's mail rule for bulk accounts, and no personal data in its log."""

from contextlib import asynccontextmanager

import pytest

from models import PortalUser, Staff
from scripts import provision_staff_accounts

NEW_EMAIL = 'zorblax.chair@example.com'
NEW_NAME = 'Zorblax Quux'
# `auth_db` already holds this login, so the staff row that carries it is skipped with an "already registered" reason.
TAKEN_EMAIL = 'manager@example.com'
TAKEN_NAME = 'Plugh Xyzzy'


def _use_session(monkeypatch, session):
    @asynccontextmanager
    async def open_session():
        yield session

    monkeypatch.setattr(provision_staff_accounts, 'open_session', open_session)


async def _seed_staff(session):
    session.add_all([
        Staff(id=9101, name=NEW_NAME, email=NEW_EMAIL, position='Барбер', company_id=1, fired=0, bookable=True),
        Staff(id=9102, name=TAKEN_NAME, email=TAKEN_EMAIL, position='Барбер', company_id=1, fired=0, bookable=True),
    ])
    await session.commit()


@pytest.mark.asyncio
async def test_without_deliverable_mail_nothing_is_created_and_the_database_is_not_opened(auth_db, monkeypatch):
    # The accounts get no password: an invite that reaches nobody leaves them locked out while the run reports success.
    await _seed_staff(auth_db)
    monkeypatch.setattr(provision_staff_accounts, 'email_is_deliverable', lambda: False)

    @asynccontextmanager
    async def database_must_stay_closed():
        raise AssertionError('the database was opened although mail cannot be delivered')
        yield

    monkeypatch.setattr(provision_staff_accounts, 'open_session', database_must_stay_closed)

    assert await provision_staff_accounts.main() != 0

    assert await auth_db.get(PortalUser, 9101) is None
    assert (await auth_db.get(Staff, 9101)).portal_user_id is None


@pytest.mark.asyncio
async def test_deliverable_mail_creates_accounts_and_the_log_carries_no_personal_data(auth_db, monkeypatch, capsys):
    await _seed_staff(auth_db)
    monkeypatch.setattr(provision_staff_accounts, 'email_is_deliverable', lambda: True)
    _use_session(monkeypatch, auth_db)

    assert await provision_staff_accounts.main() == 0

    assert (await auth_db.get(PortalUser, 9101)).email == NEW_EMAIL
    assert (await auth_db.get(Staff, 9101)).portal_user_id == 9101
    # The skipped row (its login is taken) is the path whose reason text names an address.
    assert await auth_db.get(PortalUser, 9102) is None
    captured = capsys.readouterr()
    log = captured.out + captured.err
    assert '9101' in log
    for personal in (NEW_EMAIL, NEW_NAME, TAKEN_EMAIL, TAKEN_NAME):
        assert personal not in log
