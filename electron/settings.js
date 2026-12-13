// Optional per-user settings, read from <userData>/settings.json
// (%APPDATA%/NestFeather, or the legacy nestfeather-desktop folder -- see README.md, "Using your own data").
import path from 'node:path';
import { existsSync, readFileSync, statSync } from 'node:fs';

/**
 * The data folder the user chose with `{"dataRoot": "D:/..."}`, or null when
 * they chose none. A broken file or a missing folder throws: falling back to
 * the demo data would look like the user's portfolio had vanished.
 */
export function readCustomDataRoot(userDataDir) {
  const file = path.join(userDataDir, 'settings.json');
  if (!existsSync(file)) return null;

  let settings;
  try {
    // PowerShell 5 and some editors save UTF-8 with a BOM, which JSON.parse rejects.
    settings = JSON.parse(readFileSync(file, 'utf8').replace(/^\uFEFF/, ''));
  } catch (error) {
    throw new Error(`Could not read ${file}: ${error.message}`, { cause: error });
  }

  const dataRoot = settings?.dataRoot;
  if (dataRoot === undefined) return null;
  if (typeof dataRoot !== 'string' || !path.isAbsolute(dataRoot)) {
    throw new Error(`"dataRoot" in ${file} must be a full folder path.`);
  }
  if (!existsSync(dataRoot) || !statSync(dataRoot).isDirectory()) {
    throw new Error(`The data folder set in ${file} does not exist: ${dataRoot}`);
  }
  return dataRoot;
}
