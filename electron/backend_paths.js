// Where the spawned backend keeps the files it writes for itself, as opposed to
// the portfolio data under DATA_ROOT (see externalDataDir() in main.js).
import path from 'node:path';
import { mkdirSync } from 'node:fs';

/**
 * Folders under the Electron user-data folder for the backend's own state,
 * created if missing:
 *
 * - `cwd`: the backend's working directory. backend/logging.ini writes
 *   `logs/backend.log` relative to it, so running from resources/backend put
 *   the log inside the install folder, which every update replaces.
 * - `botsStorageUri`: bot run history and bot settings. backend/bots/store.py
 *   otherwise defaults to `<bundle>/_internal/data/bots`, also inside the
 *   install folder, and does not follow DATA_ROOT. Kept out of the data folder
 *   too: that may be the user's own nestfeather-data checkout, and older
 *   installers seeded it with the build machine's bot runs under data/bots
 *   (nestfeather-advanced#878).
 *
 * The URI uses the `file://<native path>` form backend/bots/store.py builds
 * for its own default. backend/common/storage.py reads a Windows path there
 * as the URI's netloc and joins it back together; `file://C:/...` would become
 * the drive-relative `C:...`.
 */
export function backendStatePaths(userDataDir) {
  const cwd = path.join(userDataDir, 'backend');
  const botsDir = path.join(userDataDir, 'bots');
  mkdirSync(cwd, { recursive: true });
  mkdirSync(botsDir, { recursive: true });
  return { cwd, botsStorageUri: `file://${botsDir}` };
}

/**
 * The options main.js's startBackend() passes to spawn(): `cwd` from
 * backendStatePaths(), and an env of the inherited environment plus `env`.
 *
 * BOTS_STORAGE_URI is set last and unconditionally, so a value inherited from
 * the user's environment (or one passed in `env`) never wins. It is not a
 * supported desktop setting; see "Using your own data" in electron/README.md.
 */
export function buildBackendSpawnOptions(state, env, baseEnv = process.env) {
  return {
    cwd: state.cwd,
    stdio: 'pipe',
    env: { ...baseEnv, ...env, BOTS_STORAGE_URI: state.botsStorageUri },
  };
}
