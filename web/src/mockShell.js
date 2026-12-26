// MOCK of a side-menu layout (web/mock-shell.html). Not in the build; delete once the layout is decided.
import './auth.css';
import './mockShell.css';
import { initPage } from './i18n.js';

initPage({ titleKey: 'dash.title' });

const app = document.querySelector('.mock-app');
const items = [...document.querySelectorAll('.mock-item[data-screen]')];
const panels = [...document.querySelectorAll('[data-screen-panel]')];
const title = document.getElementById('mock-title');
const stubTitle = document.getElementById('mock-stub-title');

// Wide screens open the menu in full, narrower ones as an icon rail; the person's own click wins after that.
const wide = window.matchMedia('(min-width: 1500px)');
let chosenByHand = false;
function applyDefaultSide() {
  if (!chosenByHand) app.dataset.side = wide.matches ? 'expanded' : 'collapsed';
}
applyDefaultSide();
wide.addEventListener('change', applyDefaultSide);

document.getElementById('mock-collapse').addEventListener('click', () => {
  chosenByHand = true;
  app.dataset.side = app.dataset.side === 'collapsed' ? 'expanded' : 'collapsed';
});

function setDrawer(open) {
  app.dataset.drawer = open ? 'open' : 'closed';
}
document.getElementById('mock-burger').addEventListener('click', () => setDrawer(true));
document.getElementById('mock-backdrop').addEventListener('click', () => setDrawer(false));
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') setDrawer(false);
});

function selectScreen(button) {
  const name = button.dataset.screen;
  const label = button.querySelector('.mock-side__label').textContent;
  const shown = panels.some((panel) => panel.dataset.screenPanel === name) ? name : 'stub';
  for (const item of items) {
    const active = item === button;
    item.classList.toggle('is-active', active);
    if (active) item.setAttribute('aria-current', 'page');
    else item.removeAttribute('aria-current');
  }
  for (const panel of panels) panel.hidden = panel.dataset.screenPanel !== shown;
  title.textContent = label;
  stubTitle.textContent = label;
  document.querySelector('.mock-jump').hidden = shown !== 'overview';
  setDrawer(false);
}
for (const item of items) item.addEventListener('click', () => selectScreen(item));

// Invented numbers: a picture of a month, not data.
const chart = document.getElementById('mock-chart');
const days = [38, 44, 47, 62, 71, 96, 88, 36, 41, 49, 58, 74, 100, 91, 40, 43, 52, 61, 77, 97, 86, 39, 46, 50, 63, 34];
for (const height of days) {
  const bar = document.createElement('i');
  bar.style.height = `${height}%`;
  chart.append(bar);
}

const planColumns = [
  ['Выручка', 'money'], ['Клиенты', 'count'], ['Средний чек', 'money'], ['Перезапись, шт', 'count'],
  ['Перезапись, %', 'share'], ['Доп. услуги, %', 'share'], ['Косметика', 'money'], ['Отзывы', 'count'],
  ['Новые клиенты', 'count'], ['Возврат, %', 'share'],
];
const planBranches = [
  { name: 'Центр', plan: [1365000, 810, 1685, 360, 44.5, 19, 92000, 60, 140, 62], done: [104, 104, 100, 97, 94, 103, 88, 110, 96, 99] },
  { name: 'Север', plan: [1200000, 740, 1620, 330, 44.5, 19, 80000, 55, 130, 62], done: [92, 93, 99, 89, 95, 91, 76, 84, 90, 97] },
  { name: 'Юг', plan: [1000000, 620, 1610, 275, 44.5, 19, 66000, 45, 115, 62], done: [78, 79, 99, 74, 94, 86, 70, 67, 81, 95] },
];

function formatPlanValue(value, kind) {
  if (kind === 'share') return `${value.toFixed(1).replace('.', ',')}%`;
  const text = Math.round(value).toLocaleString('ru-RU');
  return kind === 'money' ? `${text} ₽` : text;
}

function planRow(cells, { head = false } = {}) {
  const row = document.createElement('tr');
  for (const text of cells) {
    const cell = document.createElement(head ? 'th' : 'td');
    cell.textContent = text;
    row.append(cell);
  }
  return row;
}

const planTable = document.getElementById('mock-plan-table');
const planHead = document.createElement('thead');
planHead.append(planRow(['Разрез', 'Показатель', ...planColumns.map(([label]) => label)], { head: true }));
const planBody = document.createElement('tbody');
for (const branch of planBranches) {
  const fact = branch.plan.map((value, index) => (value * branch.done[index]) / 100);
  planBody.append(
    planRow([branch.name, 'План', ...branch.plan.map((value, index) => formatPlanValue(value, planColumns[index][1]))]),
    planRow(['', 'Факт', ...fact.map((value, index) => formatPlanValue(value, planColumns[index][1]))]),
    planRow(['', 'Выполнение', ...branch.done.map((value) => `${value}%`)]),
  );
}
planTable.append(planHead, planBody);
