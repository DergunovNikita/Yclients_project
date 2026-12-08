import { rowMatchesGroupFilter } from './kpiGroups.js';

export function serviceManagementChanges(current = {}, saved = {}) {
  const savedRows = new Map(
    (saved.rows || []).map((row) => [`${row.company_id}:${row.service_id}`, row]),
  );
  const rowChanges = [];
  for (const row of current.rows || []) {
    const previous = savedRows.get(`${row.company_id}:${row.service_id}`);
    // An unreviewed row is sent only once it got a choice (reviewed flips), never as it stands.
    if (row.reviewed === false) continue;
    if (!previous || previous.reviewed === false || previous.kpi_group_id !== row.kpi_group_id) {
      rowChanges.push({ company_id: row.company_id, service_id: row.service_id, kpi_group_id: row.kpi_group_id });
    }
  }
  return { row_changes: rowChanges };
}

// Filters stay live while edits are unsaved: changing one asks through the shared guard. `groupsDirty` locks the
// catalogue rows instead: saving KPI groups reloads the catalogue, so only one editor may hold edits at a time.
export function serviceManagementControls({ loading, hasData, dirty, groupsDirty = false }) {
  return {
    filtersDisabled: Boolean(loading),
    editorDisabled: Boolean(loading || groupsDirty),
    refreshDisabled: Boolean(loading),
    saveDisabled: Boolean(loading || !hasData || !dirty),
    resetDisabled: Boolean(loading || !hasData || !dirty),
  };
}

export function serviceManagementLoadAllowed({ loading, dirty, groupsDirty = false }) {
  return !loading && !dirty && !groupsDirty;
}

export function latestServiceManagementTimestamp(...values) {
  return values.reduce((latest, value) => {
    if (!value) return latest;
    if (!latest) return value;
    const latestTime = Date.parse(latest);
    const valueTime = Date.parse(value);
    if (Number.isNaN(valueTime)) return latest;
    return Number.isNaN(latestTime) || valueTime > latestTime ? value : latest;
  }, null);
}

export function filterServiceManagementResult(data = {}, { kpi_group: groupFilter } = {}) {
  const rows = (data.rows || []).filter((row) => rowMatchesGroupFilter(row, data.groups, groupFilter));
  return { ...data, rows, total: rows.length };
}

export function settleServiceManagementLoad(request, setLoading) {
  setLoading(false);
  if (request.isCurrent()) request.finish();
}

export async function runServiceManagementMutation(mutate, {
  setLoading,
  onSuccess,
  onError,
}) {
  setLoading(true);
  try {
    const result = await mutate();
    onSuccess(result);
    return { ok: true, result };
  } catch (error) {
    onError(error);
    return { ok: false, error };
  } finally {
    setLoading(false);
  }
}

export function mergeServiceManagementResult(data = {}, result = {}) {
  const rows = [...(data.rows || [])];
  const rowIndexes = new Map(rows.map((row, index) => [`${row.company_id}:${row.service_id}`, index]));
  let newlyReviewed = 0;
  for (const row of result.rows || []) {
    const key = `${row.company_id}:${row.service_id}`;
    const index = rowIndexes.get(key);
    if (index === undefined) {
      rowIndexes.set(key, rows.length);
      rows.push({ ...row });
    } else {
      if (rows[index].reviewed === false && row.reviewed !== false) newlyReviewed += 1;
      rows[index] = { ...rows[index], ...row };
    }
  }
  const merged = { ...data, rows };
  // The notice counts unreviewed services of every branch; the rows just reviewed were part of it.
  if (typeof data.unreviewed_count === 'number') {
    merged.unreviewed_count = Math.max(0, data.unreviewed_count - newlyReviewed);
  }
  return merged;
}
