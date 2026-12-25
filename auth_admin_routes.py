"""Portal user and account administration routes: users, staff links, provisioning, invites."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, EmailStr, Field, StringConstraints
from sqlalchemy import func, inspect as sa_inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api_types import Int32Id
from auth_deps import forbid_demo, require_roles
from auth_hierarchy import (
    PLATFORM_ADMIN_ROLE,
    TENANT_OWNER_ROLE,
    USER_ADMIN_ROLES,
    assignable_roles,
    assert_can_assign_role,
    assert_can_manage_user,
    can_list_user,
    can_manage_user,
    validate_company_ids_for_role,
)
from auth_routes import NewPassword, _unique_conflict, _user_payload
from auth_scope import PORTAL_ACCOUNT_HEADER_REQUIRED_DETAIL, require_known_portal_account
from auth_service import (
    TOKEN_PURPOSE_RESET,
    email_is_deliverable,
    generate_bootstrap_password,
    hash_password,
    invalidate_email_tokens,
    is_deliverable_portal_email,
    load_portal_account_branch_ids,
    load_user_access_branch_ids,
    normalize_email,
    send_account_invite_email,
    set_user_branches,
)
from auth_sessions import bump_user_token_version, revoke_user_sessions
from clock import utcnow
from database import get_async_db
from models import (
    PORTAL_MIRROR_POSITIONS,
    Company,
    PortalAccount,
    PortalBranch,
    PortalUser,
    PortalUserBranch,
    Staff,
    is_service_staff_name,
)
from portal_account_provision import (
    ProvisionConflict,
    provision_all_unlinked_staff,
    provision_staff_account,
    role_for_staff,
)
from portal_audit import log_portal_audit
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
    dismissed_in_yclients,
    detach_portal_user_staff,
    is_mirror_row,
    list_unlinked_staff,
    sync_all_portal_users_staff,
    sync_portal_user_staff,
    yclients_staff_clause,
)
from yclients_credential_routes import router as credential_router

logger = logging.getLogger('yclients.auth')

router = APIRouter()
# YClients credential admin (create/list/update/delete/test) lives in its own router; mounted
# here so it rides along under both `/auth` and `/dashboard/auth` (see api.py).
router.include_router(credential_router)

CompanyIds = Annotated[list[Int32Id], Field(max_length=200)]
UNKNOWN_PORTAL_ACCOUNT_DETAIL = 'Unknown portal_account_id'
OWN_ACCOUNT_DETAIL = 'Cannot manage your own account here'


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


NetworkLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class AdminUserCreateRequest(BaseModel):
    email: EmailStr
    password: NewPassword | None = None
    full_name: str | None = Field(default=None, max_length=255)
    role: str
    portal_account_id: Int32Id | None = None
    # Name of the network a platform admin opens together with its owner; refused anywhere else.
    portal_account_label: NetworkLabel | None = None
    company_ids: CompanyIds = Field(default_factory=list)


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


async def _active_admin_portal_account_id(
    db: AsyncSession,
    actor: PortalUser,
    x_portal_account_id: int | None,
) -> int | None:
    if actor.role != PLATFORM_ADMIN_ROLE:
        return actor.portal_account_id
    if x_portal_account_id is None:
        raise HTTPException(status_code=400, detail=PORTAL_ACCOUNT_HEADER_REQUIRED_DETAIL)
    await require_known_portal_account(
        db, x_portal_account_id, status_code=400, detail=UNKNOWN_PORTAL_ACCOUNT_DETAIL
    )
    return int(x_portal_account_id)


async def _active_admin_branch_ids(
    db: AsyncSession,
    actor: PortalUser,
    x_portal_account_id: int | None,
) -> list[int]:
    if actor.role == PLATFORM_ADMIN_ROLE:
        portal_account_id = await _active_admin_portal_account_id(db, actor, x_portal_account_id)
        return await load_portal_account_branch_ids(db, portal_account_id)
    return await load_user_access_branch_ids(db, actor)


def _same_tenant(actor: PortalUser, target: PortalUser) -> bool:
    """A platform_admin reaches every tenant, others only their own."""
    if actor.role == PLATFORM_ADMIN_ROLE:
        return True
    return actor.portal_account_id is not None and actor.portal_account_id == target.portal_account_id


async def _load_manageable_user(
    db: AsyncSession, actor: PortalUser, user_id: int, *, self_detail: str
) -> tuple[PortalUser, list[int], list[int]]:
    """The account an admin changes, with the branches of the actor and of that account.

    The checks run in one order on every route: missing, yourself, another tenant, then what the actor may do to
    this account. Another tenant's account answers 404 exactly like a missing one (otherwise ids could be probed),
    and before the rank check, so a refusal never confirms that a foreign account exists. Yourself comes before the
    tenant: an owner who has not onboarded has no tenant and would read "another tenant" on their own row.
    `self_detail` is the route's own wording of the refusal; the SPA prints it as is.
    """
    user = (await db.execute(select(PortalUser).where(PortalUser.id == user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail='User not found')
    if user.id == actor.id:
        raise HTTPException(status_code=403, detail=self_detail)
    if not _same_tenant(actor, user):
        raise HTTPException(status_code=404, detail='User not found')
    actor_branch_ids = await load_user_access_branch_ids(db, actor)
    user_branch_ids = await load_user_access_branch_ids(db, user)
    assert_can_manage_user(actor.role, actor_branch_ids, user.role, user_branch_ids)
    return user, actor_branch_ids, user_branch_ids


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
            'assignable_roles': assignable_roles(actor.role),
            'portal_account_id': actor.portal_account_id,
            'company_ids': None if actor.role == PLATFORM_ADMIN_ROLE else branch_ids,
            'invites_deliverable': email_is_deliverable(),
        },
    }


@router.get('/portal-accounts')
async def admin_list_portal_accounts(
    _actor: PortalUser = Depends(require_roles(PLATFORM_ADMIN_ROLE)),
    db: AsyncSession = Depends(get_async_db),
):
    rows = (
        await db.execute(
            select(
                PortalAccount.id,
                PortalAccount.label,
                func.count(PortalBranch.company_id).label('branch_count'),
            )
            .outerjoin(PortalBranch, PortalBranch.portal_account_id == PortalAccount.id)
            .group_by(PortalAccount.id, PortalAccount.label)
            .order_by(PortalAccount.id.asc())
        )
    ).all()
    return {
        'success': True,
        'data': [
            {
                'id': row.id,
                'label': row.label,
                'branch_count': int(row.branch_count or 0),
            }
            for row in rows
        ],
    }


async def _load_staff_links(
    db: AsyncSession, portal_user_ids: list[int]
) -> tuple[dict[int, int], dict[int, set[int]], dict[int, list]]:
    """Per user: the id of the first live staff row, the branches that hold a linked row of YClients, and all rows.

    A mirror row is the portal's own placeholder, not a link; a fired linked row still counts, as it does for
    `portal_staff_link` (a branch with one takes no second link).
    """
    if not portal_user_ids:
        return {}, {}, {}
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
    rows_by_user: dict[int, list] = {}
    for row in rows:
        rows_by_user.setdefault(row.portal_user_id, []).append(row)
        if not row.fired:
            staff_ids.setdefault(row.portal_user_id, row.id)
        if not is_mirror_row(row):
            linked_companies.setdefault(row.portal_user_id, set()).add(row.company_id)
    return staff_ids, linked_companies, rows_by_user


async def _load_access_branch_ids_by_user(db: AsyncSession, users: list[PortalUser]) -> dict[int, list[int]]:
    """`load_user_access_branch_ids` for a whole list: one query per kind of role, not one per user."""
    result: dict[int, list[int]] = {user.id: [] for user in users}
    owner_tenants = {
        user.portal_account_id for user in users if user.role == TENANT_OWNER_ROLE and user.portal_account_id
    }
    scoped_ids = [user.id for user in users if user.role not in (TENANT_OWNER_ROLE, PLATFORM_ADMIN_ROLE)]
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
        if user.role == TENANT_OWNER_ROLE:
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
        repaired_user_ids = await sync_all_portal_users_staff(db, active_portal_account_id)
        if repaired_user_ids:
            # Every path that changes an account is meant to write its rows itself; a line here names an account one
            # of them forgot. Whether this repair can go is decided by this line staying silent, not by reading code.
            logger.info(
                'User list repaired staff mirror rows: portal_account_id=%s user_ids=%s',
                active_portal_account_id, repaired_user_ids,
            )
            await db.commit()

    payload = []
    staff_ids_by_user, linked_companies_by_user, staff_rows_by_user = await _load_staff_links(
        db, [user.id for user in users]
    )
    branch_ids_by_user = await _load_access_branch_ids_by_user(db, users)
    for user in users:
        branch_ids = branch_ids_by_user[user.id]
        if can_list_user(actor.role, actor_branch_ids, user.role, branch_ids):
            manageable = user.id != actor.id and can_manage_user(
                actor.role, actor_branch_ids, user.role, branch_ids
            )
            dismissed = dismissed_in_yclients(user, staff_rows_by_user.get(user.id, []))
            payload.append(
                _user_payload(
                    user,
                    branch_ids,
                    manageable=manageable,
                    staff_id=staff_ids_by_user.get(user.id),
                    # One badge per row: a dismissed account says so, not that a link is missing.
                    needs_staff_link=not dismissed
                    and _needs_staff_link(user, branch_ids, linked_companies_by_user.get(user.id, set())),
                    dismissed=dismissed,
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
    if body.role not in PORTAL_MIRROR_POSITIONS:
        # A personal role sees only its own staff row; made here it would get an empty mirror row and read zeros.
        raise HTTPException(
            status_code=400, detail='Barber and administrator accounts are created from a YClients staff member'
        )
    if not body.password and not email_is_deliverable():
        # Without a password the account waits for an invite that never leaves this server: nobody could sign in.
        raise HTTPException(status_code=400, detail='A password is required for this account')
    validate_company_ids_for_role(actor.role, actor_branch_ids, body.role, body.company_ids)
    opens_network = (
        actor.role == PLATFORM_ADMIN_ROLE and body.role == TENANT_OWNER_ROLE and body.portal_account_id is None
    )
    if body.portal_account_label is not None and not opens_network:
        raise HTTPException(status_code=400, detail='portal_account_label is only valid for the owner of a new network')

    portal_account_id = actor.portal_account_id
    if actor.role == PLATFORM_ADMIN_ROLE:
        if body.role == PLATFORM_ADMIN_ROLE:
            # Unreachable while `assert_can_assign_role` refuses a target of rank 0;
            # kept so that a loosened gate cannot hand a platform admin a tenant.
            portal_account_id = None
        elif body.portal_account_id is not None:
            await require_known_portal_account(
                db, body.portal_account_id, status_code=400, detail=UNKNOWN_PORTAL_ACCOUNT_DETAIL
            )
            portal_account_id = body.portal_account_id
        elif body.role == TENANT_OWNER_ROLE:
            label = body.portal_account_label or (body.full_name or body.email).strip()
            account = PortalAccount(label=label, created_at=utcnow())
            db.add(account)
            await db.flush()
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
    if opens_network:
        await log_portal_audit(
            db,
            actor_user_id=actor.id,
            portal_account_id=portal_account_id,
            action='portal_account.created',
            target_type='portal_account',
            target_id=portal_account_id,
        )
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
    user, actor_branch_ids, current_branch_ids = await _load_manageable_user(
        db, actor, user_id, self_detail=OWN_ACCOUNT_DETAIL
    )

    next_role = body.role if body.role is not None else user.role
    next_company_ids = body.company_ids if body.company_ids is not None else current_branch_ids

    if body.role is not None and body.role != user.role:
        assert_can_assign_role(actor.role, body.role)
        if user.role == TENANT_OWNER_ROLE and body.company_ids is None:
            # An owner's branches are the whole tenant and are not stored per user, so they cannot carry over.
            raise HTTPException(status_code=400, detail='company_ids are required when an owner is given another role')
    if body.role is not None or body.company_ids is not None:
        validate_company_ids_for_role(actor.role, actor_branch_ids, next_role, next_company_ids)

    if body.role is not None:
        user.role = body.role
    sessions_must_end = False
    email_changed = False
    if body.is_active is not None:
        user.is_active = body.is_active
        sessions_must_end = not body.is_active
    if body.full_name is not None:
        # An empty string clears the name; an absent field leaves it.
        user.full_name = body.full_name or None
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
            email_changed = True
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

    if user.role == PLATFORM_ADMIN_ROLE:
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
            # The fact alone: an address is personal data and does not belong in the log.
            **({'email_changed': True} if email_changed else {}),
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
    user, _, branch_ids = await _load_manageable_user(
        db, actor, user_id, self_detail='Cannot delete your own account'
    )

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
    user, actor_branch_ids, user_branch_ids = await _load_manageable_user(
        db, actor, user_id, self_detail=OWN_ACCOUNT_DETAIL
    )
    # A platform_admin has no branches of its own: the user's tenant is its scope.
    scope_branch_ids = (
        await load_portal_account_branch_ids(db, user.portal_account_id)
        if actor.role == PLATFORM_ADMIN_ROLE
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

    # The rows of the other branches, now: left to the next opening of the user list, the person would be missing
    # from those branches' filters until someone opened it.
    await sync_portal_user_staff(db, await db.get(PortalUser, account.user_id), company_ids)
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
    staff_ids_by_user, _, staff_rows_by_user = await _load_staff_links(db, [user.id for user in users])
    branch_ids_by_user = await _load_access_branch_ids_by_user(db, users)

    payload = []
    for user in users:
        # Closed until YClients rehires the person, and an invite to them is refused.
        if dismissed_in_yclients(user, staff_rows_by_user.get(user.id, [])):
            continue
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
    _, _, staff_rows_by_user = await _load_staff_links(db, list(users_by_id))
    dismissed_ids = {user.id for user in users if dismissed_in_yclients(user, staff_rows_by_user.get(user.id, []))}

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
        if user_id in dismissed_ids:
            # An invite would lead to a refused sign-in; an error, so the admin reads the reason.
            errors.append({'user_id': user_id, 'email': user_email, 'reason': 'Dismissed in YClients'})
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
