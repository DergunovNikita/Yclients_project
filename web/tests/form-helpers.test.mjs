import assert from 'node:assert/strict';
import test from 'node:test';

globalThis.localStorage = { getItem: () => 'en', setItem() {} };

const { withBusyButton } = await import('../src/formHelpers.js');

const fakeButton = () => {
  const classes = new Set();
  return { disabled: false, textContent: '', classList: { add: (name) => classes.add(name), remove: (name) => classes.delete(name), has: (name) => classes.has(name) } };
};

test('withBusyButton disables the button for the action and restores it after success and failure', async () => {
  const button = fakeButton();
  let disabledDuringAction;
  const result = await withBusyButton(button, async () => {
    disabledDuringAction = button.disabled;
    return 7;
  });
  assert.equal(result, 7);
  assert.equal(disabledDuringAction, true);
  assert.equal(button.disabled, false);

  await assert.rejects(withBusyButton(button, async () => { throw new Error('nope'); }), /nope/);
  assert.equal(button.disabled, false);
});
