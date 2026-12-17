// Touch behaviour of the Overview card hints (hover and focus are CSS): a tap toggles one hint and closes the others,
// Escape dismisses the hover layer until the user moves on. The hints themselves are drawn by overviewCards.js.
export function bindCardHints() {
  function closeCardHints(except = null) {
    document.querySelectorAll('[data-card-hint].is-open').forEach((button) => {
      if (button === except) return;
      button.classList.remove('is-open');
    });
  }

  // Hover and focus are handled in CSS; this only covers touch, where neither fires.
  document.addEventListener('click', (event) => {
    const hint = event.target.closest('[data-card-hint]');
    closeCardHints(hint);
    if (!hint) return;
    hint.classList.toggle('is-open');
  });

  // Escape must dismiss a tooltip opened by hover too, and CSS :hover cannot be cleared
  // from script — so suppress the whole layer until the user moves on. Any pointer move,
  // keystroke or focus change lifts it: leaving it to the pointer alone would lock a
  // keyboard-only user out of every hint for the rest of the session.
  function releaseCardHints() {
    document.body.classList.remove('hints-dismissed');
  }

  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') {
      releaseCardHints();
      return;
    }
    closeCardHints();
    if (document.body.classList.contains('hints-dismissed')) return;
    document.body.classList.add('hints-dismissed');
    document.addEventListener('pointermove', releaseCardHints, { once: true });
    document.addEventListener('focusin', releaseCardHints, { once: true });
  });
}
