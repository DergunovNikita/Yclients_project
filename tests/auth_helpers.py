"""Helpers shared by the `test_auth_*` modules."""

from fastapi import Request
from httpx import ASGITransport, AsyncClient

from clock import utcnow
import api
from api import app
from auth_service import hash_password
from conftest import issue_access_token
from models import PortalUser


async def _seed_demo_owner(db, user_id: int = 90):
    db.add(
        PortalUser(
            id=user_id,
            portal_account_id=1,
            email='demo@portal.local',
            password_hash=hash_password('DemoSeed123!'),
            full_name='Demo',
            role='owner',
            is_active=True,
            is_demo=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    await db.commit()
    return user_id


class _Api:
    """Context manager: the app wired to the test session, one client."""

    def __init__(self, auth_db):
        self.auth_db = auth_db

    async def __aenter__(self):
        async def override_db():
            try:
                yield self.auth_db
            finally:
                # Production closes the request's session, so whatever the route did not commit is gone.
                await self.auth_db.rollback()

        app.dependency_overrides[api.get_async_db] = override_db
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url='http://test')
        return await self.client.__aenter__()

    async def __aexit__(self, *exc):
        await self.client.__aexit__(*exc)


async def _bearer(auth_db, user_id, role):
    return {'Authorization': f'Bearer {await issue_access_token(auth_db, user_id, role)}'}


def _request(headers: dict[str, str] | None = None, client_host: str = '198.51.100.10') -> Request:
    return Request({
        'type': 'http',
        'headers': [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        'client': (client_host, 12345),
        'scheme': 'https',
        'server': ('test', 443),
    })
