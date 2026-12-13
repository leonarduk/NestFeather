import { test } from 'node:test';
import assert from 'node:assert/strict';
import { builderTargets, parseTarget } from './build_targets.mjs';

test('defaults to the NSIS installer', () => {
  assert.equal(parseTarget([]), 'nsis');
  assert.deepEqual(builderTargets('nsis'), ['nsis']);
});

test('reads --target in both spellings', () => {
  assert.equal(parseTarget(['--target', 'appx']), 'appx');
  assert.equal(parseTarget(['--target=all']), 'all');
  assert.deepEqual(builderTargets('all'), ['nsis', 'appx']);
});

test('rejects an unknown target', () => {
  assert.throws(() => parseTarget(['--target', 'dmg']), /Unknown --target 'dmg'/);
  assert.throws(() => parseTarget(['--target']), /Unknown --target 'undefined'/);
});
