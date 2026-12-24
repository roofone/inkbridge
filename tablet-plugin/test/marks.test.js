const assert = require('node:assert/strict');
const {test} = require('node:test');
const {MARKS, markShapes} = require('../src/marks');
const {drawMark} = require('../src/press');

const page = {width: 1920, height: 2560};
const ok = {success: true, result: true};

function tablet({size = {success: true, result: page}, insert = () => ok, answer = 2} = {}) {
  const drawn = [];
  const asked = [];
  return {
    drawn,
    asked,
    api: {
      getPageDisplaySize: async () => size,
      insertGeometry: async g => {
        const res = insert(g, asked.length, drawn.length);
        if (res.success) drawn.push(g);
        return res;
      },
    },
    manager: {
      requestPermission: async p => {
        asked.push(p);
        return answer;
      },
    },
  };
}

test('each mark is a letter inside a circle, in the corner InkBridge clears', () => {
  for (const letter of MARKS) {
    const [circle, ...lines] = markShapes(letter, page);
    const {x, y} = circle.ellipseCenterPoint;
    const r = circle.ellipseMajorAxisRadius;
    assert.ok(x - r > 1920 * 0.6 && x + r < 1920);
    assert.ok(y - r > 2560 * 0.75 && y + r < 2560);
    for (const p of lines.flatMap(l => l.points)) {
      assert.ok(Math.hypot(p.x - x, p.y - y) < r - 8);
    }
  }
});

test('the letter ends where it starts, so closing the polygon adds no line', () => {
  for (const letter of MARKS) {
    for (const {points} of markShapes(letter, page).slice(1)) {
      assert.deepEqual(points[0], points.at(-1));
    }
  }
});

test('no two marks overlap', () => {
  const circles = MARKS.map(l => markShapes(l, page)[0]);
  circles.sort((a, b) => a.ellipseCenterPoint.x - b.ellipseCenterPoint.x);
  for (const [i, b] of circles.slice(1).entries()) {
    const a = circles[i];
    assert.ok(
      b.ellipseCenterPoint.x - a.ellipseCenterPoint.x >
        a.ellipseMajorAxisRadius + b.ellipseMajorAxisRadius,
    );
  }
});

test('a landscape page is refused', () => {
  assert.throws(() => markShapes('c', {width: 2560, height: 1920}), /portrait/);
});

test('a tap draws the circle and the letter and asks for nothing', async () => {
  const t = tablet();
  await drawMark('c', t);
  assert.deepEqual(t.drawn.map(g => g.type), ['GEO_circle', 'GEO_polygon']);
  assert.deepEqual(t.asked, []);
});

test('the question mark gets its dot', async () => {
  const t = tablet();
  await drawMark('?', t);
  assert.deepEqual(t.drawn.map(g => g.type), ['GEO_circle', 'GEO_polygon', 'GEO_polygon']);
});

test('write permission is asked for only when the tablet wants it', async () => {
  const denied = {success: false, error: {code: 1501, message: 'no permission'}};
  const t = tablet({insert: (_, asked) => (asked ? ok : denied)});
  await drawMark('r', t);
  assert.equal(t.drawn.length, 2);
  assert.equal(t.asked.length, 1);

  const no = tablet({insert: () => denied, answer: 0});
  await assert.rejects(drawMark('c', no), /no permission \(1501\)/);
  assert.equal(no.drawn.length, 0);
});

test('a half-drawn mark is reported', async () => {
  const t = tablet({
    insert: (_, __, drawn) => (drawn ? {success: false, error: {code: 9, message: 'x'}} : ok),
  });
  await assert.rejects(drawMark('c', t), /Part of the mark/);
});
