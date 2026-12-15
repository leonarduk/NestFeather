import { app, BrowserWindow, dialog } from 'electron';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn, execFileSync } from 'node:child_process';
import http from 'node:http';
import net from 'node:net';
import { createServer } from 'node:http';
import {
  createReadStream, existsSync, statSync, cpSync, mkdirSync,
  readFileSync, writeFileSync, rmSync,
} from 'node:fs';
import electronUpdater from 'electron-updater';
import { checkForUpdates, readGhToken } from './updater.js';
import { readCustomDataRoot } from './settings.js';
import { backendStatePaths, buildBackendSpawnOptions } from './backend_paths.js';
import { runStartup } from './startup_sequence.js';
import { resolveUserDataDir } from './user_data.js';

// Must run before anything reads app.getPath('userData'). Keeps the data folder of
// installs made while the app was still called nestfeather (see user_data.js).
app.setPath('userData', resolveUserDataDir(app.getPath('appData')));

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// electron/run_backend.py reads PORT from the environment (defaulting to
// 8000 only when unset, e.g. a manual dev invocation) instead of hardcoding
// it, so this is just the default we try first -- findFreeBackendPort()
// below falls back to a random free port if 8000 is already taken by
// something else on the machine (nestfeather-advanced#71: previously a busy port
// meant the app couldn't start at all).
const BACKEND_HOST = '127.0.0.1';
const DEFAULT_BACKEND_PORT = 8000;
let BACKEND_PORT = DEFAULT_BACKEND_PORT;
const BACKEND_HEALTH_TIMEOUT_MS = 30_000;

/** Resolve once a port is confirmed free; used by both the probe and fallback below. */
function isPortFree(port) {
  return new Promise((resolve) => {
    const tester = net.createServer();
    tester.once('error', () => resolve(false));
    tester.once('listening', () => tester.close(() => resolve(true)));
    tester.listen(port, BACKEND_HOST);
  });
}

/** Prefer DEFAULT_BACKEND_PORT (matches most users' expectations/bookmarks); fall back to any free port. */
function findFreeBackendPort() {
  return new Promise((resolve, reject) => {
    isPortFree(DEFAULT_BACKEND_PORT).then((free) => {
      if (free) {
        resolve(DEFAULT_BACKEND_PORT);
        return;
      }
      const tester = net.createServer();
      tester.once('error', reject);
      tester.listen(0, BACKEND_HOST, () => {
        const { port } = tester.address();
        tester.close(() => resolve(port));
      });
    });
  });
}

// The renderer is served over http:// (not loaded via file://) so its
// requests to the backend carry a real Origin header that
// backend/bootstrap/middleware.py's CORS allow-list can match (a file://
// page sends "Origin: null", which the backend's CORS validation rejects
// outright since it requires an http/https scheme). See startFrontendServer().
const FRONTEND_HOST = '127.0.0.1';
const FRONTEND_PORT = 5174;

const MIME_TYPES = {
  '.html': 'text/html',
  '.js': 'text/javascript',
  '.mjs': 'text/javascript',
  '.css': 'text/css',
  '.json': 'application/json',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
};

let backendProcess = null;
let frontendServer = null;

/**
 * Where the backend's actual portfolio data (accounts, instruments, prices,
 * timeseries...) lives for this install — NOT inside the app's own resources
 * directory. backend/config.py's data_root defaults to a "data" folder next
 * to config.yaml, which for the packaged exe would otherwise resolve inside
 * resources/backend (see backend.spec's bundled seed data) — that directory
 * is reinstalled/overwritten on every update and removed on uninstall, which
 * is wrong for the user's actual financial records. app.getPath('userData')
 * (e.g. %APPDATA%/NestFeather, or the legacy nestfeather-desktop folder; see user_data.js) is Electron's standard per-user, per-app
 * directory that survives app updates and reinstalls, so that's where the
 * backend is pointed instead via the DATA_ROOT env var in startBackend().
 */
function externalDataDir() {
  return path.join(app.getPath('userData'), 'data');
}

/**
 * On first run, seed the external data directory from the demo data bundled
 * into the backend's resources (see backend.spec's data/ bundling) so a
 * fresh install isn't simply empty. Never overwrites an existing external
 * data directory -- once the user has real data there, the bundled seed is
 * irrelevant and must not clobber it on an app update.
 */
