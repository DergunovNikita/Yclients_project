import assert from 'node:assert/strict';
import test, { afterEach } from 'node:test';

const { SERVICES_IDS, createEnv, elementsById, fail, ok, tick, typeInto } = await import('./helpers/dom-env.mjs');
const { until } = await import('./helpers/page-env.mjs');
const { createServicesEditors } = await import('../src/servicesEditors.js');
const { enhanceSelect } = await import('../src/customSelect.js');

const SERVICES = '/dashboard/services';
const GROUPS_PATH = '/dashboard/kpi-groups';
const GET_SERVICES = `GET ${SERVICES}`;
const GET_GROUPS = `GET ${GROUPS_PATH}`;
const PATCH_SERVICES = `PATCH ${SERVICES}`;
const PATCH_GROUPS = `PATCH ${GROUPS_PATH}`;
const POST_GROUPS = `POST ${GROUPS_PATH}`;

const OWNER = { role: 'owner', permissions: ['kpi_groups.manage'] };

function group(id, title, extra = {}) {
  return {
    id, title, counts_as_extra: false, is_active: true, sort_order: id, service_count: 0, portal_account_id: 1, ...extra,
  };
}

function servicesResponse(rows = null) {
  const defaults = [
    { company_id: 7, service_id: 101, title: 'Cut', kpi_group_id: null, reviewed: true },
    { company_id: 7, service_id: 102, title: 'Beard', kpi_group_id: 1, reviewed: true },
    { company_id: 7, service_id: 103, title: 'Wash', kpi_group_id: null, reviewed: true },
  ];
  return ok({
    data: {
      rows: rows || defaults,
      categories: ['Hair'],
      groups: [group(1, 'Cosmo', { counts_as_extra: true }), group(2, 'Hair')],
      unreviewed_count: 0,
    },
  });
}

const groupsResponse = () => ok({ data: { groups: [group(1, 'Cosmo', { counts_as_extra: true }), group(2, 'Hair')] } });

let env;
afterEach(async () => {
  await env?.close();
  env = null;
});

// What main.js does: builds the editors over the page, enhances the three catalogue filters, binds once.
// The dropdowns are the real `enhanceSelect` ones: the module refreshes and disables them through the same registry.
function setup({ user = OWNER, branches = [], hostOverrides = {} } = {}) {
  const state = { user, branches };
  env = createEnv({
    hostOverrides: {
      currentUser: () => state.user,
      branchOptions: () => state.branches,
      ...hostOverrides,
    },
  });
  const els = elementsById(env.window.document, SERVICES_IDS);
  const filterDropdowns = [els.serviceFilterBranch, els.serviceFilterCategory, els.serviceFilterGroup]
    .map((select) => enhanceSelect(select, { placeholder: '' }));
  const servicesEditors = createServicesEditors({ els, host: env.host, filterDropdowns });
  const editor = env.attach(servicesEditors.editor);
  servicesEditors.bind();

  const doc = env.window.document;
  const select = (serviceId) => doc.querySelector(`select.service-group-select[data-service-id="${serviceId}"]`);
  const groupTitle = (groupId) => doc.querySelector(`tr[data-group-id="${groupId}"] .kpi-group-title`);
  const groupRows = () => doc.querySelectorAll('tr[data-group-id]');
  const fire = (element, type) => element.dispatchEvent(new env.window.Event(type, { bubbles: true, cancelable: true }));
  const pick = (serviceId, value) => {
    select(serviceId).value = value;
    fire(select(serviceId), 'change');
  };
  const renameGroup = (groupId, title) => typeInto(env.window, groupTitle(groupId), title);
  const load = async (services = servicesResponse(), groups = groupsResponse()) => {
    env.script(GET_SERVICES, services);
    env.script(GET_GROUPS, groups);
    await servicesEditors.load();
    await tick();
  };
  return {
    state, els, servicesEditors, editor, select, groupTitle, groupRows, fire, pick, renameGroup, load, doc,
  };
}

// The drafts a page leaves in its tab: what a reload hands to the next page.
function storedDrafts() {
  const storage = env.window.sessionStorage;
  return Array.from({ length: storage.length }, (_, index) => {
    const key = storage.key(index);
    return [key, storage.getItem(key)];
  });
}

