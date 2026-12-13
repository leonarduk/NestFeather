/**
 * The one way a startup step in main.js reports failure: an error dialog,
 * then quit. Shared so the backend, frontend-server and health-check paths
 * cannot drift apart. Takes electron's `dialog` and `app` so it can be tested
 * without Electron.
 */
export function handleStartupFailure({ dialog, app }, message) {
  dialog.showErrorBox('NestFeather failed to start', message);
  app.quit();
}
