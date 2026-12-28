// The 1,000 lights correspond to the 1,000 simulated users in release_demo.py.
// Each 5 x 5 block is one cohort. The pilot lights exactly two blocks.
import { logo, W, G, R, M, code, type, check, title, enter, terminal } from '../stage/ink.mjs';
import { top, veil } from '../stage/optics.mjs';
import {
  T,
  shoot,
  mesh,
  group,
  orb,
  wire,
  drum,
  halo,
  cube,
  batch,
  light,
  metal,
  titanium,
  graphite,
  black,
  white,
  mint,
  ice,
  red,
  lit,
  smooth,
  ease,
  mix,
  PI,
  sin,
  cos,
  tau,
} from '../stage/space.mjs';
import { processor } from '../stage/hardware.mjs';
const steel = '#b0c6e4';
const cool = light(ice, 1.3),
  hot = light(red, 2.1);
const centre = (s, x, y, px, col = W, width = 540) => type(s, x, y, px, col, 555, width, 'center');
function plate(root) {
  const off = new T.Color(0x405464),
    good = new T.Color(mint).multiplyScalar(1.48),
    danger = new T.Color(red).multiplyScalar(1.58);
  const block = group(root);
  cube(block, 0, -0.85, 0, 12.58, 0.65, 8.05, black, 0.19);
  cube(block, 0, -0.58, 0, 12.52, 0.083, 7.99, titanium, 0.036);
  cube(block, 0, -0.49, 0, 12.46, 0.17, 7.93, black, 0.068);
  const cells = Array.from({ length: 1000 }, (_, i) => {
    const a = i % 40,
      b = Math.floor(i / 40);
    const x = (a - 19.5) * 0.294 + (Math.floor(a / 5) - 3.5) * 0.058,
      z = (b - 12) * 0.294 + (Math.floor(b / 5) - 2) * 0.058;
    return { x, z, cohort: Math.floor(a / 5) * 5 + 4 - Math.floor(b / 5), dist: Math.hypot(x + 5, z - 3) };
  });

  const pins = batch(block, new T.CylinderGeometry(0.123, 0.125, 1, 12), metal(0x535f72, 0.32), 1000, () => {});
  const leds = batch(block, new T.CylinderGeometry(0.111, 0.111, 0.055, 16), light(0xffffff), 1000, () => {});
  const dummy = new T.Object3D();
  pins.frustumCulled = leds.frustumCulled = false;
  return (t, { count = 0, alarm = false, wave = 0, all = false }) => {
    cells.forEach(({ x, z, cohort, dist }, i) => {
      const on = all || cohort * 25 < count;
      const rise = wave ? smooth(wave, dist * 0.102, 0.34) : 1;
      const h =
        0.55 + 0.11 * sin(x * 0.93 + z * 1.1 + t * 1.4) + (on ? rise * 0.85 : 0) + 0.16 * cos(z * 0.8 - t * 0.8);
      dummy.position.set(x, h * 0.5 - 0.4, z);
      dummy.scale.set(1, h, 1);
      dummy.updateMatrix();
      pins.setMatrixAt(i, dummy.matrix);
      dummy.position.y = h - 0.38;
      dummy.scale.y = 1;
      dummy.updateMatrix();
      leds.setMatrixAt(i, dummy.matrix);
      leds.setColorAt(i, on && rise > 0.25 ? (alarm ? danger : good) : off);
    });
    pins.instanceMatrix.needsUpdate = leds.instanceMatrix.needsUpdate = leds.instanceColor.needsUpdate = true;
    return {
      x: 1380,
      y: 533,
      r: 25,
      tilt: 0.82,
      az: 0.48,
      bloom: 0.61,
      tint: alarm ? red : mint,
      source: [-3, 4, 3],
      intensity: 19,
    };
  };
}
export function exposure(t) {
  const intro = ease(t, 0, 2.6),
    k = smooth(t, 2.52, 1.08);
  shoot(plate, t, {
    count: 100,
    all: t < 2.97,
    x: 1390,
    r: 14 + 11.5 * intro,
    tilt: 0.19 + 0.61 * intro + 0.32 * k,
    az: 0.82 - 0.49 * intro - 0.45 * k,
    y: 600,
  });
  veil(1080);
  logo(106, 94, 519, W, G);
  code('RELEASE SIMULATION', 110, 275, 44, steel);
  if (t < 2.94) {
    type('1,000', 88, 590, 281, W, 560, 783);
    title(t + 0.12, ['users.'], 105, 754, 158, W, 743);
  } else {
    title(t, ['Start with', 'at most'], 99, 475, 135, W, 786, 2.92);
    enter(t, 3.2, () => type('100 users.', 94, 815, 174, G, 550, 849));
  }
}
export function simulate(t) {
  const hit = t > 1.31;
  shoot(plate, t, {
    count: 1000,
    alarm: hit,
    wave: Math.max(0.001, t - 0.38),
    az: 0.48 - t * 0.122,
    tilt: 0.38 + 0.65 * smooth(t, 0, 3.25),
    r: 18 + 9.4 * ease(t, 0.1, 3),
  });
  veil(1070);
  top('WORLD MODEL   /   BETA');
  title(t, ['Full rollout'], 96, 339, 124, W, 811);
  enter(t, 1.32, () => {
    type('1,000', 84, 596, 240, R, 550, 775);
    code('users   /   limit 100', 110, 704, 53, W, 742);
  });
  enter(t, 3.18, () => type('10× the limit', 103, 862, 81, R, 550, 777));
}
export function cover() {
  shoot(plate, 5, { count: 100, az: 0.38, r: 26.8, tilt: 0.73, y: 570, x: 1380 });
  veil(1210);
  logo(107, 115, 594, W, G);
  title(10, ['Rehearse', 'a release.'], 96, 468, 159, [W, G], 940);
  code('AGENT INTELLIGENCE   /   0:58', 110, 833, 44, W, 860);
}

