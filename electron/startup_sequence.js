import { handleStartupFailure as defaultHandleStartupFailure } from './startup_failure.js';

/**
 * main.js's startup sequence, with its collaborators injected so the failure
 * wiring can be tested without Electron. Order: custom-data-root read ->
 * startBackend -> startFrontendServer -> waitForBackendHealthy -> createWindow
 * -> checkForUpdates. Any failure goes through handleStartupFailure and stops
 * the sequence (the caller's `before-quit` handler stops the backend), except
 * checkForUpdates: the app works without updates, so an updater failure is
 * logged and startup still succeeds.
 *
 * Resolves true if startup completed, false if it failed and was reported.
 */
export async function runStartup({
  app,
  dialog,
  readCustomDataRoot,
  startBackend,
  startFrontendServer,
  waitForBackendHealthy,
  createWindow,
  checkForUpdates,
  isPackaged,
  healthTimeoutMs,
  handleStartupFailure = defaultHandleStartupFailure,
  log = console,
}) {
  const fail = (message) => handleStartupFailure({ dialog, app }, message);

  let customDataRoot;
  try {
    customDataRoot = readCustomDataRoot(app.getPath('userData'));
  } catch (error) {
    fail(error.message);
    return false;
  }

  try {
    startBackend(customDataRoot);
  } catch (error) {
    // e.g. the user-data folder is not writable, so the seed copy or
    // backendStatePaths()'s folders could not be created.
    fail(`Could not start the local backend: ${error.message}`);
    return false;
  }

  try {
    await startFrontendServer();
  } catch (error) {
    // e.g. the frontend port is already in use. The backend is already
    // running; before-quit stops it.
    fail(`Could not start the local web server: ${error.message}`);
    return false;
  }

  try {
    await waitForBackendHealthy(healthTimeoutMs);
  } catch (error) {
    log.error('[electron] Backend did not become healthy in time:', error);
    // Surface this instead of silently opening a window against a backend
    // that never came up -- the user would otherwise see a blank or
    // endlessly-loading dashboard with no indication of what's wrong.
    fail(
      'The local backend did not respond in time. Check the console/log ' +
        'output for details, then restart NestFeather.',
    );
    return false;
  }

  try {
    createWindow();
  } catch (error) {
    // e.g. a bad preload path. Without a window the app is unusable, so this
    // is fatal like the steps above.
    log.error('[electron] Could not create the main window:', error);
    fail(`Could not open the NestFeather window: ${error?.message ?? error}`);
    return false;
  }

  // Unpackaged runs have no installed version to replace.
  if (isPackaged) {
    // Deliberately not awaited (it can wait on a user dialog) and deliberately
    // non-fatal: updates are best-effort. Handles a sync throw and a rejection.
    Promise.resolve()
      .then(checkForUpdates)
      .catch((error) => log.error('[electron] Update check failed:', error));
  }
  return true;
}