function seedExternalDataIfMissing(backendDir) {
  const target = externalDataDir();
  if (existsSync(target)) return;

  // PyInstaller's COLLECT step (backend.spec) nests bundled datas under
  // _internal/ rather than directly in the exe's own directory.
  const seedSource = path.join(backendDir, '_internal', 'data');
  mkdirSync(path.dirname(target), { recursive: true });
  if (existsSync(seedSource)) {
    cpSync(seedSource, target, { recursive: true });
  } else {
    mkdirSync(target, { recursive: true });
  }
  // Releases bundle no accounts (see electron/seed_data.py): make sure the
  // folder exists so a fresh install starts as an empty portfolio. Only runs
  // on first seed; an existing folder returned early above and is untouched.
  mkdirSync(path.join(target, 'accounts'), { recursive: true });
}

function distDir() {
  // process.resourcesPath resolves to the app's resources directory both in
  // development (node_modules/electron/dist/resources) and in a packaged
  // install; electron-builder.yml's `files` copies frontend/dist into the
  // app's own resources root as `dist/`.
  return path.join(process.resourcesPath, 'dist');
}

/**
 * Serve the built frontend (frontend/dist) over plain http:// on localhost.
 * Needed instead of BrowserWindow.loadFile() so fetch() calls to the backend
 * carry an Origin header the backend's CORS allow-list can validate.
 */
function startFrontendServer() {
  const root = distDir();

  frontendServer = createServer((req, res) => {
    const requestPath = decodeURIComponent(req.url.split('?')[0]);

    // frontend/src/main.tsx fetches /config.json at startup and calls
    // setApiBase(payload.apiBaseUrl); serve this dynamically (rather than
    // the static frontend/public/config.json, which ships empty) so the
    // renderer talks to whatever port the backend actually ended up on --
    // see findFreeBackendPort().
    if (requestPath === '/config.json') {
      const body = JSON.stringify({ apiBaseUrl: `http://${BACKEND_HOST}:${BACKEND_PORT}` });
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(body);
      return;
    }

    // path.resolve() (not path.join()) on both sides of the containment
    // check: join() alone still normalizes "../" segments before comparing,
    // but resolve() also guarantees both sides are absolute, so a request
    // path a future change makes root-relative in an unexpected way (or a
    // Windows-specific separator/drive-letter quirk) can't slip past a
    // string-prefix comparison between a relative and an absolute path.
    const resolvedRoot = path.resolve(root);
    let filePath = path.resolve(root, requestPath === '/' ? 'index.html' : `.${requestPath}`);

    if (!filePath.startsWith(resolvedRoot + path.sep) && filePath !== resolvedRoot) {
      res.writeHead(403);
      res.end('Forbidden');
      return;
    }

    if (!existsSync(filePath) || statSync(filePath).isDirectory()) {
      // SPA fallback: client-side routing (react-router-dom) owns any path
      // that isn't a real static asset.
      filePath = path.join(root, 'index.html');
    }

    const ext = path.extname(filePath);
    res.writeHead(200, { 'Content-Type': MIME_TYPES[ext] ?? 'application/octet-stream' });
    createReadStream(filePath).pipe(res);
  });

  return new Promise((resolve, reject) => {
    frontendServer.on('error', reject);
    frontendServer.listen(FRONTEND_PORT, FRONTEND_HOST, () => resolve());
  });
}

function backendPidFile() {
  return path.join(app.getPath('userData'), 'backend.pid');
}

/**
 * If the app was previously force-killed or crashed, window-all-closed/
 * before-quit never ran and the last backend exe can still be alive,
 * holding whatever port it had (nestfeather-advanced#71: this doesn't prevent
 * orphaning at the moment of a crash -- nothing app-level runs then -- but
 * it self-heals on the *next* launch instead of leaving the orphan running
 * indefinitely). Only kills a PID that's both still running AND still an
 * nestfeather-backend(.exe) process, so a reused PID that now belongs to an
 * unrelated program is never touched.
 */
