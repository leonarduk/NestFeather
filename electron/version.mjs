import { execFileSync } from 'node:child_process';

/**
 * The installer's version: the nearest `vX.Y.Z` tag at or before HEAD. Tags are
 * used because pyproject.toml's version can lag behind the published releases.
 */
export function tagVersion(repoRoot) {
  const tag = execFileSync(
    'git', ['describe', '--tags', '--abbrev=0', '--match', 'v[0-9]*'],
    { cwd: repoRoot, encoding: 'utf8' },
  ).trim();
  const match = tag.match(/^v(\d+\.\d+\.\d+)$/);
  if (!match) throw new Error(`Expected a vX.Y.Z tag, got ${tag}.`);
  return match[1];
}
