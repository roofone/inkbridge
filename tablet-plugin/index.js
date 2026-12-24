import {AppRegistry, Image} from 'react-native';
import {PluginCommAPI, PluginManager} from 'sn-plugin-lib';
import App, {setMessage} from './App';
import {name as appName} from './app.json';
import {drawMark} from './src/press';

AppRegistry.registerComponent(appName, () => App);
PluginManager.init();

const BUTTONS = {
  100: {letter: 'c', name: 'Clean up', icon: require('./assets/clean.png')},
  101: {letter: 'r', name: 'Restructure', icon: require('./assets/restructure.png')},
  102: {letter: 'u', name: 'Undo clean-up', icon: require('./assets/undo.png')},
  103: {letter: '?', name: "Claude's notes", icon: require('./assets/notes.png')},
};

for (const [id, {name, icon}] of Object.entries(BUTTONS)) {
  PluginManager.registerButton(1, ['NOTE'], {
    id: Number(id),
    name,
    icon: Image.resolveAssetSource(icon).uri,
    showType: 0, // no screen: the mark appears on the page
  }).catch(err => console.error(`InkBridge: "${name}" not registered`, err));
}

let busy = false;

PluginManager.registerButtonListener({
  async onButtonPress(event) {
    const button = BUTTONS[event?.id];
    if (!button || busy) {
      return;
    }
    busy = true;
    try {
      await drawMark(button.letter, {api: PluginCommAPI, manager: PluginManager});
    } catch (err) {
      setMessage(err?.message ?? String(err));
      await PluginManager.showPluginView();
    } finally {
      busy = false;
    }
  },
});