async function reloadWithDrafts(drafts, options) {
  await env.close();
  const page = setup(options);
  drafts.forEach(([key, value]) => env.window.sessionStorage.setItem(key, value));
  return page;
}

const editorsDisabled = (nodes) => [...nodes].every((node) => node.disabled);
const editorsEnabled = (nodes) => [...nodes].every((node) => !node.disabled);

test('a dirty catalog locks the groups panel and a dirty groups panel locks the catalog, never both editable',
  async () => {
    const page = setup();
    await page.load();
    const groupInputs = () => page.els.kpiGroupsTable.querySelectorAll('input, button');
    const catalogSelects = () => page.els.serviceCatalogTable.querySelectorAll('select');
    assert.ok(groupInputs().length > 0 && catalogSelects().length > 0);
    assert.ok(editorsEnabled(groupInputs()) && editorsEnabled(catalogSelects()));

    page.pick(101, '2');
    assert.ok(editorsDisabled(groupInputs()), 'group inputs are locked while the catalog holds edits');
    assert.equal(page.els.kpiGroupAddSubmit.disabled, true);
    assert.ok(editorsEnabled(catalogSelects()));

    page.editor.discard();
    assert.ok(editorsEnabled(groupInputs()));

    page.renameGroup(2, 'Hair 2');
    assert.ok(editorsDisabled(catalogSelects()), 'catalog selects are locked while the groups hold edits');
    assert.equal(page.els.serviceManagementSave.disabled, true);
    assert.ok(editorsEnabled(groupInputs()));
  });

test('the registry entry reports either panel as dirty or saving, saves the dirty one and discards both', async () => {
  const page = setup();
  await page.load();
  assert.equal(page.editor.dirty, false);
  assert.equal(page.editor.saving, false);

  page.pick(101, '2');
  assert.equal(page.editor.dirty, true, 'the catalog alone makes it dirty');
  env.script(PATCH_SERVICES, env.hold);
  env.script(GET_GROUPS, groupsResponse());
  const catalogSave = page.editor.save();
  await tick();
  assert.equal(page.editor.saving, true, 'a running catalog save counts');
  assert.deepEqual(env.patched(SERVICES), [{ row_changes: [{ company_id: 7, service_id: 101, kpi_group_id: 2 }] }]);
  assert.equal(env.patched(GROUPS_PATH).length, 0);
  env.release(PATCH_SERVICES, ok({ data: { rows: [{ company_id: 7, service_id: 101, kpi_group_id: 2, reviewed: true }] } }));
  await catalogSave;
  assert.equal(page.editor.dirty, false);

  page.renameGroup(2, 'Hair 2');
  assert.equal(page.editor.dirty, true, 'the groups alone make it dirty');
  env.script(PATCH_GROUPS, env.hold);
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, groupsResponse());
  const groupsSave = page.editor.save();
  await tick();
  assert.equal(page.editor.saving, true, 'a running groups save counts');
  assert.deepEqual(env.patched(GROUPS_PATH), [{ changes: [{ id: 2, title: 'Hair 2' }] }]);
  env.release(PATCH_GROUPS, ok({ data: null }));
  await groupsSave;
  assert.equal(page.editor.saving, false);

  page.pick(101, '1');
  page.editor.discard();
  assert.equal(page.editor.dirty, false, 'discard puts the catalog back');
  assert.equal(page.select(101).value, 'none');
  page.renameGroup(2, 'Typed');
  page.editor.discard();
  assert.equal(page.editor.dirty, false, 'discard puts the groups back');
  assert.equal(page.groupTitle(2).value, 'Hair');
});

