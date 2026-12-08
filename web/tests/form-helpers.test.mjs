import assert from 'node:assert/strict';
import test from 'node:test';

globalThis.localStorage = { getItem: () => 'en', setItem() {} };

const { clearAlert, showError, withBusyButton } = await import('../src/formHelpers.js');

const fakeButton = () => {
  const classes = new Set();
  return { disabled: false, textContent: '', classList: { add: (name) => classes.add(name), remove: (name) => classes.delete(name), has: (name) => classes.has(name) } };
};

test('withBusyButton disables the button for the action and restores it after success and failure', async () => {
  const button = fakeButton();
  let seen;
  const result = await withBusyButton(button, async () => {
    seen = { disabled: button.disabled, loading: button.classList.has('is-loading') };
    return 7;
  });
  assert.equal(result, 7);
  assert.deepEqual(seen, { disabled: true, loading: true });
  assert.equal(button.disabled, false);
  assert.equal(button.classList.has('is-loading'), false);

  await assert.rejects(withBusyButton(button, async () => { throw new Error('nope'); }), /nope/);
  assert.equal(button.disabled, false);
  assert.equal(button.classList.has('is-loading'), false);
});

test('showError makes the banner visible with the message and clearAlert hides it and drops the stale text', () => {
  const banner = { hidden: true, textContent: '' };
  showError(banner, 'Wrong password');
  assert.equal(banner.hidden, false);
  assert.equal(banner.textContent, 'Wrong password');

  clearAlert(banner);
  assert.equal(banner.hidden, true);
  assert.equal(banner.textContent, '');
});

test('showError and clearAlert tolerate a page without that banner', () => {
  assert.doesNotThrow(() => showError(null, 'x'));
  assert.doesNotThrow(() => clearAlert(undefined));
});
