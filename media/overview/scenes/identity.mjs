import { shoot, project, mint, lin, smooth, ease, sin, cos, tau, orb, light, wire, random } from '../stage/space.mjs';
import { processor, conduit, levels, stations } from '../stage/hardware.mjs';
import {
  c,
  logo,
  K,
  G,
  W,
  R,
  code,
  type,
  grad,
  box,
  layer,
  dot,
  rule,
  enter,
  terminal,
  title,
} from '../stage/ink.mjs';
import { caption, veil, top, beam } from '../stage/optics.mjs';

export function order(t, replay = false) {
  const fail = replay ? t >= 2 && t < 3.5 : t >= 1.25 && t < 2;
  const twice = !replay && t >= 3,
    done = replay && t >= 4.75;
  shoot(conduit, t, { mode: replay ? 'crash' : 'hook' });
  box(0, 0, 1920, 447, grad(0, 0, 0, 447, '#040709fb', '#040709b0', '#04070900'));
  box(0, 735, 1920, 345, grad(0, 735, 0, 1080, '#03060900', '#030609fb', '#030609'));
  const at = replay ? (done ? 4.75 : t >= 3.5 ? 3.5 : fail ? 2 : 0) : twice ? 3 : t >= 2 ? 2 : fail ? 1.25 : 0;
  const headline = replay
    ? done
      ? 'One charge.'
      : fail
        ? 'Process killed.'
        : t >= 3.5
          ? 'Resume from checkpoint.'
          : 'Save each step.'
    : twice
      ? 'Charged twice.'
      : fail
        ? 'Agent crashed.'
        : t >= 2
          ? 'Retrying…'
          : 'One order.';
  const col = fail || twice ? R : done ? G : W;
  top(replay ? 'DURABLE EXECUTION' : 'ORDER A-7');
  caption(t - at + 0.12, headline, 99, 300, 1354, col, 148);
  const price = replay ? t >= 1.25 : t >= 1;
  if (price) {
    code(twice ? '2 × $79.00' : '$79.00', 1814, 283, 77, twice ? R : W, 432, 'right');
  }
  if (fail) beam(1370, 590, 990, R, 1 - lin(t, at, 0.48));
  if (replay && t < 1.17) code('find_order', 109, 880, 57, W);
  else if (!replay && t < 2.64)
    code(
      fail ? 'SIGKILL' : t >= 2 ? 'Restart at step 1' : price ? 'charge_card' : 'find_order',
      109,
      880,
      57,
      fail ? R : W
    );
  else {
    stations.forEach((g, i) => {
      const [x] = project(g),
        bad = (i === 1 && twice) || (i === 2 && fail);
      const label = ['find_order', 'charge_card', 'ship_order'][i];
      const status = bad
        ? twice
          ? 'duplicate'
          : 'interrupted'
        : replay && i < 2 && t > 1.3
          ? t >= 3.5
            ? 'from checkpoint'
            : 'saved'
          : i === 2 && done
            ? 'shipped'
            : '';
      const ax = Math.max(266, Math.min(x, 1648));
      code(label, ax, 862, 52, bad ? R : W, 399, 'center');
      if (status) code(status, ax, 918, 40, bad ? R : G, 390, 'center');
    });
  }
}
export const hook = (t) => order(t);
export function architecture(t, overview = false) {
  if (t < 3.45) {
    shoot(processor, t);
    veil(1070);
    top('ARCHITECTURE');
    const list = [
      ['Plugins', overview ? 'Agents · tools · workflows' : 'Agents · routes · tools'],
      ['Core', overview ? 'API · console · guardrails' : 'Memory · budgets · approvals'],
      ['Your stack', 'PostgreSQL · Redis · Qdrant'],
    ];
    levels.forEach((o, i) => {
      const [x, y] = project(o);
      const yy = [315, 573, 827][i];
      const k = ease(t, i * 0.24, 0.6);
      enter(t, 0.02 + i * 0.24, () => {
        type(list[i][0], 103, yy - 14, 99, W, 540, 705);
        code(list[i][1], 108, yy + 58, 44, G, 680);
      });
      if (t > 0.38 && t < 3.28)
        layer(
          () => {
            const end = x - [262, 278, 318][i];
            rule(688, yy - 39, 815, yy - 39, '#9ccfca', 2);
            rule(815, yy - 39, end, y, '#9ccfca', 2);
            dot(end, y, 6, G);
          },
          0,
          0,
          0,
          1,
          k * smooth(t, 0.38, 0.55) * (1 - smooth(t, 2.87, 0.31))
        );
    });
  } else {
    const u = t - 3.45;
    shoot(conduit, u, { mode: 'guard' });
    top('ORCHESTRATOR');
    caption(u, 'Check every request.', 99, 303, 1670, W, 140);
    box(0, 754, 1920, 326, grad(0, 754, 0, 1060, '#06080b00', '#06080bfc'));
    stations.forEach((g, i) => {
      const [x] = project(g);
      code(
        ['Input guard', 'Plugin handler', 'Output guard'][i],
        x,
        894,
        52,
        u > [0.5, 1.66, 2.85][i] ? G : W,
        474,
        'center'
      );
    });
  }
}
// Bundled optical fibres converge around the wordmark.
function vortex(root) {
  const rng = random(90),
    bands = [];
  for (let i = 0; i < 90; i++) {
    const a = (i / 90) * tau,
      r = 4.4 + rng() * 1.34;
    const pts = Array.from({ length: 44 }, (_, j) => {
      const z = j / 43,
        ang = a + z * 4.4 + sin(z * 4.2) * 0.7;
      const rad = r * (1 + 0.133 * cos(ang * 3 + z * 6));
      return [cos(ang) * rad, sin(ang) * rad, 9 - z * 42];
    });
    const w = wire(root, pts, 0.009 + rng() * 0.012, light(i % 4 ? mint : 0xadc2ec, 0.08 + rng() ** 4 * 1.65));
    const node = orb(root, 0.032, light(mint, 3));
    bands.push({ node, w, a });
  }
  return (t) => {
    for (const { node, w, a } of bands) w.path.getPointAt(1 - ((a + t * 0.39) % 1), node.position);
    return {
      r: 10.2 + ease(t, 0, 1.45) * 9 + t * 0.46,
      az: 0.051 * cos(t * 0.85),
      tilt: 0.04,
      roll: -t * 0.28,
      bloom: 1,
    };
  };
}
export function reveal(t) {
  shoot(vortex, t);
  const k = ease(t, 0.16, 1.4);
  box(0, 0, 1920, 1080, 'rgba(3,5,9,' + 0.55 * k + ')');
  layer(() => logo(-736, -85, 1472, W, G, t + 0.03), 960, 434, 0, 1 + 0.32 * (1 - k));
  beam(960, 558, 940, G, 0.75 * Math.exp(-((t - 1.46) ** 2) * 4));
  enter(t, 1.08, () => code('MULTI-AGENT, PLUGIN-FIRST FRAMEWORK', 960, 635, 49, G, 1492, 'center'));
  enter(t, 1.68, () => type('Open source   /   Self-hosted', 960, 762, 69, W, 500, 1300, 'center'));
}
export function invite(t) {
  shoot(processor, t, {
    mode: 'hero',
    az: 0.87 - 0.12 * t,
    tilt: 0.66 + 0.11 * sin(t * 0.71),
    x: 1440,
    r: 12.4 + ease(t) * 2,
    y: 520,
  });
  veil(1590);
  logo(102, 169, 887, W, G, t + 0.41);
  caption(t - 0.43, 'Try it yourself.', 95, 487, 966, W, 133);
  enter(t, 1.12, () => terminal('$ uv pip install baselith-core', 109, 694, 1000, t - 1.12, G));
  enter(t, 1.9, () => code('github.com/baselithcore/baselithcore', 109, 814, 51, W, 1080));
}
export function poster(readme) {
  shoot(processor, 1.52, { mode: 'architecture', x: 1358, r: 14.6, az: 0.67, tilt: 0.43, y: 526 });
  veil(1170);
  logo(108, 105, 724, W, G);
  title(10, ['One runtime.', 'Many agents.'], 96, 456, 143, [W, G], 916);
  if (readme) {
    dot(162, 805, 54, G);
    layer(() => {
      c.beginPath();
      c.moveTo(149, 782);
      c.lineTo(187, 805);
      c.lineTo(149, 828);
      c.fillStyle = K;
      c.fill();
    });
    type('Watch the overview   /   1:30', 250, 824, 55, W);
  } else code('MULTI-AGENT, PLUGIN-FIRST FRAMEWORK', 108, 811, 44, W, 920);
}

export const recovery = (t) => order(t, true);
