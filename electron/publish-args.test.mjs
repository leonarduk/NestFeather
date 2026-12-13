import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseArgs } from './publish-args.mjs';

test('no arguments leaves the digest check on', () => {
  assert.deepEqual(parseArgs([]), { allowUnverified: false });
});

test('--allow-unverified opts in', () => {
  assert.deepEqual(parseArgs(['--allow-unverified']), { allowUnverified: true });
});

test('an unknown argument is rejected by name, with or without the known flag', () => {
  assert.throws(() => parseArgs(['--allow-unverfied']), /Unknown argument: --allow-unverfied\. Usage:/);
  assert.throws(() => parseArgs(['--allow-unverified', '--bogus']), /Unknown argument: --bogus\./);
});
