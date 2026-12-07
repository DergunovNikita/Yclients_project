// Small DOM-free pieces of the admin page, kept apart from admin.js so node can test them.

/**
 * Open/close bookkeeping for the page's modals.
 *
 * `entries` are `{ modal, close }` in Escape priority, top-most first. The page scrolls behind an open modal
 * only when none is open, so the body class follows "is any modal open", not the last one touched.
 */
export function createModalManager(entries, body, openClass = 'admin-modal-open') {
  const anyOpen = () => entries.some(({ modal }) => !modal.hidden);
  // Focus goes back to the control that opened a modal once it closes (keyboard and screen-reader users).
  const openers = new Map();
  return {
    anyOpen,
    open(modal) {
      const opener = body.ownerDocument?.activeElement;
      // Re-opening an open modal would otherwise record a field inside it as the opener.
      if (modal.hidden && opener && opener !== body) openers.set(modal, opener);
      modal.hidden = false;
      body.classList.add(openClass);
    },
    close(modal) {
      modal.hidden = true;
      if (!anyOpen()) body.classList.remove(openClass);
      const opener = openers.get(modal);
      openers.delete(modal);
      if (opener?.isConnected && !opener.hidden) opener.focus?.();
    },
    /** Closes the top-most open modal; false when none was open. */
    closeTopmost() {
      const top = entries.find(({ modal }) => !modal.hidden);
      if (!top) return false;
      top.close();
      return true;
    },
  };
}

/**
 * Remembers which tenant a request was made for; the returned check says whether it is still the one on screen.
 *
 * A platform admin can switch tenants while the previous tenant's lists are still loading, and an older answer
 * must not overwrite the newer tenant's data.
 */
export function tenantRequestGuard(currentTenantId) {
  const requestedFor = currentTenantId();
  return () => requestedFor === currentTenantId();
}

// Mirrors ROLE_LEVEL in auth_hierarchy.py (admin and barber share a rank): the order of the Role column when sorted.
// A staff row without an account has no role and goes after every real one.
const ROLE_RANK = { platform_admin: 0, owner: 1, branch_admin: 2, manager: 3, admin: 4, barber: 4 };

export function roleRank(role) {
  return role in ROLE_RANK ? ROLE_RANK[role] : Object.keys(ROLE_RANK).length;
}

/** Position of the first of `companyIds` in the tenant's branch order; null for no branches. Unknown ids go last. */
export function firstBranchPosition(companyIds, branches) {
  if (!companyIds?.length) return null;
  const positions = companyIds.map((id) => {
    const index = branches.findIndex((branch) => branch.id === id);
    return index === -1 ? branches.length : index;
  });
  return Math.min(...positions);
}

/**
 * Roles whose visible metrics differ between what the server sent (`loaded`) and what is ticked now (`current`),
 * as `[role, codes]` in the loaded order. Both are `{role: codes[]}`; code order does not matter.
 */
export function changedVisibility(loaded, current) {
  return Object.keys(loaded)
    .filter((role) => {
      const before = new Set(loaded[role] || []);
      const after = new Set(current[role] || []);
      return before.size !== after.size || [...after].some((code) => !before.has(code));
    })
    .map((role) => [role, [...(current[role] || [])]]);
}

/** What a form holds right now, to compare with the same snapshot taken when it was opened. */
export function fieldsSnapshot(fields) {
  return JSON.stringify(fields.map((field) => {
    if (field.type === 'checkbox') return field.checked;
    if (field.multiple) return [...field.selectedOptions].map((option) => option.value);
    return field.value;
  }));
}