test('a catalog save posts only the changed rows and cuts the merged list by the params it was LOADED with',
  async () => {
    const page = setup();
    await page.load();
    // Narrow the list to the rows without a group: the loaded params now carry kpi_group=none.
    page.els.serviceFilterGroup.value = 'none';
    env.script(GET_SERVICES, servicesResponse([
      { company_id: 7, service_id: 101, title: 'Cut', kpi_group_id: null, reviewed: true },
      { company_id: 7, service_id: 103, title: 'Wash', kpi_group_id: null, reviewed: true },
    ]));
    env.script(GET_GROUPS, groupsResponse());
    page.fire(page.els.serviceFilterGroup, 'change');
    await tick();
    await tick();
    assert.equal(env.calls('fetchJson').filter((call) => call[1] === SERVICES).at(-1)[2].kpi_group, 'none');

    page.pick(101, '1');
    // The controls drifted from what is on screen (a choice the guard has not answered yet).
    page.els.serviceFilterGroup.value = '';
    env.script(PATCH_SERVICES, ok({
      data: { rows: [{ company_id: 7, service_id: 101, kpi_group_id: 1, reviewed: true }] },
    }));
    await page.editor.save();

    assert.deepEqual(env.patched(SERVICES), [{ row_changes: [{ company_id: 7, service_id: 101, kpi_group_id: 1 }] }]);
    // A boolean, not the element: a failed comparison would have node print the whole document.
    assert.equal(page.select(101) === null, true, 'the saved row left the list that was loaded for kpi_group=none');
    assert.ok(page.select(103), 'the untouched row of that list stays');
    assert.equal(page.editor.dirty, false);
    assert.equal(page.editor.loading, false);
    assert.equal(page.els.serviceFilterLoad.disabled, false);
    assert.ok(editorsEnabled(page.els.serviceCatalogTable.querySelectorAll('select')), 'the catalogue is editable again');
  });

test('a failed catalog save keeps the edits, releases the controls and offers a retry', async () => {
  const page = setup();
  await page.load();
  page.pick(101, '2');
  env.script(PATCH_SERVICES, fail('Server error', 500));

  await page.editor.save();

  assert.equal(page.editor.dirty, true);
  assert.equal(page.editor.saving, false);
  assert.equal(page.editor.loading, false);
  assert.equal(page.select(101).value, '2', 'the typed choice is still there');
  assert.equal(page.els.serviceFilterLoad.disabled, false);
  assert.ok(editorsEnabled(page.els.serviceCatalogTable.querySelectorAll('select')));
  const errors = env.calls('showError');
  assert.equal(errors.length, 1);
  assert.equal(errors[0][1], 'Server error');
  assert.equal(errors[0][2].retry, true, 'an ordinary failure offers the retry');

  env.script(PATCH_SERVICES, ok({ data: { rows: [{ company_id: 7, service_id: 101, kpi_group_id: 2, reviewed: true }] } }));
  await page.editor.save();
  assert.equal(env.patched(SERVICES).length, 2);
  assert.equal(page.editor.dirty, false);
});

test('a stale-state answer to a catalog save drops both drafts, re-reads both panels and shows the error', async () => {
  const page = setup();
  await page.load();
  page.renameGroup(2, 'Typed');
  env.runDraftTimers();
  const staleGroupsDraft = storedDrafts();
  page.editor.discard();
  assert.equal(storedDrafts().length, 0);
  staleGroupsDraft.forEach(([key, value]) => env.window.sessionStorage.setItem(key, value));

  page.pick(101, '2');
  env.runDraftTimers();
  assert.equal(storedDrafts().length, 2, 'a draft of each panel is stored');
  const readsBefore = env.requests().length;

  env.script(PATCH_SERVICES, fail('Conflict', 409));
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, groupsResponse());
  await page.editor.save();
  await tick();

  assert.equal(storedDrafts().length, 0, 'neither draft survives the conflict');
  const after = env.requests().slice(readsBefore);
  assert.equal(after[0], `patchJson ${SERVICES}`);
  assert.deepEqual([...after.slice(1)].sort(), [`fetchJson ${GROUPS_PATH}`, `fetchJson ${SERVICES}`]);
  assert.equal(env.calls('showError').length, 1);
  assert.equal(env.log.at(-1)[0], 'showError', 'the error is shown after the re-read, which would clear it');
  assert.equal(page.editor.dirty, false);
  assert.equal(page.select(101).value, 'none', 'the typed choice was not merged into the fresh state');
  assert.equal(page.groupTitle(2).value, 'Hair');
});

