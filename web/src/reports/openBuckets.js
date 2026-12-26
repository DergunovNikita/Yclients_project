// Buckets of a time axis that are not over yet.
//
// Facts are read up to "now", so the day that is still running holds a part of its numbers and the days after it
// hold none. Drawn like finished days, they bend every line down at the right edge; the page marks the running
// bucket and leaves the ones that have not begun blank. No DOM here, so Node tests can import it.

const ISO_DAY = /^\d{4}-\d{2}-\d{2}$/;

/**
 * Where the finished part of a time axis ends.
 *
 * `labels` are bucket keys: the ISO first day of a day, week or month. `period.today` is the branch's business
 * day the numbers were read on. Returns `{ running, futureFrom }`: the index of the bucket today falls in (-1
 * when the window starts after today) and the index of the first bucket that has not begun. Null when the window
 * ended before today, or the axis is not keyed by dates (month names made by the server).
 */
export function openBuckets(labels, period) {
  const today = String(period?.today || '');
  const end = String(period?.end || '');
  const keys = (labels || []).map(String);
  if (!keys.length || !ISO_DAY.test(today) || !ISO_DAY.test(end) || end < today) return null;
  if (!keys.every((key) => ISO_DAY.test(key))) return null;
  const firstFuture = keys.findIndex((key) => key > today);
  const futureFrom = firstFuture === -1 ? keys.length : firstFuture;
  return { running: futureFrom - 1, futureFrom };
}

/**
 * The spec with the buckets that have not begun left blank.
 *
 * A zero there is not a fact, and a line that falls to it reads as a collapse. A real number in a future bucket
 * (a visit already booked) stays where it is.
 */
export function withOpenBuckets(spec) {
  const open = spec?.open;
  if (!open) return spec;
  return {
    ...spec,
    datasets: (spec.datasets || []).map((dataset) => ({
      ...dataset,
      data: (dataset.data || []).map((value, index) => (index >= open.futureFrom && !Number(value) ? null : value)),
    })),
  };
}
