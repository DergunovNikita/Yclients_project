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
import { closePage, createPage } from './helpers/dom-env.mjs';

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

const DIRTY = { dirty: true, saving: false };
const SAVING = { dirty: false, saving: true };
const HIDDEN = { visible: false, saving: false };
const SHOWN = { visible: true, saving: false };
const SHOWN_SAVING = { visible: true, saving: true };

const DOCK_CASES = [
  ['a clean active editor', 'planSettings', {}, {}, HIDDEN],
  ['plan settings with edits', 'planSettings', { planSettings: DIRTY }, {}, SHOWN],
  ['plan settings while saving', 'planSettings', { planSettings: SAVING }, {}, SHOWN_SAVING],
  ['review facts with edits', 'reviewFacts', { reviewFacts: DIRTY }, {}, SHOWN],
  ['OPZ facts with edits', 'opzFacts', { opzFacts: DIRTY }, {}, SHOWN],
  ['OPZ facts while saving', 'opzFacts', { opzFacts: SAVING }, {}, SHOWN_SAVING],
  ['daily Yandex Pay with edits', 'yandexPayFacts', { yandexPayFacts: DIRTY }, {}, SHOWN],
  ['daily Yandex Pay while saving', 'yandexPayFacts', { yandexPayFacts: SAVING }, {}, SHOWN_SAVING],
  ['monthly Yandex Pay with edits', 'yandexPayMonthly', { yandexPayMonthly: DIRTY }, {}, SHOWN],
  ['services with edits', 'serviceManagement', { serviceManagement: DIRTY }, {}, SHOWN],
  ['services while saving', 'serviceManagement', { serviceManagement: SAVING }, {}, SHOWN_SAVING],
  ['clean services', 'serviceManagement', {}, {}, HIDDEN],
  ['metric visibility with edits', 'metricVisibility', { metricVisibility: DIRTY }, {}, SHOWN],
  ['metric visibility while saving', 'metricVisibility', { metricVisibility: SAVING }, {}, SHOWN_SAVING],
  ['clean metric visibility', 'metricVisibility', { metricVisibility: { dirty: false, saving: false } }, {}, HIDDEN],
  ['another editor\'s edits on daily Yandex Pay', 'yandexPayFacts', { opzFacts: DIRTY }, {}, HIDDEN],
  ['daily Yandex Pay edits on the OPZ tab', 'opzFacts', { yandexPayFacts: DIRTY }, {}, HIDDEN],
  ['monthly edits on the daily tab', 'yandexPayFacts', { yandexPayMonthly: DIRTY }, {}, HIDDEN],
  ['daily edits on the monthly tab', 'yandexPayMonthly', { yandexPayFacts: DIRTY }, {}, HIDDEN],
  ['a view without an editor', 'overview', { planSettings: DIRTY }, {}, HIDDEN],
  ['services edits on another view', 'overview', { serviceManagement: DIRTY }, {}, HIDDEN],
  ['demo mode on plan settings', 'planSettings', { planSettings: DIRTY }, { isDemo: true }, HIDDEN],
  ['demo mode on daily Yandex Pay', 'yandexPayFacts', { yandexPayFacts: DIRTY }, { isDemo: true }, HIDDEN],
  ['demo mode on services', 'serviceManagement', { serviceManagement: DIRTY }, { isDemo: true }, HIDDEN],
  ['demo mode on metric visibility', 'metricVisibility', { metricVisibility: DIRTY }, { isDemo: true }, HIDDEN],
];

test('the floating save dock shows only for the active editor with edits or a save in flight, never in demo', () => {
  for (const [label, activeView, overrides, extra, expected] of DOCK_CASES) {
    assert.deepEqual(editorSaveDockState({ activeView, editors: editorsOf(overrides), ...extra }), expected, label);
  }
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

test('one edit re-checks the draft once: change for toggles, input for typed cells', async () => {
  const window = createPage();
  try {
    const field = (tag, type) => {
      const element = window.document.createElement(tag);
      if (type) element.setAttribute('type', type);
      return element;
    };
    const checkbox = field('input', 'checkbox');
    const select = field('select');
    const text = field('input', 'text');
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
  } finally {
    await closePage(window);
  }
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
