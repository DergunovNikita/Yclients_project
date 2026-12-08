import assert from 'node:assert/strict';
import test from 'node:test';

import {
  anyEditorUnsaved,
  createUnsavedChangesGuard,
  editEventChecksDraft,
  editorIsDirty,
  editorIsSaving,
  editorSaveDockState,
  historyNavigationDecision,
  shouldHandleSameTabNavigation,
} from '../src/unsavedChanges.js';

test('clean forms navigate without confirmation', async () => {
  let confirmations = 0;
  let navigations = 0;
  const guard = createUnsavedChangesGuard({
    isDirty: () => false,
    confirmLeave: async () => {
      confirmations += 1;
      return false;
    },
    onDiscard: () => {},
  });

  assert.equal(await guard.run(async () => { navigations += 1; }), true);
  assert.equal(confirmations, 0);
  assert.equal(navigations, 1);
});

test('staying preserves dirty state and cancels navigation', async () => {
  let dirty = true;
  let navigations = 0;
  const guard = createUnsavedChangesGuard({
    isDirty: () => dirty,
    confirmLeave: async () => false,
    onDiscard: () => { dirty = false; },
  });

  assert.equal(await guard.run(async () => { navigations += 1; }), false);
  assert.equal(dirty, true);
  assert.equal(navigations, 0);
});

test('leaving discards the draft before navigation', async () => {
  let dirty = true;
  const events = [];
  const guard = createUnsavedChangesGuard({
    isDirty: () => dirty,
    confirmLeave: async () => true,
    onDiscard: () => {
      dirty = false;
      events.push('discard');
    },
  });

  assert.equal(await guard.run(async () => { events.push('navigate'); }), true);
  assert.equal(dirty, false);
  assert.deepEqual(events, ['discard', 'navigate']);
});

test('pending saves and duplicate decisions block navigation', async () => {
  let resolveDecision;
  let blocked = true;
  let navigations = 0;
  const guard = createUnsavedChangesGuard({
    isDirty: () => true,
    isBlocked: () => blocked,
    confirmLeave: () => new Promise((resolve) => { resolveDecision = resolve; }),
    onDiscard: () => {},
  });

  assert.equal(await guard.run(async () => { navigations += 1; }), false);
  blocked = false;
  const first = guard.run(async () => { navigations += 1; });
  assert.equal(await guard.run(async () => { navigations += 1; }), false);
  resolveDecision(true);
  assert.equal(await first, true);
  assert.equal(navigations, 1);
});

const idle = () => ({ dirty: false, saving: false });
const editorsOf = (overrides = {}) => ({
  planSettings: idle(),
  serviceManagement: idle(),
  reviewFacts: idle(),
  opzFacts: idle(),
  yandexPayFacts: idle(),
  yandexPayMonthly: idle(),
  ...overrides,
});

test('floating save dock follows the active editor dirty and saving state', () => {
  const dock = (activeView, overrides) => editorSaveDockState({ activeView, editors: editorsOf(overrides) });

  assert.deepEqual(dock('planSettings'), { visible: false, saving: false });
  assert.deepEqual(
    dock('planSettings', { planSettings: { dirty: true, saving: false } }),
    { visible: true, saving: false },
  );
  assert.deepEqual(
    dock('planSettings', { planSettings: { dirty: false, saving: true } }),
    { visible: true, saving: true },
  );
  assert.deepEqual(
    dock('reviewFacts', { reviewFacts: { dirty: true, saving: false } }),
    { visible: true, saving: false },
  );
  assert.deepEqual(
    dock('opzFacts', { opzFacts: { dirty: true, saving: false } }),
    { visible: true, saving: false },
  );
  assert.deepEqual(
    dock('opzFacts', { opzFacts: { dirty: false, saving: true } }),
    { visible: true, saving: true },
  );
});

