// Layout of the Plan/fact tables: sticky first column, sticky header vs. fit, aligned columns. Measures real layout,
// so it is only checked in a browser.

import { alignedColumnWidths, unionColumnKeys } from './planTableColumns.js';

/**
 * The two ResizeObservers are created here and touch nothing until `syncStickyOffsets` runs.
 *
 * @returns syncStickyOffsets, called after every render of the table
 */
export function createPlanTableLayout({ els }) {
  // The 1st sticky column's width varies by locale/content (e.g. Italian "Dimensione" won't
  // break), so the 2nd column's `left` reads a CSS variable that this keeps in sync with it
  // instead of a hardcoded offset. Both the observer and the initial measurement below share
  // stickyColumnWidth() — getBoundingClientRect(), the border-box size `left` has to match
  // under this page's `box-sizing: border-box` — never a ResizeObserver entry's own
  // contentRect, which excludes padding and undershoots by exactly that much.
  //
  // A ResizeObserver, not a plain window resize listener: renderPlanFact can run while the
  // Plan/actual view is still `display: none` (branch cell measures 0 then), and only the
  // observer fires again once the view is shown and the cell gets its real layout box.
  function stickyColumnWidth(cell) {
    return cell.getBoundingClientRect().width;
  }

  const planTableStickyObserver = new ResizeObserver((entries) => {
    entries.forEach((entry) => {
      const width = stickyColumnWidth(entry.target);
      if (!width) return;
      entry.target.closest('.plan-table')?.style.setProperty('--plan-col1-width', `${width}px`);
    });
  });

  // A table that fits is not a scroll container, so its sticky header follows the page; one that does not fit
  // scrolls inside a height-limited box instead (see .table-scroll--sticky-head in dashboard.css).
  // The width is compared with the box's inner width *including* the room a vertical scrollbar would take: the
  // table is as wide as max(min-content, room), so the answer is the same whether or not the box scrolls right now.
  // `scroll.scrollWidth <= scroll.clientWidth` would not be: a table between the two widths would stay in whichever
  // state it was in (not fitting with a scrollbar, fitting without one) until the next resize.
  function syncPlanTableFit(scroll) {
    const table = scroll.querySelector('.plan-table');
    if (!table) return;
    const style = getComputedStyle(scroll);
    const inner = scroll.offsetWidth - (parseFloat(style.borderLeftWidth) || 0) - (parseFloat(style.borderRightWidth) || 0);
    scroll.classList.toggle('table-scroll--fits', table.offsetWidth <= inner + 1);
    // The sticky header's real height: a jump to a sub-header row must land below it (see dashboard.css).
    const head = table.querySelector('thead');
    if (head) scroll.style.setProperty('--plan-head-height', `${head.offsetHeight}px`);
  }

  function columnKey(cell, index) {
    return cell.dataset.metric || `col${index}`;
  }

  // The branch table and the staff table below it carry the same metric columns; left to auto layout, each spreads
  // its spare room by its own content and the columns drift apart. Measured at min-content (what the cells need),
  // then laid out fixed with one width per column key (see planTableColumns.js). The board's tables are people
  // columns, not metrics, and stay on auto layout. Re-run on every resize: the spare room depends on the box width.
  function alignPlanTableColumns(root) {
    const tables = [...root.querySelectorAll('.plan-table:not(.plan-board)')];
    if (tables.length < 2) return;
    tables.forEach((table) => {
      table.querySelector(':scope > colgroup')?.remove();
      table.style.tableLayout = '';
      table.style.width = 'min-content';
    });
    const minWidths = new Map();
    const keysByTable = tables.map((table) => [...(table.tHead?.rows[0]?.cells || [])].map((cell, index) => {
      const key = columnKey(cell, index);
      minWidths.set(key, Math.max(minWidths.get(key) || 0, Math.ceil(cell.getBoundingClientRect().width)));
      return key;
    }));
    const allKeys = unionColumnKeys(keysByTable);
    tables.forEach((table, index) => {
      const scroll = table.closest('.table-scroll');
      const inner = scroll ? scroll.clientWidth : 0;
      // Hidden view (nothing measured yet): back to auto layout; the fit observer runs this again once it is shown.
      if (!inner || ![...minWidths.values()].some(Boolean)) {
        table.style.width = '';
        return;
      }
      const widths = alignedColumnWidths(keysByTable[index], allKeys, minWidths, inner);
      const colgroup = document.createElement('colgroup');
      widths.forEach((width) => {
        const col = document.createElement('col');
        col.style.width = `${width}px`;
        colgroup.append(col);
      });
      table.prepend(colgroup);
      table.style.tableLayout = 'fixed';
      table.style.width = `${widths.reduce((sum, width) => sum + width, 0)}px`;
    });
  }

  const planTableFitObserver = new ResizeObserver((entries) => {
    alignPlanTableColumns(els.planFactTable);
    entries.forEach((entry) => syncPlanTableFit(entry.target.closest('.table-scroll') || entry.target));
  });

  function syncPlanTableStickyOffsets() {
    // Disconnect first: each render replaces the table markup wholesale, so the previous
    // .branch-cell elements are already detached and would otherwise pile up as dead
    // observations for as long as the page stays open.
    planTableStickyObserver.disconnect();
    planTableFitObserver.disconnect();
    alignPlanTableColumns(els.planFactTable);
    document.querySelectorAll('.plan-table').forEach((table) => {
      const scroll = table.closest('.table-scroll');
      if (scroll) {
        scroll.classList.add('table-scroll--sticky-head');
        syncPlanTableFit(scroll);
        planTableFitObserver.observe(scroll);
        planTableFitObserver.observe(table);
      }
      const branchCell = table.querySelector('.branch-cell');
      if (!branchCell) return;
      // box: 'border-box' — the default (content-box) would miss a future CSS edit that
      // changes only padding at the 560px breakpoint without also changing `width`; today's
      // rule changes both, but observing the box we actually measure above is what makes
      // that true by construction instead of by coincidence.
      planTableStickyObserver.observe(branchCell, { box: 'border-box' });
      const width = stickyColumnWidth(branchCell);
      if (width) table.style.setProperty('--plan-col1-width', `${width}px`);
    });
  }

  return { syncStickyOffsets: syncPlanTableStickyOffsets };
}
