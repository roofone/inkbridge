# InkBridge buttons for Supernote (trial)

A Supernote plugin that adds two buttons to the note toolbar:

- **Clean up** draws a circled **c** in the bottom-right corner of the open page.
- **Restructure** draws a circled **r** there.

They are the same marks you can draw by hand, so InkBridge needs no changes and the button works
offline: the page reaches InkBridge with the tablet's next sync. Drawing them by hand still works.
To take a mark back before syncing, erase it.

Status: Restructure works on a Manta (A5 X2). Clean up uses the same code but hasn't been tried on a
tablet yet.

## Install

Needs Supernote firmware Chauvet 3.31.45 or later (plugins were added there). 3.32.46 fixes several
plugin bugs, so update first.

1. Put `InkBridgeButtons.snplg` in the tablet's `MyStyle` folder.
2. On the tablet: Settings > Apps > Plugins > Add Plugin, and choose it.
3. Open a note. The buttons are in the toolbar's plugin list.

## How it works

`src/marks.js` holds the shapes and `src/press.js` what a tap does. The mark is inserted with
`PluginCommAPI.insertGeometry` (a circle, and the letter as a line traced there and back, since the
tablet offers polygons but no open curves). There is no network access. The plugin declares file
write access because the tablet may require it for drawing on a page, and asks for it only if the
tablet refuses without it.

If a mark can't be drawn, the plugin opens a page with the tablet's reason.

## Build and test

```sh
npm test                    # no install needed
npm ci && npm run build     # build/outputs/InkBridgeButtons.snplg
```

React Native must stay at 0.79.2, the version the tablet runs. Raise `versionName` and `versionCode`
in `PluginConfig.json` for each release, and never change `pluginID`.

`buildPlugin.sh`, `babel.config.js` and `metro.config.js` come from Supernote's
[plugin template](https://www.npmjs.com/package/@supernote-plugin/sn-plugin-template) (MIT license).
