import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import test from 'node:test';

// Every colour on the site comes from the tokens in src/theme.css. A colour literal anywhere else is stuck in one
// theme. A line that really is a fixed identity colour carries the marker `fixed-color`, e.g.
//   background: #fff; /* fixed-color: the table snapshot is always light */

const ROOT = new URL('..', import.meta.url).pathname;
const MARKER = 'fixed-color';
const HEX = /(?<![\w&#-])#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3,4})(?![\w-])/i;
const FUNCTION = /(?<![\w-])(?:rgba?|hsla?)\(\s*[\d.]/i;
const NAMED = /(?<![\w-])(?:white|black)(?![\w-])/i;

function walk(dir, accept, found = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === 'node_modules' || entry.name === 'dist') continue;
    const path = join(dir, entry.name);
    if (entry.isDirectory()) walk(path, accept, found);
    else if (accept(path)) found.push(path);
  }
  return found;
}

/** [lineNumber, text] of the CSS declarations in `lines`, with comments blanked (line numbers are kept). */
function cssLines(lines) {
  let inComment = false;
  return lines.map((raw, index) => {
    let text = '';
    let rest = raw;
    while (rest) {
      if (inComment) {
        const end = rest.indexOf('*/');
        if (end < 0) { rest = ''; break; }
        inComment = false;
        rest = rest.slice(end + 2);
      } else {
        const start = rest.indexOf('/*');
        if (start < 0) { text += rest; rest = ''; break; }
        text += rest.slice(0, start);
        inComment = true;
        rest = rest.slice(start + 2);
      }
    }
    return [index + 1, text, raw];
  });
}

function cssOffences(file, source, firstLine = 1) {
  const found = [];
  for (const [number, text, raw] of cssLines(source.split('\n'))) {
    if (raw.includes(MARKER)) continue;
    const colon = text.indexOf(':');
    if (colon < 0) continue;
    const value = text.slice(colon + 1);
    if (HEX.test(value) || FUNCTION.test(value) || NAMED.test(value)) {
      found.push(`${file}:${number + firstLine - 1}: ${raw.trim()}`);
    }
  }
  return found;
}

function styleBlocks(html) {
  const blocks = [];
  for (const match of html.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)) {
    const before = html.slice(0, match.index + match[0].indexOf('>') + 1);
    blocks.push({ source: match[1], firstLine: before.split('\n').length });
  }
  return blocks;
}

test('pages and stylesheets use theme tokens, not colour literals', () => {
  const offences = [];
  const pages = readdirSync(ROOT).filter((name) => name.endsWith('.html'));
  for (const page of pages) {
    for (const { source, firstLine } of styleBlocks(readFileSync(join(ROOT, page), 'utf8'))) {
      offences.push(...cssOffences(page, source, firstLine));
    }
  }
  const sheets = walk(join(ROOT, 'src'), (path) => path.endsWith('.css') && !path.endsWith('/theme.css'));
  for (const sheet of sheets) {
    offences.push(...cssOffences(relative(ROOT, sheet), readFileSync(sheet, 'utf8')));
  }
  assert.deepEqual(offences, []);
});

const CHART_SOURCES = ['src/main.js', 'src/overviewRenderer.js', 'src/chartKit.js', 'src/planFactView.js', 'src/reports/charts.js', 'src/reports/chartSpec.js', 'src/chartTheme.js'];
const COLOR_LITERAL = /(['"])(?:#[0-9a-f]{3,8}|(?:rgba?|hsla?)\([^'"]*\))\1/i;

test('chart sources take colours from the theme, not from string literals', () => {
  const offences = [];
  for (const file of CHART_SOURCES) {
    readFileSync(join(ROOT, file), 'utf8').split('\n').forEach((line, index) => {
      if (!line.includes(MARKER) && COLOR_LITERAL.test(line)) offences.push(`${file}:${index + 1}: ${line.trim()}`);
    });
  }
  assert.deepEqual(offences, []);
});

test('the scanner flags what it should and spares what it should', () => {
  const sample = [
    'a { color: #fff; }',
    'a { color: var(--text); }',
    'a { background: rgba(0, 0, 0, .5); }',
    'a { white-space: nowrap; }',
    'a { color: white; }',
    'a { color: black; /* fixed-color: identity */ }',
    '#abc { margin: 0; }',
    'a { background: color-mix(in srgb, var(--brand) 20%, transparent); }',
    '/* #fff in a comment */',
  ].join('\n');
  assert.deepEqual(cssOffences('x.css', sample).map((line) => line.split(':')[1]), ['1', '3', '5']);
});

test('text never takes the --brand fill token (it fails contrast on the dark surface; use --brand-text)', () => {
  const offences = [];
  const sources = [
    ...readdirSync(ROOT).filter((name) => name.endsWith('.html')),
    ...walk(join(ROOT, 'src'), (path) => path.endsWith('.css')).map((path) => relative(ROOT, path)),
  ];
  for (const file of sources) {
    readFileSync(join(ROOT, file), 'utf8').split('\n').forEach((line, index) => {
      if (!line.includes(MARKER) && /(^|[^-\w])color:\s*var\(--brand\)/.test(line)) offences.push(`${file}:${index + 1}: ${line.trim()}`);
    });
  }
  assert.deepEqual(offences, []);
});
