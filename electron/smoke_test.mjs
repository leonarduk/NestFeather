#!/usr/bin/env node
/**
 * Fails fast if the PyInstaller-built backend exe is broken, before
 * spending several minutes on the electron-builder/NSIS packaging step
 * (nestfeather-advanced#71 -- previously the packaging pipeline had no automated
 * check at all, and a broken exe would only surface as a silent/blank
 * window after a full install).
 *
 * Launches dist/nestfeather-backend/nestfeather-backend.exe directly (no
 * Electron involved), polls GET /health, and asserts a real
 * {"status":"ok",...} response -- the same check electron/main.js's
 * waitForBackendHealthy() does against the packaged app.
 *
 * Everything the running backend writes (logs/backend.log relative to its
 * cwd, the cache under DATA_ROOT, bot runs under BOTS_STORAGE_URI) goes to a
 * temporary directory that is removed afterwards, and the test fails if the
 * exe's own directory changes at all: electron-builder.yml packages
 * dist/nestfeather-backend as-is, so anything written there ships in the
 * installer (nestfeather-advanced#878).
 *
 * Before that, runs the exe once with `--check-imports` (electron/
 * run_backend.py), which imports the modules the scheduler loads by name and
 * exits: a module can be in the exe yet fail to import, e.g. a transitive
 * dependency PyInstaller did not collect.
 *
 * Run from nestfeather-advanced/ (wired into build.mjs right after `pyinstaller
 * backend.spec`):
 *
 *   node electron/smoke_test.mjs
 */
import { spawn, spawnSync } from 'node:child_process';
import http from 'node:http';
import path from 'node:path';
import { existsSync, mkdtempSync, readdirSync, rmSync, statSync } from 'node:fs';
import os from 'node:os';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..');

const HOST = '127.0.0.1';
const PORT = 8123; // deliberately not 8000, so this can run alongside a dev backend
const HEALTH_TIMEOUT_MS = 30_000;
const IMPORT_PROBE_TIMEOUT_MS = 60_000;

const exePath = process.platform === 'win32'
  ? path.join(repoRoot, 'dist', 'nestfeather-backend', 'nestfeather-backend.exe')
  : path.join(repoRoot, 'dist', 'nestfeather-backend', 'nestfeather-backend');

/** path relative to dir -> "size:mtimeMs" for every file and folder under it. */
function snapshot(dir) {
  const entries = new Map();
  for (const name of readdirSync(dir, { recursive: true })) {
    const stat = statSync(path.join(dir, name));
    entries.set(name, stat.isDirectory() ? 'dir' : `${stat.size}:${stat.mtimeMs}`);
  }
  return entries;
}

function changedEntries(before, after) {
  const changed = [];
  for (const [name, sig] of after) {
    if (!before.has(name)) changed.push(`added ${name}`);
    else if (before.get(name) !== sig) changed.push(`modified ${name}`);
  }
  for (const name of before.keys()) {
    if (!after.has(name)) changed.push(`removed ${name}`);
  }
  return changed.sort();
}

/**
 * Removes folders the run added that hold no files, deepest first, and
 * returns their names. backend/logging_setup.py creates <bundle root>/logs
 * (_internal/logs when frozen) even though the log file itself goes to the
 * cwd; an empty folder is harmless, so it is cleaned rather than failed on.
 */
function removeAddedEmptyDirs(dir, before, after) {
  const added = [...after.keys()].filter((name) => !before.has(name) && after.get(name) === 'dir');
  const removed = [];
  for (const name of added.sort((a, b) => b.length - a.length)) {
    const prefix = name + path.sep;
    const holdsFiles = [...after].some(([other, sig]) => sig !== 'dir' && other.startsWith(prefix));
    if (!holdsFiles) {
      rmSync(path.join(dir, name), { recursive: true });
      removed.push(name);
    }
  }
  return removed;
}

function stopBackend(proc) {
  return new Promise((resolve) => {
    if (proc.exitCode !== null || proc.signalCode !== null) {
      resolve();
      return;
    }
    const killTimer = setTimeout(() => {
      try { proc.kill('SIGKILL'); } catch { /* already gone */ }
    }, 3_000);
    // Never hang the build on a process that ignores SIGKILL.
    const giveUpTimer = setTimeout(resolve, 10_000);
    proc.once('exit', () => {
      clearTimeout(killTimer);
      clearTimeout(giveUpTimer);
      resolve();
    });
    proc.kill('SIGTERM');
  });
}

