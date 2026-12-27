// Which way report bars run. The pure decisions are tested directly; the two things only a live chart can
// answer — that every name is really on the axis, and that a resize turns the bars — go through the manager.
process.env.TZ = 'Europe/Moscow';

import test from 'node:test';
import assert from 'node:assert/strict';

import { stubCanvas, stubLocaleStorage } from './stub-canvas.mjs';

stubLocaleStorage();

const { NARROW_CHART_WIDTH } = await import('../src/chartResponsive.js');
const { barsRunSideways, sidewaysChartHeight, sidewaysLabelLines } = await import('../src/reports/barOrientation.js');
const { ReportChartManager } = await import('../src/reports/charts.js');
const { formatValue } = await import('../src/reports/format.js');

const PHONE = 320;
const STAFF = [
  'Александр Иванов', 'Дмитрий Смирнов', 'Максим Кузнецов', 'Артём Попов', 'Иван Васильев', 'Михаил Петров',
  'Никита Соколов', 'Егор Михайлов', 'Андрей Новиков', 'Илья Фёдоров', 'Кирилл Морозов', 'Роман Волков',
];
const staffSpec = (extra = {}) => ({
  id: 'staff_revenue',
  type: 'bar',
  x_kind: 'category',
  labels: STAFF,
  // The longest bar stops a hair short of the axis end (100 000), so its value has the least room there is.
  datasets: [{ label: 'Выручка', data: STAFF.map((_, index) => 99999 - index * 7000), format: 'money' }],
  ...extra,
});

test('bars of names that do not fit a narrow canvas run sideways, everything else stays upright', () => {
  assert.equal(barsRunSideways(staffSpec(), 'bar', PHONE), true);
  // The same chart on a desktop canvas has room to tilt its labels.
  assert.equal(barsRunSideways(staffSpec(), 'bar', NARROW_CHART_WIDTH), false);
  // Not measured yet (a chart built while its view is hidden).
  assert.equal(barsRunSideways(staffSpec(), 'bar', 0), false);
  // Periods read left to right, and skipping a date loses nothing.
  assert.equal(barsRunSideways(staffSpec({ x_kind: 'time' }), 'bar', PHONE), false);
  assert.equal(barsRunSideways(staffSpec(), 'line', PHONE), false);
  // A few short names fit in a row as they are.
  assert.equal(barsRunSideways(staffSpec({ labels: ['Сити', 'Арбат', 'Ривьера'] }), 'bar', PHONE), false);
  // Hours are an ordered scale: they do not fit either, but every other mark is enough.
  const hours = Array.from({ length: 14 }, (_, hour) => `${hour + 9}:00`);
  assert.equal(barsRunSideways(staffSpec({ labels: hours }), 'bar', PHONE), false);
  // Sideways there is one value axis; a chart that needs two keeps both.
  const twoAxes = staffSpec({ datasets: [{ label: 'Выручка', data: [1] }, { label: 'Чек', data: [2], axis: 'y1' }] });
  assert.equal(barsRunSideways(twoAxes, 'bar', PHONE), false);
});

test('a name beside a sideways bar never outgrows its column', () => {
  assert.equal(sidewaysLabelLines('Артём Попов', PHONE), 'Артём Попов');

  // One unbroken word cannot wrap, so it is cut to exactly the column.
  const word = sidewaysLabelLines('Суперпупердлинноеназваниеуслугибезпробелов', PHONE);
  assert.equal(word.length, 1);
  assert.equal(word[0].endsWith('…'), true);
  const column = word[0].length;

  const service = 'Мужская стрижка и моделирование бороды с тонированием и укладкой';
  const lines = sidewaysLabelLines(service, PHONE);
  assert.equal(lines.length, 2);
  assert.equal(lines.every((line) => line.length <= column), true);
  assert.equal(lines[0], service.slice(0, lines[0].length), 'the name starts as written');
  assert.equal(lines[1].endsWith('…'), true, 'what was cut is marked');

  // A wider canvas gives the same name more room: the limit follows the canvas, not a constant.
  const wider = sidewaysLabelLines(service, PHONE + 120);
  assert.ok(wider.join(' ').length > lines.join(' ').length);
});

test('sideways bars ask for more height as rows and series are added', () => {
  const one = sidewaysChartHeight(staffSpec());
  assert.ok(sidewaysChartHeight(staffSpec({ labels: STAFF.slice(0, 4) })) < one);
  const compared = staffSpec({ datasets: [{ data: [] }, { data: [] }, { data: [] }] });
  assert.ok(sidewaysChartHeight(compared) > one, 'three bars per row need a taller row than one');
  // A stack is one bar however many series it has.
  assert.equal(sidewaysChartHeight({ ...compared, stacked: true }), one);
});

test('on a phone-wide canvas every bar of a chart of names keeps its label', () => {
  const manager = new ReportChartManager();
  const { canvas } = stubCanvas({ width: PHONE, height: 300 });
  manager.render(canvas, staffSpec());

  const chart = manager.instances.get('staff_revenue');
  assert.equal(chart.options.indexAxis, 'y');
  // The row is too short for twelve two-line names with the skipping a narrow chart otherwise gets.
  assert.equal(chart.scales.y.ticks.length, STAFF.length);
  manager.clear();
});

