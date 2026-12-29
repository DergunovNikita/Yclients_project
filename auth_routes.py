"""Portal authentication routes: registration, sessions, password and e-mail tokens, the public connection request."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from clock import utcnow
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import AfterValidator, BaseModel, EmailStr, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api_types import Int32Id
from auth_deps import forbid_demo, get_current_user, get_dashboard_access
from auth_hierarchy import PLATFORM_ADMIN_ROLE, TENANT_OWNER_ROLE
from auth_rate_limit import (
    AUTH_RATE_LIMIT_ROUTES,
    connect_request_allowed,
    demo_login_allowed,
    enforce_auth_rate_limit,
)
from auth_scope import (
    AccessContext,
    can_view_branch_payments,
    can_view_yandex_pay,
    has_capability,
    manual_fact_staff_keys,
)
from auth_service import (
    DUMMY_PASSWORD_HASH,
    PORTAL_PASSWORD_MIN_LENGTH,
    TOKEN_PURPOSE_RESET,
    TOKEN_PURPOSE_VERIFY,
    check_password_bytes,
    consume_email_token,
    create_access_token,
    email_cooldown_active,
    email_is_deliverable,
    hash_password,
    is_deliverable_portal_email,
    is_dismissed_in_yclients,
    load_user_access_branch_ids,
    normalize_email,
    send_connect_request_email,
    send_password_reset_email,
    send_verification_email,
    verify_password,
)
from auth_sessions import (
    REFRESH_COOKIE_NAME,
    bump_user_token_version,
    clear_auth_cookies,
    client_ip,
    enforce_csrf,
    issue_session,
    list_user_sessions,
    revoke_refresh,
    revoke_session_by_id,
    replace_password,
    revoke_user_sessions,
    rotate_session,
    set_auth_cookies,
)
from manual_fact_editor import manual_fact_entry_keys
from database import get_async_db, get_async_session_factory
from models import PortalUser
from payment_methods import DAILY_ENTRY_FROM
from yandex_pay_daily import has_yandex_pay_entry
from config import (
    AUTH_EMAIL_VERIFY_REQUIRED,
    AUTH_PUBLIC_REGISTRATION_ENABLED,
    CONNECT_REQUESTS_ENABLED,
    IS_PRODUCTION,
)

logger = logging.getLogger('yclients.auth')

router = APIRouter()


# bcrypt looks only at the first 72 bytes, so the limit is in bytes (not characters).
NewPassword = Annotated[
    str,
    Field(min_length=PORTAL_PASSWORD_MIN_LENGTH, max_length=128),
    AfterValidator(check_password_bytes),
]


class RegisterRequest(BaseModel):
    email: EmailStr
    password: NewPassword
    full_name: str | None = Field(default=None, max_length=255)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    # Over-long input is a plain 401 in verify_password; only the body size is capped here.
    password: str = Field(max_length=128)


class TokenRequest(BaseModel):
    token: str = Field(min_length=10, max_length=256)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=10, max_length=256)
    password: NewPassword


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


def _on_one_line(value: str) -> str:
    return ' '.join(value.split())


# A short text of the connection request is trimmed, length-checked, then folded onto one line of the letter:
# a line break typed into a field must not start a line of its own there.
_OneLine = AfterValidator(_on_one_line)


class ConnectRequest(BaseModel):
    """What a visitor of the selling page leaves to have a network connected."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100), _OneLine]
    contact: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=200), _OneLine]
    network: Annotated[str, StringConstraints(strip_whitespace=True, max_length=150), _OneLine] = ''
    branches: Literal['1', '2-5', '6-10', '11+'] | None = None
    # Personal data is taken only with the visitor's consent; the page links the policy next to the checkbox.
    consent: Literal[True]
    # The page hides this field from people, so only a script that fills every input sends it.
    trap: str = Field(default='', max_length=200)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(max_length=128)
    new_password: NewPassword


