import { test } from 'node:test';
import assert from 'node:assert/strict';
import { handleStartupFailure } from './startup_failure.js';

test('shows the error dialog, then quits', () => {
  const calls = [];
  const dialog = { showErrorBox: (title, message) => calls.push(['dialog', title, message]) };
  const app = { quit: () => calls.push(['quit']) };

  handleStartupFailure({ dialog, app }, 'Could not start the local web server: EADDRINUSE');

  assert.deepEqual(calls, [
    ['dialog', 'NestFeather failed to start', 'Could not start the local web server: EADDRINUSE'],
    ['quit'],
  ]);
});
