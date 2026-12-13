// Where the app keeps its per-user state (settings.json, data/, bots/).
//
// The app used to be called "nestfeather", and Electron derives the default
// userData folder from the app name, so existing installs keep their
// portfolio data in %APPDATA%/nestfeather-desktop (or %APPDATA%/nestfeather).
// Renaming the app must not make that data look like it vanished, so an
// existing legacy folder is reused; only a fresh install gets the new name.
import path from 'node:path';
import { existsSync } from 'node:fs';

export const USER_DATA_DIR_NAME = 'NestFeather';
export const LEGACY_USER_DATA_DIR_NAMES = ['nestfeather-desktop', 'nestfeather'];
// Anything the app itself writes under userData (see backend_paths.js and settings.js).
const STATE_ENTRIES = ['data', 'settings.json', 'bots', 'backend'];

/** Folder (under appData) holding user state: a legacy one if it has any, else the new name. */
export function resolveUserDataDir(appDataDir, exists = existsSync) {
  for (const name of LEGACY_USER_DATA_DIR_NAMES) {
    const dir = path.join(appDataDir, name);
    if (STATE_ENTRIES.some((entry) => exists(path.join(dir, entry)))) return dir;
  }
  return path.join(appDataDir, USER_DATA_DIR_NAME);
}