test('saving or adding a KPI group re-reads the catalogue afterwards', async () => {
  const page = setup();
  await page.load();
  page.renameGroup(2, 'Hair 2');
  env.script(PATCH_GROUPS, ok({ data: null }));
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, groupsResponse());
  const before = env.requests().length;
  await page.editor.save();
  await tick();
  const afterSave = env.requests().slice(before);
  assert.equal(afterSave[0], `patchJson ${GROUPS_PATH}`);
  assert.ok(afterSave.includes(`fetchJson ${SERVICES}`), 'the catalogue was read again after the save');

  typeInto(env.window, page.els.kpiGroupAddTitle, 'Brows');
  env.script(POST_GROUPS, ok({ data: null }));
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, groupsResponse());
  const beforeAdd = env.requests().length;
  page.fire(page.els.kpiGroupAddForm, 'submit');
  await tick();
  await tick();
  assert.deepEqual(env.posted(GROUPS_PATH), [{ title: 'Brows', counts_as_extra: true }]);
  const afterAdd = env.requests().slice(beforeAdd);
  assert.equal(afterAdd[0], `postJson ${GROUPS_PATH}`);
  assert.ok(afterAdd.includes(`fetchJson ${SERVICES}`), 'the catalogue was read again after the add');
  assert.equal(page.els.kpiGroupAddTitle.value, '', 'the add form is emptied once the group is in');
});

async function catalogDraft() {
  const first = setup();
  await first.load();
  first.pick(101, '2');
  env.runDraftTimers();
  const drafts = storedDrafts();
  assert.equal(drafts.length, 1);
  return drafts;
}

test('a catalog draft typed before a reload comes back dirty after the next server load', async () => {
  const drafts = await catalogDraft();
  const page = await reloadWithDrafts(drafts);
  await page.load();
  assert.equal(page.select(101).value, '2');
  assert.equal(page.editor.dirty, true);
});

test('a stale catalog draft left in the tab is not put over the list a save has just rendered', async () => {
  const drafts = await catalogDraft();
  const page = await reloadWithDrafts(drafts);
  await page.load();
  page.editor.discard();
  drafts.forEach(([key, value]) => env.window.sessionStorage.setItem(key, value));
  page.pick(103, '1');
  env.script(PATCH_SERVICES, ok({ data: { rows: [{ company_id: 7, service_id: 103, kpi_group_id: 1, reviewed: true }] } }));
  await page.editor.save();
  assert.equal(page.select(101).value, 'none', 'the draft is not applied by the save re-render');
  assert.equal(page.editor.dirty, false);
});

test('a catalog draft is not restored over groups that hold edits when the catalogue answer arrives', async () => {
  const drafts = await catalogDraft();
  const page = await reloadWithDrafts(drafts);
  env.script(GET_SERVICES, env.hold);
  env.script(GET_GROUPS, groupsResponse());
  const loading = page.servicesEditors.load();
  await tick();
  page.renameGroup(2, 'Typed meanwhile');
  env.release(GET_SERVICES, servicesResponse());
  await loading;
  assert.equal(page.select(101).value, 'none');
});

test('a groups draft comes back after a load over the same list, but not over a dirty catalog', async () => {
  const first = setup();
  await first.load();
  first.renameGroup(2, 'Typed');
  env.runDraftTimers();
  const drafts = storedDrafts();
  assert.equal(drafts.length, 1);

  const same = await reloadWithDrafts(drafts);
  await same.load();
  assert.equal(same.groupTitle(2).value, 'Typed');
  assert.equal(same.editor.dirty, true);

  // The catalogue gets edited while the groups answer is still on its way.
  const over = await reloadWithDrafts(drafts);
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, env.hold);
  await over.servicesEditors.load();
  over.pick(101, '2');
  env.release(GET_GROUPS, groupsResponse());
  await tick();
  assert.equal(over.groupTitle(2).value, 'Hair', 'the groups draft is not restored over a dirty catalog');
  assert.equal(over.select(101).value, '2');
});

test('changing a filter with unsaved edits asks the guard, staying puts the filter back and leaving reloads',
  async () => {
    const page = setup();
    await page.load();
    page.pick(101, '2');
    page.els.serviceFilterQuery.value = 'cut';
    env.confirmAnswer = false;
    const readsBefore = env.calls('fetchJson').length;

    page.fire(page.els.serviceFilterCategory, 'change');
    await tick();

    assert.equal(env.calls('confirmLeave').length, 1);
    assert.equal(env.calls('fetchJson').length, readsBefore, 'nothing was requested for the new filter');
    assert.equal(page.els.serviceFilterQuery.value, '', 'the controls are back on what the rows were loaded for');
    assert.equal(page.select(101).value, '2', 'the edits are kept');
    assert.equal(page.editor.dirty, true);

    env.confirmAnswer = true;
    page.els.serviceFilterQuery.value = 'cut';
    env.script(GET_SERVICES, servicesResponse());
    env.script(GET_GROUPS, groupsResponse());
    page.fire(page.els.serviceFilterCategory, 'change');
    await tick();
    await tick();
    assert.equal(page.editor.dirty, false, 'leaving discards the edits');
    assert.equal(env.calls('fetchJson').filter((call) => call[1] === SERVICES).at(-1)[2].q, 'cut');
  });

