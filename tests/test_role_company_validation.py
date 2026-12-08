"""`validate_company_ids_for_role`: the guard that stops a user admin from handing out roles or branches it lacks."""

import pytest
from fastapi import HTTPException

from auth_hierarchy import validate_company_ids_for_role

OWN_BRANCHES = [1, 2]


def _status(actor_role, actor_branch_ids, target_role, company_ids) -> int | None:
    """HTTP status the guard raises, or None when it lets the request through."""
    try:
        validate_company_ids_for_role(actor_role, actor_branch_ids, target_role, company_ids)
    except HTTPException as refused:
        return refused.status_code
    return None


@pytest.mark.parametrize('target_role', ['platform_admin', 'owner'])
def test_a_tenant_wide_role_cannot_be_pinned_to_branches(target_role):
    """Branch rows on `platform_admin` / `owner` would be silently ignored: the request is refused instead.

    The actor is the one allowed to create these roles, so only the branch list can be what is refused.
    """
    assert _status('platform_admin', [], target_role, [1]) == 400


@pytest.mark.parametrize('target_role', ['platform_admin', 'owner'])
@pytest.mark.parametrize('actor_role', ['owner', 'branch_admin', 'manager', 'admin', 'barber'])
def test_only_a_platform_admin_creates_tenant_wide_roles(actor_role, target_role):
    """An owner must not mint a second owner or a platform admin: that is a privilege escalation."""
    assert _status(actor_role, OWN_BRANCHES, target_role, []) == 403


@pytest.mark.parametrize('target_role', ['platform_admin', 'owner'])
def test_a_platform_admin_creates_tenant_wide_roles_without_branches(target_role):
    assert _status('platform_admin', [], target_role, []) is None


@pytest.mark.parametrize('target_role', ['branch_admin', 'manager', 'admin', 'barber'])
@pytest.mark.parametrize('actor_role', ['platform_admin', 'owner', 'branch_admin'])
def test_a_branch_scoped_role_needs_at_least_one_branch(actor_role, target_role):
    """Without a branch the account would be created able to see nothing (or, worse, be read as unscoped)."""
    assert _status(actor_role, OWN_BRANCHES, target_role, []) == 400


@pytest.mark.parametrize('target_role', ['branch_admin', 'manager', 'admin', 'barber'])
@pytest.mark.parametrize('actor_role', ['branch_admin', 'manager'])
def test_a_scoped_actor_cannot_hand_out_a_branch_it_does_not_have(actor_role, target_role):
    """The branches of a new account must be inside the creator's own: otherwise a branch admin widens itself."""
    assert _status(actor_role, OWN_BRANCHES, target_role, [1, 3]) == 403
    assert _status(actor_role, OWN_BRANCHES, target_role, [3]) == 403


@pytest.mark.parametrize('actor_role', ['branch_admin', 'manager'])
def test_a_scoped_actor_with_no_branches_of_its_own_can_hand_out_none(actor_role):
    assert _status(actor_role, [], 'manager', [1]) == 403


@pytest.mark.parametrize('target_role', ['branch_admin', 'manager', 'admin', 'barber'])
@pytest.mark.parametrize('company_ids', [[1], [2], [1, 2]])
def test_a_scoped_actor_may_hand_out_its_own_branches(target_role, company_ids):
    assert _status('branch_admin', OWN_BRANCHES, target_role, company_ids) is None


@pytest.mark.parametrize('actor_role', ['platform_admin', 'owner'])
def test_a_tenant_level_actor_is_not_limited_to_branches_of_its_own(actor_role):
    """Their reach is the tenant (checked against the tenant's branches elsewhere), not a per-user branch list."""
    assert _status(actor_role, [], 'manager', [1, 2, 3]) is None
