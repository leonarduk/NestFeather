# NestFeather branding

Original icon: an "N" whose diagonal is a feather (concept C). Colours: #3b2a6b, #f4f1ea, #ffb347.

- `icons/icon.svg`, `icons/icon-simple.svg` - masters (simple = no barbs, used at small sizes)
- `icons/` - MSIX assets (Square44/71/150/310, Wide310x150, StoreLogo, SplashScreen at all scales), `nestfeather.ico`, favicons, PWA and maskable PNGs
- Regenerate: `NODE_PATH=$(npm root -g) node branding/tools/build-icons.cjs branding/icons` (needs playwright), then rebuild the .ico with ImageMagick from the 16-256 px targetsize PNGs.

The Electron build uses these: `node electron/build.mjs --target appx` copies the tile images into `electron/build/appx/`.