test('a failed load puts the filters back on what the rows were loaded for, and Retry asks for the choice again', async () => {
  let retry = null;
  const page = setup({
    branches: [{ id: 7, title: 'Alpha' }, { id: 8, title: 'Beta' }],
    hostOverrides: {
      showError: (message, options) => { retry = options?.retry; },
      fillBranchSelect: (select, branches) => {
        select.innerHTML = `<option value=""></option>${branches.map(({ id }) => `<option value="${id}"></option>`).join('')}`;
      },
    },
  });
  page.servicesEditors.renderBranchOptions();
  page.els.serviceFilterBranch.value = '7';
  await page.load();

  env.script(GET_SERVICES, fail('Server error', 500));
  env.script(GET_GROUPS, groupsResponse());
  page.els.serviceFilterBranch.value = '8';
  page.fire(page.els.serviceFilterBranch, 'change');
  await until(() => retry, 'the error with a retry');
  await tick();
  assert.equal(page.els.serviceFilterBranch.value, '7', 'the rows on screen are still those of the first branch');

  page.pick(101, '2');
  env.confirmAnswer = false;
  await retry();
  assert.equal(page.els.serviceFilterBranch.value, '7', 'staying with the edits keeps the filter of their rows');
  assert.equal(page.select(101).value, '2');
  page.editor.discard();

  env.script(GET_SERVICES, env.hold);
  env.script(GET_GROUPS, groupsResponse());
  retry();
  await tick();
  assert.equal(page.els.serviceFilterBranch.value, '8');
  retry();
  await tick();
  assert.equal(page.els.serviceFilterBranch.value, '8', 'a second press while the list loads changes nothing');
  env.release(GET_SERVICES, servicesResponse());
  await tick();
  await tick();
  const reads = env.calls('fetchJson').filter((call) => call[1] === SERVICES).map((call) => call[2].company_id);
  assert.deepEqual(reads, ['7', '8', '8']);
  assert.equal(page.els.serviceFilterBranch.value, '8');
});

test('a tab reopened with a search typed but never asked for, whose load fails, shows the search of its rows', async () => {
  const page = setup();
  await page.load();
  page.els.serviceFilterQuery.value = 'cut';
  await page.load(fail('Server error', 500));
  assert.equal(page.els.serviceFilterQuery.value, '');
});

test('Save is named as saving while a save is out, not while the list loads', async () => {
  const page = setup();
  const idle = page.els.serviceManagementSave.textContent;
  env.script(GET_SERVICES, env.hold);
  env.script(GET_GROUPS, groupsResponse());
  const loading = page.servicesEditors.load();
  await tick();
  assert.equal(page.els.serviceManagementSave.textContent, idle);
  env.release(GET_SERVICES, servicesResponse());
  await loading;

  page.pick(101, '2');
  env.script(PATCH_SERVICES, env.hold);
  const saving = page.editor.save();
  await tick();
  assert.notEqual(page.els.serviceManagementSave.textContent, idle);
  env.release(PATCH_SERVICES, fail('Server error', 500));
  await saving;
  assert.equal(page.els.serviceManagementSave.textContent, idle);
});

test('the loading flag and the controls are released after a failed catalog load', async () => {
  const page = setup();
  env.script(GET_SERVICES, env.hold);
  env.script(GET_GROUPS, groupsResponse());
  const loading = page.servicesEditors.load();
  await tick();
  assert.equal(page.editor.loading, true);
  assert.equal(page.els.serviceFilterLoad.disabled, true);

  env.release(GET_SERVICES, fail('Server error', 500));
  await loading;
  await tick();

  assert.equal(page.editor.loading, false);
  assert.equal(page.els.serviceFilterLoad.disabled, false);
  assert.equal(env.calls('showError').length, 1);
  assert.equal(env.calls('markViewLoaded').length, 0);
  assert.equal(env.calls('requestFinish').length, 1, 'the view request was settled');
});