// Three groups torus triangles by the cross section, but the animated stroke
// must reveal all sides of one angular slice at a time.
function meterGeometry(torus) {
  const geo = torus.geometry.clone();
  const { radialSegments: n, tubularSegments: m } = geo.parameters;
  const ids = geo.index.array,
    ordered = [];
  for (let i = 0; i < m; i++)
    for (let j = 0; j < n; j++) {
      const offset = 6 * (i + j * m);
      ordered.push(...ids.subarray(offset, offset + 6));
    }
  geo.setIndex(ordered);
  torus.geometry = geo;
}
// Three distinct braided rotors. The mechanical iris follows each bid.
export function bidders(root) {
  const nodes = [-4.9, 0, 4.9].map((x, i) => {
    const hub = group(root, x, 0, 0),
      rotor = group(hub);
    mesh(rotor, new T.TorusKnotGeometry(0.93, 0.208, 236, 14, 2 + i, 3 + i), titanium);
    const thread = mesh(rotor, new T.TorusKnotGeometry(0.93, 0.214, 214, 6, 2 + i, 3 + i), i === 1 ? lit : cool);
    thread.material = thread.material.clone();
    thread.material.wireframe = true;
    const rim = group(hub);
    rim.rotation.x = PI / 2;
    halo(rim, 0, 1.86, 0.035, black);
    halo(rim, 0, 1.77, 0.009, graphite);
    const stroke = halo(rim, 0.02, 1.87, 0.044, cool);
    meterGeometry(stroke);
    stroke.rotation.z = PI / 2;
    orb(hub, 0.27, white);
    return { hub, rotor, stroke, thread };
  });
  return (t) => {
    const win = smooth(t, 4.05, 0.63);
    nodes.forEach(({ hub, rotor, stroke, thread }, i) => {
      const a = ease(t, 0.06 + i * 0.22, 1);
      hub.scale.setScalar(0.001 + a * (1 + (i === 1 ? 0.12 : -0.17) * win));
      rotor.rotation.set(t * 0.23 + i, t * 0.6 + i, 0.11 * t);
      const v = [0.58, 0.94, 0.51][i] * ease(t, 1.7 + 0.45 * i, 1.4);
      stroke.geometry.setDrawRange(0, Math.floor(v * 160) * 48);
      stroke.material = win && i === 1 ? lit : cool;
      thread.material.color.set(win && i === 1 ? mint : ice).multiplyScalar(win && i !== 1 ? 0.26 : 1.04);
    });
    return { az: 0.09 * cos(t * 0.64), tilt: 0.05 * sin(t), r: 18.2 + 0.49 * cos(t * 0.97), y: 506, bloom: 0.43 };
  };
}
export function auction(t) {
  shoot(bidders, t);
  top('SWARM   /   TASK AUCTION');
  code('EXPERIMENTAL', 1814, 113, 35, M, 474, 'right');
  const win = t > 4.32;
  centre(win ? 'Release wins the task.' : 'Who should plan the rollout?', 960, 252, 117, W, 1722);
  ['Build', 'Release', 'QA'].forEach((v, i) => {
    const x = [429, 960, 1491][i],
      col = win ? (i === 1 ? G : M) : W;
    enter(t, 0.14 + i * 0.23, () => centre(v, x, 794, 80, col));
    enter(t, 1.78 + i * 0.45, () => code([0.58, 0.94, 0.51][i].toFixed(2), x, 885, 63, col, 220, 'center'));
  });
}