/**
 * True when a `ps -o args=` line runs the nestfeather-backend executable itself:
 * the name as a whole path segment followed by an argument or the end, so
 * `grep nestfeather-backend` or `vim .../nestfeather-backend.log` never match.
 */
function isBackendCommandLine(args) {
  return /(^|[\\/])nestfeather-backend(\.exe)?(\s|$)/i.test(args.trim());
}

function killStaleBackendFromPreviousRun() {
  const pidFile = backendPidFile();
  if (!existsSync(pidFile)) return;

  const pid = parseInt(readFileSync(pidFile, 'utf8').trim(), 10);
  rmSync(pidFile, { force: true });
  if (!Number.isInteger(pid) || pid <= 0) return;

  if (process.platform === 'win32') {
    try {
      const out = execFileSync('tasklist', ['/FI', `PID eq ${pid}`, '/FO', 'CSV', '/NH'], {
        encoding: 'utf8',
      });
      if (!out.toLowerCase().includes('nestfeather-backend')) return;
      execFileSync('taskkill', ['/PID', String(pid), '/T', '/F']);
      console.log(`[electron] Killed stale backend process from a previous run (pid ${pid}).`);
    } catch {
      // Already gone, or tasklist/taskkill unavailable -- nothing to clean up.
    }
  } else {
    try {
      // `args` (full command line), not `comm`: Linux truncates comm to 15
      // characters ("nestfeather-backe"). `-ww` stops ps cutting args to a width.
      const out = execFileSync('ps', ['-ww', '-p', String(pid), '-o', 'args='], { encoding: 'utf8' });
      if (!isBackendCommandLine(out)) {
        console.log(`[electron] Not killing pid ${pid} from the stale pid file: it is not nestfeather-backend.`);
        return;
      }
      process.kill(pid, 'SIGKILL');
      console.log(`[electron] Killed stale backend process from a previous run (pid ${pid}).`);
    } catch (err) {
      // ps exits 1 for an unknown PID and kill raises ESRCH once it has gone:
      // nothing to clean up. Anything else (no ps, EPERM) is worth a line.
      if (err.status !== 1 && err.code !== 'ESRCH') {
        console.warn(`[electron] Could not check or stop stale backend pid ${pid}: ${err.message}`);
      }
    }
  }
}

/**
 * Spawn the PyInstaller backend binary bundled in extraResources (see
 * electron-builder.yml and ../backend.spec). COORD: the spec's COLLECT name
 * is "nestfeather-backend", so the executable is nestfeather-backend.exe
 * (Windows) / nestfeather-backend (other platforms).
 */
function startBackend(customDataRoot) {
  const backendDir = path.join(process.resourcesPath, 'backend');
  const backendExe = process.platform === 'win32'
    ? path.join(backendDir, 'nestfeather-backend.exe')
    : path.join(backendDir, 'nestfeather-backend');

  // Never seed demo data into a folder the user pointed us at.
  if (!customDataRoot) seedExternalDataIfMissing(backendDir);
  killStaleBackendFromPreviousRun();
  // Logs and bot runs go under userData, not the install folder.
  const state = backendStatePaths(app.getPath('userData'));

  backendProcess = spawn(backendExe, [], buildBackendSpawnOptions(state, {
    // Merged with backend/bootstrap/middleware.py's default_cors list
    // (localhost:3000/5173), so this just adds the Electron renderer's
    // own origin to the allow-list.
    CORS_ORIGINS: `http://${FRONTEND_HOST}:${FRONTEND_PORT}`,
    // See externalDataDir(): keeps the user's actual portfolio data
    // outside the app's own (reinstallable/removable) resources dir.
    DATA_ROOT: customDataRoot ?? externalDataDir(),
    // electron/run_backend.py reads this (falling back to 8000 only if
    // unset); BACKEND_PORT was resolved by findFreeBackendPort() before
    // startBackend() is called.
    PORT: String(BACKEND_PORT),
  }));

  if (backendProcess.pid) {
    writeFileSync(backendPidFile(), String(backendProcess.pid));
  }

  backendProcess.on('error', (err) => {
    console.error(`[backend] failed to start: ${err.message}`);
    backendProcess = null;
  });

  backendProcess.stdout.on('data', (data) => {
    console.log(`[backend] ${data}`);
  });

  backendProcess.stderr.on('data', (data) => {
    console.error(`[backend] ${data}`);
  });

  backendProcess.on('exit', (code) => {
    console.log(`[backend] exited with code ${code}`);
    backendProcess = null;
    rmSync(backendPidFile(), { force: true });
  });
}

