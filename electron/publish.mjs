#!/usr/bin/env node
// Attaches the built installer to its GitHub release, which is what installed
// copies check (see updater.js). Run after the release exists and build.mjs has run,
// from the release's tag:  node electron/publish.mjs [--allow-unverified]
//
// By default publishing fails if GitHub holds no sha256 digest for an attached
// asset, since a stale same-size copy would then pass the check. --allow-unverified
// accepts a name-and-size check for those assets, with a warning.
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { parseArgs } from './publish-args.mjs';
import { tagVersion } from './version.mjs';
import { describeFile, verifyRelease, uploadAssets, UnverifiedAssetsError } from './release-assets.mjs';

const { allowUnverified } = parseArgs(process.argv.slice(2));

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const version = tagVersion(repoRoot);
const tag = `v${version}`;
const installer = `nestfeather-${version}-x64.exe`;
// latest.yml goes last: it is what tells installed copies the others are there.
const assets = [installer, `${installer}.blockmap`, 'latest.yml']
  .map((name) => path.join(repoRoot, 'release', name));

const git = (...args) => execFileSync('git', args, { cwd: repoRoot, encoding: 'utf8' }).trim();

const missing = assets.filter((file) => !existsSync(file));
if (missing.length) {
  throw new Error(`Build first (node electron/build.mjs). Missing:\n${missing.join('\n')}`);
}
if (git('rev-parse', 'HEAD') !== git('rev-list', '-n', '1', tag)) {
  throw new Error(`HEAD is not ${tag}. Check out the tag and rebuild before publishing.`);
}
if (git('status', '--porcelain', '--untracked-files=no')) {
  throw new Error('The checkout has uncommitted changes. Publish from a clean one.');
}

uploadAssets(tag, assets);
// Ask GitHub what the release now holds rather than trusting the uploads.
const built = await Promise.all(assets.map((file) => describeFile(file)));
let sizeOnly;
try {
  sizeOnly = verifyRelease(tag, built, undefined, { allowUnverified });
} catch (err) {
  if (err instanceof UnverifiedAssetsError) err.message += ' Re-run with --allow-unverified to accept that.';
  throw err;
}
if (sizeOnly.length) {
  console.warn(`Checked by name and size only (GitHub gave no sha256 digest): ${sizeOnly.join(', ')}`);
}
console.log(`Published ${installer} to ${tag}.`);
