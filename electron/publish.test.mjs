import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { Readable } from 'node:stream';
import { describeFile, verifyRelease, uploadAssets, UnverifiedAssetsError, REPO } from './release-assets.mjs';

const sha = (c) => createHash('sha256').update(c).digest('hex');
const files = { 'release/app.exe': 'installer', 'release/app.exe.blockmap': 'map', 'release/latest.yml': 'yml' };
const built = await Promise.all(Object.keys(files).map(
  (f) => describeFile(f, { openStream: () => Readable.from([Buffer.from(files[f])]) }),
));
const asset = (name, content, extra = {}) =>
  ({ name, size: Buffer.byteLength(content), digest: `sha256:${sha(content)}`, ...extra });
const complete = [asset('app.exe', 'installer'), asset('app.exe.blockmap', 'map'), asset('latest.yml', 'yml')];

// A fake `gh` that returns canned `gh release view` JSON. It rejects any call
// that does not name the repo, so every test below pins `--repo` on its gh calls.
function fakeGh(assets) {
  const calls = [];
  const run = (cmd, args, opts) => {
    calls.push({ cmd, args, opts });
    assertRepoArg(cmd, args);
    return JSON.stringify({ assets });
  };
  return { run, calls };
}

function assertRepoArg(cmd, args) {
  assert.equal(cmd, 'gh');
  const at = args.indexOf('--repo');
  assert.notEqual(at, -1, `gh ${args.join(' ')} lacks --repo`);
  assert.equal(args[at + 1], REPO);
}

test('passes when every asset is attached, and asks gh for the right thing', () => {
  const { run, calls } = fakeGh(complete);
  assert.deepEqual(verifyRelease('v1.2.3', built, run), []);
  assert.equal(calls[0].cmd, 'gh');
  assert.deepEqual(calls[0].args, ['release', 'view', 'v1.2.3', '--json', 'assets', '--repo', REPO]);
});

test('fails naming the asset that is missing', () => {
  const { run } = fakeGh(complete.filter((a) => a.name !== 'latest.yml'));
  assert.throws(() => verifyRelease('v1.2.3', built, run), /v1\.2\.3.*: latest\.yml$/);
});

test('fails naming the asset with the wrong size', () => {
  const { run } = fakeGh(complete.map((a) => (a.name === 'app.exe' ? { ...a, size: 1 } : a)));
  assert.throws(() => verifyRelease('v1.2.3', built, run), /: app\.exe$/);
});

test('fails naming the asset with the right size but the wrong hash', () => {
  const stale = complete.map((a) => (a.name === 'app.exe.blockmap' ? asset(a.name, 'MAP!'.slice(0, 3)) : a));
  assert.equal(stale[1].size, built[1].size); // same size, different content
  const { run } = fakeGh(stale);
  assert.throws(() => verifyRelease('v1.2.3', built, run), /: app\.exe\.blockmap$/);
});

const noDigest = complete.map(({ digest, ...a }) => a);
const allNames = ['app.exe', 'app.exe.blockmap', 'latest.yml'];

test('fails closed, naming the assets, when gh gives no digest', () => {
  const { run } = fakeGh(noDigest);
  assert.throws(
    () => verifyRelease('v1.2.3', built, run),
    (err) => err instanceof UnverifiedAssetsError
      && err.assets.join() === allNames.join()
      && allNames.every((n) => err.message.includes(n))
      && !/--allow-unverified/.test(err.message), // a CLI flag: publish.mjs adds that hint
  );
});

test('with allowUnverified, passes but reports the size-only assets', () => {
  const { run } = fakeGh(noDigest);
  assert.deepEqual(verifyRelease('v1.2.3', built, run, { allowUnverified: true }), allNames);
});

test('treats a malformed or non-sha256 digest as absent: size-only, not a mismatch', () => {
  const odd = complete.map((a, i) => ({ ...a, digest: i ? 'md5:abc' : 'sha256:nothex' }));
  const { run } = fakeGh(odd);
  assert.throws(() => verifyRelease('v1.2.3', built, run), /no sha256 digest/);
  assert.deepEqual(verifyRelease('v1.2.3', built, run, { allowUnverified: true }), allNames);
});

test('a missing asset is reported as missing, not as size-only', () => {
  const { run } = fakeGh(noDigest.filter((a) => a.name !== 'latest.yml'));
  assert.throws(() => verifyRelease('v1.2.3', built, run, { allowUnverified: true }), /: latest\.yml$/);
});

test('uploads every file with --clobber and --repo', () => {
  const calls = [];
  uploadAssets('v1.2.3', ['a', 'b', 'c'], (cmd, args) => { assertRepoArg(cmd, args); calls.push(args); });
  assert.deepEqual(calls.map((a) => a.slice(0, 4)), [
    ['release', 'upload', 'v1.2.3', 'a'], ['release', 'upload', 'v1.2.3', 'b'], ['release', 'upload', 'v1.2.3', 'c'],
  ]);
  assert.ok(calls.every((a) => a.includes('--clobber')));
});

test('describeFile hashes a multi-chunk stream without buffering it whole', async () => {
  const chunks = [Buffer.from('ab'), Buffer.from('cde'), Buffer.from('f')];
  const got = await describeFile('x', { openStream: () => Readable.from(chunks) });
  assert.deepEqual(got, { file: 'x', size: 6, sha256: sha('abcdef') });
});
