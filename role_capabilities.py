"""Role x capability catalog: what an owner may switch on or off for a subordinate role, and the effective result.

A leaf module: nothing here reads the database. The owner's choices live in
`PortalMetricVisibility.capability_overrides`; `effective_capabilities` turns them (plus the money codes the role
may see) into the set a request is checked against.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from auth_hierarchy import PLATFORM_ADMIN_ROLE, TENANT_OWNER_ROLE
from plan_config import ALL_MONEY_CODES

_ROLES_WITH_ALL = (PLATFORM_ADMIN_ROLE, TENANT_OWNER_ROLE)
_STAFF_ROLES = ('branch_admin', 'manager', 'admin', 'barber')


@dataclass(frozen=True)
class Capability:
    """One switchable ability.

    `default_roles` is today's behaviour; `configurable_roles` is the ceiling: the owner may flip the capability
    for these roles only. `requires` / `requires_money` make a capability unusable without another capability /
    money code, whatever the owner ticked.
    """

    code: str
    label: str
    section: str
    default_roles: tuple[str, ...]
    configurable_roles: tuple[str, ...]
    requires: tuple[str, ...] = ()
    requires_money: tuple[str, ...] = ()


CAPABILITY_SECTIONS: tuple[tuple[str, str], ...] = (
    ('reports', 'Отчёты'),
    ('editors', 'Редакторы и настройки'),
    ('clients', 'Клиенты'),
)

# One per report group of `dashboard_reports.REPORT_GROUP_ORDER` except `diagnostics` (platform-only usage report);
# `dashboard_reports` checks the two stay in step at import.
REPORT_CAPABILITY_GROUPS: tuple[tuple[str, str], ...] = (
    ('finance', 'Отчёты: финансы'),
    ('services', 'Отчёты: услуги'),
    ('team', 'Отчёты: команда'),
    ('operations', 'Отчёты: операции'),
    ('clients', 'Отчёты: клиенты'),
    ('goods', 'Отчёты: товары'),
)

CAPABILITIES: tuple[Capability, ...] = (
    *(
        Capability(f'reports.{group}', label, 'reports', _STAFF_ROLES, _STAFF_ROLES)
        for group, label in REPORT_CAPABILITY_GROUPS
    ),
    Capability(
        'plan.settings',
        'Настройка плана',
        'editors',
        ('branch_admin',),
        ('branch_admin', 'manager'),
        requires_money=('revenue',),
    ),
    Capability('services.manage', 'Группы услуг', 'editors', ('branch_admin',), ('branch_admin', 'manager')),
    Capability(
        'kpi_groups.manage',
        'KPI-группы',
        'editors',
        (),
        ('branch_admin',),
        requires=('services.manage',),
    ),
    Capability(
        'payments.branch_totals',
        'Платежи филиала',
        'editors',
        ('branch_admin', 'manager'),
        ('branch_admin', 'manager'),
        requires_money=('revenue',),
    ),
    Capability('manual_facts.edit', 'Ручные факты', 'editors', _STAFF_ROLES, _STAFF_ROLES),
    # The one capability that opens personal data (names and phones). The front desk makes the call-backs, so the
    # owner may switch it on for `admin` (his decision of 29.12.2026); the chair never gets it. Off for `admin` until
    # he ticks it: on by default would be `admin` added to the first tuple (`default_roles`) below, no other code edit.
    # A stored value wins over the default only where the row holds this key: a row saved from the panel since the box
    # exists (the panel sends the role's whole map). A row saved earlier has no such key and follows the default.
    Capability(
        'clients.lists',
        'Статусы клиентов, списки с именами и телефонами, отметки звонков',
        'clients',
        ('branch_admin', 'manager'),
        ('branch_admin', 'manager', 'admin'),
    ),
)

CAPABILITY_BY_CODE: dict[str, Capability] = {capability.code: capability for capability in CAPABILITIES}
ALL_CAPABILITY_CODES: frozenset[str] = frozenset(CAPABILITY_BY_CODE)


def validate_catalog(capabilities: Iterable[Capability]) -> None:
    """Fail at import on a catalog the resolver and the editor would read differently."""
    capabilities = tuple(capabilities)
    by_code = {capability.code: capability for capability in capabilities}
    if len(by_code) != len(capabilities):
        raise RuntimeError('duplicate capability code')
    for capability in by_code.values():
        if not set(capability.default_roles) | set(capability.configurable_roles) <= set(_STAFF_ROLES):
            raise RuntimeError(f'capability {capability.code}: bad roles')
        if not set(capability.requires) <= set(by_code):
            raise RuntimeError(f'capability {capability.code}: unknown requirement')
        if not set(capability.requires_money) <= ALL_MONEY_CODES:
            raise RuntimeError(f'capability {capability.code}: unknown money code')
        if capability.section not in dict(CAPABILITY_SECTIONS):
            raise RuntimeError(f'capability {capability.code}: unknown section')
        for need in capability.requires:
            # The editor counts a prerequisite the role cannot tick as met; the resolver would not.
            if not set(capability.configurable_roles) <= set(by_code[need].configurable_roles):
                raise RuntimeError(f'capability {capability.code}: {need} is not configurable for all its roles')
    for code in by_code:
        seen: set[str] = set()
        stack = list(by_code[code].requires)
        while stack:
            need = stack.pop()
            if need == code:
                raise RuntimeError(f'capability {code}: requirement cycle')
            if need not in seen:
                seen.add(need)
                stack.extend(by_code[need].requires)


validate_catalog(CAPABILITIES)


def report_capability(group: str) -> str | None:
    """Capability that opens the reports of a group; `None` for a group without one (`diagnostics`)."""
    code = f'reports.{group}'
    return code if code in ALL_CAPABILITY_CODES else None


def configurable_capabilities_for_role(role: str) -> list[Capability]:
    return [capability for capability in CAPABILITIES if role in capability.configurable_roles]


def default_capability_map(role: str) -> dict[str, bool]:
    """`{code: default}` for every capability configurable for the role."""
    return {
        capability.code: role in capability.default_roles for capability in configurable_capabilities_for_role(role)
    }


def stored_capability_map(role: str, overrides: Any) -> dict[str, bool]:
    """What the owner ticked: the stored bool where there is one, the default elsewhere (not dependency-reduced)."""
    stored = overrides if isinstance(overrides, dict) else {}
    return {
        code: stored[code] if isinstance(stored.get(code), bool) else default
        for code, default in default_capability_map(role).items()
    }


def effective_capabilities(
    role: str | None,
    overrides: Any,
    money_codes: Iterable[str],
) -> frozenset[str]:
    """Capabilities a role really has: defaults, the owner's overrides inside the ceiling, then dependencies."""
    if role in _ROLES_WITH_ALL:
        return ALL_CAPABILITY_CODES
    if role not in _STAFF_ROLES:
        return frozenset()
    stored: Mapping[str, Any] = overrides if isinstance(overrides, dict) else {}
    money = set(money_codes)
    granted: set[str] = set()
    for capability in CAPABILITIES:
        value = stored.get(capability.code)
        if role in capability.configurable_roles and isinstance(value, bool):
            allowed = value
        else:
            allowed = role in capability.default_roles
        if allowed and set(capability.requires_money) <= money:
            granted.add(capability.code)
    changed = True
    while changed:
        changed = False
        for code in tuple(granted):
            if not set(CAPABILITY_BY_CODE[code].requires) <= granted:
                granted.discard(code)
                changed = True
    return frozenset(granted)
