import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const dir = path.dirname(fileURLToPath(import.meta.url));
// A Windows checkout with core.autocrlf has CRLF endings; match on LF.
const read = (f) => readFileSync(path.join(dir, f), 'utf8').replace(/\r\n/g, '\n');

const sources = ['main.js', 'electron-builder.yml'];

test('main.js and electron-builder.yml reference preload.cjs, and it exists', () => {
  for (const f of sources) {
    assert.match(read(f), /\bpreload\.cjs\b/, `${f} does not reference preload.cjs`);
  }
  assert.ok(existsSync(path.join(dir, 'preload.cjs')), 'preload.cjs does not exist');
});

test('main.js and electron-builder.yml have no stale preload.js / preload.mjs reference', () => {
  for (const f of sources) {
    assert.doesNotMatch(read(f), /\bpreload\.m?js\b/, `${f} references a non-.cjs preload`);
  }
});

test('electron-builder.yml files: list ships preload.cjs', () => {
  // `files:` is a top-level block of `  - name` lines; match within it only,
  // so a mention elsewhere in the config (e.g. a comment) does not count.
  const block = read('electron-builder.yml').match(/^files:\n((?:[ \t]+(?:-|#).*\n?)+)/m);
  assert.ok(block, 'electron-builder.yml has no files: list');
  const entries = block[1]
    .split('\n')
    .filter((l) => /^\s*-/.test(l))
    .map((l) => l.replace(/^\s*-\s*/, '').trim());
  assert.ok(entries.includes('preload.cjs'), `files: is ${JSON.stringify(entries)}`);
});

test('preload is CommonJS: no ESM import/export', () => {
  const src = read('preload.cjs');
  assert.doesNotMatch(src, /^\s*import[\s{*'"]/m);
  assert.doesNotMatch(src, /^\s*export[\s{*]/m);
});

test('preload exposes window.nestfeather.platform (and the nestfeather alias) via contextBridge', () => {
  const exposed = {};
  const fakeElectron = {
    contextBridge: { exposeInMainWorld: (k, v) => (exposed[k] = v) },
  };
  const require = (id) => {
    if (id === 'electron') return fakeElectron;
    return createRequire(import.meta.url)(id);
  };
  vm.runInNewContext(read('preload.cjs'), { require, process }, { filename: 'preload.cjs' });
  assert.equal(exposed.nestfeather.platform, process.platform);
  assert.equal(exposed.nestfeather.platform, process.platform);
});