def _user_payload(
    user: PortalUser,
    branch_ids: list[int],
    manageable: bool | None = None,
    *,
    staff_id: int | None = None,
    manual_fact_scope: str | None = None,
    branch_payments_access: bool | None = None,
    yandex_pay_scope: str | None = None,
    yandex_pay_daily_from: str | None = None,
    needs_staff_link: bool = False,
    dismissed: bool = False,
    permissions: list[str] | None = None,
) -> dict:
    payload = {
        'id': user.id,
        'staff_id': staff_id,
        'manual_fact_scope': manual_fact_scope,
        'branch_payments_access': branch_payments_access,
        'yandex_pay_scope': yandex_pay_scope,
        # The «Яндекс Пэй» tab opens the by-day editor from this day on and the branch's monthly sums before it.
        'yandex_pay_daily_from': yandex_pay_daily_from,
        'email': user.email,
        'full_name': user.full_name,
        'role': user.role,
        'portal_account_id': user.portal_account_id,
        'is_active': user.is_active,
        'is_demo': bool(user.is_demo),
        'email_verified': user.email_verified_at is not None,
        'company_ids': branch_ids,
        'is_portal_user': True,
        'manageable': manageable,
        'password_changed': user.password_changed_at is not None,
        'needs_staff_link': needs_staff_link,
        # Linked to YClients and fired on every linked row: access is closed. Only the Team list fills it.
        'dismissed_in_yclients': dismissed,
        # Effective `role_capabilities` codes; only the caller's own `/auth/me` fills it, other payloads say `None`.
        'permissions': permissions,
    }
    return payload


@asynccontextmanager
async def _unique_conflict(db: AsyncSession, detail: str = 'Email already registered'):
    """A lost race on a unique index (the check-then-insert is not atomic) is the 409 the check would have given."""
    try:
        yield
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=detail) from exc


@router.post('/register')
async def register(body: RegisterRequest, request: Request, db: AsyncSession = Depends(get_async_db)):
    if not AUTH_PUBLIC_REGISTRATION_ENABLED:
        raise HTTPException(status_code=403, detail='Public registration is disabled')

    email = normalize_email(body.email)
    enforce_auth_rate_limit(request, AUTH_RATE_LIMIT_ROUTES['register'], email)
    existing = (await db.execute(select(PortalUser).where(PortalUser.email == email))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail='Email already registered')

    now = utcnow()
    user = PortalUser(
        portal_account_id=None,
        email=email,
        password_hash=await asyncio.to_thread(hash_password, body.password),
        full_name=body.full_name,
        role=TENANT_OWNER_ROLE,
        is_active=True,
        email_verified_at=None if AUTH_EMAIL_VERIFY_REQUIRED else now,
        created_at=now,
    )
    db.add(user)
    if AUTH_EMAIL_VERIFY_REQUIRED:
        async with _unique_conflict(db):
            await db.flush()
        try:
            await send_verification_email(db, user)
        except Exception as exc:
            raise HTTPException(status_code=503, detail='Email delivery failed') from exc
    else:
        async with _unique_conflict(db):
            await db.commit()
    return {
        'success': True,
        'message_key': 'register.verifySuccess' if AUTH_EMAIL_VERIFY_REQUIRED else 'register.success',
        'message': (
            'Регистрация успешна. Проверьте почту для подтверждения email.'
            if AUTH_EMAIL_VERIFY_REQUIRED
            else 'Регистрация успешна. Можно войти и подключить источник данных.'
        ),
    }


def _access_token_for(user: PortalUser, session_id: int) -> str:
    return create_access_token(user.id, user.role, user.token_version, session_id)


async def _finalize_session_response(db: AsyncSession, response: Response, user: PortalUser, session) -> dict:
    await db.commit()
    set_auth_cookies(response, session)
    branch_ids = await load_user_access_branch_ids(db, user)
    return {
        'success': True,
        'data': {'user': _user_payload(user, branch_ids)},
    }


