// The machine behind every hand-entered editor (reviews, additional OPZ, Yandex Pay): load, edit, save with
// optimistic locking, the unsaved-changes guard and the filter listeners. What differs between the editors —
// markup, request body, what a typed cell means — arrives as `config`; the page's own services arrive as `host`.
import { changedRows, decideDraftRestore } from './editorDrafts.js';
import { t } from './i18n.js';
import { idListParam, parseIdList, selectedValues, setSelectedValues } from './multiSelect.js';
import { isHalfTypedDay } from './reportingWindow.js';

/**
 * @param config.view         view name for request scoping and `host.markViewLoaded`
 * @param config.filter       the pickers: `{ <periodField>, branch, load }` plus `staff` where the editor has one;
 *                            branch and staff are multiple selects, their loaded scope is a comma-separated id list
 * @param config.periodField  name of the period picker in `filter` and in the filter scope: `'month'` (default) or `'day'`
 * @param config.editorEl     container whose `input` events mark the draft dirty
 * @param config.saveButton   inline save button
 * @param config.path         endpoint, GET and POST alike
 * @param config.params       (filters) => GET query
 * @param config.render       (data, loadedFilters) => draws the rows, then calls `editor.accept()`
 * @param config.draftSnapshot () => comparable form of what the cells hold now
 * @param config.request      () => `{ body, filters }`; may throw, which is shown like a failed save
 * @param config.precheck     optional, runs before the saving state starts: a falsy result means the draft was
 *                            refused (and already reported), otherwise it is the `request()` result
 * @param config.conflictMessageKey  what a 409 tells the user
 * @param config.onInput      optional, runs on every `input` event before the dirty check
 * @param config.draft        optional, with `host.drafts`: keeps what was typed across a reload. `{ id, collect, apply }` —
 *                            `collect()` lists every row as `{ key, cells, server, previous }` (`previous` is what the
 *                            row's `previous_value` would be), `apply([{ key, cells }])` types the cells back in
 * @param host  dashboard services: fetchJson, postJson, beginViewRequest, clearError, showError,
 *              setFilterLoading, loadSyncStatus, markViewLoaded, isSupersededRequest,
 *              updateFloatingEditorSave, refreshStaffForBranch, refilterForPeriod, guard, filterDropdowns,
 *              and optionally `drafts` (editorDrafts.js controller)
 */
