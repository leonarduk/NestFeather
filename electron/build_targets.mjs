/** Which electron-builder Windows targets a `build.mjs --target` value means. */
const TARGETS = {
  nsis: ['nsis'],
  appx: ['appx'],
  all: ['nsis', 'appx'],
};

/** `--target <name>` or `--target=<name>` from argv; defaults to nsis. */
export function parseTarget(argv) {
  let value;
  let seen = false;
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--target') { value = argv[i + 1]; seen = true; }
    else if (argv[i].startsWith('--target=')) { value = argv[i].slice('--target='.length); seen = true; }
  }
  if (!seen) return 'nsis';
  if (!Object.hasOwn(TARGETS, value)) {
    throw new Error(`Unknown --target '${value}'; use one of: ${Object.keys(TARGETS).join(', ')}`);
  }
  return value;
}

export function builderTargets(target) {
  return TARGETS[target];
}