// The same rejected proposal returns on three consecutive attempts.
export function watchdog(root) {
  const dial = group(root);
  const rings = Array.from({ length: 3 }, (_, i) => {
    const r = 2.3 + i * 0.63;
    halo(dial, 0, r, 0.217, graphite);
    halo(dial, 0.096, r + 0.183, 0.014, titanium);
    halo(dial, 0.096, r - 0.183, 0.014, titanium);
    const line = halo(dial, 0.217, r, 0.057, hot);
    meterGeometry(line);
    line.rotation.z = PI / 2;
    const pointer = orb(dial, 0.114, white);
    return { line, pointer, r };
  });
  drum(dial, -0.2, 1.88, 0.5, black);
  halo(dial, 0.06, 1.76, 0.019, titanium);
  batch(dial, new T.BoxGeometry(0.033, 0.07, 0.17), titanium, 120, (b, i) => {
    const a = (i / 120) * tau;
    b.position.set(4.08 * sin(a), 0, 4.08 * cos(a));
    b.rotation.y = a;
    b.scale.z = i % 5 ? 1 : 2;
  });
  return (t) => {
    dial.rotation.set(0.16 * sin(t), t * 0.24, 0.12 * cos(t));
    rings.forEach(({ line, pointer, r }, i) => {
      const u = smooth(t, 0.06 + i * 1.4, 1.08);
      line.geometry.setDrawRange(0, Math.floor(160 * u) * 48);
      line.visible = u > 0;
      pointer.visible = u > 0 && u < 1;
      pointer.position.set(-r * sin(u * tau), 0.26, -r * cos(u * tau));
    });
    return {
      x: 1379,
      y: 536,
      r: 19.2 + 0.65 * cos(t),
      tilt: 0.67 + 0.76 * ease(t, 0.15, 4),
      az: -0.25,
      tint: red,
      bloom: 0.62,
    };
  };
}
export function verify(t) {
  shoot(watchdog, t);
  veil(1010);
  top('VERIFIER LOOP   /   STALL GUARD');
  code('EXPERIMENTAL', 1814, 113, 35, M, 474, 'right');
  const stopped = t >= 4.58;
  title(
    t,
    stopped ? ['Loop stopped.', 'Review needed.'] : ['Same plan.', 'Same failure.'],
    102,
    341,
    121,
    stopped ? [R, W] : [W, W],
    827,
    stopped ? 4.56 : 0
  );
  for (let i = 0; i < 3; i++) {
    const y = 605 + i * 114;
    enter(t, 0.53 + i * 1.4, () => {
      check(141, y - 17, R, 1.05, false);
      code('0' + (i + 1), 208, y, 52, M);
      type('1,000 > 100', 360, y, 71, W, 540, 446);
    });
  }
  const n = Math.min(3, Math.max(0, Math.floor((t - 0.53) / 1.4) + 1));
  if (stopped) check(1379, 536, R, 4.5, false);
  else centre(String(n), 1379, 597, 182, W);
}
function split(root) {
  const routes = [1, -1].map((s, i) => {
    const pts = [
      [-8, 0, 0],
      [-5, 0, 0],
      [-3, 0, 0],
      [-1, s * 0.6, 0],
      [1, s * 1.45, 0],
      [3, s * 1.55, 0],
      [7, s * 1.55, 0],
    ];
    const rail = wire(root, pts, 0.112, graphite);
    const ribbon = wire(
      root,
      pts.map(([x, y, z]) => [x, y, z + 0.107]),
      0.032,
      i ? lit : hot
    );
    const spark = orb(root, 0.136, white);
    for (let j = 0; j < 7; j++) {
      const pt = rail.path.getPointAt(0.5 + j * 0.08);
      const hoop = halo(root, 0, 0.24, 0.024, titanium);
      hoop.position.copy(pt);
      hoop.rotation.z = PI / 2;
    }
    return { ribbon, spark };
  });
  const hub = group(root, -3, 0, 0);
  orb(hub, 0.32, lit);
  const gyros = [0.62, 0.76, 0.93].map((r, i) => halo(hub, 0, r, 0.028, i === 1 ? lit : titanium));
  return (t) => {
    gyros.forEach((v, i) => {
      v.rotation.y = t * 0.66 + i;
      v.rotation.x = 1.28 + t * (0.41 + i * 0.2);
    });
    routes.forEach(({ ribbon, spark }, i) => {
      const a = i ? smooth(t, 1.2, 1.73) : 1 - smooth(t, 0.18, 1.05);
      const p = 0.322 + 0.678 * a;
      ribbon.visible = a > 0 || (i === 1 && t > 1);
      ribbon.geometry.setDrawRange(0, Math.floor((p * ribbon.geometry.index.count) / 6) * 6);
      ribbon.path.getPointAt(p, spark.position);
      spark.visible = a > 0 && a < 1;
    });
    return { az: 0.32 - 0.117 * t, tilt: 0.24 - 0.087 * t, r: 18.7 - 0.41 * t, y: 565, bloom: 0.76 };
  };
}
export function branch(t) {
  if (t < 3.86) {
    shoot(split, t);
    top('CHECKPOINT   /   FORK');
    title(t, ['Try a second plan.'], 98, 293, 119, W, 1525);
    code('Saved plan', 114, 742, 54, W);
    code('Full rollout', 1779, 332, 58, M, 546, 'right');
    enter(t, 1.55, () => code('5% pilot', 1779, 852, 69, G, 474, 'right'));
  } else {
    const u = t - 3.86;
    shoot(plate, u, {
      count: 50,
      az: -0.32 + 0.094 * u,
      tilt: 0.67 + 0.42 * ease(u, 0, 3),
      r: 23 + 4 * ease(u, 0, 2.1),
    });
    veil(1020);
    top('WORLD MODEL   /   5% PILOT');
    type('50', 88, 522, 319, G, 564, 712);
    type('users out of 1,000', 108, 634, 81, W, 530, 743);
    enter(u, 1.34, () => {
      check(145, 808, G, 1.21);
      type('Within limit', 226, 836, 91, G, 540, 614);
    });
  }
}

