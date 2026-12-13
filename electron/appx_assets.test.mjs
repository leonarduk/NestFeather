import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, mkdirSync, readdirSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { APPX_ASSETS, copyAppxAssets } from './appx_assets.mjs';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

test('every mapped branding file exists in the repo', () => {
  for (const source of Object.values(APPX_ASSETS)) {
    assert.ok(existsSync(path.join(repoRoot, 'branding', 'icons', source)), source);
  }
});

test('copies each asset under the name electron-builder expects', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'appx-'));
  const icons = path.join(root, 'branding', 'icons');
  mkdirSync(icons, { recursive: true });
  for (const source of Object.values(APPX_ASSETS)) writeFileSync(path.join(icons, source), 'x');
  const out = copyAppxAssets(root);
  assert.deepEqual(readdirSync(out).sort(), Object.keys(APPX_ASSETS).sort());
});

test('names every missing branding file', () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'appx-'));
  mkdirSync(path.join(root, 'branding', 'icons'), { recursive: true });
  assert.throws(() => copyAppxAssets(root), /StoreLogo\.scale-100\.png.*SplashScreen\.scale-100\.png/);
});
