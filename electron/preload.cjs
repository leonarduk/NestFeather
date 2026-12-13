// CommonJS on purpose: a sandboxed preload cannot run ESM `import`, and this
// package is "type": "module", so the .cjs extension is required.
const { contextBridge } = require('electron');

const api = { platform: process.platform };

contextBridge.exposeInMainWorld('nestfeather', api);
// Deprecated alias from the app's previous name; kept so an older page or script reading it keeps working.
contextBridge.exposeInMainWorld('nestfeather', api);
