#!/usr/bin/env node
/**
 * Orchestrates the desktop build: frontend -> backend exe -> electron-builder.
 * Run from the repo root (`node electron/build.mjs [--target nsis|appx|all]`,
 * or `npm run --prefix electron build`). `nsis` (default) is the direct
 * installer; `appx` is the MSIX-compatible package for the Microsoft Store.
 *
 * The relative asset base path Electron needs is passed as a vite CLI flag
 * rather than set in vite.config.ts, which the web build also uses.
 */
import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { tagVersion } from './version.mjs';
import { pythonCommand } from './python_command.mjs';
import { copyAppxAssets } from './appx_assets.mjs';
import { builderTargets, parseTarget } from './build_targets.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..');
const frontendDir = path.join(repoRoot, 'frontend');
// The installer's version is what updater.js compares with the latest release.
const version = tagVersion(repoRoot);
const target = parseTarget(process.argv.slice(2));

// `PYTHON=<interpreter>` pins the one that has pyinstaller installed; see
// python_command.mjs for the default.
function runPython(script, cwd) {
  const { command, args } = pythonCommand();
  run(command, [...args, script], cwd);
}

function run(command, args, cwd) {
  console.log(`[build] ${command} ${args.join(' ')} (cwd: ${cwd})`);
  const result = spawnSync(command, args, { cwd, stdio: 'inherit', shell: process.platform === 'win32' });
  if (result.error?.code === 'ENOENT') {
    console.error(`[build] Command not found: ${command}`);
    process.exit(1);
  }
  if (result.status !== 0) {
    console.error(`[build] Command failed: ${command} ${args.join(' ')}`);
    process.exit(result.status ?? 1);
  }
}

run('npx', ['tsc', '-b'], frontendDir);
run('npx', ['vite', 'build', '--base', './'], frontendDir);
// Catches an allowlist drift (a boto3 call added to backend/ without
// updating electron/boto_services.py) before the several-minute
// pyinstaller/electron-builder steps below, rather than as an obscure
// runtime UnknownServiceError in the frozen exe (nestfeather-advanced#71).
runPython('electron/check_boto_services.py', repoRoot);
run('pyinstaller', ['backend.spec'], repoRoot);
// Fails fast on a broken backend exe before spending time on
// packaging (nestfeather-advanced#71).
run('node', ['electron/smoke_test.mjs'], repoRoot);
// Fails the build if a backend module is missing from the exe or the build
// directory holds bot runs, logs or caches, before electron-builder copies
// it into the installer (nestfeather-advanced#878).
runPython('electron/check_bundle.py', repoRoot);
if (builderTargets(target).includes('appx')) {
  console.log(`[build] AppX assets -> ${copyAppxAssets(repoRoot)}`);
}
run('npx', [
  'electron-builder', '--win', ...builderTargets(target), '--config', 'electron-builder.yml',
  `-c.extraMetadata.version=${version}`, '--publish', 'never',
], __dirname);