@router.post('/login')
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    email = normalize_email(body.email)
    enforce_auth_rate_limit(request, AUTH_RATE_LIMIT_ROUTES['login'], email)
    user = (await db.execute(select(PortalUser).where(PortalUser.email == email))).scalar_one_or_none()
    token_version = user.token_version if user is not None else None
    password_matches = await asyncio.to_thread(
        verify_password, body.password, user.password_hash if user is not None else DUMMY_PASSWORD_HASH
    )
    if user is not None and password_matches:
        # The check above takes a quarter of a second. A password change, reset or «end all sessions» committed
        # meanwhile ends this login too; one that comes later waits on this lock and then deletes the new session.
        await db.refresh(user, with_for_update={'key_share': True})
        password_matches = user.token_version == token_version
    if user is None or not password_matches:
        logger.warning('login failed user_id=%s', user.id if user is not None else None)
        raise HTTPException(status_code=401, detail='Invalid email or password')
    if not user.is_active:
        raise HTTPException(status_code=403, detail='Account disabled')
    if await is_dismissed_in_yclients(db, user):
        # The SPA translates this detail (`errorMessage` in web/src/auth.js).
        raise HTTPException(status_code=403, detail='Account closed: the employee is dismissed in YClients')
    if AUTH_EMAIL_VERIFY_REQUIRED and user.email_verified_at is None:
        raise HTTPException(status_code=403, detail='Email verification required')

    user.last_login_at = utcnow()
    session = await issue_session(db, user, request, access_token_fn=_access_token_for)
    return await _finalize_session_response(db, response, user, session)


@router.post('/demo-login')
async def demo_login(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    """Passwordless login into the shared read-only demo tenant.

    Issues a normal session for the seeded demo owner (``is_demo=True``). Returns
    503 when the demo tenant has not been provisioned (see scripts/seed_demo.py).
    """
    if not demo_login_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail='Too many demo login attempts, try again shortly')

    user = (
        await db.execute(
            select(PortalUser)
            .where(
                PortalUser.is_demo.is_(True),
                PortalUser.role == TENANT_OWNER_ROLE,
                PortalUser.is_active.is_(True),
            )
            .order_by(PortalUser.id.asc())
            .limit(1)
        )
    ).scalars().first()
    if user is None:
        raise HTTPException(status_code=503, detail='Demo mode is not available')

    user.last_login_at = utcnow()
    session = await issue_session(db, user, request, access_token_fn=_access_token_for)
    return await _finalize_session_response(db, response, user, session)


@router.post('/connect-request')
async def connect_request(body: ConnectRequest, request: Request, db: AsyncSession = Depends(get_async_db)):
    """Mail a visitor's request to the platform admins, the people who create a network.

    The answer is the truth about the letter: a request that reached nobody is an error the visitor sees.
    The one exception is a filled trap field, which is told "sent" and mails nobody. Nothing is stored.
    """
    # Console mode prints the letter where a developer reads it; in production it prints no body, so nobody would.
    if not CONNECT_REQUESTS_ENABLED or (IS_PRODUCTION and not email_is_deliverable()):
        raise HTTPException(status_code=503, detail='Requests are not accepted right now')
    if body.trap:
        return {'success': True}
    if not connect_request_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail='Too many requests, try again later')
    emails = (
        await db.execute(
            select(PortalUser.email)
            .where(
                PortalUser.role == PLATFORM_ADMIN_ROLE,
                PortalUser.is_active.is_(True),
                PortalUser.is_demo.is_(False),
            )
            .order_by(PortalUser.id.asc())
        )
    ).scalars().all()
    # The letter can take seconds: the pool connection goes back before it is sent, not after.
    await db.rollback()
    # The bootstrap admin may sit on a synthetic address: not an inbox, and a refused recipient the mail service counts.
    recipients = [email for email in emails if is_deliverable_portal_email(email)]
    if not recipients:
        raise HTTPException(status_code=503, detail='Requests are not accepted right now')
    try:
        await asyncio.to_thread(
            send_connect_request_email,
            recipients,
            name=body.name,
            contact=body.contact,
            network=body.network,
            branches=body.branches or '',
        )
    except Exception as exc:
        logger.warning('connect request mail failed error=%s', type(exc).__name__)
        raise HTTPException(status_code=502, detail='The request could not be sent') from None
    logger.info('connect request mailed recipients=%s', len(recipients))
    return {'success': True}


