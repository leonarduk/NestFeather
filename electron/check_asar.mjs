// Packaging smoke test: asserts the built app.asar actually contains what
// main.js loads. Run after electron-builder:
//   node check_asar.mjs [path/to/app.asar]
// Default path is the win-unpacked output of electron-builder.yml.
import asar from '@electron/asar';
import { readFileSync, existsSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));

/**
 * Paths (posix, no leading slash) listed inside an asar. Uses @electron/asar's
 * JS API in-process: no subprocess, so no shell and no path quoting issues on
 * Windows. `asarLib` is injectable for tests.
 */
export function listAsar(asarPath, asarLib = asar) {
  return new Set(
    asarLib
      // isPack: false = list the archive's own paths (as `asar list` does), not
      // the pack-time unpack markers. Verified against a real asar in the tests.
      .listPackage(asarPath, { isPack: false })
      .map((l) => l.trim().replace(/\\/g, '/').replace(/^\//, ''))
      .filter(Boolean),
  );
}

/** Preload file names from `path.join(__dirname, '<name>')` in `preload:` lines. */
export function preloadPaths(mainSource) {
  return [...mainSource.matchAll(/preload:\s*path\.join\(__dirname,\s*'([^']+)'\)/g)].map((m) => m[1]);
}

/** Relative ('./x.js') imports of main.js, which must also be in the asar. */
export function relativeImports(mainSource) {
  return [...mainSource.matchAll(/^import[^;]*?from\s+'(\.\/[^']+)'/gms)].map((m) => m[1].slice(2));
}

/**
 * main.js plus every local module it reaches, transitively. `readSource(name)`
 * returns a module's source, or undefined if it is not in the source tree.
 */
export function localModules(mainSource, readSource) {
  const seen = new Set(['main.js']);
  const queue = [mainSource];
  while (queue.length) {
    for (const f of relativeImports(queue.pop())) {
      if (seen.has(f)) continue;
      seen.add(f);
      const src = readSource(f);
      if (src !== undefined) queue.push(src);
    }
  }
  return seen;
}

/** Returns a list of human-readable problems; empty means pass. */
export function check(entries, mainSource, readSource = () => undefined) {
  const problems = [];
  const preloads = preloadPaths(mainSource);
  if (preloads.length === 0) problems.push("main.js has no `preload: path.join(__dirname, '...')` to check");
  for (const p of preloads) {
    if (!entries.has(p)) problems.push(`preload '${p}' referenced by main.js is not inside app.asar`);
  }
  if (!entries.has('preload.cjs')) problems.push('preload.cjs is not inside app.asar');
  for (const f of localModules(mainSource, readSource)) {
    if (!entries.has(f)) problems.push(`'${f}' (main.js or a module it imports) is not inside app.asar`);
  }
  return problems;
}

const readLocal = (f) => {
  const p = path.join(here, f);
  return existsSync(p) ? readFileSync(p, 'utf8') : undefined;
};

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const asar = path.resolve(process.argv[2] ?? path.join(here, '../release/win-unpacked/resources/app.asar'));
  if (!existsSync(asar)) {
    console.error(`app.asar not found at ${asar}`);
    process.exit(1);
  }
  const problems = check(listAsar(asar), readFileSync(path.join(here, 'main.js'), 'utf8'), readLocal);
  if (problems.length) {
    console.error(`Packaging check failed for ${asar}:\n- ${problems.join('\n- ')}`);
    process.exit(1);
  }
  console.log(`OK: ${asar} contains main.js, its imports and the preload.`);
}
