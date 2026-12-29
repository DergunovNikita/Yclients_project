import './auth.css';
import './landing.css';
import { authFetch } from './auth.js';
import { clearAlert, showError, withBusyButton } from './formHelpers.js';
import { initPage } from './i18n.js';

initPage({ titleKey: 'landing.title' });

// The connection request: the server mails it to the platform admins and answers with the truth about the letter,
// so "sent" is shown only for a letter that left. The messages are the form's data-* attributes: this page keeps
// every text in its markup until the texts are approved and moved to the locales.
const MIN_CONTACT_LENGTH = 5; // a hint before the request, as the server counts it; the server decides

const form = document.getElementById('landing-form');
const fields = document.getElementById('landing-form-fields');
const sent = document.getElementById('landing-form-sent');
const errorEl = document.getElementById('landing-form-error');
const submitBtn = document.getElementById('landing-form-submit');
const field = (id) => document.getElementById(id);

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  clearAlert(errorEl);
  const request = {
    name: field('lead-name').value.trim(),
    contact: field('lead-contact').value.trim(),
    network: field('lead-network').value.trim(),
    branches: field('lead-branches').value || null,
    consent: field('lead-consent').checked,
    trap: field('lead-trap').value,
  };
  if (!request.name || request.contact.length < MIN_CONTACT_LENGTH) {
    showError(errorEl, form.dataset.errorRequired);
    return;
  }
  if (!request.consent) {
    showError(errorEl, form.dataset.errorConsent);
    return;
  }
  try {
    await withBusyButton(submitBtn, () =>
      authFetch('/auth/connect-request', { method: 'POST', body: JSON.stringify(request) }));
  } catch (error) {
    showError(errorEl, error.status === 429 ? form.dataset.errorBusy : form.dataset.errorFailed);
    return;
  }
  fields.hidden = true;
  sent.hidden = false;
  sent.focus();
});