export function createManualEntryEditor(config, host) {
  const { filter } = config;
  const field = config.periodField || 'month';
  const drafts = config.draft ? host.drafts || null : null;
  const editor = {
    rows: [],
    editable: true,
    dirty: false,
    saving: false,
    loading: false,
    loadedFilters: null,
    savedData: null,
    savedSnapshot: '',
  };

  // The branch and worker lists the loaded scope was chosen from.
  let loadedOptions = null;
  const optionLists = () => ({ branch: filter.branch.innerHTML, staff: filter.staff?.innerHTML });
  function setOptionLists(lists) {
    filter.branch.innerHTML = lists.branch;
    if (filter.staff) filter.staff.innerHTML = lists.staff;
  }
  const offers = (select, list) => {
    const offered = new Set(Array.from(select.options, (option) => option.value));
    return parseIdList(list).every((id) => offered.has(id));
  };

  // The pickers as they read now, as opposed to `loadedFilters`: what the rows were fetched or saved for.
  editor.filters = () => ({
    [field]: filter[field].value,
    branch: idListParam(selectedValues(filter.branch)),
    ...(filter.staff ? { staff: idListParam(selectedValues(filter.staff)) } : {}),
  });

  function setPickers(filters) {
    filter[field].value = filters[field];
    setSelectedValues(filter.branch, parseIdList(filters.branch));
    if (filter.staff) setSelectedValues(filter.staff, parseIdList(filters.staff));
    host.filterDropdowns[filter.branch.id]?.refresh();
    if (filter.staff) host.filterDropdowns[filter.staff.id]?.refresh();
  }

  editor.restoreFilters = () => {
    const loaded = editor.loadedFilters;
    if (!loaded) return;
    const now = editor.filters();
    // Both lists follow the period and the worker list the branches: rebuilt for others, they offer other choices,
    // and a choice with no option reads as «all».
    if (now.branch !== loaded.branch || now[field] !== loaded[field]
      || (filter.staff && !offers(filter.staff, loaded.staff))) {
      setOptionLists(loadedOptions);
    }
    setPickers(loaded);
  };

  editor.setDirty = (isDirty) => {
    editor.dirty = isDirty;
    config.saveButton.disabled = editor.saving || editor.loading || !editor.rows.length || !editor.editable;
    host.updateFloatingEditorSave();
  };

  // From a picker change until its load settles the rows still belong to the old scope while the pickers name the
  // new one: a value typed then would be saved into the old day or month. Loads overlap, so they are counted.
  let pendingLoads = 0;
  const lockRows = () => { config.editorEl.inert = editor.saving || editor.loading; };
  async function whileLoading(action) {
    pendingLoads += 1;
    editor.loading = true;
    lockRows();
    editor.setDirty(editor.dirty);
    try {
      return await action();
    } finally {
      pendingLoads -= 1;
      editor.loading = pendingLoads > 0;
      lockRows();
      editor.setDirty(editor.dirty);
    }
  }

  editor.updateDirtyFromForm = () => {
    editor.setDirty(config.draftSnapshot() !== editor.savedSnapshot);
  };

  // The draft follows the scope the rows were loaded for, whatever the pickers show now.
  function scheduleDraft() {
    if (!drafts || !editor.loadedFilters || editor.saving) return;
    drafts.schedule(config.draft.id, editor.loadedFilters, () => {
      const rows = changedRows(config.draft.collect());
      return rows.length ? { rows } : null;
    });
  }

  // Only after a plain load: a save, a discard and a 409 reload all mean the typed values are settled or refused.
  function restoreDraft() {
    if (!drafts || !editor.rows.length || !editor.editable) return;
    const scope = editor.loadedFilters;
    const stored = drafts.read(config.draft.id, scope);
    const rows = Array.isArray(stored?.rows)
      ? stored.rows.filter((row) => row && typeof row.key === 'string' && row.cells && typeof row.cells === 'object')
      : [];
    if (!rows.length) {
      if (stored) drafts.clear(config.draft.id, scope);
      return;
    }
    const { apply, dropped } = decideDraftRestore(rows, config.draft.collect());
    if (!apply.length) {
      drafts.clear(config.draft.id, scope);
      drafts.showNotice(config.editorEl, 'outdated');
      return;
    }
    config.draft.apply(apply);
    editor.updateDirtyFromForm();
    scheduleDraft();
    drafts.showNotice(config.editorEl, 'restored', { dropped, onDiscard: () => editor.discard() });
  }

  // Called by `config.render` once the rows are on the page: this is the new baseline.
  editor.accept = (data, loadedFilters) => {
    drafts?.cancel(config.draft.id);
    drafts?.hideNotice(config.editorEl);
    editor.savedData = structuredClone(data || { rows: [] });
    editor.loadedFilters = loadedFilters;
    loadedOptions = optionLists();
    editor.savedSnapshot = config.draftSnapshot();
    editor.setDirty(false);
  };

  editor.discard = () => {
    if (editor.loadedFilters) drafts?.clear(config.draft.id, editor.loadedFilters);
    editor.restoreFilters();
    if (editor.savedData) config.render(structuredClone(editor.savedData), editor.filters());
    else editor.setDirty(false);
  };

  editor.loadEditor = async ({ signal = null, restore = false } = {}) => {
    const filters = editor.filters();
    const payload = await host.fetchJson(config.path, config.params(filters), {
      retry: () => editor.load(),
      signal,
    });
    config.render(payload.data, filters);
    if (restore) restoreDraft();
  };

  editor.load = () => whileLoading(loadScope);

  async function loadScope() {
    const request = host.beginViewRequest(config.view);
    host.clearError();
    host.setFilterLoading(filter, true);
    const wanted = { filters: editor.filters(), options: optionLists() };

    const syncStatus = host.loadSyncStatus();
    try {
      await editor.loadEditor({ signal: request.signal, restore: true });
      if (!request.isCurrent()) return;
      host.markViewLoaded(config.view);
      host.clearError();
      await syncStatus;
    } catch (error) {
      if (host.isSupersededRequest(error) || !request.isCurrent()) return;
      host.showError(error.message, { retry: retryOfFailedLoad(wanted) });
    } finally {
      // Same rule as runViewLoad: a load cancelled by a tab switch has no successor to enable the button again.
      if (!request.hasSuccessor()) host.setFilterLoading(filter, false);
      if (request.isCurrent()) request.finish();
    }
  }

  // The rows and Save still belong to the loaded scope, so the pickers go back to it; Retry asks for what was wanted,
  // behind the same unsaved-changes guard as a picker: something may have been typed since the failure.
  function retryOfFailedLoad(wanted) {
    if (!editor.loadedFilters) return () => editor.load();
    editor.restoreFilters();
    return () => guarded(async () => {
      setOptionLists(wanted.options);
      setPickers(wanted.filters);
      await editor.load();
    });
  }

  // Someone saved the same period between our load and our save. Their value wins; what we typed
  // is not merged in, because the sum of two people's edits is nobody's intent.
  async function recoverFromConflict() {
    if (editor.loadedFilters) drafts?.clear(config.draft.id, editor.loadedFilters);
    try {
      await editor.loadEditor();
      host.showError(t(config.conflictMessageKey));
    } catch (reloadError) {
      host.showError(reloadError.message, { retry: () => editor.load() });
    }
  }

  editor.save = async () => {
    if (editor.saving || editor.loading || !editor.rows.length || !editor.editable) return;
    let refused = null;
    if (config.precheck) {
      refused = config.precheck();
      if (!refused) return;
    }
    editor.saving = true;
    try {
      // A key typed while the request is out would be lost: the response re-renders the rows and takes a new baseline.
      config.editorEl.inert = true;
      host.updateFloatingEditorSave();
      host.clearError();
      config.saveButton.disabled = true;
      config.saveButton.textContent = t('common.saving');

      // The saved response belongs to the scope the rows were loaded for, whatever the pickers show now.
      const { body, filters } = refused || config.request();
      const payload = await host.postJson(config.path, body);
      config.render(payload.data, filters);
      drafts?.clear(config.draft.id, filters);
    } catch (error) {
      if (error.status === 409) await recoverFromConflict();
      else host.showError(error.message, { retry: () => editor.save() });
    } finally {
      editor.saving = false;
      lockRows();
      config.saveButton.textContent = t('dash.saveFact');
      editor.setDirty(editor.dirty);
    }
  };

  // Every picker change goes through the guard; declining puts the pickers back where the rows came from.
  async function guarded(action) {
    const changed = await host.guard.run(() => whileLoading(action));
    if (!changed) editor.restoreFilters();
  }

  editor.bind = () => {
    filter.load.addEventListener('click', () => host.guard.run(() => editor.load()));
    filter[field].addEventListener('change', async () => {
      const requestedPeriod = filter[field].value;
      // A half-typed period has no data to ask for; leave the editor on the one it holds.
      if (!requestedPeriod) {
        editor.restoreFilters();
        return;
      }
      // Chromium reports every digit of a typed year; restoring or loading now would break the typing.
      if (field === 'day' && isHalfTypedDay(requestedPeriod)) return;
      await guarded(async () => {
        filter[field].value = requestedPeriod;
        // The branch and worker lists depend on the period, and only a period the user kept may rebuild them.
        if ((await host.refilterForPeriod(filter)) === false) return;
        await editor.load();
      });
    });
    // Left unfinished, the day must not name one the rows do not belong to.
    filter[field].addEventListener('blur', () => {
      if (field === 'day' && isHalfTypedDay(filter.day.value)) editor.restoreFilters();
    });
    filter.branch.addEventListener('change', async () => {
      const requestedBranch = selectedValues(filter.branch);
      await guarded(async () => {
        setSelectedValues(filter.branch, requestedBranch);
        host.filterDropdowns[filter.branch.id]?.refresh();
        if (filter.staff) await host.refreshStaffForBranch(filter, () => editor.load());
        else await editor.load();
      });
    });
    if (filter.staff) {
      filter.staff.addEventListener('change', async () => {
        const requestedStaff = selectedValues(filter.staff);
        await guarded(async () => {
          setSelectedValues(filter.staff, requestedStaff);
          host.filterDropdowns[filter.staff.id]?.refresh();
          await editor.load();
        });
      });
    }
    config.saveButton.addEventListener('click', () => editor.save());
    config.editorEl.addEventListener('input', (event) => {
      config.onInput?.(event);
      editor.updateDirtyFromForm();
      scheduleDraft();
    });
  };

  return editor;
}
