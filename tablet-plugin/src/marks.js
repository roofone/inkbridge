// The page marks InkBridge looks for, as shapes the tablet can insert: a small letter in a
// circle in the page's bottom-right corner ("c" cleans the page up, "r" restructures it).
// Coordinates are page pixels on a Manta portrait page (1920 x 2560), scaled to the open page.

const PAGE_W = 1920;
const PAGE_H = 2560;
const RADIUS = 56;
const PEN = {penColor: 0, penType: 10, penWidth: 500}; // black fineliner

// Side by side, so a page with both marks still shows two readable letters. Both sit in the
// corner InkBridge removes marks from (right of 60% and below 75% of the page).
const CENTRES = {c: {x: 1780, y: 2430}, r: {x: 1630, y: 2430}};

const arc = (cx, cy, rx, ry, from, to, steps) =>
  Array.from({length: steps + 1}, (_, i) => {
    const a = ((from + ((to - from) * i) / steps) * Math.PI) / 180;
    return {x: cx + rx * Math.cos(a), y: cy + ry * Math.sin(a)};
  });

// Letters as one pen line around (0, 0), y down.
const LETTERS = {
  c: arc(3, 0, 24, 27, -48, -312, 16),
  r: [
    {x: -13, y: -26},
    {x: -13, y: 27},
    {x: -13, y: -6},
    ...arc(5, -6, 18, 19, -165, -40, 8),
  ],
};

// The tablet has no open curve, only polygons, and may join the last point to the first. So
// the line is traced there and back: the joining edge then has no length and the letter
// stays open.
const thereAndBack = line => [...line, ...line.slice(0, -1).reverse()];

const MARKS = Object.keys(LETTERS);

function markShapes(letter, page = {width: PAGE_W, height: PAGE_H}) {
  if (!LETTERS[letter]) {
    throw new Error(`unknown mark "${letter}"`);
  }
  if (!(page.width > 0 && page.height > page.width)) {
    throw new Error('InkBridge only cleans up portrait pages.');
  }
  const sx = page.width / PAGE_W;
  const sy = page.height / PAGE_H;
  const at = ({x, y}) => ({
    x: Math.round((CENTRES[letter].x + x) * sx),
    y: Math.round((CENTRES[letter].y + y) * sy),
  });
  const base = {...PEN, showLassoAfterInsert: false};
  const radius = Math.round(RADIUS * sx);
  return [
    {
      ...base,
      type: 'GEO_circle',
      points: [],
      ellipseCenterPoint: at({x: 0, y: 0}),
      ellipseMajorAxisRadius: radius,
      ellipseMinorAxisRadius: radius,
      ellipseAngle: 0,
    },
    {
      ...base,
      type: 'GEO_polygon',
      points: thereAndBack(LETTERS[letter]).map(at),
      ellipseCenterPoint: null,
      ellipseMajorAxisRadius: 0,
      ellipseMinorAxisRadius: 0,
      ellipseAngle: 0,
    },
  ];
}

module.exports = {MARKS, markShapes};
