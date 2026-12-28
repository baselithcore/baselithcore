import { c, logo, W, G, code, type, grad, box, layer, dot, rule, smooth, enter, sin } from './ink.mjs';
export function veil(edge = 1050, alpha = 0.94) {
  box(
    0,
    0,
    edge,
    1080,
    grad(0, 0, edge, 0, 'rgba(4,7,10,' + alpha + ')', 'rgba(4,7,10,' + alpha * 0.83 + ')', '#04070a00')
  );
}
export function haze(x, y, r, col, a) {
  const glow = c.createRadialGradient(x, y, 0, x, y, r);
  glow.addColorStop(0, col);
  glow.addColorStop(0.24, col + '65');
  glow.addColorStop(1, col + '00');
  layer(
    () => {
      c.globalCompositeOperation = 'screen';
      box(x - r, y - r, 2 * r, 2 * r, glow);
    },
    0,
    0,
    0,
    1,
    a
  );
}
export function spark(x, y, r = 12, color = G) {
  haze(x, y, r * 6, color, 0.6);
  dot(x, y, r, color);
  dot(x, y, r * 0.54, W);
}
export function caption(t, str, x, y, max = 760, col = W, size = 114) {
  enter(t, 0, () => type(str, x, y, size, col, 550, max), 34, 0.52);
}
export function tag(str, x, y, align = 'left', col = G, px = 40) {
  code(str, x, y, px, col, 1550, align);
}
export function leader(x, y, end, name, sub, t, color = G) {
  const l = end < x ? -1 : 1,
    align = l === -1 ? 'left' : 'right';
  const joint = x + l * 72,
    k = smooth(t, 0, 0.4);
  layer(
    () => {
      rule(x, y, joint, y - 36, color, 2);
      rule(joint, y - 36, end, y - 36, color, 2);
      dot(x, y, 6, color);
      type(name, end, y - 57, 60, W, 560, 550, align);
      code(sub, end, y + 24, 39, color, 590, align);
    },
    0,
    0,
    0,
    1,
    k
  );
}
export function beam(x, y, r, color = G, power = 1) {
  layer(
    () => {
      c.globalCompositeOperation = 'screen';
      const g = grad(-r, 0, r, 0, color + '00', color + '36', W, color + '36', color + '00');
      box(-r, -1, 2 * r, 2, g);
      haze(0, 0, r * 0.17, color, 0.78);
    },
    x,
    y,
    0,
    1,
    power
  );
}
export function top(label) {
  logo(103, 77, 34, G, G, 10, true);
  code(label, 168, 113, 35, '#c7ddd9');
}
export function flow(pts, k, color = G, width = 4) {
  const path = new Path2D();
  path.moveTo(...pts[0]);
  for (let i = 1; i < pts.length; i += 3) path.bezierCurveTo(...pts[i], ...pts[i + 1], ...pts[i + 2]);
  const a = Math.min(pts.length - 4, Math.floor((k * (pts.length - 1)) / 3) * 3),
    u = (k * (pts.length - 1)) / 3 - a / 3;
  const at = (j) =>
    pts[a][j] * (1 - u) ** 3 +
    3 * u * (1 - u) ** 2 * pts[a + 1][j] +
    3 * u * u * (1 - u) * pts[a + 2][j] +
    u ** 3 * pts[a + 3][j];
  c.strokeStyle = color + '77';
  c.lineWidth = width;
  c.stroke(path);
  if (k > 0) spark(at(0), at(1), 10, color);
}

// An orthographic plane for diagrams. Pulses trace the exact same curves as the branches.
export function field(t, red = false) {
  box(0, 0, 1920, 1080, grad(0, 0, 1670, 1080, '#030507', '#081019', '#06090c'));
  haze(1544 + 190 * sin(t), 352, 923, red ? '#c83236' : '#178768', 0.16);
  const x0 = (22 * t) % 70;
  for (let x = x0; x < 1920; x += 70)
    for (let y = 21; y < 1080; y += 70) {
      box(x, y, 2, 2, '#acfff632');
    }
}
export function route(x, y, u, v, k, col = G, size = 3) {
  const path = new Path2D();
  path.moveTo(x, y);
  path.bezierCurveTo(x + (u - x) * 0.54, y, u - (u - x) * 0.54, v, u, v);
  c.strokeStyle = '#4d656c';
  c.lineWidth = size;
  c.stroke(path);
  const px = (s) => x + (u - x) * (3 * (1 - s) ** 2 * s * 0.54 + 3 * (1 - s) * s * s * 0.46 + s ** 3);
  const py = (s) => y + (v - y) * smooth(s, 0, 1);
  if (k > 0) {
    const pts = [];
    for (let j = 0; j <= 60; j++) {
      const s = (j * k) / 60;
      pts.push([px(s), py(s)]);
    }
    c.beginPath();
    for (const p of pts) c.lineTo(...p);
    c.strokeStyle = col;
    c.lineWidth = size + 1;
    c.stroke();
    spark(px(k), py(k), 10, col);
  }
}
