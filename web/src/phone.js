// Phone numbers as YClients stores them: digits, with or without a leading plus. Pure.

/** The digits of a phone and nothing else. */
export function phoneDigits(value) {
  return String(value ?? '').replace(/\D/g, '');
}

function isRussianNumber(digits) {
  return digits.length === 11 && digits[0] === '7';
}

/** `+7 916 000-00-01` for a Russian number; any other number as it is stored. */
export function formatPhone(value) {
  const digits = phoneDigits(value);
  if (isRussianNumber(digits)) {
    return `+7 ${digits.slice(1, 4)} ${digits.slice(4, 7)}-${digits.slice(7, 9)}-${digits.slice(9)}`;
  }
  return String(value ?? '').trim();
}

/** The `tel:` address of a number that names its country, '' for anything else (a typo, a placeholder). */
export function phoneHref(value) {
  const digits = phoneDigits(value);
  const international = String(value ?? '').trim().startsWith('+') && digits.length >= 10;
  return international || isRussianNumber(digits) ? `tel:+${digits}` : '';
}