test('abortRequests cancels the in-flight groups request, its late answer is not drawn', async () => {
  const page = setup();
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, env.hold);
  await page.servicesEditors.load();
  assert.equal(page.groupRows().length, 0);

  page.servicesEditors.abortRequests();
  env.release(GET_GROUPS, groupsResponse());
  await tick();

  assert.equal(page.groupRows().length, 0, 'the answer to an aborted request is dropped');
});

test('the groups panel is read-only for a user without kpi_groups.manage, judged by the user at render time', async () => {
  const page = setup();
  await page.load();
  assert.ok(page.groupTitle(2), 'the owner with the capability edits groups');
  assert.equal(page.els.kpiGroupAddForm.hidden, false);

  page.state.user = { role: 'owner', permissions: [] };
  await page.load();

  assert.equal(page.groupTitle(2) === null, true, 'no editable cell once the capability is gone');
  assert.equal(page.els.kpiGroupAddForm.hidden, true);
  assert.equal(page.els.kpiGroupsSave.hidden, true);
  assert.equal(page.groupRows().length, 2, 'the groups are still listed');
});

test('renderBranchOptions offers the branches the host holds now, not those at construction', async () => {
  const filled = [];
  const page = setup({
    branches: [{ id: 7, title: 'Alpha' }],
    hostOverrides: { fillBranchSelect: (select, options) => filled.push(options.map((branch) => branch.id)) },
  });
  page.servicesEditors.renderBranchOptions();
  page.state.branches = [{ id: 8, title: 'Beta' }, { id: 9, title: 'Gamma' }];
  page.servicesEditors.renderBranchOptions();

  assert.deepEqual(filled, [[7], [8, 9]]);
});

test('a catalogue answer superseded by a newer view request is not drawn', async () => {
  const page = setup();
  env.script(GET_SERVICES, env.hold);
  env.script(GET_GROUPS, groupsResponse());
  const loading = page.servicesEditors.load();
  await tick();
  env.host.beginViewRequest('serviceManagement');

  env.release(GET_SERVICES, servicesResponse());
  await loading;
  await tick();

  assert.equal(page.select(101) === null, true, 'the superseded answer drew no rows');
  assert.equal(env.calls('markViewLoaded').length, 0);
});

test('the catalogue is marked loaded only after the stored draft is put back, so the loader never lifts on bare rows',
  async () => {
    const drafts = await catalogDraft();
    const seen = [];
    let page;
    page = await reloadWithDrafts(drafts, {
      hostOverrides: { markViewLoaded: () => seen.push(page.select(101).value) },
    });
    await page.load();

    assert.deepEqual(seen, ['2']);
  });

test('"show unreviewed" clears the narrowing filters and loads the unreviewed list', async () => {
  const page = setup();
  await page.load();
  page.els.serviceFilterQuery.value = 'cut';
  page.els.serviceFilterCategory.value = 'Hair';
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, groupsResponse());

  page.fire(page.els.serviceUnreviewedShow, 'click');
  await tick();
  await tick();

  const params = env.calls('fetchJson').filter((call) => call[1] === SERVICES).at(-1)[2];
  assert.equal(params.kpi_group, 'unreviewed');
  assert.equal(params.q, '');
  assert.equal(params.category, '');
});

test('a groups answer that arrives after the user began typing does not redraw the panel over the edits', async () => {
  const page = setup();
  await page.load();
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, env.hold);
  await page.servicesEditors.load();
  page.renameGroup(2, 'Typed');

  env.release(GET_GROUPS, groupsResponse());
  await tick();

  assert.equal(page.groupTitle(2)?.value, 'Typed');
  assert.equal(page.editor.dirty, true);
});

test('a failed groups re-read does not wipe the groups panel while it holds edits', async () => {
  const page = setup();
  await page.load();
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, env.hold);
  await page.servicesEditors.load();
  page.renameGroup(2, 'Typed');

  env.release(GET_GROUPS, fail('Server error', 500));
  await tick();

  assert.equal(page.groupTitle(2)?.value, 'Typed');
  assert.equal(page.editor.dirty, true);
});

