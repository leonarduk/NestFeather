/**
 * The interpreter build.mjs runs electron/check_*.py with. A bare `python` is
 * not guaranteed: on Windows it is often only the Microsoft Store stub, on
 * Debian/Ubuntu only `python3` exists.
 *
 * `PYTHON` pins one (CI, or a venv that holds pyinstaller); otherwise `py -3`
 * on Windows and `python3` elsewhere.
 */
export function pythonCommand(env = process.env, platform = process.platform) {
  if (env.PYTHON) return { command: env.PYTHON, args: [] };
  if (platform === 'win32') return { command: 'py', args: ['-3'] };
  return { command: 'python3', args: [] };
}
