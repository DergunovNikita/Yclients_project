"""`scripts/provision_staff_accounts.py`: the API's mail rule for bulk accounts, and no personal data in its log."""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select

from models import PortalUser, Staff
from scripts import provision_staff_accounts

NEW_STAFF_ID = 9101
NEW_EMAIL = 'zorblax.chair@example.com'
NEW_NAME = 'Zorblax Quux'
# `auth_db` already holds this login, so the staff row that carries it is skipped with an "already registered" reason.
TAKEN_STAFF_ID = 9102
TAKEN_EMAIL = 'manager@example.com'
TAKEN_NAME = 'Plugh Xyzzy'


def _use_session(monkeypatch, session):
    @asynccontextmanager
    async def open_session():
        yield session

    monkeypatch.setattr(provision_staff_accounts, 'open_session', open_session)


async def _account_email(session, staff_id):
    """The login of the account the staff row is linked to, if it has one."""
    return await session.scalar(
        select(PortalUser.email).join(Staff, Staff.portal_user_id == PortalUser.id).where(Staff.id == staff_id)
    )


async def _seed_staff(session):
    for staff_id, name, email in (
        (NEW_STAFF_ID, NEW_NAME, NEW_EMAIL),
        (TAKEN_STAFF_ID, TAKEN_NAME, TAKEN_EMAIL),
    ):
        session.add(Staff(id=staff_id, name=name, email=email, position='Барбер', company_id=1, fired=0, bookable=True))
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

    assert await _account_email(auth_db, NEW_STAFF_ID) is None
    assert await auth_db.scalar(select(PortalUser.id).where(PortalUser.email == NEW_EMAIL)) is None


@pytest.mark.asyncio
async def test_deliverable_mail_creates_accounts_and_the_log_carries_no_personal_data(auth_db, monkeypatch, capsys):
    await _seed_staff(auth_db)
    monkeypatch.setattr(provision_staff_accounts, 'email_is_deliverable', lambda: True)
    _use_session(monkeypatch, auth_db)

    assert await provision_staff_accounts.main() == 0

    # A dropped commit() is not caught here: on SQLite the first savepoint's RELEASE commits what the script never did.
    assert await _account_email(auth_db, NEW_STAFF_ID) == NEW_EMAIL
    # The skipped row (its login is taken) is the path whose reason text names an address.
    assert await _account_email(auth_db, TAKEN_STAFF_ID) is None
    captured = capsys.readouterr()
    log = captured.out + captured.err
    assert str(NEW_STAFF_ID) in log
    for personal in (NEW_EMAIL, NEW_NAME, TAKEN_EMAIL, TAKEN_NAME):
        assert personal not in log
