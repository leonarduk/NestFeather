import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { check, listAsar, localModules, preloadPaths } from './check_asar.mjs';

const read = (f) => readFileSync(new URL(`./${f}`, import.meta.url), 'utf8');
const main = read('main.js');
const all = () => new Set(['preload.cjs', ...localModules(main, read)]);

test('parses the real main.js', () => {
  assert.deepEqual(preloadPaths(main), ['preload.cjs']);
  assert.ok(localModules(main, read).has('startup_failure.js'), 'transitive import');
});

test('passes when everything main.js loads is packaged', () => {
  const entries = all();
  assert.deepEqual(check(entries, main, read), []);
});

test('names a missing preload', () => {
  const entries = all();
  entries.delete('preload.cjs');
  assert.match(check(entries, main, read).join('\n'), /preload\.cjs is not inside app\.asar/);
});

test('names an unresolved preload path (renamed without updating main.js)', () => {
  const entries = all();
  entries.delete('preload.cjs');
  entries.add('preload.js');
  assert.match(check(entries, main, read).join('\n'), /preload 'preload\.cjs' referenced by main\.js/);
});

test('names an unpackaged import', () => {
  const entries = all();
  entries.delete('startup_failure.js');
  assert.match(check(entries, main, read).join('\n'), /'startup_failure\.js'/);
});

test('listAsar normalises paths from the in-process asar API (no subprocess)', () => {
  const calls = [];
  const fake = { listPackage: (p, o) => { calls.push([p, o]); return ['\\main.js', '/sub/a.js', 'sub\\b.js', '']; } };
  const out = listAsar('C:\\Program Files\\x\\app.asar', fake);
  assert.deepEqual([...out].sort(), ['main.js', 'sub/a.js', 'sub/b.js']);
  assert.deepEqual(calls, [['C:\\Program Files\\x\\app.asar', { isPack: false }]]);
});

test('listAsar reads a real asar through the real library', async () => {
  const { mkdtempSync, mkdirSync, writeFileSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const path = await import('node:path');
  const asar = (await import('@electron/asar')).default;
  const dir = mkdtempSync(path.join(tmpdir(), 'dir with space-'));
  mkdirSync(path.join(dir, 'src', 'sub'), { recursive: true });
  writeFileSync(path.join(dir, 'src', 'main.js'), '');
  writeFileSync(path.join(dir, 'src', 'sub', 'a.js'), '');
  const out = path.join(dir, 'app.asar');
  await asar.createPackage(path.join(dir, 'src'), out);
  assert.deepEqual([...listAsar(out)].sort(), ['main.js', 'sub', 'sub/a.js']);
});
