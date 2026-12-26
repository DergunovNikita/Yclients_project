import './auth.css';
import './landing.css';
import { initPage } from './i18n.js';

initPage({ titleKey: 'landing.title' });

// DRAFT: the form has no endpoint yet. What a request does (a letter to the owner or a real account) is the
// owner's open decision, so a submit only says that nothing was sent.
const form = document.getElementById('landing-form');
const note = document.getElementById('landing-form-note');

form?.addEventListener('submit', (event) => {
  event.preventDefault();
  if (note) note.hidden = false;
});
