import {
  T,
  lin,
  smooth,
  ease,
  mix,
  PI,
  sin,
  cos,
  tau,
  mint,
  ice,
  red,
  metal,
  light,
  graphite,
  titanium,
  black,
  lit,
  dim,
  white,
  group,
  cube,
  halo,
  orb,
  badge,
  batch,
  random,
} from './space.mjs';
const alloy = metal(0x46525c, 0.21),
  ceramic = metal(0x121921, 0.33, 0.31);
const unit = new T.BoxGeometry();
// Contacts, routing and plated leads on the carrier board.
export function pcb(root, y = -2.4) {
  const p = group(root, 0, y, 0),
    rng = random(67);
  cube(p, 0, -0.16, 0, 50, 0.29, 50, black);
  batch(p, unit, ceramic, 1800, (o, i) => {
    const x = (i % 45) - 22,
      z = Math.floor(i / 45) - 20;
    const h = 0.025 + rng() ** 14 * 0.25;
    o.position.set(x, h * 0.5, z);
    o.scale.set(0.98, h, 0.98);
    if (Math.abs(x) < 4 && Math.abs(z) < 4) o.scale.y = 0.01;
  });
  for (let j = 0; j < 4; j++) {
    const g = group(p);
    g.rotation.y = (j * PI) / 2;
    batch(g, unit, alloy, 100, (o, i) => {
      const x = (i % 50) - 25;
      o.position.set(x * 0.129, 0.085, 6.6 + Math.floor(i / 50) * 9);
      o.scale.set(0.045, 0.03, 8.5);
    });
    batch(g, unit, dim, 39, (o, i) => {
      o.position.set((rng() - 0.5) * 8, 0.105, 4 + rng() * 9);
      o.scale.set(0.02, 0.015, 0.4 + rng() * 2);
    });
  }
  return p;
}
export function ic(p, y, w, material = graphite, signal = lit) {
  const g = group(p, 0, y, 0);
  cube(g, 0, 0, 0, w, 0.37, w, material, 0.09);
  cube(g, 0, -0.19, 0, w - 0.11, 0.06, w - 0.11, signal, 0.028);
  cube(g, 0, -0.31, 0, w - 0.05, 0.17, w - 0.05, black, 0.05);
  cube(g, 0, 0.175, 0, w - 0.36, 0.048, w - 0.36, ceramic, 0.022);
  for (let i = 0; i < 4; i++) {
    const h = group(g);
    h.rotation.y = (PI / 2) * i;
    const n = Math.floor(w * 7.5);
    batch(h, unit, titanium, n, (o, j) => {
      o.position.set((j - (n - 1) / 2) * 0.116, -0.27, w * 0.5 + 0.036);
      o.scale.set(0.058, 0.125, 0.25);
    });
    cube(h, 0, 0.202, w * 0.5 - 0.24, w - 0.5, 0.013, 0.012, titanium);
    for (const side of [-1, 1]) cube(h, side * (w * 0.5 - 0.52), 0.207, w * 0.5 - 0.34, 0.31, 0.014, 0.042, signal);
  }
  return g;
}
export const levels = [],
  stations = [];
