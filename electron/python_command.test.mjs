import { test } from 'node:test';
import assert from 'node:assert/strict';
import { pythonCommand } from './python_command.mjs';

test('PYTHON wins on every platform', () => {
  for (const platform of ['win32', 'linux', 'darwin']) {
    assert.deepEqual(pythonCommand({ PYTHON: 'C:\\venv\\python.exe' }, platform), {
      command: 'C:\\venv\\python.exe',
      args: [],
    });
  }
});

test('an empty PYTHON is ignored', () => {
  assert.deepEqual(pythonCommand({ PYTHON: '' }, 'linux'), { command: 'python3', args: [] });
});

test('Windows uses the py launcher', () => {
  assert.deepEqual(pythonCommand({}, 'win32'), { command: 'py', args: ['-3'] });
});

test('other platforms use python3', () => {
  assert.deepEqual(pythonCommand({}, 'linux'), { command: 'python3', args: [] });
  assert.deepEqual(pythonCommand({}, 'darwin'), { command: 'python3', args: [] });
});
