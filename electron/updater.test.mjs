import { test } from 'node:test';
import assert from 'node:assert/strict';
import os from 'node:os';
import path from 'node:path';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { checkForUpdates, readGhToken } from './updater.js';
import { readCustomDataRoot } from './settings.js';

function fakes({ available = true, answers = [], downloadError } = {}) {
  const calls = [];
  const errors = [];
  return {
    calls,
    errors,
    autoUpdater: {
      setFeedURL: (feed) => calls.push(`feed:${feed.repo}:${feed.token}`),
      checkForUpdates: async () => ({ isUpdateAvailable: available, updateInfo: { version: '1.2.3' } }),
      downloadUpdate: async () => {
        if (downloadError) throw new Error(downloadError);
        calls.push('download');
      },
      quitAndInstall: () => calls.push('install'),
    },
    dialog: {
      showMessageBox: async () => ({ response: answers.shift() }),
      showErrorBox: (title, body) => errors.push(body),
    },
    getToken: async () => 'tok',
    beforeInstall: async () => calls.push('stop-backend'),
    log: { warn: () => {}, error: () => {} },
  };
}

test('skips the check without a token', async () => {
  const deps = { ...fakes(), getToken: async () => null };
  assert.equal(await checkForUpdates(deps), 'no-token');
  assert.deepEqual(deps.calls, []);
});

test('does nothing when up to date', async () => {
  assert.equal(await checkForUpdates(fakes({ available: false })), 'up-to-date');
});

test('does not download when declined', async () => {
  const deps = fakes({ answers: [1] });
  assert.equal(await checkForUpdates(deps), 'declined');
  assert.deepEqual(deps.calls, ['feed:nestfeather-advanced:tok']);
});

test('leaves the install for quit when restart is declined', async () => {
  const deps = fakes({ answers: [0, 1] });
  assert.equal(await checkForUpdates(deps), 'on-quit');
  assert.ok(!deps.calls.includes('install'));
});

test('stops the backend before installing', async () => {
  const deps = fakes({ answers: [0, 0] });
  assert.equal(await checkForUpdates(deps), 'installing');
  assert.deepEqual(deps.calls.slice(1), ['download', 'stop-backend', 'install']);
});

test('reports a failed download to the user', async () => {
  const deps = fakes({ answers: [0], downloadError: 'boom' });
  assert.equal(await checkForUpdates(deps), 'failed');
  assert.match(deps.errors[0], /boom/);
});

test('stays quiet when the check itself fails', async () => {
  const deps = fakes();
  deps.autoUpdater.checkForUpdates = async () => { throw new Error('offline'); };
  assert.equal(await checkForUpdates(deps), 'failed');
  assert.deepEqual(deps.errors, []);
});

test('readGhToken returns null when gh fails', async () => {
  assert.equal(await readGhToken((c, a, o, done) => done(new Error('missing'), '')), null);
  assert.equal(await readGhToken((c, a, o, done) => done(null, 'abc\n')), 'abc');
});

test('reads a custom data folder, and rejects a missing one', () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'nestfeather-settings-'));
  const write = (text) => writeFileSync(path.join(dir, 'settings.json'), text);
  assert.equal(readCustomDataRoot(dir), null);
  write(`﻿${JSON.stringify({ dataRoot: dir })}`);
  assert.equal(readCustomDataRoot(dir), dir);
  write(JSON.stringify({ dataRoot: path.join(dir, 'nope') }));
  assert.throws(() => readCustomDataRoot(dir), /does not exist/);
  write('{');
  assert.throws(() => readCustomDataRoot(dir), /Could not read/);
});