export function processor(root) {
  const board = pcb(root, -2.63);
  const base = ic(root, -2, 5.6, graphite, dim);
  const core = ic(root, 0, 5, alloy, lit);
  const cap = ic(root, 2, 4.4, black, dim);
  badge(cap, 0.21, 2.52, light(0x66ffbe, 1.08));
  levels.push(cap, core, base);
  const tracks = [];
  for (let i = 0; i < 4; i++) {
    const side = group(core);
    side.rotation.y = (i * PI) / 2;
    for (let j = -6; j <= 6; j++) {
      const x = j * 0.215;
      cube(side, x, 0.205, 1.81, 0.026, 0.015, 0.78, j % 3 === 0 ? lit : titanium);
    }
    const pin = group(root);
    pin.rotation.y = (PI / 2) * i;
    batch(pin, unit, alloy, 23, (o, j) => {
      o.position.set((j - 11) * 0.158, 0, 1.92);
      o.scale.set(0.042, 1, 0.042);
    });
    tracks.push(pin);
  }
  const slots = [];
  for (let j = -1; j <= 1; j++)
    for (let i = -1; i <= 1; i++) {
      const o = cube(core, i * 0.887, 0.26, j * 0.887, 0.766, 0.145, 0.766, i || j ? graphite : lit, 0.055);
      slots.push(o);
    }
  const lines = [];
  for (let i = 0; i < 4; i++) {
    const p = group(board);
    p.rotation.y = (i * PI) / 2;
    for (let j = -3; j <= 3; j++) {
      const x = j * 0.39;
      lines.push(cube(p, x, 0.15, 4, 0.034, 0.028, 2, j ? lit : white));
    }
  }
  return (t, { mode = 'architecture' }) => {
    const plugin = mode === 'plugin',
      hero = mode === 'hero';
    const unfold = hero
      ? 0
      : plugin
        ? 0.29 + 0.33 * (1 - smooth(t, 0, 0.87)) + 0.33 * smooth(t, 4.87, 0.63)
        : smooth(t, 0.03, 1.06) * (1 - smooth(t, 2.95, 0.58));
    const drift = sin(t * 1.6) * 0.06;
    const gap = 0.67 + unfold * 1.45;
    core.position.y = -1.98 + gap;
    cap.position.y = -1.98 + gap * 2 + drift * unfold;
    cap.rotation.y = (1 - ease(t, 0, 1.1)) * (plugin ? 1.57 : 0.8) + 0.16 * smooth(t, 5.35, 0.86) * (plugin ? 1 : 0);
    tracks.forEach((p) => {
      p.scale.y = gap * 2;
      p.position.y = core.position.y;
    });
    slots.forEach((v, i) => {
      v.position.y = 0.26 + 0.43 * unfold * (0.5 + 0.5 * sin(t * 4 + i));
    });
    lines.forEach((v, i) => (v.position.z = 3.4 + ((i * 5.7 + t * 4) % 11)));
    const focus = plugin ? -0.84 : hero ? -0.88 : -1.17 + 1.23 * unfold;
    board.visible = true;
    const hit = plugin && t >= 5.45 && t < 6.78;
    return {
      az: plugin ? 0.62 + 0.58 * sin(0.86 * t) : 0.92 - 0.18 * t + 0.12 * sin(t),
      tilt: hero ? 0.64 : plugin ? 0.67 + 0.21 * sin(t * 1.5) : 0.82 - 0.49 * unfold,
      r: hero
        ? 12.4
        : plugin
          ? 14.8 + 0.88 * sin(t) - 2.4 * (1 - ease(t))
          : mix(8.7, 15.2, ease(t, 0, 1.2)) - 5 * smooth(t, 2.9, 0.65),
      aim: [0, focus, 0],
      x: 1340,
      y: 534,
      source: [1, cap.position.y + 2, 1.7],
      intensity: hit ? 50 : 9,
      tint: hit ? red : mint,
      roll: 0.04 * sin(t),
    };
  };
}
// The same three physical gates appear in the opening, the guarded request and recovery.
export function conduit(root) {
  pcb(root, -1.62);
  const tunnel = group(root);
  const gates = [],
    sparks = [];
  const fail = light(red, 2.9);
  for (let i = 0; i < 3; i++) {
    const g = group(tunnel, (i - 1) * 5.5, 0, 0);
    g.rotation.z = PI / 2;
    const a = light(mint),
      h = group(g);
    for (let j = 0; j < 3; j++) {
      halo(g, (j - 1) * 0.29, 1.53, 0.125, graphite);
      halo(g, (j - 1) * 0.29, 1.401, 0.027, j === 1 ? white : a);
    }
    halo(g, 0.425, 1.546, 0.026, a);
    halo(g, -0.425, 1.546, 0.026, a);
    batch(h, unit, titanium, 56, (o, j) => {
      const angle = (j / 56) * tau;
      o.position.set(1.69 * cos(angle), 0, 1.69 * sin(angle));
      o.rotation.y = -angle;
      o.scale.set(j % 7 ? 0.15 : 0.31, j % 7 ? 0.68 : 0.96, 0.129);
    });
    for (let j = 0; j < 4; j++) halo(h, j % 2 ? 0.46 : -0.46, 1.8, 0.038, a, 1.08).rotation.z = (j * PI) / 2;
    gates.push({ g, h, a });
    stations.push(g);
  }
  for (let i = -12; i <= 12; i++) {
    const z = i * 0.088;
    cube(tunnel, 0, -1.36, z, 50, 0.02, 0.018, i % 5 ? alloy : dim);
  }
  const tracks = [];
  for (let j = 0; j < 24; j++) {
    const a = (j / 24) * tau;
    const m = light(mint, 0.41);
    const o = cube(tunnel, 0, cos(a) * 0.32, sin(a) * 0.32, 1, 0.012, 0.014, m);
    tracks.push(o);
  }
  const pulse = orb(tunnel, 0.24, white),
    tail = cube(tunnel, 0, 0, 0, 1, 0.061, 0.061, lit);
  const rng = random(12);
  for (let j = 0; j < 185; j++)
    sparks.push({
      o: cube(tunnel, 0, 0, 0, 0.045, 0.045, 0.045, fail),
      dir: new T.Vector3((rng() - 0.275) * 7, (rng() - 0.45) * 9, (rng() - 0.5) * 10),
    });
  return (t, { mode = 'hook' }) => {
    const crash = mode === 'crash',
      guards = mode === 'guard';
    const stop = crash ? 2 : 1.25,
      again = crash ? 3.5 : 2;
    const fault = !guards && t >= stop && t < again,
      dup = !guards && !crash && t >= 3;
    const x = guards
      ? mix(-8, 8, lin(t, 0, 3.46))
      : crash
        ? t < 2
          ? t < 0.75
            ? mix(-7.3, -5.5, t / 0.75)
            : t < 1.25
              ? -5.5 + (t - 0.75) * 11
              : (5.5 * (t - 1.25)) / 0.75
          : mix(0.1, 10, lin(t, 3.5, 2.25))
        : t < again
          ? t < 0.5
            ? -7.7 + 4.4 * t
            : -11 + 11 * t
          : -11 + 11 * (t - 2);
    const px = fault ? (crash ? 5.5 : 2.75) : x;
    gates.forEach(({ g, h, a }, i) => {
      const bad = (dup && i === 1) || (fault && i === 2);
      const through = px >= (i - 1) * 5.5 || (crash && t > 2 && i < 2);
      h.rotation.y = (i % 2 ? 1 : -1) * t * 0.52 + 0.32 * sin(t + i);
      g.scale.setScalar(1 + 0.12 * Math.exp(-((px - (i - 1) * 5.5) ** 2)));
      a.color.set(bad ? red : through ? mint : ice).multiplyScalar(bad ? 4 : through ? 2.45 : 0.24);
    });
    const color = dup || fault ? red : mint;
    pulse.position.x = px;
    pulse.visible = !fault;
    tail.scale.x = Math.max(0.001, px + 25);
    tail.position.x = px - tail.scale.x / 2;
    tail.material = dup ? fail : lit;
    tracks.forEach((v, i) => {
      const w = 2.8 + 1.05 * sin(t * 2 + i);
      v.scale.x = w;
      v.position.x = px - w * 0.5 - ((i * 4.44 + t * 3) % 12);
      v.material.color.set(color).multiplyScalar(0.7 + sin(t * 4 + i) * 0.42);
    });
    sparks.forEach(({ o, dir }) => {
      o.visible = fault;
      if (fault) {
        const u = t - stop;
        o.position.copy(dir).multiplyScalar(u);
        o.position.x += px;
        o.position.y -= u * u * 3;
        o.scale.setScalar(Math.exp(-u * 2) * 2);
      }
    });
    return {
      az: guards ? -0.33 + 0.18 * t : -1.19 + 1.02 * ease(t, 0.02, 2.8) + 0.038 * t,
      tilt: 0.16 + 0.12 * cos(t * 1.34),
      r: guards ? 18 : mix(10.6, 18.3, smooth(t, 0.06, 2.91)),
      aim: [guards ? 0 : mix(-5.4, 0, ease(t, 0, 2.55)), 0, 0],
      y: 656,
      x: 960,
      source: [px, 0.16, 0.37],
      intensity: fault ? 95 : 32,
      tint: color,
      bloom: 0.71,
    };
  };
}
