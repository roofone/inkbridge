// What a tap does: draw the mark on the open page. Nothing is sent anywhere; the tablet's own
// sync carries the page to InkBridge, which reads the mark like a handwritten one.

const {markShapes} = require('./marks');

const WRITE = 'plugin.permission.FILE:WRITE';
const NO_WRITE_PERMISSION = 1501;

const reason = res => {
  const {code, message} = res?.error ?? {};
  return `${message ?? 'the tablet gave no reason'}${code == null ? '' : ` (${code})`}`;
};

// api: PluginCommAPI. manager: PluginManager. Throws with a message for the owner.
async function drawMark(letter, {api, manager}) {
  const size = await api.getPageDisplaySize();
  if (!size?.success || !size.result) {
    throw new Error(`Couldn't read the page size: ${reason(size)}`);
  }
  const shapes = markShapes(letter, size.result);
  for (const [n, shape] of shapes.entries()) {
    let res = await api.insertGeometry(shape);
    if (!res?.success && res?.error?.code === NO_WRITE_PERMISSION) {
      const answer = await manager.requestPermission(WRITE);
      if (answer > 0) {
        res = await api.insertGeometry(shape);
      }
    }
    if (!res?.success || res.result === false) {
      const half = n > 0 ? ' Part of the mark is on the page: erase it and try again.' : '';
      throw new Error(`Couldn't draw the mark: ${reason(res)}.${half}`);
    }
  }
}

module.exports = {drawMark};
