// The README cut. A-7 stays the example throughout. See overview_demo.py.
import {
  W,
  G,
  R,
  M,
  code,
  type,
  title,
  check,
  enter,
  rule,
  box,
  dot,
  terminal,
  lin,
  smooth,
  ease,
  sin,
} from '../stage/ink.mjs';
import { top, veil, field, route, spark, beam } from '../stage/optics.mjs';
import { shoot, group, cube, badge, graphite, black, titanium, lit, light, ice } from '../stage/space.mjs';
import { processor } from '../stage/hardware.mjs';
import { approvalKey, neuron } from '../stage/network.mjs';
import { bidders, watchdog, switches } from './release.mjs';
import { architecture } from './identity.mjs';
import { storage } from './state.mjs';
import { budget } from './run.mjs';
const steel = '#b2c9e6';
const status = (s) => code(s, 1811, 113, 36, M, 552, 'right');
const center = (s, x, y, px, col = W, width = 500) => type(s, x, y, px, col, 550, width, 'center');

export function stack(t) {
  architecture(t * 0.85, true);
}
export function extensions(t) {
  const changed = t >= 2.35;
  const u = t - 2.35;
  // Reverse the travel of the add-on after its failing health check.
  const h = changed ? 4.7 + Math.min(u, 1.42) * 0.94 - 1.6 * smooth(u, 1.45, 0.65) : t;
  shoot(processor, h, { mode: 'plugin', x: 1427, y: 504 });
  veil(1240);
  if (!changed) {
    top('PLUGIN SYSTEM');
    title(t, ['Your plugin,', 'your license.'], 100, 351, 133, [W, G], 934);
    code('Agents · API routes · tools', 112, 664, 52, W, 851);
    code('Skills · web UI · graph types', 112, 756, 52, W, 851);
  } else {
    top('SIGNED PLUGIN UPDATE   /   OPT-IN');
    const rolled = u > 1.47;
    title(u, ['Health check', 'failed.'], 100, 341, 127, [W, R], 917);
    enter(u, 0.37, () => code('refund_desk', 110, 622, 54, W));
    enter(u, 1.36, () => {
      check(151, 788, G, 1.3);
      type('Rolled back', 218, 824, 101, G, 545, 728);
    });
    if (!rolled) beam(1410, 277 + 420 * lin(u, 0, 1.4), 565, R, 0.89);
  }
}
export function checklist(t) {
  const n = t >= 2.8 ? 4 : t >= 1.55 ? 2 : 3;
  shoot(switches, t * 2.33, { n });
  top('SKILL EVOLUTION   /   LOAD ON DEMAND');
  status('EXPERIMENTAL GATE');
  title(t, ['Refund checks'], 100, 300, 98, W, 706);
  code('SKILL.md', 110, 418, 63, steel);
  const col = n === 3 ? W : n === 4 ? G : R;
  type(n + '/4', 90, 663, 227, col, 540, 560);
  type(n === 3 ? 'Baseline' : n === 2 ? 'Rejected' : 'Published', 108, 824, 101, col, 540, 654);
  ['Find order', 'Check amount', 'Ask for approval', 'Record refund'].forEach((v, i) => {
    const y = 281 + i * 181;
    enter(t, 0.08 + i * 0.1, () => {
      type(v, 1180, y, 62, i < n ? W : M, 510, 435, 'right');
      check(1249, y - 20, i < n ? G : n === 2 ? R : M, 0.88, i < n);
    });
  });
}
export function dispatch(t) {
  const auction = t >= 2.16;
  const u = auction ? t - 2.16 : t;
  shoot(bidders, auction ? 1.65 + u * 1.68 : 0.64 + u * 0.44);
  top(auction ? 'SWARM   /   TASK AUCTION' : 'CREWS   /   A-7');
  if (auction) status('EXPERIMENTAL');
  const win = auction && u > 1.58;
  center(
    !auction ? 'Three agents in parallel.' : win ? 'Courier wins the task.' : 'Who ships A-7?',
    960,
    249,
    110,
    W,
    1704
  );
  ['Clerk', 'Courier', 'Support'].forEach((s, i) => {
    const x = [439, 960, 1481][i],
      color = win ? (i === 1 ? G : M) : W;
    center(s, x, auction ? 777 : 808, 76, color);
    if (auction)
      enter(u, 0.04 + i * 0.139, () => code(['0.58', '0.94', '0.51'][i], x, 868, 59, color, 236, 'center'));
  });
  if (!auction) {
    code('Sequential    /    Parallel    /    Manager-led', 960, 911, 48, steel, 1470, 'center');
  }
}

