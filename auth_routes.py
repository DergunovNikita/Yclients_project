"""Portal authentication and user administration routes."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from clock import utcnow
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response
from pydantic import AfterValidator, BaseModel, EmailStr, Field
from sqlalchemy import func, inspect as sa_inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api_types import Int32Id
from auth_deps import forbid_demo, get_current_user, get_dashboard_access, require_roles
from auth_hierarchy import (
    USER_ADMIN_ROLES,
    assignable_roles,
    assert_can_assign_role,
    assert_can_manage_user,
    can_list_user,
    can_manage_user,
    validate_company_ids_for_role,
)
from auth_scope import (
    BRANCH_SCOPE_ROLES,
    AccessContext,
    can_view_branch_payments,
    can_view_yandex_pay,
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
    generate_bootstrap_password,
    hash_password,
    invalidate_email_tokens,
    load_portal_account_branch_ids,
    load_user_access_branch_ids,
    normalize_email,
    send_password_reset_email,
    send_account_invite_email,
    is_deliverable_portal_email,
    send_verification_email,
    set_user_branches,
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
from dashboard_service import manual_fact_entry_keys
from database import get_async_db, get_async_session_factory
from models import Company, PortalAccount, PortalBranch, PortalUser, PortalUserBranch, Staff, is_service_staff_name
from payment_methods import DAILY_ENTRY_FROM
from portal_audit import log_portal_audit
from yandex_pay_daily import has_yandex_pay_entry
from portal_account_provision import (
    ProvisionConflict,
    provision_all_unlinked_staff,
    provision_staff_account,
    role_for_staff,
)
from portal_staff_link import (
    LINKABLE_ROLES,
    StaffLinkConflict,
    StaffLinkNotFound,
    StaffLinkRefused,
    link_staff,
    list_staff_links,
    unlink_staff,
)
from portal_staff_sync import (
    detach_portal_user_staff,
    is_mirror_row,
    list_unlinked_staff,
    sync_all_portal_users_staff,
    sync_portal_user_staff,
    yclients_staff_clause,
)
from yclients_credential_routes import router as credential_router
from config import (
    AUTH_EMAIL_VERIFY_REQUIRED,
    AUTH_PUBLIC_REGISTRATION_ENABLED,
    AUTH_RATE_LIMIT_IP_MAX_REQUESTS,
    AUTH_RATE_LIMIT_MAX_REQUESTS,
    AUTH_RATE_LIMIT_WINDOW_SECONDS,
)

logger = logging.getLogger('yclients.auth')

router = APIRouter()
# YClients credential admin (create/list/update/delete/test) lives in its own router; mounted
# here so it rides along under both `/auth` and `/dashboard/auth` (see api.py) with no change
# there.
router.include_router(credential_router)
AUTH_RATE_LIMIT_ROUTES = {
    'login': '/auth/login',
    'register': '/auth/register',
    'forgot_password': '/auth/forgot-password',
    'reset_password': '/auth/reset-password',
    'change_password': '/auth/change-password',
}


# bcrypt looks only at the first 72 bytes, so the limit is in bytes (not characters).
NewPassword = Annotated[
    str,
    Field(min_length=PORTAL_PASSWORD_MIN_LENGTH, max_length=128),
    AfterValidator(check_password_bytes),
]
CompanyIds = Annotated[list[Int32Id], Field(max_length=200)]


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


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(max_length=128)
    new_password: NewPassword


class AdminStaffCreateAccountRequest(BaseModel):
    email: EmailStr | None = None
    role: str | None = None
    password: NewPassword | None = None
    company_ids: CompanyIds | None = None


class DistributeCredentialsRequest(BaseModel):
    user_ids: list[Int32Id] = Field(min_length=1, max_length=500)


class AdminUserUpdateRequest(BaseModel):
    email: EmailStr | None = None
    role: str | None = None
    is_active: bool | None = None
    full_name: str | None = Field(default=None, max_length=255)
    company_ids: CompanyIds | None = None


class AdminStaffLinkRequest(BaseModel):
    staff_id: Int32Id


class AdminUserCreateRequest(BaseModel):
    email: EmailStr
    password: NewPassword | None = None
    full_name: str | None = Field(default=None, max_length=255)
    role: str
    portal_account_id: Int32Id | None = None
    company_ids: CompanyIds = Field(default_factory=list)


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
    }
    return payload


def _staff_payload(staff: Staff) -> dict:
    email = normalize_email(staff.email or '') if staff.email else ''
    can_create_account = bool(email and is_deliverable_portal_email(email))
    return {
        'id': None,
        'staff_id': staff.id,
        'email': email or '—',
        'full_name': staff.name,
        'role': 'staff',
        'position': staff.position,
        'is_active': True,
        'email_verified': False,
        'company_ids': [staff.company_id],
        'is_portal_user': False,
        # Only rows of the actor's own branches are listed, and only user admins reach the route.
        'manageable': True,
        'can_create_account': can_create_account,
        # What the role picker should land on. Derived here so the browser never has to own a
        # second copy of the rule — the two cannot agree on a title like «Барбер-администратор».
        'suggested_role': role_for_staff(staff),
    }


async def _load_manageable_staff(
    db: AsyncSession,
    staff_id: int,
    actor_branch_ids: list[int],
) -> Staff:
    staff = (
        await db.execute(
            select(Staff).where(
                Staff.id == staff_id,
                Staff.portal_user_id.is_(None),
                Staff.fired == 0,
                yclients_staff_clause(),
            )
        )
    ).scalar_one_or_none()
    if staff is None:
        raise HTTPException(status_code=404, detail='Staff member not found')
    if staff.company_id not in actor_branch_ids:
        # 404 for every role: "exists in a branch you cannot reach" must look like "does not exist".
        raise HTTPException(status_code=404, detail='Staff member not found')
    if is_service_staff_name(staff.name):
        raise HTTPException(status_code=400, detail='Service staff rows cannot have an account')
    return staff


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
        role='owner',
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


def _session_payload(user: PortalUser, branch_ids: list[int], csrf_token: str) -> dict:
    return {
        'csrf_token': csrf_token,
        'user': _user_payload(user, branch_ids),
    }


async def _finalize_session_response(db: AsyncSession, response: Response, user: PortalUser, session) -> dict:
    await db.commit()
    set_auth_cookies(response, session)
    branch_ids = await load_user_access_branch_ids(db, user)
    return {
        'success': True,
        'data': _session_payload(user, branch_ids, session.csrf_token),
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
    password_matches = await asyncio.to_thread(
        verify_password, body.password, user.password_hash if user is not None else DUMMY_PASSWORD_HASH
    )
    if user is None or not password_matches:
        logger.warning('login failed user_id=%s', user.id if user is not None else None)
        raise HTTPException(status_code=401, detail='Invalid email or password')
    if not user.is_active:
        raise HTTPException(status_code=403, detail='Account disabled')
    if AUTH_EMAIL_VERIFY_REQUIRED and user.email_verified_at is None:
        raise HTTPException(status_code=403, detail='Email verification required')

    user.last_login_at = utcnow()
    session = await issue_session(db, user, request, access_token_fn=_access_token_for)
    return await _finalize_session_response(db, response, user, session)


# Best-effort in-memory rate limits (per process, per client IP): demo login caps refresh-token
# churn from abuse, the auth buckets slow password guessing. No dependency, no shared state.
_DEMO_LOGIN_WINDOW_SECONDS = 60.0
_DEMO_LOGIN_MAX_PER_WINDOW = 10
_RATE_LIMIT_SWEEP_INTERVAL_SECONDS = 60.0
_demo_login_hits: dict[str, list[float]] = {}
_auth_rate_limit_hits: dict[tuple[str, str, str, str], list[float]] = {}
_last_rate_limit_sweep = 0.0


def _sweep_idle_rate_limit_keys(now: float) -> None:
    """Drop keys whose every hit left the window; touched keys are pruned on access instead."""
    global _last_rate_limit_sweep
    if now - _last_rate_limit_sweep < _RATE_LIMIT_SWEEP_INTERVAL_SECONDS:
        return
    _last_rate_limit_sweep = now
    for hits, window_seconds in (
        (_auth_rate_limit_hits, float(AUTH_RATE_LIMIT_WINDOW_SECONDS)),
        (_demo_login_hits, _DEMO_LOGIN_WINDOW_SECONDS),
    ):
        for key in [key for key, stamps in hits.items() if not stamps or now - stamps[-1] >= window_seconds]:
            del hits[key]


def _auth_rate_limit_client_ip(request: Request) -> str:
    return client_ip(request) or 'unknown'


def _check_rate_limit_bucket(
    key: tuple[str, str, str, str],
    max_requests: int,
    window_seconds: float,
    now: float,
) -> None:
    if max_requests <= 0:
        return
    recent = [ts for ts in _auth_rate_limit_hits.get(key, ()) if now - ts < window_seconds]
    if len(recent) >= max_requests:
        _auth_rate_limit_hits[key] = recent
        retry_after = max(1, int(window_seconds - (now - recent[0])))
        logger.warning('auth rate limit hit route=%s bucket=%s', key[1], key[0])
        raise HTTPException(
            status_code=429,
            detail='Too many authentication attempts, try again shortly',
            headers={'Retry-After': str(retry_after)},
        )
    recent.append(now)
    _auth_rate_limit_hits[key] = recent


def enforce_auth_rate_limit(request: Request, route: str, email: str | None = None) -> None:
    max_email_requests = int(AUTH_RATE_LIMIT_MAX_REQUESTS)
    max_ip_requests = int(AUTH_RATE_LIMIT_IP_MAX_REQUESTS)
    window_seconds = float(AUTH_RATE_LIMIT_WINDOW_SECONDS)
    if (max_email_requests <= 0 and max_ip_requests <= 0) or window_seconds <= 0:
        return

    now = time.monotonic()
    _sweep_idle_rate_limit_keys(now)
    ip = _auth_rate_limit_client_ip(request)
    _check_rate_limit_bucket(('ip', route, ip, ''), max_ip_requests, window_seconds, now)
    if email:
        _check_rate_limit_bucket(
            ('email_ip', route, ip, normalize_email(email)),
            max_email_requests,
            window_seconds,
            now,
        )


def _demo_login_allowed(ip: str | None) -> bool:
    now = time.monotonic()
    _sweep_idle_rate_limit_keys(now)
    key = ip or 'unknown'
    recent = [ts for ts in _demo_login_hits.get(key, ()) if now - ts < _DEMO_LOGIN_WINDOW_SECONDS]
    if len(recent) >= _DEMO_LOGIN_MAX_PER_WINDOW:
        _demo_login_hits[key] = recent
        logger.warning('auth rate limit hit route=demo-login bucket=ip')
        return False
    recent.append(now)
    _demo_login_hits[key] = recent
    return True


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
    if not _demo_login_allowed(_auth_rate_limit_client_ip(request)):
        raise HTTPException(status_code=429, detail='Too many demo login attempts, try again shortly')

    user = (
        await db.execute(
            select(PortalUser)
            .where(
                PortalUser.is_demo.is_(True),
                PortalUser.role == 'owner',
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


async def _active_admin_portal_account_id(
    db: AsyncSession,
    actor: PortalUser,
    x_portal_account_id: int | None,
) -> int | None:
    if actor.role != 'platform_admin':
        return actor.portal_account_id
    if x_portal_account_id is None:
        raise HTTPException(status_code=400, detail='X-Portal-Account-Id is required')
    account = await db.get(PortalAccount, x_portal_account_id)
    if account is None:
        raise HTTPException(status_code=400, detail='Unknown portal_account_id')
    return int(x_portal_account_id)


async def _active_admin_branch_ids(
    db: AsyncSession,
    actor: PortalUser,
    x_portal_account_id: int | None,
) -> list[int]:
    if actor.role == 'platform_admin':
        portal_account_id = await _active_admin_portal_account_id(db, actor, x_portal_account_id)
        return await load_portal_account_branch_ids(db, portal_account_id)
    return await load_user_access_branch_ids(db, actor)


def _same_tenant(actor: PortalUser, target: PortalUser) -> bool:
    """A platform_admin reaches every tenant, others only their own."""
    if actor.role == 'platform_admin':
        return True
    return actor.portal_account_id is not None and actor.portal_account_id == target.portal_account_id


async def _tenant_scoped_users(
    db: AsyncSession,
    portal_account_id: int | None,
    *conditions,
) -> list[PortalUser]:
    """List portal users within one resolved tenant, for the admin user-listing endpoints.

    `None` means no tenant was resolved (an owner who registered but has not onboarded yet) and
    must return nothing: `PortalUser.portal_account_id == None` compiles to SQL `IS NULL`, which
    would otherwise match every other not-yet-onboarded owner across every tenant.
    """
    if portal_account_id is None:
        return []
    stmt = (
        select(PortalUser)
        .where(PortalUser.portal_account_id == portal_account_id, *conditions)
        .order_by(PortalUser.id.asc())
    )
    return (await db.execute(stmt)).scalars().all()


async def _validate_company_ids_in_tenant(
    db: AsyncSession,
    portal_account_id: int | None,
    company_ids: list[int],
) -> None:
    """Branches given to a user or staff row must belong to that tenant, whoever the actor is.

    Checking against the actor's own scope is not enough: a platform_admin has none, and a
    branch handed across tenants would open the other tenant's data to the user.
    """
    await _validate_company_ids_exist(db, company_ids)
    if not company_ids:
        return
    tenant_company_ids = set(await load_portal_account_branch_ids(db, portal_account_id))
    invalid = sorted(set(company_ids) - tenant_company_ids)
    if invalid:
        raise HTTPException(status_code=403, detail=f'Companies outside tenant: {invalid}')


async def _validate_company_ids_exist(db: AsyncSession, company_ids: list[int]) -> None:
    if not company_ids:
        return
    existing = (await db.execute(select(Company.id).where(Company.id.in_(company_ids)))).scalars().all()
    missing = set(company_ids) - set(existing)
    if missing:
        raise HTTPException(status_code=400, detail=f'Unknown company ids: {sorted(missing)}')


@router.get('/admin/meta')
async def admin_meta(
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    branch_ids = await load_user_access_branch_ids(db, actor)
    return {
        'success': True,
        'data': {
            'role': actor.role,
            'can_manage_users': True,
            'assignable_roles': assignable_roles(actor.role),
            'portal_account_id': actor.portal_account_id,
            'company_ids': None if actor.role == 'platform_admin' else branch_ids,
            'invites_deliverable': email_is_deliverable(),
        },
    }


@router.get('/portal-accounts')
async def admin_list_portal_accounts(
    _actor: PortalUser = Depends(require_roles('platform_admin')),
    db: AsyncSession = Depends(get_async_db),
):
    rows = (
        await db.execute(
            select(
                PortalAccount.id,
                PortalAccount.label,
                PortalAccount.created_at,
                func.count(PortalBranch.company_id).label('branch_count'),
            )
            .outerjoin(PortalBranch, PortalBranch.portal_account_id == PortalAccount.id)
            .group_by(PortalAccount.id, PortalAccount.label, PortalAccount.created_at)
            .order_by(PortalAccount.id.asc())
        )
    ).all()
    return {
        'success': True,
        'data': [
            {
                'id': row.id,
                'label': row.label,
                'created_at': row.created_at.isoformat() if row.created_at else None,
                'branch_count': int(row.branch_count or 0),
            }
            for row in rows
        ],
    }


async def _load_staff_links(
    db: AsyncSession, portal_user_ids: list[int]
) -> tuple[dict[int, int], dict[int, set[int]]]:
    """Per user: the id of the first live staff row, and the branches that hold a linked row of YClients.

    A mirror row is the portal's own placeholder, not a link; a fired linked row still counts, as it does for
    `portal_staff_link` (a branch with one takes no second link).
    """
    if not portal_user_ids:
        return {}, {}
    rows = (
        await db.execute(
            select(
                Staff.id,
                Staff.portal_user_id,
                Staff.company_id,
                Staff.fired,
                Staff.source_type,
                Staff.external_id,
            )
            .where(Staff.portal_user_id.in_(portal_user_ids))
            .order_by(Staff.id.asc())
        )
    ).all()
    staff_ids: dict[int, int] = {}
    linked_companies: dict[int, set[int]] = {}
    for row in rows:
        if not row.fired:
            staff_ids.setdefault(row.portal_user_id, row.id)
        if not is_mirror_row(row):
            linked_companies.setdefault(row.portal_user_id, set()).add(row.company_id)
    return staff_ids, linked_companies


async def _load_access_branch_ids_by_user(db: AsyncSession, users: list[PortalUser]) -> dict[int, list[int]]:
    """`load_user_access_branch_ids` for a whole list: one query per kind of role, not one per user."""
    result: dict[int, list[int]] = {user.id: [] for user in users}
    owner_tenants = {user.portal_account_id for user in users if user.role == 'owner' and user.portal_account_id}
    scoped_ids = [user.id for user in users if user.role not in ('owner', 'platform_admin')]
    tenant_branches: dict[int, list[int]] = {tenant: [] for tenant in owner_tenants}
    if owner_tenants:
        rows = await db.execute(
            select(PortalBranch.portal_account_id, PortalBranch.company_id)
            .where(PortalBranch.portal_account_id.in_(owner_tenants))
            .order_by(PortalBranch.company_id.asc())
        )
        for tenant, company_id in rows.all():
            tenant_branches[tenant].append(company_id)
    if scoped_ids:
        rows = await db.execute(
            select(PortalUserBranch.user_id, PortalUserBranch.company_id)
            .where(PortalUserBranch.user_id.in_(scoped_ids))
            .order_by(PortalUserBranch.company_id.asc())
        )
        for user_id, company_id in rows.all():
            result[user_id].append(company_id)
    for user in users:
        if user.role == 'owner':
            result[user.id] = list(tenant_branches.get(user.portal_account_id, []))
    return result


def _needs_staff_link(user: PortalUser, branch_ids: list[int], linked_companies: set[int]) -> bool:
    """An admin or barber account gets its own numbers through a YClients row; with none in a branch it has none."""
    return (
        user.role in LINKABLE_ROLES
        and user.is_active
        and not user.is_demo
        and not set(branch_ids) <= linked_companies
    )


@router.get('/admin/users')
async def admin_list_users(
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    active_portal_account_id = await _active_admin_portal_account_id(db, actor, x_portal_account_id)
    actor_branch_ids = await _active_admin_branch_ids(db, actor, x_portal_account_id)
    users = await _tenant_scoped_users(db, active_portal_account_id)
    if active_portal_account_id is not None:
        # Scoped to the resolved tenant only: unscoped, this repaired every tenant's Staff
        # mirror rows on any admin's GET — a branch_admin of tenant A writing and committing
        # rows for tenant B. See portal_staff_sync.sync_all_portal_users_staff.
        # Commit only a real repair: this is a GET, and a demo owner can reach it too.
        if await sync_all_portal_users_staff(db, active_portal_account_id):
            await db.commit()

    payload = []
    staff_ids_by_user, linked_companies_by_user = await _load_staff_links(db, [user.id for user in users])
    branch_ids_by_user = await _load_access_branch_ids_by_user(db, users)
    for user in users:
        branch_ids = branch_ids_by_user[user.id]
        if can_list_user(actor.role, actor_branch_ids, user.role, branch_ids):
            manageable = user.id != actor.id and can_manage_user(
                actor.role, actor_branch_ids, user.role, branch_ids
            )
            payload.append(
                _user_payload(
                    user,
                    branch_ids,
                    manageable=manageable,
                    staff_id=staff_ids_by_user.get(user.id),
                    needs_staff_link=_needs_staff_link(user, branch_ids, linked_companies_by_user.get(user.id, set())),
                )
            )

    for staff in await list_unlinked_staff(db, actor_branch_ids):
        payload.append(_staff_payload(staff))
    return {'success': True, 'data': payload}


@router.post('/admin/users', dependencies=[Depends(forbid_demo)])
async def admin_create_user(
    body: AdminUserCreateRequest,
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    actor_branch_ids = await load_user_access_branch_ids(db, actor)
    assert_can_assign_role(actor.role, body.role)
    if body.role not in BRANCH_SCOPE_ROLES:
        # A personal role sees only its own staff row; made here it would get an empty mirror row and read zeros.
        raise HTTPException(
            status_code=400, detail='Barber and administrator accounts are created from a YClients staff member'
        )
    if not body.password and not email_is_deliverable():
        # Without a password the account waits for an invite that never leaves this server: nobody could sign in.
        raise HTTPException(status_code=400, detail='A password is required for this account')
    validate_company_ids_for_role(actor.role, actor_branch_ids, body.role, body.company_ids)

    portal_account_id = actor.portal_account_id
    if actor.role == 'platform_admin':
        if body.role == 'owner':
            if body.portal_account_id is not None:
                account = await db.get(PortalAccount, body.portal_account_id)
                if account is None:
                    raise HTTPException(status_code=400, detail='Unknown portal_account_id')
                portal_account_id = account.id
            else:
                account = PortalAccount(
                    label=(body.full_name or body.email).strip(),
                    created_at=utcnow(),
                )
                db.add(account)
                await db.flush()
                portal_account_id = account.id
        elif body.role == 'platform_admin':
            portal_account_id = None
        elif body.portal_account_id is not None:
            account = await db.get(PortalAccount, body.portal_account_id)
            if account is None:
                raise HTTPException(status_code=400, detail='Unknown portal_account_id')
            portal_account_id = account.id
        else:
            raise HTTPException(status_code=400, detail='portal_account_id is required for tenant users')

    await _validate_company_ids_in_tenant(db, portal_account_id, body.company_ids)

    email = normalize_email(body.email)
    existing = (await db.execute(select(PortalUser).where(PortalUser.email == email))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail='Email already registered')

    password = body.password or generate_bootstrap_password()
    user = PortalUser(
        portal_account_id=portal_account_id,
        email=email,
        password_hash=await asyncio.to_thread(hash_password, password),
        full_name=body.full_name,
        role=body.role,
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    db.add(user)
    async with _unique_conflict(db):
        await db.flush()
    if body.company_ids:
        await set_user_branches(db, user.id, body.company_ids)
    branch_ids = body.company_ids or []
    await sync_portal_user_staff(db, user, branch_ids)
    await log_portal_audit(
        db,
        actor_user_id=actor.id,
        portal_account_id=portal_account_id,
        action='portal_user.created',
        target_type='portal_user',
        target_id=user.id,
        metadata={'role': user.role, 'company_ids': branch_ids},
    )
    await db.commit()
    await db.refresh(user)
    branch_ids = await load_user_access_branch_ids(db, user)
    return {
        'success': True,
        'data': _user_payload(user, branch_ids, manageable=None),
    }


@router.patch('/admin/users/{user_id}', dependencies=[Depends(forbid_demo)])
async def admin_update_user(
    user_id: Int32Id,
    body: AdminUserUpdateRequest,
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    user = (await db.execute(select(PortalUser).where(PortalUser.id == user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail='User not found')
    if user.id == actor.id:
        raise HTTPException(status_code=403, detail='Cannot manage your own account here')
    if not _same_tenant(actor, user):
        # 404, not 403: matches _load_credential/_load_manageable_staff. A distinguishable
        # status for "exists in another tenant" vs "does not exist" is an id-enumeration oracle.
        raise HTTPException(status_code=404, detail='User not found')

    actor_branch_ids = await load_user_access_branch_ids(db, actor)
    current_branch_ids = await load_user_access_branch_ids(db, user)
    assert_can_manage_user(actor.role, actor_branch_ids, user.role, current_branch_ids)

    next_role = body.role if body.role is not None else user.role
    next_company_ids = body.company_ids if body.company_ids is not None else current_branch_ids

    if body.role is not None and body.role != user.role:
        assert_can_assign_role(actor.role, body.role)
        if user.role == 'owner' and body.company_ids is None:
            # An owner's branches are the whole tenant and are not stored per user, so they cannot carry over.
            raise HTTPException(status_code=400, detail='company_ids are required when an owner is given another role')
    if body.role is not None or body.company_ids is not None:
        validate_company_ids_for_role(actor.role, actor_branch_ids, next_role, next_company_ids)

    if body.role is not None:
        user.role = body.role
    sessions_must_end = False
    if body.is_active is not None:
        user.is_active = body.is_active
        sessions_must_end = not body.is_active
    if body.full_name is not None:
        user.full_name = body.full_name
    if body.email is not None:
        email = normalize_email(body.email)
        if not email:
            raise HTTPException(status_code=400, detail='Email must not be empty')
        if email != user.email:
            existing = (
                await db.execute(select(PortalUser).where(PortalUser.email == email))
            ).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409, detail='Email already registered')
            user.email = email
            user.email_verified_at = utcnow()
            async with _unique_conflict(db):
                await db.flush()
            sessions_must_end = True
            # A reset link mailed to the old address must not outlive the address.
            await invalidate_email_tokens(db, user.id, TOKEN_PURPOSE_RESET)

    if sessions_must_end:
        # Same as a password reset: whoever held the old address or the disabled account loses every live session.
        bump_user_token_version(user)
        await revoke_user_sessions(db, user.id)

    if user.role == 'platform_admin':
        user.portal_account_id = None
        await set_user_branches(db, user.id, [])
    elif body.company_ids is not None:
        await _validate_company_ids_in_tenant(db, user.portal_account_id, body.company_ids)
        await set_user_branches(db, user.id, body.company_ids)

    branch_ids = await load_user_access_branch_ids(db, user)
    await sync_portal_user_staff(db, user, branch_ids)
    await log_portal_audit(
        db,
        actor_user_id=actor.id,
        portal_account_id=user.portal_account_id,
        action='portal_user.updated',
        target_type='portal_user',
        target_id=user.id,
        metadata={
            'role': user.role,
            'is_active': user.is_active,
            'company_ids': branch_ids,
        },
    )
    await db.commit()
    return {'success': True, 'data': _user_payload(user, branch_ids, manageable=None)}


@router.delete('/admin/users/{user_id}', dependencies=[Depends(forbid_demo)])
async def admin_delete_user(
    user_id: Int32Id,
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    user = (await db.execute(select(PortalUser).where(PortalUser.id == user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail='User not found')
    if user.id == actor.id:
        raise HTTPException(status_code=403, detail='Cannot delete your own account')

    actor_branch_ids = await load_user_access_branch_ids(db, actor)
    if not _same_tenant(actor, user):
        # 404, not 403: see the matching comment in admin_update_user.
        raise HTTPException(status_code=404, detail='User not found')
    branch_ids = await load_user_access_branch_ids(db, user)
    assert_can_manage_user(actor.role, actor_branch_ids, user.role, branch_ids)

    await detach_portal_user_staff(db, user.id)
    await log_portal_audit(
        db,
        actor_user_id=actor.id,
        portal_account_id=user.portal_account_id,
        action='portal_user.deleted',
        target_type='portal_user',
        target_id=user.id,
        metadata={'role': user.role, 'company_ids': branch_ids},
    )
    await db.delete(user)
    await db.commit()
    return {'success': True, 'message': 'User deleted'}


async def _load_staff_link_target(
    db: AsyncSession, actor: PortalUser, user_id: int
) -> tuple[PortalUser, list[int], list[int]]:
    """The account whose staff links an admin edits, with its branches and the branches the actor may touch."""
    user = (await db.execute(select(PortalUser).where(PortalUser.id == user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail='User not found')
    if user.id == actor.id:
        raise HTTPException(status_code=403, detail='Cannot manage your own account here')
    if not _same_tenant(actor, user):
        raise HTTPException(status_code=404, detail='User not found')
    actor_branch_ids = await load_user_access_branch_ids(db, actor)
    user_branch_ids = await load_user_access_branch_ids(db, user)
    assert_can_manage_user(actor.role, actor_branch_ids, user.role, user_branch_ids)
    # A platform_admin has no branches of its own: the user's tenant is its scope.
    scope_branch_ids = (
        await load_portal_account_branch_ids(db, user.portal_account_id)
        if actor.role == 'platform_admin'
        else actor_branch_ids
    )
    return user, user_branch_ids, scope_branch_ids


@asynccontextmanager
async def _staff_link_errors(db: AsyncSession):
    """Refusals of the link service as HTTP errors; the transaction is dropped, nothing of a refused call stays."""
    try:
        yield
    except (StaffLinkNotFound, StaffLinkConflict, StaffLinkRefused) as exc:
        await db.rollback()
        status = 404 if isinstance(exc, StaffLinkNotFound) else 409 if isinstance(exc, StaffLinkConflict) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except IntegrityError as exc:
        # Lost a race on a unique index (two first entries of the same manual value): the other writer won.
        await db.rollback()
        raise HTTPException(status_code=409, detail='The staff data changed meanwhile; reload and try again') from exc


@router.get('/admin/users/{user_id}/staff-links')
async def admin_list_staff_links(
    user_id: Int32Id,
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    user, user_branch_ids, scope_branch_ids = await _load_staff_link_target(db, actor, user_id)
    async with _staff_link_errors(db):
        branches = await list_staff_links(db, user, user_branch_ids, scope_branch_ids)
    return {'success': True, 'data': {'user_id': user.id, 'branches': branches}}


@router.post('/admin/users/{user_id}/staff-links', dependencies=[Depends(forbid_demo)])
async def admin_link_staff(
    user_id: Int32Id,
    body: AdminStaffLinkRequest,
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    user, user_branch_ids, scope_branch_ids = await _load_staff_link_target(db, actor, user_id)
    async with _staff_link_errors(db):
        result = await link_staff(
            db,
            actor_user_id=actor.id,
            user=user,
            staff_id=body.staff_id,
            user_branch_ids=user_branch_ids,
            scope_branch_ids=scope_branch_ids,
        )
        await db.commit()
    return {
        'success': True,
        'data': {
            'staff_id': result.staff_id,
            'company_id': result.company_id,
            'retired_staff_ids': result.retired_staff_ids,
            'moved_fact_values': result.moved_fact_values,
        },
    }


@router.delete('/admin/users/{user_id}/staff-links/{staff_id}', dependencies=[Depends(forbid_demo)])
async def admin_unlink_staff(
    user_id: Int32Id,
    staff_id: Int32Id,
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    user, user_branch_ids, scope_branch_ids = await _load_staff_link_target(db, actor, user_id)
    async with _staff_link_errors(db):
        company_id = await unlink_staff(
            db,
            actor_user_id=actor.id,
            user=user,
            staff_id=staff_id,
            user_branch_ids=user_branch_ids,
            scope_branch_ids=scope_branch_ids,
        )
        await db.commit()
    return {'success': True, 'data': {'staff_id': staff_id, 'company_id': company_id}}


def _provisioned_payload(account) -> dict:
    return {
        'staff_id': account.staff_id,
        'user_id': account.user_id,
        'email': account.email,
        'full_name': account.full_name,
        'company_id': account.company_id,
        'role': account.role,
    }


async def _audit_staff_account_created(
    db: AsyncSession, actor: PortalUser, portal_account_id: int | None, account, company_ids: list[int], *,
    bulk: bool = False,
) -> None:
    metadata = {'role': account.role, 'company_ids': company_ids, 'staff_id': account.staff_id}
    if bulk:
        metadata['bulk'] = True
    await log_portal_audit(
        db,
        actor_user_id=actor.id,
        portal_account_id=portal_account_id,
        action='portal_user.created',
        target_type='portal_user',
        target_id=account.user_id,
        metadata=metadata,
    )


@router.post('/admin/provision-accounts', dependencies=[Depends(forbid_demo)])
async def admin_provision_accounts(
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    if not email_is_deliverable():
        # Accounts made in bulk get no password: the invite mail is the only way in, and here it reaches nobody.
        raise HTTPException(status_code=400, detail='Bulk account creation needs e-mail delivery')
    actor_branch_ids = await _active_admin_branch_ids(db, actor, x_portal_account_id)
    created, errors = await provision_all_unlinked_staff(db, actor_branch_ids)
    portal_account_id = await _active_admin_portal_account_id(db, actor, x_portal_account_id)
    for account in created:
        await _audit_staff_account_created(db, actor, portal_account_id, account, [account.company_id], bulk=True)
    await db.commit()
    return {
        'success': True,
        'data': {
            'created': [_provisioned_payload(item) for item in created],
            'errors': errors,
            'created_count': len(created),
        },
    }


@router.post('/admin/staff/{staff_id}/create-account', dependencies=[Depends(forbid_demo)])
async def admin_create_staff_account(
    staff_id: Int32Id,
    body: AdminStaffCreateAccountRequest,
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    actor_branch_ids = await _active_admin_branch_ids(db, actor, x_portal_account_id)
    staff = await _load_manageable_staff(db, staff_id, actor_branch_ids)
    # No role in the body means nobody picked one (the row-menu shortcut skips the modal), so
    # the CRM position decides — the same rule bulk provisioning follows.
    role = body.role or role_for_staff(staff)
    assert_can_assign_role(actor.role, role)
    if role not in LINKABLE_ROLES:
        raise HTTPException(status_code=400, detail='A staff account is either admin or barber')
    if not body.password and not email_is_deliverable():
        # No mail leaves this server, so an account without a password is one nobody can sign into.
        raise HTTPException(status_code=400, detail='A password is required for this account')
    company_ids = body.company_ids if body.company_ids is not None else [staff.company_id]
    if staff.company_id not in company_ids:
        # The account's only live staff row is in this branch: outside its scope every widget says "unknown staff_id".
        raise HTTPException(status_code=400, detail="company_ids must include the staff member's branch")
    validate_company_ids_for_role(actor.role, actor_branch_ids, role, company_ids)
    portal_account_id = await _active_admin_portal_account_id(db, actor, x_portal_account_id)
    await _validate_company_ids_in_tenant(db, portal_account_id, company_ids)

    try:
        async with _unique_conflict(db, 'The account could not be created: the e-mail or the staff member was taken'):
            account = await provision_staff_account(
                db,
                staff,
                email=body.email,
                role=role,
                password=body.password,
                company_ids=company_ids,
            )
    except ProvisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await _audit_staff_account_created(db, actor, portal_account_id, account, company_ids)
    await db.commit()
    return {'success': True, 'data': _provisioned_payload(account)}


@router.get('/admin/initial-passwords')
async def admin_list_initial_passwords(
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    active_portal_account_id = await _active_admin_portal_account_id(db, actor, x_portal_account_id)
    actor_branch_ids = await _active_admin_branch_ids(db, actor, x_portal_account_id)
    users = await _tenant_scoped_users(
        db,
        active_portal_account_id,
        PortalUser.is_active.is_(True),
        PortalUser.is_demo.is_(False),
        PortalUser.last_login_at.is_(None),
    )
    staff_ids_by_user, _ = await _load_staff_links(db, [user.id for user in users])
    branch_ids_by_user = await _load_access_branch_ids_by_user(db, users)

    payload = []
    for user in users:
        branch_ids = branch_ids_by_user[user.id]
        if not can_manage_user(actor.role, actor_branch_ids, user.role, branch_ids):
            continue
        payload.append({
            **_user_payload(
                user,
                branch_ids,
                manageable=True,
                staff_id=staff_ids_by_user.get(user.id),
            ),
            'user_id': user.id,
            'password_reset_sent_at': (
                user.password_reset_sent_at.isoformat() if user.password_reset_sent_at else None
            ),
        })

    return {'success': True, 'data': payload}


@router.post('/admin/distribute-credentials', dependencies=[Depends(forbid_demo)])
async def admin_distribute_credentials(
    body: DistributeCredentialsRequest,
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*USER_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    if not email_is_deliverable():
        # In console mode a send "succeeds" without reaching anyone, and the admin would report invites that never left.
        raise HTTPException(status_code=400, detail='Invite e-mails need e-mail delivery')
    active_portal_account_id = await _active_admin_portal_account_id(db, actor, x_portal_account_id)
    actor_branch_ids = await _active_admin_branch_ids(db, actor, x_portal_account_id)
    unique_ids = sorted(set(body.user_ids))
    # Scoped to the active tenant, same as admin_list_users/admin_list_initial_passwords: a
    # cross-tenant id must never even reach `users_by_id`, or its email leaks into `errors`.
    users = await _tenant_scoped_users(db, active_portal_account_id, PortalUser.id.in_(unique_ids))
    users_by_id = {user.id: user for user in users}
    # A failed send rolls the session back and expires every loaded row, so everything the loop reads
    # is taken into locals now; a user about to be mailed is refreshed only if a rollback expired it.
    profiles = {user.id: (user.email, user.role) for user in users}
    actor_role = actor.role
    actor_id = actor.id
    branch_ids_by_user = await _load_access_branch_ids_by_user(db, users)

    sent: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []

    for user_id in unique_ids:
        user = users_by_id.get(user_id)
        if user is None:
            errors.append({'user_id': user_id, 'reason': 'User not found'})
            continue

        user_email, user_role = profiles[user_id]
        if not can_manage_user(actor_role, actor_branch_ids, user_role, branch_ids_by_user[user_id]):
            errors.append({'user_id': user_id, 'email': user_email, 'reason': 'Access denied'})
            continue
        if not is_deliverable_portal_email(user_email):
            skipped.append({
                'user_id': user_id,
                'email': user_email,
                'reason': 'Synthetic login address (@portal.local) — specify a real email',
            })
            continue

        try:
            if sa_inspect(user).expired:
                await db.refresh(user)
            # Pending until the sender's own commit, so the event lands with the token or not at all.
            await log_portal_audit(
                db,
                actor_user_id=actor_id,
                portal_account_id=active_portal_account_id,
                action='portal_user.invite_sent',
                target_type='portal_user',
                target_id=user_id,
                metadata={'role': user_role},
            )
            await send_account_invite_email(db, user)
        except Exception as exc:
            # The raw message can carry the SMTP host or DB internals; it must not reach the browser.
            logger.warning('invite email failed user_id=%s error=%s', user_id, type(exc).__name__)
            errors.append({'user_id': user_id, 'email': user_email, 'reason': 'Email delivery failed'})
            # A database error before the sender's own try leaves the session needing a rollback.
            await db.rollback()
            continue

        sent.append({'user_id': user_id, 'email': user_email})

    return {
        'success': True,
        'data': {
            'sent': sent,
            'skipped': skipped,
            'errors': errors,
            'sent_count': len(sent),
        },
    }