export function switches(root) {
  const board = group(root);
  cube(board, 0, 0, -0.52, 3.8, 7.36, 0.74, graphite, 0.27);
  cube(board, 0, 0, -0.187, 3.71, 7.26, 0.15, titanium, 0.07);
  cube(board, 0, 0, -0.096, 3.65, 7.2, 0.15, black, 0.07);
  const rows = Array.from({ length: 4 }, (_, i) => {
    const slot = group(board, 0, (1.5 - i) * 1.69, 0);
    cube(slot, 0, 0, 0.04, 3.04, 1.26, 0.21, graphite, 0.1);
    cube(slot, 0, 0, 0.17, 2.95, 1.13, 0.14, black, 0.066);
    const strip = cube(slot, 0, 0, 0.24, 2.57, 0.087, 0.05, lit, 0.02);
    const key = group(slot);
    cube(key, 0, 0, 0.43, 1.11, 1.07, 0.43, titanium, 0.16);
    cube(key, 0, 0, 0.59, 1.04, 1, 0.19, graphite, 0.084);
    const led = cube(key, 0, 0, 0.69, 0.14, 0.57, 0.035, lit, 0.016);
    return { key, led, strip };
  });
  return (t, { n }) => {
    rows.forEach(({ key, led, strip }, i) => {
      const value =
        smooth(t, 0.15 + i * 0.34, 0.45) * (i < 3 ? 1 : 0) -
        (i === 2 ? smooth(t, 3.31, 0.43) : 0) +
        (i > 1 ? smooth(t, 6.03 + (i - 2) * 0.18, 0.47) : 0);
      led.material = strip.material = value > 0.5 ? lit : n === 2 ? hot : cool;
      key.position.x = mix(-0.83, 0.83, value);
    });
    return {
      x: 1545,
      y: 527,
      r: 17.2,
      az: 0.48 * cos(0.6 * t),
      tilt: 0.14 * sin(0.48 * t),
      bloom: 0.53,
      tint: n === 2 ? red : mint,
      source: [-2, 2, 4],
    };
  };
}
export function skill(t) {
  const n = t >= 6.5 ? 4 : t >= 3.5 ? 2 : 3;
  shoot(switches, t, { n });
  top('SKILL EVOLUTION   /   RELEASE');
  code('EXPERIMENTAL', 1814, 113, 35, M, 474, 'right');
  const status = n === 4 ? 'Published' : n === 2 ? 'Rejected' : 'Baseline';
  const color = n === 4 ? G : n === 2 ? R : W;
  type('Checklist', 100, 302, 112, W, 552, 692);
  const at = n === 4 ? 6.49 : n === 2 ? 3.47 : 0.34;
  enter(t, at, () => {
    type(n + '/4', 93, 601, 256, color, 570, 572);
    type(status, 108, 751, 104, color, 530, 630);
  });
  ['Count users', 'Check exposure', 'Ask for approval', 'Plan rollback'].forEach((v, i) => {
    const y = 281 + i * 181;
    const ok = i < n;
    enter(t, 0.14 + i * 0.28, () => {
      type(v, 1180, y, 61, ok ? W : M, 502, 482, 'right');
      check(1249, y - 20, ok ? G : n === 2 ? R : M, 0.88, ok);
    });
  });
}
export function rerun(t) {
  const over = t > 3.5;
  shoot(plate, t, {
    count: 50 + 25 * Math.floor(6 * smooth(t, 1.98, 1.47)),
    alarm: t > 2.715,
    az: 0.23 - 0.083 * t,
    r: 27.5 - 2 * smooth(t, 3.5, 0.87),
    tilt: 1.04 + 0.17 * sin(0.9 * t),
  });
  veil(1020);
  top('REPLAY   /   RELEASE_DEMO.PY');
  title(t, ['Try a larger pilot.'], 99, 315, 107, W, 884);
  terminal('PILOT_PERCENT = 20', 107, 467, 805, t - 0.32, G);
  if (over) {
    enter(t, 3.51, () => {
      type('200 > 100', 91, 698, 165, R, 555, 802);
      code('pilot verdict: stalled', 110, 831, 53, R, 786);
    });
  } else {
    enter(t, 1.93, () => code('20% of 1,000 users', 110, 671, 63, W, 730));
  }
}
export function tryRelease(t) {
  shoot(processor, t, {
    mode: 'hero',
    az: 1.16 - 0.17 * t,
    tilt: 0.63 + 0.08 * sin(0.66 * t),
    x: 1504,
    r: 14 + ease(t) * 1.82,
    y: 526,
  });
  veil(1600);
  logo(105, 143, 898, W, G, t + 0.38);
  title(t, ['Run the simulation.'], 96, 491, 118, W, 1078, 0.36);
  enter(t, 0.88, () => code('$ uv pip install baselith-core', 111, 621, 56, steel, 1010));
  terminal('$ python release_demo.py', 111, 713, 971, t - 1.6, G);
  enter(t, 2.46, () => code('github.com/baselithcore/baselithcore', 110, 853, 48, W, 1087));
}