// Each parcel travels the same distance. The transit times are inputs to the demo.
function lanes(root) {
  const blue = light(ice, 1.14);
  const parcels = [-1.52, 1.52].map((z, i) => {
    const deck = group(root, 0, 0, z);
    cube(deck, 0, -0.52, 0, 10.64, 0.42, 1.79, graphite, 0.14);
    for (const s of [-1, 1]) cube(deck, 0, -0.27, s * 0.78, 10.38, 0.05, 0.05, i ? lit : blue);
    for (let n = 0; n < 40; n++) cube(deck, (n - 19.5) * 0.255, -0.27, 0, 0.18, 0.13, 1.36, titanium, 0.052);
    const crate = group(deck);
    cube(crate, 0, 0.44, 0, 1.24, 1.23, 1.24, black, 0.086);
    cube(crate, 0, 0.47, 0, 1.262, 0.12, 1.262, i ? lit : blue, 0.023);
    badge(crate, 1.06, 0.64, i ? lit : blue);
    return crate;
  });
  return (u) => {
    parcels.forEach((g, i) => {
      g.position.x = -4.5 + 9 * smooth(u, 0.06, i ? 0.76 : 2.28);
    });
    return { r: 19.2, az: 0.23 - 0.102 * u, tilt: 0.89 + 0.1 * sin(u), x: 1144, y: 587, bloom: 0.43 };
  };
}
export function forecast(t) {
  if (t < 2.74) {
    shoot(neuron, t, { x: 1368, r: 14.6 - 1.9 * smooth(t, 2, 0.75) });
    veil(1022);
    top('ORCHESTRATION');
    type('20+', 83, 438, 296, G, 550, 810);
    type('agentic patterns', 101, 580, 105, W, 538, 875);
    ['Planning', 'Reflection', 'Tree of Thoughts', 'World model'].forEach((s, i) => {
      enter(t, 0.08 + i * 0.1, () =>
        code(s, 111 + (i % 2) * 483, 728 + Math.floor(i / 2) * 93, 49, i === 3 ? G : W, 448)
      );
    });
  } else {
    const u = t - 2.74;
    shoot(lanes, u);
    top('WORLD MODEL   /   SIMULATION');
    status('BETA');
    title(u, ['A-7 is due tomorrow.'], 100, 285, 123, W, 1706);
    ['Standard', 'Express'].forEach((v, i) => {
      const y = 481 + i * 256;
      type(v, 106, y, 77, i ? G : W, 550, 369);
      code(i ? '1 day' : '3 days', 110, y + 87, 56, i ? G : steel, 337);
    });
  }
}
export function stall(t) {
  shoot(watchdog, 2 * t);
  veil(1000);
  top('VERIFIER LOOP   /   STALL GUARD');
  status('EXPERIMENTAL');
  const halt = t >= 2.21;
  title(
    t,
    halt ? ['Loop stopped.', 'Review needed.'] : ['Deliver by', 'tomorrow.'],
    101,
    330,
    119,
    halt ? [R, W] : [W, G],
    823,
    halt ? 2.2 : 0
  );
  for (let i = 0; i < 3; i++)
    enter(t, 0.24 + i * 0.67, () => {
      const y = 595 + i * 120;
      check(131, y - 22, R, 1, false);
      code('0' + (i + 1), 195, y, 49, M);
      type('Standard · late', 311, y, 69, W, 540, 520);
    });
  if (halt) check(1379, 536, R, 4.5, false);
  else center(String(Math.min(3, 1 + Math.floor(t / 0.7))), 1379, 597, 181);
}
export function isolation(t) {
  storage(t, true);
}

