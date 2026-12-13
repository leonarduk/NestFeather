import { test } from 'node:test';
import assert from 'node:assert/strict';
import { runStartup } from './startup_sequence.js';

// Every collaborator records into one ordered log, so tests can assert both
// what ran and what did not.
function harness(overrides = {}) {
  const calls = [];
  const rec = (name, impl = () => undefined) => (...args) => {
    calls.push([name, ...args]);
    return impl(...args);
  };
  const deps = {
    app: { getPath: rec('getPath', () => '/userData') },
    dialog: {},
    readCustomDataRoot: rec('readCustomDataRoot', () => '/custom'),
    startBackend: rec('startBackend'),
    startFrontendServer: rec('startFrontendServer', async () => {}),
    waitForBackendHealthy: rec('waitForBackendHealthy', async () => {}),
    createWindow: rec('createWindow'),
    checkForUpdates: rec('checkForUpdates'),
    handleStartupFailure: rec('handleStartupFailure'),
    isPackaged: true,
    healthTimeoutMs: 1234,
    log: { error: rec('log.error') },
  };
  for (const [name, impl] of Object.entries(overrides)) deps[name] = rec(name, impl);
  return { deps, calls, names: () => calls.map((c) => c[0]) };
}

const failure = (calls) => calls.filter((c) => c[0] === 'handleStartupFailure');

test('success: backend -> frontend -> health check -> window -> updater', async () => {
  const h = harness();
  assert.equal(await runStartup(h.deps), true);
  assert.deepEqual(h.names(), [
    'getPath', 'readCustomDataRoot', 'startBackend', 'startFrontendServer',
    'waitForBackendHealthy', 'createWindow', 'checkForUpdates',
  ]);
  assert.deepEqual(h.calls.find((c) => c[0] === 'startBackend'), ['startBackend', '/custom']);
  assert.deepEqual(h.calls.find((c) => c[0] === 'waitForBackendHealthy'), ['waitForBackendHealthy', 1234]);
});

test('custom-data-root read failure: reported verbatim, nothing started', async () => {
  const h = harness({ readCustomDataRoot: () => { throw new Error('bad settings.json'); } });
  assert.equal(await runStartup(h.deps), false);
  assert.equal(failure(h.calls).length, 1);
  assert.equal(failure(h.calls)[0][2], 'bad settings.json');
  assert.deepEqual(h.names().slice(-2), ['readCustomDataRoot', 'handleStartupFailure']);
  assert.ok(!h.names().includes('startBackend'));
  assert.ok(!h.names().includes('startFrontendServer'));
});

test('backend start failure: preserved message prefix, no frontend/health/window/updater', async () => {
  const h = harness({ startBackend: () => { throw new Error('EACCES'); } });
  assert.equal(await runStartup(h.deps), false);
  assert.equal(failure(h.calls).length, 1);
  assert.equal(failure(h.calls)[0][2], 'Could not start the local backend: EACCES');
  for (const later of ['startFrontendServer', 'waitForBackendHealthy', 'createWindow', 'checkForUpdates']) {
    assert.ok(!h.names().includes(later), `${later} must not run`);
  }
});

test('frontend start rejection: reported once, no health check/window/updater', async () => {
  const h = harness({ startFrontendServer: async () => { throw new Error('EADDRINUSE'); } });
  assert.equal(await runStartup(h.deps), false);
  assert.equal(failure(h.calls).length, 1);
  assert.equal(failure(h.calls)[0][2], 'Could not start the local web server: EADDRINUSE');
  for (const later of ['waitForBackendHealthy', 'createWindow', 'checkForUpdates']) {
    assert.ok(!h.names().includes(later), `${later} must not run`);
  }
});

test('frontend start failing synchronously is also caught', async () => {
  const h = harness({ startFrontendServer: () => { throw new Error('sync boom'); } });
  assert.equal(await runStartup(h.deps), false);
  assert.equal(failure(h.calls).length, 1);
  assert.ok(!h.names().includes('waitForBackendHealthy'));
});

test('health-check timeout: reported, no window/updater', async () => {
  const h = harness({ waitForBackendHealthy: async () => { throw new Error('timeout'); } });
  assert.equal(await runStartup(h.deps), false);
  assert.equal(failure(h.calls).length, 1);
  assert.match(failure(h.calls)[0][2], /^The local backend did not respond in time\./);
  assert.ok(h.names().includes('log.error'));
  assert.ok(!h.names().includes('createWindow'));
  assert.ok(!h.names().includes('checkForUpdates'));
});

test('default handleStartupFailure shows the dialog then quits', async () => {
  const calls = [];
  const h = harness({ startBackend: () => { throw new Error('x'); } });
  delete h.deps.handleStartupFailure;
  h.deps.dialog = { showErrorBox: (t, m) => calls.push(['dialog', t, m]) };
  h.deps.app.quit = () => calls.push(['quit']);
  await runStartup(h.deps);
  assert.deepEqual(calls, [
    ['dialog', 'NestFeather failed to start', 'Could not start the local backend: x'],
    ['quit'],
  ]);
});

test('unpackaged run opens the window but never checks for updates', async () => {
  const h = harness();
  h.deps.isPackaged = false;
  assert.equal(await runStartup(h.deps), true);
  assert.ok(h.names().includes('createWindow'));
  assert.ok(!h.names().includes('checkForUpdates'));
});

test('createWindow failure is fatal: reported, updater not run', async () => {
  const h = harness({ createWindow: () => { throw new Error('bad preload'); } });
  assert.equal(await runStartup(h.deps), false);
  assert.equal(failure(h.calls).length, 1);
  assert.equal(failure(h.calls)[0][2], 'Could not open the NestFeather window: bad preload');
  assert.ok(h.names().includes('waitForBackendHealthy'), 'health check ran before the window');
  assert.ok(!h.names().includes('checkForUpdates'));
});

test('updater rejection is logged, not fatal', async () => {
  const h = harness({ checkForUpdates: async () => { throw new Error('feed down'); } });
  assert.equal(await runStartup(h.deps), true);
  await new Promise((r) => setImmediate(r));
  assert.equal(failure(h.calls).length, 0);
  const logged = h.calls.find((c) => c[0] === 'log.error');
  assert.match(logged[1], /Update check failed/);
  assert.equal(logged[2].message, 'feed down');
});

test('updater sync throw is logged, not fatal', async () => {
  const h = harness({ checkForUpdates: () => { throw new Error('sync feed'); } });
  assert.equal(await runStartup(h.deps), true);
  await new Promise((r) => setImmediate(r));
  assert.equal(failure(h.calls).length, 0);
  assert.ok(h.names().includes('log.error'));
});

test('a slow updater does not delay startup completing', async () => {
  let release;
  const h = harness({ checkForUpdates: () => new Promise((r) => { release = r; }) });
  assert.equal(await runStartup(h.deps), true);
  release();
});
