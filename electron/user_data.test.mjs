import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { resolveUserDataDir } from './user_data.js';

const root = path.join('base', 'appdata');
const existing = (...paths) => (p) => paths.map((x) => path.join(...x)).includes(p);

test('a fresh install uses the NestFeather folder', () => {
  assert.equal(resolveUserDataDir(root, () => false), path.join(root, 'NestFeather'));
});

test('an install with data in nestfeather-desktop keeps using it', () => {
  const exists = existing([root, 'nestfeather-desktop', 'data']);
  assert.equal(resolveUserDataDir(root, exists), path.join(root, 'nestfeather-desktop'));
});

test('a settings.json alone (custom dataRoot) also counts as existing state', () => {
  const exists = existing([root, 'nestfeather', 'settings.json']);
  assert.equal(resolveUserDataDir(root, exists), path.join(root, 'nestfeather'));
});

test('nestfeather-desktop wins when both legacy folders hold state', () => {
  const exists = existing([root, 'nestfeather-desktop', 'data'], [root, 'nestfeather', 'data']);
  assert.equal(resolveUserDataDir(root, exists), path.join(root, 'nestfeather-desktop'));
});

test('an empty legacy folder does not pin the old name', () => {
  assert.equal(resolveUserDataDir(root, existing([root, 'nestfeather-desktop'])), path.join(root, 'NestFeather'));
});

test('a legacy folder holding only bots/ or backend/ state is still reused', () => {
  assert.equal(resolveUserDataDir(root, existing([root, 'nestfeather-desktop', 'bots'])), path.join(root, 'nestfeather-desktop'));
  assert.equal(resolveUserDataDir(root, existing([root, 'nestfeather', 'backend'])), path.join(root, 'nestfeather'));
});
