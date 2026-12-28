import { galaxy } from '../stage/network.mjs';
import { shoot } from '../stage/space.mjs';
import { field, top, veil, spark, haze } from '../stage/optics.mjs';
import {
  c,
  K,
  W,
  G,
  R,
  D,
  M,
  S,
  sin,
  cos,
  PI,
  tau,
  mix,
  lin,
  ease,
  smooth,
  layer,
  enter,
  box,
  bg,
  line,
  circle,
  type,
  code,
  title,
  rule,
  arrow,
  hatch,
  ticks,
  logo,
  topic,
  check,
} from '../stage/ink.mjs';

export function evidence(t) {
  field(t);
  top(t < 2.77 ? 'AUDIT TRAIL' : 'INCIDENT REPORTING');
  if (t < 2.77) {
    const broken = t >= 1.6;
    title(
      t,
      [broken ? 'Edit detected.' : 'Verifying the log.'],
      103,
      334,
      155,
      broken ? R : W,
      1698,
      broken ? 1.6 : 0
    );
    const p = lin(t, 0.25, 1.35);
    for (let i = 0; i < 5; i++) {
      const x = 245 + i * 356,
        red = broken && i === 2,
        col = red ? R : i <= p * 2.02 ? G : M;
      if (i < 4) rule(x + 109, 585, x + 247, 585, i < 2 && p * 2 > i ? G : S, 5);
      circle(x, 585, 109, col, 4);
      code('0' + (i + 1), x, 610, 81, col, 200, 'center');
      if (i === Math.floor(p * 2 + 0.5)) haze(x, 585, 170, col, 0.22);
      if (red) check(x + 78, 511, R, 1.24, false);
    }
    enter(t, 1.57, () => code('broken_at=3', 114, 860, 61, R));
  } else {
    const u = t - 2.77;
    title(u, ['Track reporting deadlines.'], 102, 320, 127, W, 1704);
    const laws = ['DORA', 'NIS2', 'GDPR', 'AI Act'];
    laws.forEach((s, i) => {
      const x = 316 + i * 430,
        at = 0.15 + i * 0.14;
      enter(u, at, () => {
        circle(x, 611, 157, '#333a37', 3);
        for (let j = 0; j < 60; j++) {
          const a = (j * tau) / 60 - PI / 2;
          line(
            [144, j % 5 ? 151 : 157].map((r) => [x + r * cos(a), 611 + r * sin(a)]),
            M,
            2
          );
        }
        circle(x, 611, 171, G, 7, ease(u, at, 0.86));
        type(['4 h', '24 h', '72 h', '15 d'][i], x, 641, 84, W, 550, 238, 'center');
        type(s, x, 868, 56, W, 520, 322, 'center');
      });
    });
  }
}
// Timings of the original service_demo.py trace capture, in milliseconds.
const spans = [
  ['order-agent', 0, 688],
  ['chat', 4, 127],
  ['find_order', 164, 228],
  ['chat', 229, 352],
  ['charge_card', 355, 565],
  ['chat', 565, 688],
];
export function trace(t) {
  field(t);
  top('OPENTELEMETRY   /   PROMETHEUS');
  const now = 688 * lin(t, 0.35, 1.7);
  const x = 613,
    w = 1163;
  type('Run cost', 107, 328, 128, W, 540);
  const count = spans.filter(([name, , to]) => name === 'chat' && now >= to).length;
  type('$' + ((0.0127 * count) / 3).toFixed(4), 1786, 327, 165, G, 540, 776, 'right');
  ticks(x, 413, w, 80, 31, M);
  spans.forEach(([s, a, b], i) => {
    const y = 499 + i * 74;
    code(s, i ? 163 : 110, y, 50, now < a ? M : W);
    const start = x + (w * a) / 688,
      len = (w * (Math.min(now, b) - a)) / 688;
    if (len > 0) {
      box(start, y - 40, len, 42, i === 0 ? W : i % 2 ? G : '#326c52');
      if (i && i % 2 === 0) hatch(start, y - 40, len, 42, G, 11, 3);
    }
  });
  const pointer = x + (w * now) / 688;
  spark(pointer, 408, 11);
  rule(pointer, 403, pointer, 907, W, 3);
  code('0 ms', x, 393, 35, M);
  code('688 ms', x + w, 393, 35, M, 218, 'right');
}
export function promote(t) {
  field(t);
  top('REGRESSION TESTING');
  title(t, ['Turn a run into a test.'], 100, 306, 134, W, 1710);
  enter(t, 0.62, () => code('order-7.yaml', 115, 445, 55, G));
  for (let i = 0; i < 2; i++) {
    const y = 609 + i * 195,
      at = i ? 0.97 : 0.13,
      pass = i === 0;
    enter(t, at, () => {
      rule(115, y - 94, 1806, y - 94, '#adb5b1');
      const show = t >= (pass ? 2 : 2.8);
      ['find_order', 'charge_card', 'ship_order'].forEach((s, j) => {
        const x = 115 + j * 455;
        code(s, x, y + 18, 51, !pass && j === 1 ? M : W, 374);
        if (j < 2) arrow(x + 353, y, x + 407, y, W, 4, 13);
        if (j === 1 && !pass) rule(x, y + 3, x + 321, y + 3, R, 6);
      });
      if (show) {
        const col = pass ? G : R;
        check(1516, y, col, 1.1, pass);
        type(pass ? 'Passed' : 'Failed', 1587, y + 20, 62, col);
      }
    });
  }
}
export function proof(t) {
  shoot(galaxy, t);
  layer(
    () => {
      veil(1132);
      type('23,019', 81, 507, 266, G, 560, 846);
      type('tests', 103, 720, 192, W, 520);
      code('Collected in December 2026', 114, 864, 42, M, 793);
    },
    0,
    27 * (1 - ease(t, 0.62)),
    0,
    1,
    smooth(t, 0.54, 0.56)
  );
}