test('floating save dock follows the Yandex Pay editors', () => {
  const dock = (activeView, overrides, extra = {}) => editorSaveDockState({
    activeView,
    editors: editorsOf(overrides),
    ...extra,
  });
  const dirty = { dirty: true, saving: false };

  assert.deepEqual(dock('yandexPayFacts', { yandexPayFacts: dirty }), { visible: true, saving: false });
  assert.deepEqual(
    dock('yandexPayFacts', { yandexPayFacts: { dirty: false, saving: true } }),
    { visible: true, saving: true },
  );
  // Another editor's draft does not light up this tab's dock, and vice versa.
  assert.equal(dock('yandexPayFacts', { opzFacts: dirty }).visible, false);
  assert.equal(dock('opzFacts', { yandexPayFacts: dirty }).visible, false);
  assert.equal(dock('yandexPayFacts', { yandexPayMonthly: dirty }).visible, false);
  assert.equal(dock('yandexPayMonthly', { yandexPayMonthly: dirty }).visible, true);
  assert.equal(dock('yandexPayMonthly', { yandexPayFacts: dirty }).visible, false);
  assert.equal(dock('yandexPayFacts', { yandexPayFacts: dirty }, { isDemo: true }).visible, false);
});

test('floating save dock stays hidden outside editors and in demo mode', () => {
  const dirtyPlan = editorsOf({ planSettings: { dirty: true, saving: false } });

  assert.deepEqual(
    editorSaveDockState({ activeView: 'overview', editors: dirtyPlan }),
    { visible: false, saving: false },
  );
  assert.deepEqual(
    editorSaveDockState({ activeView: 'planSettings', editors: dirtyPlan, isDemo: true }),
    { visible: false, saving: false },
  );
});

test('repeated history traversals restore the guarded position instead of navigating', () => {
  assert.deepEqual(historyNavigationDecision({
    targetPosition: 3,
    currentPosition: 5,
    handlingNavigation: true,
    needsGuard: true,
  }), {
    type: 'restore',
    delta: 2,
  });

  assert.deepEqual(historyNavigationDecision({
    targetPosition: 2,
    currentPosition: 5,
    restorationPosition: 5,
    handlingNavigation: true,
    needsGuard: true,
  }), {
    type: 'restore',
    delta: 3,
  });

  assert.deepEqual(historyNavigationDecision({
    targetPosition: 5,
    currentPosition: 5,
    restorationPosition: 5,
    handlingNavigation: true,
    needsGuard: true,
  }), {
    type: 'completeRestoration',
    position: 5,
  });
});

test('untagged history entries cannot bypass a dirty-form guard', () => {
  assert.deepEqual(historyNavigationDecision({
    targetPosition: Number.NaN,
    currentPosition: 5,
    needsGuard: true,
  }), {
    type: 'guardUnknown',
  });
  assert.deepEqual(historyNavigationDecision({
    targetPosition: Number.NaN,
    currentPosition: 5,
    needsGuard: false,
  }), {
    type: 'navigate',
    position: null,
  });
});

test('same-tab navigation guard preserves modified link clicks', () => {
  assert.equal(shouldHandleSameTabNavigation({ button: 0 }), true);
  assert.equal(shouldHandleSameTabNavigation({ button: 1 }), false);
  assert.equal(shouldHandleSameTabNavigation({ button: 0, metaKey: true }), false);
  assert.equal(shouldHandleSameTabNavigation({ button: 0, ctrlKey: true }), false);
  assert.equal(shouldHandleSameTabNavigation({ button: 0, shiftKey: true }), false);
  assert.equal(shouldHandleSameTabNavigation({ button: 0, altKey: true }), false);
});

