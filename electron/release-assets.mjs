import path from 'node:path';
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { createReadStream } from 'node:fs';

export const REPO = 'leonarduk/NestFeather';

/** Thrown by verifyRelease when assets lack a remote digest; `assets` names them. */
export class UnverifiedAssetsError extends Error {
  constructor(tag, assets) {
    super(
      `${tag}: GitHub gave no sha256 digest for ${assets.join(', ')}, so only name and size were `
      + 'checked and a stale same-size copy would pass.',
    );
    this.name = 'UnverifiedAssetsError';
    this.assets = assets;
  }
}

/**
 * Built-asset record for `file`: its size and sha256 (hex). The file is streamed
 * through the hash, so memory stays bounded however large the installer is.
 * `openStream` is injectable so tests need no files on disk.
 * @returns {Promise<{file: string, size: number, sha256: string}>}
 */
export async function describeFile(file, { openStream = createReadStream } = {}) {
  const hash = createHash('sha256');
  let size = 0;
  for await (const chunk of openStream(file)) {
    size += chunk.length;
    hash.update(chunk);
  }
  return { file, size, sha256: hash.digest('hex') };
}

// GitHub reports `digest` as "sha256:<hex>", or null/absent for assets uploaded
// before it began recording one.
const remoteSha256 = (asset) => /^sha256:([0-9a-f]{64})$/i.exec(asset.digest ?? '')?.[1].toLowerCase();

/**
 * Names of the built files a release lacks, holds at a different size, or holds
 * with different content. `attached` is the `assets` array from
 * `gh release view --json assets`.
 *
 * Content is compared by sha256 only when both sides have one: the built entry
 * needs `sha256` (see describeFile) and the attached asset a `digest`. Where
 * either is missing the check is name and size only, so a same-size stale copy
 * goes undetected there; contentUnverified() lists those files.
 */
export function missingAssets(built, attached) {
  const byName = new Map(attached.map((asset) => [asset.name, asset]));
  return built
    .filter(({ file, size, sha256 }) => {
      const remote = byName.get(path.basename(file));
      if (!remote || remote.size !== size) return true;
      const remoteHash = remoteSha256(remote);
      return Boolean(sha256 && remoteHash && sha256.toLowerCase() !== remoteHash);
    })
    .map(({ file }) => path.basename(file));
}

/**
 * Names of built files that are attached but that missingAssets can only compare
 * by name and size. Absent files are not listed: they are missingAssets' to report.
 */
export function contentUnverified(built, attached) {
  const byName = new Map(attached.map((asset) => [asset.name, asset]));
  return built
    .filter(({ file, sha256 }) => {
      const remote = byName.get(path.basename(file));
      return remote && (!sha256 || !remoteSha256(remote));
    })
    .map(({ file }) => path.basename(file));
}

/**
 * Uploads `files` to the release `tag`, in order. --clobber lets a retry replace
 * what an interrupted run already uploaded. `run` is injectable, as in verifyRelease.
 */
export function uploadAssets(tag, files, run = execFileSync) {
  for (const file of files) {
    run('gh', ['release', 'upload', tag, file, '--clobber', '--repo', REPO], { stdio: 'inherit' });
  }
}

/**
 * Asks GitHub which assets `tag` holds and checks `built` against them, throwing
 * if any are missing, wrong-sized or (where digests exist) different in content.
 * Files GitHub holds no sha256 digest for can only be checked by size, so a stale
 * same-size copy would pass: that throws too, unless `allowUnverified` is set, in
 * which case their names are returned for the caller to report. `run` is
 * injectable so tests need no `gh`; it defaults to execFileSync.
 */
export function verifyRelease(tag, built, run = execFileSync, { allowUnverified = false } = {}) {
  const { assets: attached } = JSON.parse(run(
    'gh', ['release', 'view', tag, '--json', 'assets', '--repo', REPO],
    { encoding: 'utf8' },
  ));
  const incomplete = missingAssets(built, attached);
  if (incomplete.length) {
    throw new Error(`${tag} is missing, or has wrong-sized or different-content copies of: ${incomplete.join(', ')}`);
  }
  const unverified = contentUnverified(built, attached);
  if (unverified.length && !allowUnverified) {
    throw new UnverifiedAssetsError(tag, unverified);
  }
  return unverified;
}