export function spend(t) {
  if (t >= 2.41) {
    budget(t - 2.41);
    return;
  }
  field(t);
  top('MODEL ROUTING');
  title(t, ['Route by task.'], 101, 310, 134, W, 1552);
  const tasks = [
    ['Classify', 'claude-haiku-4-5'],
    ['Plan', 'claude-opus-5'],
  ];
  tasks.forEach(([label, model], i) => {
    const y = 504 + i * 294;
    const u = t - 0.09 - 0.46 * i;
    route(137, 637, 438, y, smooth(u, 0, 0.49));
    enter(u, 0, () => type(label, 503, y + 24, 88, W, 552, 379));
    enter(u, 0.24, () => code(model, 1030, y + 23, 77, G, 777));
  });
}
export function steer(t) {
  const deciding = t >= 2.15,
    ok = t >= 3.55;
  shoot(approvalKey, Math.max(0, t - 0.55));
  veil(1318);
  if (!deciding) {
    top('RUN MESSAGES   /   1.10.0');
    title(t, ['Change a live', 'request.'], 98, 315, 129, W, 940);
    code('Replace it.', 115, 625, 70, M);
    rule(108, 602, 108 + 439 * ease(t, 0.29, 0.34), 602, R, 4);
    terminal('Refund it instead.', 113, 786, 871, t - 0.44);
  } else {
    top('HUMAN APPROVAL');
    title(t, [ok ? 'Refund approved.' : 'Approve refund?'], 100, 351, 118, ok ? G : W, 938, ok ? 3.5 : 2.13);
    code('refund_payment', 108, 510, 58, W);
    code('A-7     $79.00', 108, 607, 63, G);
    code('Approve? [y/N] ' + (ok ? 'y' : ''), 108, 789, 69, W);
    if (!ok && t % 0.62 < 0.37) box(682, 739, 32, 55, G);
  }
}
export function monitor(t) {
  field(t);
  top('OPENTELEMETRY   /   PROMETHEUS');
  type('Run cost', 102, 288, 112, W, 540);
  type('$0.0127', 95, 482, 158, G, 557, 738);
  [
    ['find_order', 164, 228],
    ['charge_card', 355, 565],
  ].forEach(([s, a, b], i) => {
    const y = 651 + i * 143;
    code(s, 105, y, 48, W);
    box(453, y - 32, 402, 30, '#20343b');
    box(453 + (402 * a) / 688, y - 32, ((402 * (b - a)) / 688) * ease(t, 0.26 + i * 0.46, 0.43), 30, G);
  });
  rule(936, 182, 936, 885, '#3a5055');
  const bad = t >= 2.86;
  enter(t, 0.78, () => {
    type('Online evaluation', 1010, 287, 100, W, 542, 797);
    code('Rolling score · demo', 1016, 393, 47, M);
    const end = 1765,
      y = 646;
    const samples = [
      [1050, 493],
      [1280, 493],
      [1510, 493],
      [end, 745],
    ];
    for (let i = 0; i < 3; i++) {
      const [x0, y0] = samples[i],
        [x1, y1] = samples[i + 1],
        k = smooth(t, 1.08 + i * 0.6, 0.56);
      rule(x0, y0, x0 + (x1 - x0) * k, y0 + (y1 - y0) * k, i === 2 ? R : G, 7);
      if (k > 0) dot(x0, y0, 12, G);
      if (i === 2 && k > 0) spark(x0 + (x1 - x0) * k, y0 + (y1 - y0) * k, 12, R);
    }
    rule(1021, y, end, y, '#729399', 2);
    code('Floor 0.80', 1020, y - 18, 44, steel);
    if (bad) type('0.67   Degraded', 1010, 864, 82, R, 552, 775);
  });
}