test('one edit re-checks the draft once: change for toggles, input for typed cells', () => {
  const control = (selectors) => ({ matches: (selector) => selector.split(', ').some((one) => selectors.includes(one)) });
  const checkbox = control(['input[type="checkbox"]']);
  const select = control(['select']);
  const text = control([]);
  const fired = (target, ...types) => types.filter((type) => editEventChecksDraft({ type, target })).length;

  // A click on a checkbox or a pick in a select fires input and change; only one of them counts.
  assert.equal(fired(checkbox, 'input', 'change'), 1);
  assert.equal(fired(select, 'input', 'change'), 1);
  assert.equal(editEventChecksDraft({ type: 'change', target: checkbox }), true);
  // Typing fires input per keystroke and change once on blur; only the keystrokes count.
  assert.equal(fired(text, 'input', 'change'), 1);
  assert.equal(editEventChecksDraft({ type: 'input', target: text }), true);
  // A target that cannot say what it is counts as typed.
  assert.equal(editEventChecksDraft({ type: 'input', target: {} }), true);
  assert.equal(editEventChecksDraft({ type: 'change', target: {} }), false);
});

test('the services editor drives the dock like any other, and only on its own view', () => {
  // How main.js folds the two Services panels into one `{ dirty, saving }` is covered by the browser check only.
  const dock = (state, extra = {}) => editorSaveDockState({
    activeView: 'serviceManagement',
    editors: editorsOf({ serviceManagement: state }),
    ...extra,
  });
  assert.deepEqual(dock({ dirty: false, saving: false }), { visible: false, saving: false });
  assert.deepEqual(dock({ dirty: true, saving: false }), { visible: true, saving: false });
  assert.deepEqual(dock({ dirty: false, saving: true }), { visible: true, saving: true });
  assert.deepEqual(
    editorSaveDockState({
      activeView: 'overview',
      editors: editorsOf({ serviceManagement: { dirty: true, saving: false } }),
    }),
    { visible: false, saving: false },
  );
  assert.deepEqual(dock({ dirty: true, saving: false }, { isDemo: true }), { visible: false, saving: false });
});

test('the metric visibility editor of the Team page shows the dock while dirty or saving, never in demo', () => {
  const dock = (state, extra = {}) => editorSaveDockState({
    activeView: 'metricVisibility',
    editors: { metricVisibility: state },
    ...extra,
  });
  assert.deepEqual(dock({ dirty: true, saving: false }), { visible: true, saving: false });
  assert.deepEqual(dock({ dirty: false, saving: true }), { visible: true, saving: true });
  assert.deepEqual(dock({ dirty: false, saving: false }), { visible: false, saving: false });
  assert.deepEqual(dock({ dirty: true, saving: false }, { isDemo: true }), { visible: false, saving: false });
});

test('navigation asks about the active editor only, closing the tab asks about every editor', () => {
  const editors = {
    planSettings: { dirty: true, saving: false },
    reviewFacts: { dirty: false, saving: true },
    yandexPayFacts: { dirty: false, saving: false },
  };

  // Another editor's unsaved work must not hold the user on a clean view.
  assert.equal(editorIsDirty(editors, 'planSettings'), true);
  assert.equal(editorIsDirty(editors, 'reviewFacts'), false);
  assert.equal(editorIsSaving(editors, 'reviewFacts'), true);
  assert.equal(editorIsSaving(editors, 'planSettings'), false);
  // A view without an editor has nothing to lose, whatever the other editors hold.
  assert.equal(editorIsDirty(editors, 'overview'), false);
  assert.equal(editorIsSaving(editors, 'overview'), false);

  // The tab close guard sees work on a view the user is not looking at.
  assert.equal(anyEditorUnsaved(editors), true);
  assert.equal(anyEditorUnsaved({ ...editors, planSettings: { dirty: false }, reviewFacts: { saving: false } }), false);
  assert.equal(anyEditorUnsaved({ yandexPayFacts: { dirty: true } }), true);
  // Clean editors in front must not hide the one that holds work.
  assert.equal(anyEditorUnsaved({ ...editorsOf(), yandexPayMonthly: { dirty: true, saving: false } }), true);
  assert.equal(anyEditorUnsaved({ yandexPayFacts: { saving: true } }), true);
  assert.equal(anyEditorUnsaved({}), false);
});
