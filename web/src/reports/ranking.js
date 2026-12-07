export function rankingRowsForMetric(table, metric) {
  const ranking = table?.ranking;
  if (!ranking) return table?.rows || [];
  return ranking.rows_by_metric?.[metric] || [];
}

export function tableHasRows(table) {
  if ((table?.rows || []).length) return true;
  const byMetric = table?.ranking?.rows_by_metric || {};
  return Object.values(byMetric).some((rows) => (rows || []).length > 0);
}

const LEVEL_DIGITS = 3;

function positiveNumber(value) {
  if (value === null || value === undefined || value === '') return null;
  const number = Number(value);
  return Number.isFinite(number) && number > 0 ? number : null;
}

function level(value, max) {
  return Number(Math.min(1, Math.max(0, value / max)).toFixed(LEVEL_DIGITS));
}

/**
 * Shading of a table body: `heat` shades the cells of `table.heatmap_columns` against the largest of them,
 * `bar` draws a bar in the column of the selected ranking metric against that column's largest displayed value.
 *
 * Returns `(rowIndex, columnKey) => { heat?, bar? }` with levels in [0, 1]; only positive numbers get a level.
 * Keys that are not among the rendered `columns` (a hidden money column) and the first column (sticky, opaque)
 * are ignored; a table without any positive value gets no shading.
 */
export function tableShading(table, rows, columns, barMetric = null) {
  const rendered = new Set(columns.slice(1).map((column) => column.key));
  const heatKeys = (table?.heatmap_columns || []).filter((key) => rendered.has(key));
  const barKey = table?.ranking && rendered.has(barMetric) ? barMetric : null;
  const heatValues = rows.flatMap((row) => heatKeys.map((key) => positiveNumber(row[key])));
  const heatMax = Math.max(0, ...heatValues.filter((value) => value !== null));
  const barMax = barKey ? Math.max(0, ...rows.map((row) => positiveNumber(row[barKey]) ?? 0)) : 0;
  return (rowIndex, columnKey) => {
    const value = rows[rowIndex]?.[columnKey];
    const positive = positiveNumber(value);
    if (positive === null) return {};
    if (heatMax > 0 && heatKeys.includes(columnKey)) return { heat: level(positive, heatMax) };
    if (barMax > 0 && columnKey === barKey) return { bar: level(positive, barMax) };
    return {};
  };
}