@router.post('/refresh')
async def refresh(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    enforce_csrf(request)
    raw_refresh = request.cookies.get(REFRESH_COOKIE_NAME)
    if not raw_refresh:
        raise HTTPException(status_code=401, detail='Missing refresh token')
    user, session = await rotate_session(db, raw_refresh, request, access_token_fn=_access_token_for)
    return await _finalize_session_response(db, response, user, session)


@router.post('/logout')
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_async_db),
):
    enforce_csrf(request)
    raw_refresh = request.cookies.get(REFRESH_COOKIE_NAME)
    if raw_refresh:
        await revoke_refresh(db, raw_refresh)
        await db.commit()
    clear_auth_cookies(response)
    return {'success': True}


@router.post('/logout-all', dependencies=[Depends(forbid_demo)])
async def logout_all(
    response: Response,
    user: PortalUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    await revoke_user_sessions(db, user.id)
    bump_user_token_version(user)
    await db.commit()
    clear_auth_cookies(response)
    return {'success': True}


@router.get('/sessions')
async def list_sessions(
    user: PortalUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    sessions = await list_user_sessions(db, user.id, is_demo=user.is_demo)
    await db.commit()
    return {
        'success': True,
        'data': [
            {
                'id': item.id,
                'device_label': item.device_label,
                'created_at': item.created_at.isoformat() if item.created_at else None,
                'last_used_at': item.last_used_at.isoformat() if item.last_used_at else None,
                'expires_at': item.expires_at.isoformat() if item.expires_at else None,
            }
            for item in sessions
        ],
    }


@router.delete('/sessions/{session_id}', dependencies=[Depends(forbid_demo)])
async def delete_session(
    session_id: Int32Id,
    user: PortalUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    removed = await revoke_session_by_id(db, user.id, session_id)
    await db.commit()
    if not removed:
        raise HTTPException(status_code=404, detail='Session not found')
    return {'success': True}


async def _manual_fact_scope(
    db: AsyncSession,
    user: PortalUser,
    ctx: AccessContext,
) -> tuple[str, int | None]:
    """How the reviews / additional-OPZ tabs must open for this user, and their staff row.

    `branch` — every row of the assigned branches, `self` — only own rows, `none` — the tabs
    stay off the screen. The rows come from `manual_fact_staff_keys`, the same scope the
    editors enforce: deriving them a second time here is exactly how a tab that refuses to
    open appears, because the second copy misses the branch filter.
    """
    if ctx.user_id != user.id:
        # The cached context belongs to someone else (API key, dependency override): the
        # safe answer for an access decision is the one that shows nothing.
        return 'none', None
    if not has_capability(ctx, 'manual_facts.edit'):
        return 'none', None
    staff_keys = manual_fact_staff_keys(ctx)
    if staff_keys is None:
        return 'branch', None
    entry_keys = await manual_fact_entry_keys(db, staff_keys)
    return ('self' if entry_keys else 'none'), ctx.staff_id


async def _yandex_pay_scope(db: AsyncSession, user: PortalUser, ctx: AccessContext) -> str:
    """How the by-day Yandex Pay tab opens: `branch`, `self` (own rows) or `none`; same rule as the editor's gate."""
    if ctx.user_id != user.id:
        return 'none'
    staff_keys = manual_fact_staff_keys(ctx)
    if staff_keys is None:
        return 'branch' if can_view_yandex_pay(ctx) else 'none'
    return 'self' if await has_yandex_pay_entry(db, staff_keys) else 'none'


@router.get('/me')
async def me(
    user: PortalUser = Depends(get_current_user),
    ctx: AccessContext = Depends(get_dashboard_access),
    db: AsyncSession = Depends(get_async_db),
):
    branch_ids = await load_user_access_branch_ids(db, user)
    scope, staff_id = await _manual_fact_scope(db, user, ctx)
    return {
        'success': True,
        'data': _user_payload(
            user,
            branch_ids,
            manageable=None,
            staff_id=staff_id,
            manual_fact_scope=scope,
            # Same guard as `_manual_fact_scope`: a context cached for someone else shows nothing.
            branch_payments_access=ctx.user_id == user.id and can_view_branch_payments(ctx),
            yandex_pay_scope=await _yandex_pay_scope(db, user, ctx),
            yandex_pay_daily_from=DAILY_ENTRY_FROM.isoformat(),
            permissions=sorted(ctx.capabilities) if ctx.user_id == user.id else [],
        ),
    }


@router.post('/verify-email')
async def verify_email(body: TokenRequest, db: AsyncSession = Depends(get_async_db)):
    user = await consume_email_token(db, body.token, TOKEN_PURPOSE_VERIFY)
    if user is None:
        raise HTTPException(status_code=400, detail='Invalid or expired token')
    user.email_verified_at = utcnow()
    await db.commit()
    return {'success': True, 'message': 'Email подтверждён. Теперь можно войти в кабинет.'}


# (sender name, user id) -> monotonic time the mail was queued. The reset cooldown is stamped only after the
# mail has gone out, so without this a burst of requests lands inside the SMTP round trip, each passes the
# cooldown check and each queues its own mail. The time bounds the entry if a task is ever lost.
_auth_emails_in_flight: dict[tuple[str, int], float] = {}
_AUTH_EMAIL_IN_FLIGHT_SECONDS = 60.0


def _queue_auth_email(background_tasks: BackgroundTasks, user_id: int, sender) -> None:
    key = (getattr(sender, '__name__', repr(sender)), user_id)
    queued_at = _auth_emails_in_flight.get(key)
    now = time.monotonic()
    if queued_at is not None and now - queued_at < _AUTH_EMAIL_IN_FLIGHT_SECONDS:
        return
    _auth_emails_in_flight[key] = now
    background_tasks.add_task(_send_auth_email_after_response, user_id, sender)


async def _send_auth_email_after_response(user_id: int, sender) -> None:
    """Mail the user once the response is gone, so latency and SMTP errors never reveal the address exists.

    Runs on its own session: the request session may already be closed by the time a background task runs.
    """
    try:
        async with get_async_session_factory()() as session:
            user = await session.get(PortalUser, user_id)
            if user is not None:
                await sender(session, user)
    except Exception as exc:
        logger.warning('auth email failed user_id=%s error=%s', user_id, type(exc).__name__)
    finally:
        _auth_emails_in_flight.pop((getattr(sender, '__name__', repr(sender)), user_id), None)


@router.post('/forgot-password')
async def forgot_password(
    body: ForgotPasswordRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_async_db),
):
    email = normalize_email(body.email)
    enforce_auth_rate_limit(request, AUTH_RATE_LIMIT_ROUTES['forgot_password'], email)
    user = (await db.execute(select(PortalUser).where(PortalUser.email == email))).scalar_one_or_none()
    if user is not None and user.is_active and not email_cooldown_active(user.password_reset_sent_at):
        _queue_auth_email(background_tasks, user.id, send_password_reset_email)
    return {
        'success': True,
        'message': 'Если аккаунт с таким email существует, на почту отправлена ссылка для сброса пароля.',
    }


@router.post('/reset-password')
async def reset_password(
    body: ResetPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    enforce_auth_rate_limit(request, AUTH_RATE_LIMIT_ROUTES['reset_password'])
    user = await consume_email_token(db, body.token, TOKEN_PURPOSE_RESET)
    if user is None:
        raise HTTPException(status_code=400, detail='Invalid or expired token')
    await replace_password(db, user, await asyncio.to_thread(hash_password, body.password))
    await db.commit()
    return {'success': True, 'message': 'Пароль обновлён. Теперь можно войти в кабинет.'}


@router.post('/change-password', dependencies=[Depends(forbid_demo)])
async def change_password(
    request: Request,
    body: ChangePasswordRequest,
    user: PortalUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    enforce_auth_rate_limit(request, AUTH_RATE_LIMIT_ROUTES['change_password'], user.email)
    if not await asyncio.to_thread(verify_password, body.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail='Current password is incorrect')
    if body.current_password == body.new_password:
        raise HTTPException(status_code=400, detail='New password must differ from the current password')

    await replace_password(db, user, await asyncio.to_thread(hash_password, body.new_password))
    await db.commit()
    return {'success': True, 'message': 'Пароль успешно изменён. Войдите снова.'}
