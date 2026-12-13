/**
 * The NestFeather branding files electron-builder needs for an MSIX/AppX
 * package, copied from branding/icons/ (the single source of truth) into
 * electron/build/appx/ under the names electron-builder looks for.
 *
 * Only the 100% scale of each tile is used: Windows scales the base asset,
 * and a base file whose size matches the manifest's declared size is what the
 * Store validation expects. The generated files are git-ignored.
 */
import { copyFileSync, existsSync, mkdirSync } from 'node:fs';
import path from 'node:path';

// electron-builder name -> file in branding/icons/
export const APPX_ASSETS = {
  'StoreLogo.png': 'StoreLogo.scale-100.png',
  'Square44x44Logo.png': 'Square44x44Logo.scale-100.png',
  'Square150x150Logo.png': 'Square150x150Logo.scale-100.png',
  'Wide310x150Logo.png': 'Wide310x150Logo.scale-100.png',
  'SmallTile.png': 'Square71x71Logo.scale-100.png',
  'LargeTile.png': 'Square310x310Logo.scale-100.png',
  'SplashScreen.png': 'SplashScreen.scale-100.png',
};

/** Copies the assets; throws naming every branding file that is missing. */
export function copyAppxAssets(repoRoot) {
  const from = path.join(repoRoot, 'branding', 'icons');
  const to = path.join(repoRoot, 'electron', 'build', 'appx');
  const missing = Object.values(APPX_ASSETS).filter((f) => !existsSync(path.join(from, f)));
  if (missing.length > 0) {
    throw new Error(`Missing branding files in ${from}: ${missing.join(', ')}`);
  }
  mkdirSync(to, { recursive: true });
  for (const [name, source] of Object.entries(APPX_ASSETS)) {
    copyFileSync(path.join(from, source), path.join(to, name));
  }
  return to;
}
