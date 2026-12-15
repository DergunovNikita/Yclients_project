// Pure logic of the Team page's access matrix (role × money metric / capability), kept free of the DOM for node tests.
//
// State is `{role: {money: {code: bool}, caps: {code: bool}}}` and holds what is ticked *including* the remembered
// value of a capability whose prerequisite is off: that value is what Save sends (the server reduces on read) and
// what comes back when the prerequisite is ticked again.

const MONEY = 'money';
const CAPABILITY = 'capability';
export const MONEY_SECTION = 'money';

/**
 * Rows grouped in sections, money metrics first, then the server's capability sections in its order.
 * A server without `capabilities` (older release) yields the money section only.
 */
export function buildAccessMatrix(data) {
  const roles = Object.keys(data?.roles || {});
  const sections = [];
  const moneyRows = (data?.money_metrics || []).map((metric) => ({
    kind: MONEY, code: metric.code, label: metric.label, roles, requires: [], requiresMoney: [],
  }));
  if (moneyRows.length) sections.push({ code: MONEY_SECTION, label: '', rows: moneyRows });

  // A role the server sent no switches for (server skew) has no configurable capability: it must neither show them
  // unticked nor store `false` for all of them on Save.
  const capabilityRoles = new Set(Object.keys(data?.role_capabilities || {}));
  const bySection = new Map((data?.capability_sections || []).map((s) => [s.code, { code: s.code, label: s.label, rows: [] }]));
  for (const capability of data?.capabilities || []) {
    // A section the server did not declare still renders: nothing the response holds is dropped.
    if (!bySection.has(capability.section)) {
      bySection.set(capability.section, { code: capability.section, label: capability.section, rows: [] });
    }
    bySection.get(capability.section).rows.push({
      kind: CAPABILITY,
      code: capability.code,
      label: capability.label,
      roles: (capability.roles || []).filter((role) => capabilityRoles.has(role)),
      requires: capability.requires || [],
      requiresMoney: capability.requires_money || [],
    });
  }
  for (const section of bySection.values()) if (section.rows.length) sections.push(section);
  return { roles, sections, rows: sections.flatMap((section) => section.rows) };
}

const configurable = (row, role) => row.kind === MONEY || row.roles.includes(role);

/** What the server says is ticked now; money limited to the metrics on screen, capabilities to configurable pairs. */
export function createAccessState(data, matrix) {
  const state = {};
  for (const role of matrix.roles) {
    const visible = new Set(data?.roles?.[role] || []);
    const stored = data?.role_capabilities?.[role] || {};
    state[role] = { money: {}, caps: {} };
    for (const row of matrix.rows) {
      if (!configurable(row, role)) continue;
      if (row.kind === MONEY) state[role].money[row.code] = visible.has(row.code);
      else state[role].caps[row.code] = Boolean(stored[row.code]);
    }
  }
  return state;
}

const slot = (row) => (row.kind === MONEY ? 'money' : 'caps');

export function setAccessValue(state, role, row, value) {
  return { ...state, [role]: { ...state[role], [slot(row)]: { ...state[role][slot(row)], [row.code]: Boolean(value) } } };
}

function findRow(matrix, kind, code) {
  return matrix.rows.find((row) => row.kind === kind && row.code === code);
}

function prerequisites(matrix, row) {
  return [
    ...row.requires.map((code) => findRow(matrix, CAPABILITY, code)),
    ...row.requiresMoney.map((code) => findRow(matrix, MONEY, code)),
  ].filter(Boolean);
}

/**
 * One cell: `available` false is a "not available" cell (no checkbox); otherwise `checked` is what is shown (the
 * remembered value, cleared while a prerequisite is off), `disabled` says a prerequisite is off and `missing` lists
 * those prerequisite rows. A prerequisite that is not configurable for the role cannot be ticked here and counts as met.
 */
export function accessCell(matrix, state, role, row, seen = new Set()) {
  if (!configurable(row, role)) return { available: false, checked: false, disabled: true, missing: [] };
  const raw = Boolean(state[role]?.[slot(row)]?.[row.code]);
  const guard = new Set(seen).add(`${row.kind}:${row.code}`);
  const missing = prerequisites(matrix, row).filter((need) => {
    if (guard.has(`${need.kind}:${need.code}`) || !configurable(need, role)) return false;
    return !accessCell(matrix, state, role, need, guard).checked;
  });
  return { available: true, checked: raw && !missing.length, disabled: missing.length > 0, missing };
}

const differs = (matrix, loaded, current, role, kind) => matrix.rows.some((row) => row.kind === kind
  && configurable(row, role)
  && Boolean(loaded[role]?.[slot(row)]?.[row.code]) !== Boolean(current[role]?.[slot(row)]?.[row.code]));

/**
 * The body of one role's PUT. `capabilities` (the role's whole configurable map) goes only when a capability differs
 * from `loaded`: a money-only edit must not turn every current default into a stored override.
 */
export function accessRequestBody(matrix, loaded, current, role) {
  const roleState = current[role];
  const body = {
    role,
    visible_codes: matrix.rows.filter((row) => row.kind === MONEY && roleState.money[row.code]).map((row) => row.code),
  };
  if (differs(matrix, loaded, current, role, CAPABILITY)) body.capabilities = { ...roleState.caps };
  return body;
}

/** PUT bodies of the roles whose money codes or capabilities differ from what was loaded, in the loaded role order. */
export function changedAccess(matrix, loaded, current) {
  return matrix.roles
    .filter((role) => differs(matrix, loaded, current, role, MONEY) || differs(matrix, loaded, current, role, CAPABILITY))
    .map((role) => accessRequestBody(matrix, loaded, current, role));
}
