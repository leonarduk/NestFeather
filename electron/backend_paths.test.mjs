import { test } from 'node:test';
import assert from 'node:assert/strict';
import os from 'node:os';
import path from 'node:path';
import { existsSync, mkdtempSync, statSync } from 'node:fs';
import { backendStatePaths, buildBackendSpawnOptions } from './backend_paths.js';

test('backend state lives under userData and the folders exist', () => {
  const userData = mkdtempSync(path.join(os.tmpdir(), 'nestfeather-userdata-'));
  const { cwd, botsStorageUri } = backendStatePaths(userData);

  assert.equal(cwd, path.join(userData, 'backend'));
  assert.ok(statSync(cwd).isDirectory());
  const botsDir = path.join(userData, 'bots');
  assert.equal(botsStorageUri, `file://${botsDir}`);
  assert.ok(statSync(botsDir).isDirectory());
});

test('calling it again keeps the existing folders', () => {
  const userData = mkdtempSync(path.join(os.tmpdir(), 'nestfeather-userdata-'));
  backendStatePaths(userData);
  assert.doesNotThrow(() => backendStatePaths(userData));
  assert.ok(existsSync(path.join(userData, 'bots')));
});

test('the backend runs in the userData backend folder with the bots URI', () => {
  const userData = mkdtempSync(path.join(os.tmpdir(), 'nestfeather-userdata-'));
  const state = backendStatePaths(userData);
  const options = buildBackendSpawnOptions(state, { PORT: '8123' }, { PATH: '/bin' });

  assert.equal(options.cwd, path.join(userData, 'backend'));
  assert.equal(options.env.BOTS_STORAGE_URI, `file://${path.join(userData, 'bots')}`);
  assert.equal(options.env.PORT, '8123');
  assert.equal(options.env.PATH, '/bin');
});

test('an inherited or passed BOTS_STORAGE_URI is overridden', () => {
  const state = { cwd: '/u/backend', botsStorageUri: 'file:///u/bots' };
  const options = buildBackendSpawnOptions(
    state,
    { BOTS_STORAGE_URI: 'file:///from-env-arg' },
    { BOTS_STORAGE_URI: 'file:///inherited' },
  );
  assert.equal(options.env.BOTS_STORAGE_URI, 'file:///u/bots');
});