test('a load asked for while either panel holds edits reads nothing, so the edits are not overwritten', async () => {
  const page = setup();
  await page.load();
  page.pick(101, '2');
  const reads = () => env.calls('fetchJson').length;
  const before = reads();
  await page.servicesEditors.load();
  assert.equal(reads(), before, 'dirty catalog');
  assert.equal(page.select(101).value, '2');

  page.editor.discard();
  page.renameGroup(2, 'Typed');
  const beforeGroups = reads();
  await page.servicesEditors.load();
  assert.equal(reads(), beforeGroups, 'dirty groups');
  assert.equal(page.groupTitle(2).value, 'Typed');
});

test('adding a group is refused while the groups hold edits, and a failed add keeps what was typed', async () => {
  const page = setup();
  await page.load();
  page.renameGroup(2, 'Typed');
  typeInto(env.window, page.els.kpiGroupAddTitle, 'Brows');

  page.fire(page.els.kpiGroupAddForm, 'submit');
  await tick();
  assert.deepEqual(env.posted(GROUPS_PATH), [], 'the edits would have been dropped by the re-read that follows an add');
  assert.equal(page.groupTitle(2).value, 'Typed');

  page.editor.discard();
  env.script(POST_GROUPS, fail('Server error', 500));
  const notCancelled = page.fire(page.els.kpiGroupAddForm, 'submit');
  await tick();
  assert.equal(notCancelled, false, 'the browser does not submit the form itself and reload the page');
  assert.equal(env.posted(GROUPS_PATH).length, 1);
  assert.equal(page.els.kpiGroupAddTitle.value, 'Brows', 'a refused add leaves the title to correct');
});

test('every control of the panels reaches its handler: checkbox change, archive, saves, resets, filters', async () => {
  const page = setup();
  await page.load();
  const readsOfCatalogue = () => env.calls('fetchJson').filter((call) => call[1] === SERVICES).length;
  const click = (element) => page.fire(element, 'click');
  const extraBox = () => page.doc.querySelector('tr[data-group-id="2"] .kpi-group-extra');
  const archive = () => page.doc.querySelector('tr[data-group-id="2"] .kpi-group-toggle');

  // The checkbox only fires `change`, and the archive button only `click`: both must mark the groups dirty.
  extraBox().checked = true;
  page.fire(extraBox(), 'change');
  assert.equal(page.editor.dirty, true);
  click(page.els.kpiGroupsReset);
  assert.equal(page.editor.dirty, false);
  click(archive());
  assert.equal(page.editor.dirty, true);
  env.script(PATCH_GROUPS, ok({ data: null }));
  env.script(GET_SERVICES, servicesResponse());
  env.script(GET_GROUPS, groupsResponse());
  click(page.els.kpiGroupsSave);
  await tick();
  await tick();
  assert.equal(env.patched(GROUPS_PATH).length, 1);

  page.pick(101, '2');
  click(page.els.serviceManagementReset);
  assert.equal(page.editor.dirty, false);
  page.pick(101, '2');
  env.script(PATCH_SERVICES, ok({ data: { rows: [{ company_id: 7, service_id: 101, kpi_group_id: 2, reviewed: true }] } }));
  click(page.els.serviceManagementSave);
  await tick();
  await tick();
  assert.equal(env.patched(SERVICES).length, 1);

  const reloadBy = async (trigger) => {
    env.script(GET_SERVICES, servicesResponse());
    env.script(GET_GROUPS, groupsResponse());
    const before = readsOfCatalogue();
    trigger();
    await tick();
    await tick();
    return readsOfCatalogue() - before;
  };
  assert.equal(await reloadBy(() => click(page.els.serviceFilterLoad)), 1, 'refresh button');
  assert.equal(await reloadBy(() => page.fire(page.els.serviceFilterBranch, 'change')), 1, 'branch filter');
  assert.equal(await reloadBy(() => page.els.serviceFilterQuery.dispatchEvent(
    new env.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
  )), 1, 'Enter in the search');
});

test('after a regrouping is saved the group panel shows the new service counts', async () => {
  const ctx = setup();
  await ctx.load();
  ctx.pick(101, '2');
  env.script(PATCH_SERVICES, ok({ data: { rows: [] } }));
  env.script(GET_GROUPS, ok({ data: { groups: [group(1, 'Cosmo'), group(2, 'Hair', { service_count: 41 })] } }));
  await ctx.servicesEditors.editor.save();
  await tick();

  const cellsText = [...ctx.doc.querySelector('tr[data-group-id="2"]').children].map((cell) => cell.textContent.trim());
  assert.equal(cellsText.includes('41'), true);
});
