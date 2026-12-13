// Command-line parsing for publish.mjs, kept apart because importing publish.mjs
// runs a publish.
export const USAGE = 'node electron/publish.mjs [--allow-unverified]';

/**
 * Fails closed: an unrecognised argument throws rather than being ignored, so a
 * mistyped flag cannot silently leave the digest check on or off.
 * @param {string[]} argv arguments after the script name
 * @returns {{allowUnverified: boolean}}
 */
export function parseArgs(argv) {
  const unknown = argv.filter((arg) => arg !== '--allow-unverified');
  if (unknown.length) {
    throw new Error(`Unknown argument: ${unknown.join(' ')}. Usage: ${USAGE}`);
  }
  return { allowUnverified: argv.includes('--allow-unverified') };
}
