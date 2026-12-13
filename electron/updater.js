// Checks this repo's GitHub releases for a newer installer (see README.md,
// "Updates"). The repo is private, so the check borrows the token from the
// user's own `gh` sign-in at runtime; no credential is built into the app.
// Everything Electron-specific is passed in, so this runs under `node --test`.
import { execFile } from 'node:child_process';

export const UPDATE_FEED = Object.freeze({
  provider: 'github',
  owner: 'leonarduk',
  repo: 'nestfeather-advanced',
  private: true,
});

/** The signed-in `gh` token, or null when gh is missing or signed out. */
export function readGhToken(run = execFile) {
  return new Promise((resolve) => {
    run('gh', ['auth', 'token'], { windowsHide: true, timeout: 10_000 }, (error, stdout) => {
      resolve(error ? null : String(stdout).trim() || null);
    });
  });
}

async function confirm(dialog, message, detail, action) {
  const { response } = await dialog.showMessageBox({
    type: 'info',
    title: 'NestFeather update',
    message,
    detail,
    buttons: [action, 'Later'],
    defaultId: 0,
    cancelId: 1,
  });
  return response === 0;
}

/**
 * Offer any newer release: ask before downloading, then ask before restarting.
 * A download that is not installed straight away is installed on the next quit.
 * Returns what happened; never throws, so a failed check cannot stop the app.
 */
export async function checkForUpdates({ autoUpdater, dialog, getToken, beforeInstall, log }) {
  let version = null;
  try {
    const token = await getToken();
    if (!token) {
      log.warn('[update] Skipped: no GitHub token. Run `gh auth login` to receive updates.');
      return 'no-token';
    }
    autoUpdater.setFeedURL({ ...UPDATE_FEED, token });
    autoUpdater.autoDownload = false;
    const result = await autoUpdater.checkForUpdates();
    if (!result?.isUpdateAvailable) return 'up-to-date';

    version = result.updateInfo.version;
    const download = await confirm(
      dialog, `NestFeather ${version} is available.`, 'Download it now?', 'Download',
    );
    if (!download) return 'declined';

    await autoUpdater.downloadUpdate();
    const restart = await confirm(
      dialog,
      `NestFeather ${version} is ready to install.`,
      'Restart now, or it will be installed when you close the app.',
      'Restart',
    );
    if (!restart) return 'on-quit';

    await beforeInstall();
    autoUpdater.quitAndInstall();
    return 'installing';
  } catch (error) {
    log.error(`[update] Failed: ${error.message}`);
    // Only interrupt the user once they have been told about a new version.
    if (version) {
      dialog.showErrorBox('NestFeather update failed', `Could not install ${version}: ${error.message}`);
    }
    return 'failed';
  }
}