test('a resize across the narrow line redraws the bars the other way, and back', async () => {
  const manager = new ReportChartManager();
  const { canvas } = stubCanvas({ width: PHONE, height: 300 });
  manager.render(canvas, staffSpec());
  const sideways = () => manager.instances.get('staff_revenue').options.indexAxis === 'y';
  assert.equal(sideways(), true);

  manager.instances.get('staff_revenue').resize(900, 300);
  await Promise.resolve();
  assert.equal(sideways(), false, 'a wide canvas has room for upright bars');

  manager.instances.get('staff_revenue').resize(PHONE, 300);
  await Promise.resolve();
  assert.equal(sideways(), true);

  // A height-only resize is the page growing the box for the rows: it must not start another redraw.
  const settled = manager.instances.get('staff_revenue');
  settled.resize(PHONE, 520);
  await Promise.resolve();
  assert.equal(manager.instances.get('staff_revenue') === settled, true);
  manager.clear();
});

test('the value of the longest sideways bar is painted inside the canvas', () => {
  // No axis tick reads 99 999, so this text can only be the value of the longest bar.
  const assertValueInside = (drawn, when) => {
    const value = drawn.find((item) => item.text.replace(/\s/g, '') === '99999');
    assert.ok(value, `${when}: the value is painted`);
    assert.ok(value.x + value.text.length * 6 <= PHONE, `${when}: painted at ${value.x}, past the right edge`);
  };

  const opened = new ReportChartManager();
  opened.setDataLabels(true);
  const first = stubCanvas({ width: PHONE, height: 520 });
  opened.render(first.canvas, staffSpec());
  assertValueInside(first.drawn, 'opened with values on');
  opened.clear();

  const toggled = new ReportChartManager();
  const second = stubCanvas({ width: PHONE, height: 520 });
  toggled.render(second.canvas, staffSpec());
  const barsEnd = () => toggled.instances.get('staff_revenue').chartArea.right;
  const plain = barsEnd();
  second.drawn.length = 0;
  toggled.setDataLabels(true);
  assertValueInside(second.drawn, 'values switched on later');
  toggled.setDataLabels(false);
  assert.equal(barsEnd(), plain, 'with values off the bars get their width back');
  toggled.clear();
});

test('in a sideways stack a value is written inside its own segment, and a sliver gets none', () => {
  const manager = new ReportChartManager();
  manager.setDataLabels(true);
  const { canvas, drawn } = stubCanvas({ width: PHONE, height: 400 });
  const shares = [[61, 97], [39, 3]];
  manager.render(canvas, staffSpec({
    id: 'shares',
    stacked: true,
    labels: ['Барбершоп «Центральный»', 'Барбершоп «Северный»'],
    datasets: shares.map((data, index) => ({ label: `Форма ${index}`, data, format: 'percent' })),
  }));

  const chart = manager.instances.get('shares');
  assert.equal(chart.options.indexAxis, 'y');
  const painted = (value) => drawn.find((item) => item.text === formatValue(value, 'percent'));
  shares.forEach((data, datasetIndex) => data.forEach((value, index) => {
    if (value === 3) return;
    const { x, base } = chart.getDatasetMeta(datasetIndex).data[index].getProps(['x', 'base'], true);
    const text = painted(value);
    assert.ok(text, `${value}: painted`);
    // After the end of its segment it would sit in the next one and read as that segment's value.
    assert.ok(Math.min(x, base) < text.x && text.x < Math.max(x, base), `${value}: painted at ${text.x}, outside ${base}–${x}`);
  }));
  assert.equal(painted(3), undefined, 'a value wider than its segment would cover the neighbours');
  manager.clear();
});

test('the box of sideways bars grows for its rows and gives the height back when the bars stand up', async () => {
  const manager = new ReportChartManager();
  const boxed = (labels) => {
    const { canvas } = stubCanvas({ width: PHONE, height: 260 });
    // What the stylesheet gives the box; the inline height is what the chart asked for on top of it.
    // `querySelector` is for the empty-state note, which looks into the same box.
    canvas.parentElement = { clientWidth: PHONE, clientHeight: 260, style: { height: '' }, querySelector: () => null };
    manager.render(canvas, staffSpec({ labels, datasets: [{ label: 'Выручка', data: labels.map(() => 5) }] }));
    return canvas.parentElement;
  };

  const tall = boxed(STAFF);
  assert.ok(Number.parseInt(tall.style.height, 10) > tall.clientHeight);
  manager.instances.get('staff_revenue').resize(900, 300);
  await Promise.resolve();
  assert.equal(tall.style.height, '');

  // Three rows fit the height the stylesheet already gives: sideways, but nothing to ask for.
  const short = boxed(STAFF.slice(0, 3));
  assert.equal(manager.instances.get('staff_revenue').options.indexAxis, 'y');
  assert.equal(short.style.height, '');
  manager.clear();
});

test('a chart cleared between a resize and its redraw is not brought back', async () => {
  const manager = new ReportChartManager();
  const { canvas } = stubCanvas({ width: PHONE, height: 300 });
  manager.render(canvas, staffSpec());

  // The reader opens another report while the turn of this chart is still queued.
  manager.instances.get('staff_revenue').resize(900, 300);
  manager.clear();
  await Promise.resolve();
  assert.equal(manager.instances.size, 0);
});