function isHealthPayload(body) {
  try {
    const parsed = JSON.parse(body);
    return Boolean(parsed) && typeof parsed === 'object' && parsed.status === 'ok';
  } catch {
    return false;
  }
}

function waitForHealthy(timeoutMs) {
  const start = Date.now();
  return new Promise((resolve, reject) => {
    const poll = () => {
      const req = http.get({ hostname: HOST, port: PORT, path: '/health', timeout: 1_000 }, (res) => {
        let body = '';
        res.setEncoding('utf8');
        res.on('data', (chunk) => { body += chunk; });
        res.on('end', () => {
          if (res.statusCode === 200 && isHealthPayload(body)) {
            resolve();
          } else {
            retry();
          }
        });
      });
      req.on('error', retry);
      req.on('timeout', () => req.destroy(new Error('timeout')));
    };
    const retry = () => {
      if (Date.now() - start >= timeoutMs) {
        reject(new Error(`Backend did not become healthy within ${timeoutMs}ms.`));
        return;
      }
      setTimeout(poll, 150);
    };
    poll();
  });
}

async function main() {
  if (!existsSync(exePath)) {
    console.error(`[smoke-test] Backend exe not found at ${exePath}. Run \`pyinstaller backend.spec\` first.`);
    process.exit(1);
  }

  const bundleDir = path.dirname(exePath);
  const before = snapshot(bundleDir);
  const scratchDir = mkdtempSync(path.join(os.tmpdir(), 'nestfeather-smoke-'));

  // Same env for the probe and the server, so neither writes to the bundle.
  const env = {
    ...process.env,
    PORT: String(PORT),
    // As electron/main.js does; otherwise config.yaml's data_root
    // resolves to <bundle>/nestfeather-data.
    DATA_ROOT: path.join(scratchDir, 'data'),
    // backend.bots.store's default is <bundle>/_internal/data/bots, the
    // folder electron/main.js seeds the user's data folder from. Same
    // file://<native path> form as that default.
    BOTS_STORAGE_URI: `file://${path.join(scratchDir, 'bots')}`,
  };

  console.log('[smoke-test] Importing the scheduler modules with --check-imports...');
  const probe = spawnSync(exePath, ['--check-imports'], {
    cwd: scratchDir,
    env,
    encoding: 'utf8',
    timeout: IMPORT_PROBE_TIMEOUT_MS,
  });
  const importsOk = probe.status === 0;
  if (importsOk) {
    console.log('[smoke-test] PASS: the scheduler modules import in the exe.');
  } else {
    console.error(`[smoke-test] FAIL: --check-imports ${probe.error ? `could not run: ${probe.error.message}` : `exited with ${probe.status ?? probe.signal}`}`);
    if (probe.stderr) console.error(`[smoke-test] import probe stderr:\n${probe.stderr}`);
  }

  console.log(`[smoke-test] Launching ${exePath} on port ${PORT} (scratch dir ${scratchDir})...`);
  const proc = spawn(exePath, [], { cwd: scratchDir, stdio: 'pipe', env });

  let stderr = '';
  proc.stderr.on('data', (d) => { stderr += d; });
  proc.on('error', (err) => {
    console.error(`[smoke-test] Failed to launch backend exe: ${err.message}`);
    process.exit(1);
  });

  let healthy = false;
  try {
    await waitForHealthy(HEALTH_TIMEOUT_MS);
    healthy = true;
    console.log('[smoke-test] PASS: GET /health returned a healthy response.');
  } catch (err) {
    console.error(`[smoke-test] FAIL: ${err.message}`);
    if (stderr) console.error(`[smoke-test] backend stderr:\n${stderr}`);
  } finally {
    await stopBackend(proc);
  }

  const removedDirs = removeAddedEmptyDirs(bundleDir, before, snapshot(bundleDir));
  for (const name of removedDirs) console.log(`[smoke-test] Removed empty folder the backend created: ${name}`);
  const changed = changedEntries(before, snapshot(bundleDir));
  if (changed.length > 0) {
    console.error(`[smoke-test] FAIL: the backend wrote to ${bundleDir}, which the installer packages:`);
    for (const line of changed) console.error(`  ${line}`);
  } else {
    console.log(`[smoke-test] PASS: ${bundleDir} is unchanged.`);
  }

  try {
    rmSync(scratchDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 500 });
  } catch (err) {
    console.warn(`[smoke-test] Could not remove ${scratchDir}: ${err.message}`);
  }

  process.exitCode = importsOk && healthy && changed.length === 0 ? 0 : 1;
}

main();
