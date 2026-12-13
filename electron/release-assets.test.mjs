import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { missingAssets, contentUnverified } from './release-assets.mjs';

const built = [{ file: 'release/app.exe', size: 10 }, { file: 'release/latest.yml', size: 2 }];

test('accepts a release holding every built file', () => {
  const attached = [{ name: 'app.exe', size: 10 }, { name: 'latest.yml', size: 2 }];
  assert.deepEqual(missingAssets(built, attached), []);
});

test('reports absent and wrong-sized files', () => {
  assert.deepEqual(missingAssets(built, [{ name: 'app.exe', size: 9 }]), ['app.exe', 'latest.yml']);
});

const sha = (c) => createHash('sha256').update(c).digest('hex');
const hashed = [
  { file: 'release/app.exe', size: 4, sha256: sha('aaaa') },
  { file: 'release/latest.yml', size: 4, sha256: sha('yml1') },
];

test('detects a same-size copy with different content when digests exist', () => {
  const attached = [
    { name: 'app.exe', size: 4, digest: `sha256:${sha('aaaa')}` },
    { name: 'latest.yml', size: 4, digest: `sha256:${sha('OLD1')}` },
  ];
  assert.deepEqual(missingAssets(hashed, attached), ['latest.yml']);
  assert.deepEqual(contentUnverified(hashed, attached), []);
});

test('falls back to size only, and says so, when GitHub gives no digest', () => {
  const attached = [{ name: 'app.exe', size: 4 }, { name: 'latest.yml', size: 4, digest: null }];
  // Same-size stale content is NOT detected here: the documented limitation.
  assert.deepEqual(missingAssets(hashed, attached), []);
  assert.deepEqual(contentUnverified(hashed, attached), ['app.exe', 'latest.yml']);
});

test('contentUnverified lists only attached files; absent ones are missingAssets\' to report', () => {
  const unhashed = [{ file: 'release/a.exe', size: 4 }, { file: 'release/b.yml', size: 4 }];
  const attached = [{ name: 'a.exe', size: 4, digest: `sha256:${sha('aaaa')}` }];
  assert.deepEqual(missingAssets(unhashed, attached), ['b.yml']);
  assert.deepEqual(contentUnverified(unhashed, attached), ['a.exe']);
  assert.deepEqual(contentUnverified(unhashed, []), []);
});
