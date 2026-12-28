// Coordinates are in 1080p output pixels. Text positions refer to the baseline.
export const c = document.querySelector('#film').getContext('2d', { alpha: false, willReadFrequently: true });
c.canvas.width = 1920;
c.canvas.height = 1080;
export const K = '#0a0a0a',
  W = '#f5f6f2',
  G = '#76e5ae',
  R = '#ff785f',
  D = '#006340',
  M = '#a2aba7',
  S = '#555e59';
export const { sin, cos, PI } = Math,
  tau = 2 * PI;
export const mix = (a, b, k) => a + (b - a) * k;
export const lin = (t, a = 0, b = 1) => Math.min(1, Math.max(0, (t - a) / b));
export const ease = (t, a = 0, b = 0.5) => 1 - (1 - lin(t, a, b)) ** 4;
export const smooth = (t, a = 0, b = 0.5) => {
  const u = lin(t, a, b);
  return u * u * (3 - 2 * u);
};
export function layer(draw, x = 0, y = 0, angle = 0, scale = 1, opacity = 1) {
  if (opacity <= 0 || scale <= 0) return;
  c.save();
  c.globalAlpha *= opacity;
  c.translate(x, y);
  c.rotate(angle);
  c.scale(scale, scale);
  draw();
  c.restore();
}
export function enter(t, start, draw, dist = 52, duration = 0.48) {
  const k = ease(t, start, duration);
  layer(draw, 0, dist * (1 - k), 0, 1, lin(t, start, 0.16));
}
export function box(x, y, w, h, color) {
  c.fillStyle = color;
  c.fillRect(x, y, w, h);
}
export const bg = (color) => box(0, 0, 1920, 1080, color);
export function line(pts, color, w = 2, fill = false) {
  c.beginPath();
  for (const [x, y] of pts) c.lineTo(x, y);
  if (fill) {
    c.closePath();
    c.fillStyle = color;
    c.fill();
  } else {
    c.strokeStyle = color;
    c.lineWidth = w;
    c.stroke();
  }
}
export function dot(x, y, r, color) {
  if (r <= 0) return;
  c.beginPath();
  c.arc(x, y, r, 0, tau);
  c.fillStyle = color;
  c.fill();
}
export function circle(x, y, r, color, w = 2, amount = 1, start = -PI / 2) {
  c.beginPath();
  c.arc(x, y, r, start, start + amount * tau);
  c.lineWidth = w;
  c.strokeStyle = color;
  c.stroke();
}
export function grad(x, y, u, v, ...colors) {
  const g = c.createLinearGradient(x, y, u, v);
  colors.forEach((s, i) => g.addColorStop(i / (colors.length - 1), s));
  return g;
}
export function type(str, x, y, px, color = K, weight = 550, max = 1920, align = 'left', mono = false) {
  const tracking = mono ? -0.032 : px >= 96 ? -0.064 : -0.039;
  function size(s) {
    c.font = weight + ' ' + s + 'px ' + (mono ? '"Geist Mono"' : 'Geist');
    c.letterSpacing = s * tracking + 'px';
  }
  size(px);
  const w = c.measureText(str).width;
  if (w > max) size((px * max) / w);
  c.fillStyle = color;
  c.textAlign = align;
  c.fillText(str, x, y);
}
export const code = (str, x, y, px, color = K, max = 1800, align = 'left') =>
  type(str, x, y, px, color, 500, max, align, true);
export function title(t, lines, x, y, px, color, max, at = 0) {
  lines.forEach((str, i) => {
    const start = at + i * 0.074,
      base = y + i * px * 0.965;
    layer(() => {
      c.beginPath();
      c.rect(x - 12, base - px * 0.82, max + 36, px * 1.1);
      c.clip();
      type(
        str,
        x,
        base + (1 - ease(t, start, 0.53)) * px * 1.1,
        px,
        Array.isArray(color) ? color[i] : color,
        570,
        max
      );
    });
  });
}
export function rule(x, y, u, v, color, w = 2) {
  line(
    [
      [x, y],
      [u, v],
    ],
    color,
    w
  );
}
export function dash(x, y, u, v, color, w = 2) {
  c.setLineDash([9, 11]);
  rule(x, y, u, v, color, w);
  c.setLineDash([]);
}
export function arrow(x, y, x2, y2, color, w = 5, r = 15) {
  rule(x, y, x2, y2, color, w);
  layer(
    () =>
      line(
        [
          [-r, -r],
          [0, 0],
          [-r, r],
        ],
        color,
        w
      ),
    x2,
    y2,
    Math.atan2(y2 - y, x2 - x)
  );
}
export function hatch(x, y, w, h, color, spacing = 13, thick = 2) {
  layer(() => {
    c.beginPath();
    c.rect(x, y, w, h);
    c.clip();
    for (let i = 0; i < w + h; i += spacing) rule(x + i, y, x + i - h, y + h, color, thick);
  });
}
export function ticks(x, y, w, n, height, color) {
  for (let i = 0; i <= n; i++)
    box(x + (w * i) / n, y, 2, height * (i % 10 === 0 ? 1 : i % 5 === 0 ? 0.68 : 0.34), color);
}
const svg = new DOMParser().parseFromString(await (await fetch('/logo.svg')).text(), 'image/svg+xml');
const paths = [...svg.querySelectorAll('path')].map((p) => new Path2D(p.getAttribute('d')));
export function logo(x, y, width, color = K, accent = G, t = 10, symbol = false) {
  layer(
    () =>
      paths.forEach((path, i) => {
        if (symbol && i < 13) return;
        const k = ease(t, i > 12 ? (15 - i) * 0.12 : 0.45 + i * 0.033, 0.53);
        layer(
          () => {
            c.fillStyle = i === 12 ? accent : color;
            c.fill(path);
          },
          0,
          (1 - k) * (i > 12 ? -80 : 40),
          0,
          1,
          k
        );
      }),
    x,
    y,
    0,
    width / (symbol ? 94.56 : 1005.65)
  );
}
export function topic(label, dark = true, x = 112, y = 108) {
  const ink = dark ? W : K;
  logo(x, y - 38, 35, dark ? G : K, G, 10, true);
  code(label, x + 62, y, 34, ink);
}
export function check(x, y, color, scale = 1, ok = true) {
  layer(
    () => {
      if (ok)
        line(
          [
            [-21, 0],
            [-6, 15],
            [23, -16],
          ],
          color,
          7
        );
      else {
        rule(-16, -16, 16, 16, color, 7);
        rule(16, -16, -16, 16, color, 7);
      }
    },
    x,
    y,
    0,
    scale
  );
}
export function terminal(str, x, y, w, t, color = G) {
  const s = str.slice(0, Math.floor(str.length * lin(t, 0, 0.65)));
  code(s, x, y, Math.min(64, w / (0.57 * str.length)), color, w);
}