function killBackend() {
  if (!backendProcess) return;
  const proc = backendProcess;
  backendProcess = null;
  proc.kill('SIGTERM');
  const timer = setTimeout(() => {
    try { proc.kill('SIGKILL'); } catch (_) { /* already gone */ }
  }, 5000);
  if (timer.unref) timer.unref();
}

/** Stop the backend and wait for it to exit, so an update can replace its files. */
function stopBackendAndWait() {
  const proc = backendProcess;
  if (!proc) return Promise.resolve();
  const exited = new Promise((resolve) => proc.once('exit', resolve));
  killBackend();
  const timedOut = new Promise((resolve) => setTimeout(resolve, 10_000));
  return Promise.race([exited, timedOut]);
}

/** True if `body` parses as JSON matching backend/app.py's health() response shape. */
function isNestFeatherHealthPayload(body) {
  try {
    const parsed = JSON.parse(body);
    return Boolean(parsed) && typeof parsed === 'object' && parsed.status === 'ok';
  } catch {
    return false;
  }
}

/**
 * Poll GET /health until the backend responds or timeoutMs elapses.
 *
 * startBackend() only spawns the process — it returns long before uvicorn
 * has finished initialising — so this avoids the renderer's first API call
 * racing a backend that isn't listening yet.
 */
function waitForBackendHealthy(timeoutMs) {
  const start = Date.now();

  return new Promise((resolve, reject) => {
    const poll = () => {
      const req = http.get(
        { hostname: BACKEND_HOST, port: BACKEND_PORT, path: '/health', timeout: 1_000 },
        (res) => {
          let body = '';
          res.setEncoding('utf8');
          res.on('data', (chunk) => { body += chunk; });
          res.on('end', () => {
            if (res.statusCode === 200 && isNestFeatherHealthPayload(body)) {
              resolve();
              return;
            }
            retry();
          });
        },
      );

      req.on('error', retry);
      req.on('timeout', () => {
        req.destroy(new Error('Health check timeout'));
      });
    };

    const retry = () => {
      if (Date.now() - start >= timeoutMs) {
        reject(new Error(`Backend failed to become healthy within ${timeoutMs}ms.`));
        return;
      }
      setTimeout(poll, 150);
    };

    poll();
  });
}

function createWindow() {
  const mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  mainWindow.loadURL(`http://${FRONTEND_HOST}:${FRONTEND_PORT}`);
}

app.whenReady().then(async () => {
  BACKEND_PORT = await findFreeBackendPort();
  if (BACKEND_PORT !== DEFAULT_BACKEND_PORT) {
    console.log(`[electron] Port ${DEFAULT_BACKEND_PORT} was busy; backend using ${BACKEND_PORT} instead.`);
  }

  const started = await runStartup({
    app,
    dialog,
    readCustomDataRoot,
    startBackend,
    startFrontendServer,
    waitForBackendHealthy,
    createWindow,
    isPackaged: app.isPackaged,
    checkForUpdates: () => checkForUpdates({
      autoUpdater: electronUpdater.autoUpdater,
      dialog,
      getToken: readGhToken,
      beforeInstall: stopBackendAndWait,
      log: console,
    }),
    healthTimeoutMs: BACKEND_HEALTH_TIMEOUT_MS,
  });
  if (!started) return;

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow();
    }
  });
});

app.on('window-all-closed', () => {
  killBackend();
  if (frontendServer) frontendServer.close();
  if (process.platform !== 'darwin') {
    app.quit();
  }
});

// Belt-and-suspenders alongside window-all-closed: covers app.quit() being
// called directly (e.g. the health-check failure path above) without going
// through a window-close first. Does not cover the app process itself being
// force-killed (taskkill /F, a crash) -- no app-level handler runs in that
// case, so the spawned backend can still be left orphaned holding port 8000;
// see electron/README.md's known gaps.
app.on('before-quit', () => {
  killBackend();
  if (frontendServer) frontendServer.close();
});
