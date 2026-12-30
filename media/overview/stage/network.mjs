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
  light,
  graphite,
  titanium,
  black,
  lit,
  dim,
  white,
  group,
  cube,
  drum,
  halo,
  orb,
  badge,
  batch,
  wire,
  random,
} from './space.mjs';
import { ic, pcb } from './hardware.mjs';
const svg = new DOMParser().parseFromString(await (await fetch('/logo.svg')).text(), 'image/svg+xml');
const symbolPaths = Array.from(svg.querySelectorAll('path'))
  .slice(-3)
  .map((p) => new Path2D(p.getAttribute('d')));
const unit = new T.BoxGeometry();
// Luminous agent with a geodesic shell, a rotating point cloud and a solid nucleus.
function brain(parent, r, seed, tone = mint) {
  const g = group(parent),
    rng = random(seed);
  const ball = group(g);
  const geo = new T.IcosahedronGeometry(r, 3);
  const lines = new T.LineSegments(
    new T.WireframeGeometry(geo),
    new T.LineBasicMaterial({
      color: tone,
      opacity: 0.23,
      transparent: true,
      blending: T.AdditiveBlending,
      depthWrite: false,
    })
  );
  ball.add(lines);
  const particles = [],
    colors = [];
  for (let i = 0; i < 6200; i++) {
    const a = rng() * tau,
      b = Math.acos(2 * rng() - 1);
    const k = 1 + 0.13 * sin(3 * a + 5 * b) * sin(b) + 0.03 * rng();
    const dist = r * k * (i % 3 ? 1 : rng());
    particles.push(cos(a) * sin(b) * dist, cos(b) * dist, sin(a) * sin(b) * dist);
    const lum = rng() ** 4 * 1.6 + 0.12;
    colors.push(...new T.Color(tone).multiplyScalar(lum).toArray());
  }
  const dust = new T.BufferGeometry();
  dust.setAttribute('position', new T.Float32BufferAttribute(particles, 3));
  dust.setAttribute('color', new T.Float32BufferAttribute(colors, 3));
  ball.add(
    new T.Points(
      dust,
      new T.PointsMaterial({
        vertexColors: true,
        transparent: true,
        blending: T.AdditiveBlending,
        size: r * 0.037,
        depthWrite: false,
      })
    )
  );
  const edges = [];
  for (let i = 0; i < 64; i++) {
    const a = rng() * tau,
      b = Math.acos(2 * rng() - 1);
    const v = new T.Vector3(cos(a) * sin(b), cos(b), sin(a) * sin(b)).multiplyScalar(r * 0.99);
    orb(ball, r * (0.012 + rng() * 0.024), i % 4 ? light(tone, 2) : white, ...v.toArray());
    edges.push(...v.toArray(), ...v.clone().multiplyScalar(0.23).toArray());
  }
  const rays = new T.BufferGeometry();
  rays.setAttribute('position', new T.Float32BufferAttribute(edges, 3));
  ball.add(
    new T.LineSegments(
      rays,
      new T.LineBasicMaterial({ color: tone, transparent: true, opacity: 0.42, blending: T.AdditiveBlending })
    )
  );
  orb(g, r * 0.235, light(tone, 2.1));
  const rings = Array.from({ length: 3 }, (_, i) =>
    halo(g, 0, r * (1.15 + 0.134 * i), r * 0.006, light(tone, 0.92), tau * (0.55 + i * 0.066))
  );
  g.update = (t) => {
    ball.rotation.set(t * 0.124, t * 0.57, sin(t) * 0.28);
    rings.forEach((v, i) => v.rotation.set(0.43 + i * 0.82 + t * 0.23, 0.47 * t + i, t * 0.51));
    ball.scale.setScalar(1 + 0.024 * sin(4 * t));
  };
  return g;
}
export function neuron(root) {
  const main = brain(root, 2.46, 71),
    others = [];
  const rng = random(33);
  for (let i = 0; i < 26; i++) {
    const v = [(rng() - 0.5) * 17, (rng() - 0.5) * 14, -3 - rng() * 7];
    const o = orb(root, 0.045, lit, ...v);
    wire(root, [[0, 0, 0], v], 0.009, dim);
    others.push(o);
  }
  return (t) => {
    main.update(t);
    others.forEach((o, i) => o.scale.setScalar(1 + 0.78 * sin(t * 4 + i)));
    return {
      r: 14.5 + sin(t * 0.72) * 1.5,
      tilt: 0.29 - 0.1 * t,
      az: -0.62 + t * 0.31,
      bloom: 0.85,
      x: 1337,
      y: 534,
    };
  };
}
export function link(root) {
  const first = brain(root, 1.35, 321),
    second = brain(root, 1.35, 600, ice);
  first.position.x = -4.35;
  second.position.x = 4.35;
  const tool = ic(root, 0, 2.58);
  badge(tool, 0.215, 1.52);
  tool.position.x = 4.35;
  const strands = [];
  for (let i = 0; i < 28; i++) {
    const a = (i / 28) * tau;
    const coords = Array.from({ length: 19 }, (_, j) => {
      const u = j / 18,
        f = sin(PI * u) * 0.56,
        twist = 3 * PI * u + a;
      return [-4.35 + 8.7 * u, f * cos(twist), f * sin(twist)];
    });
    const w = wire(root, coords, i % 6 ? 0.009 : 0.019, light(i % 4 ? mint : ice, i % 6 ? 0.43 : 1.55));
    const o = orb(root, 0.061, white);
    strands.push({ w, o });
  }
  return (t, { team }) => {
    first.update(t);
    second.update(t + 3);
    const exchange = smooth(t, 2.27, 0.53);
    tool.scale.setScalar(team ? 0.001 : 1 - exchange + 0.001);
    tool.rotation.set(0.84, t * 0.81, 0.18);
    second.scale.setScalar(team ? 1 : exchange + 0.001);
    strands.forEach(({ w, o }, i) => {
      const u = (t * 0.85 + i * 0.114) % 1;
      w.path.getPointAt(u, o.position);
      o.scale.setScalar(0.2 + sin(u * PI) * 0.86);
    });
    return {
      r: team ? 21 : 16.5 + 1.2 * cos(t * 1.5),
      tilt: 0.24 * sin(t),
      az: 0.44 * cos(t * 1.24),
      y: 557,
      x: 960,
      source: [4.35, 1, 1],
      intensity: 3,
      bloom: 0.71,
    };
  };
}
export const plates = [];
export function vault(root) {
  const rotors = [],
    pulses = [];
  for (let i = 0; i < 3; i++) {
    const p = group(root);
    plates.push(p);
    drum(p, 0, 2.9, 0.215, black);
    drum(p, 0.112, 2.81, 0.035, titanium);
    drum(p, 0.14, 2.67, 0.04, graphite);
    halo(p, -0.04, 2.91, 0.039, lit);
    halo(p, 0.14, 2.52, 0.019, dim);
    const spin = group(p);
    batch(spin, unit, titanium, 96, (o, j) => {
      const angle = (j / 96) * tau;
      o.position.set(cos(angle) * 2.87, 0.045, sin(angle) * 2.87);
      o.scale.set(0.16, 0.11, 0.056);
      o.rotation.y = -angle;
    });
    for (let j = 0; j < 20; j++) {
      const h = halo(spin, 0.18, 0.38 + 0.104 * j, 0.018, j % 3 ? dim : lit, tau * (0.32 + 0.21 * sin(j)));
      h.rotation.z = 3 * j;
    }
    const gate = light(mint);
    halo(p, 0.194, 2.68, 0.041, gate);
    for (let j = 0; j < 4; j++) halo(spin, -0.17, 2.86, 0.039, gate, 0.98).rotation.z = (j * PI) / 2;
    rotors.push({ spin, p, gate });
  }
  const rng = random(42);
  for (let j = 0; j < 120; j++) {
    const angle = tau * rng();
    const r = rng() * 2.2;
    const a = orb(root, 0.018 + rng() * 0.022, j % 3 ? lit : white);
    pulses.push({ a, angle, r });
  }
  const pulse = orb(root, 0.22, white);
  const rail = cube(root, 0, 0, 0, 0.033, 4, 0.033, lit);
  return (t, { store = false }) => {
    const k = store ? 1 : ease(t, 0, 0.83);
    const gap = 0.43 + 1.61 * k;
    const at = store
      ? lin(t, 0, 1.33) * 2
      : smooth(t, 1.06, 0.53) + smooth(t, 1.99, 0.53) - 2 * smooth(t, 3.32, 0.66);
    rotors.forEach(({ spin, p, gate }, i) => {
      p.position.y = (1 - i) * gap;
      spin.rotation.y = (i % 2 ? 1 : -1) * t * 0.96;
      gate.color.set(Math.abs(at - i) < 0.48 ? mint : ice).multiplyScalar(Math.abs(at - i) < 0.48 ? 3 : 0.38);
    });
    pulse.position.set(0, gap * (1 - at), 2.92);
    rail.position.z = 2.92;
    rail.scale.y = gap / 2;
    pulses.forEach(({ a, angle, r }, i) => {
      const f = angle + t * (0.4 + (i % 4) * 0.23);
      a.position.set(
        cos(f) * r,
        ((((i * 0.137 + t * 0.69 * (t > 3.32 ? 1 : -1)) % 1) + 1) % 1) * gap * 2 - gap,
        sin(f) * r
      );
    });
    return {
      r: 16.9 + 1.18 * sin(t * 1.47),
      az: -0.35 + 0.14 * t,
      tilt: 0.29 + 0.33 * (1 - k) + 0.09 * sin(t),
      x: 1422,
      y: 521,
      bloom: 0.49,
      source: [0, pulse.position.y, 3.34],
      intensity: 6,
    };
  };
}
// Instrument made of independently lit contacts. The white mark is the configured ceiling.
export function dial(root) {
  const g = group(root),
    bars = [];
  g.rotation.x = PI / 2;
  drum(g, 0, 3.36, 0.51, black);
  drum(g, 0.278, 3.23, 0.09, graphite);
  drum(g, 0.35, 2.28, 0.13, black);
  for (let i = 0; i < 6; i++) halo(g, 0.4, 2.26 + i * 0.161, 0.014, titanium);
  for (let j = 0; j < 120; j++) {
    const a = PI * 1.25 - (j / 120) * 1.5 * PI;
    const p = group(g);
    p.rotation.y = a;
    const mat = light(mint);
    cube(p, 2.72, 0.41, 0, 0.67, 0.085, 0.057, mat);
    cube(p, 3.18, 0.34, 0, j % 10 ? 0.085 : 0.23, 0.061, 0.024, titanium);
    bars.push(mat);
  }
  const stop = group(g);
  stop.rotation.y = 0;
  cube(stop, 2.85, 0.56, 0, 1.21, 0.08, 0.063, white);
  const h = group(g);
  for (let i = 0; i < 5; i++) halo(h, 0.33, 3.33, 0.034, dim, 0.93).rotation.z = (i * tau) / 5;
  return (t, { value }) => {
    bars.forEach((m, j) => m.color.set(j >= 100 ? red : mint).multiplyScalar(j < value * 120 ? 1.86 : 0.035));
    h.rotation.y = t * 0.51;
    g.rotation.y = 0.18 * cos(t) * Math.exp(-t * 3);
    return {
      az: -0.39 * (1 - ease(t, 0, 1.09)),
      tilt: 0.08 * sin(t),
      x: 1370,
      y: 531,
      r: 14.8 + 1.5 * (1 - ease(t)),
      source: [2, 1, 2],
      intensity: 5,
      tint: value > 5 / 6 ? red : mint,
    };
  };
}
export function approvalKey(root) {
  pcb(root, -1.44);
  const key = group(root);
  for (let j = 0; j < 5; j++)
    cube(root, 0, -1.22 + j * 0.21, 0, 4.1 - j * 0.07, 0.16, 4.1 - j * 0.07, j === 2 ? lit : black, 0.08);
  cube(key, 0, 0, 0, 3.93, 0.77, 3.93, graphite, 0.27);
  cube(key, 0, 0.33, 0, 3.68, 0.21, 3.68, black, 0.093);
  const m = light(ice);
  for (const [a, b, x, z] of [
    [0.59, 1.47, -0.367, -0.45],
    [-0.59, 1.47, 0.367, -0.45],
    [0, 1.21, 0, 0.52],
  ])
    cube(key, x, 0.45, z, 0.28, 0.05, b, m).rotation.y = a;
  return (t) => {
    key.position.y = 0.49 - 0.69 * smooth(t, 2.85, 0.17) + 0.69 * smooth(t, 3.03, 0.38);
    m.color.set(t < 3 ? ice : mint).multiplyScalar(t < 3 ? 0.63 : 2.5);
    return {
      az: 0.47 - 0.116 * t,
      tilt: 1.04 + 0.21 * cos(t),
      r: 10.4 - 1.3 * smooth(t, 2.47, 0.56) + 1.4 * smooth(t, 3.06, 0.64),
      x: 1406,
      y: 544,
      intensity: t >= 3 ? 13 : 2,
      source: [0, 2, 1],
    };
  };
}

// The number of points is the December 2026 collection count. The wordmark
// supplies the silhouette, sampled once in local coordinates.
export function galaxy(root) {
  const N = 23019,
    xyz = [],
    dest = [],
    rand = random(203),
    color = [];
  const canvas = document.createElement('canvas');
  canvas.width = 192;
  canvas.height = 232;
  const ctx = canvas.getContext('2d');
  ctx.scale(2, 2);
  for (const path of symbolPaths) ctx.fill(path);
  const alpha = ctx.getImageData(0, 0, 192, 232).data;
  for (let i = 0; i < N; i++) {
    const a = i * 2.399963,
      r = rand() ** 0.67 * 7;
    xyz.push(cos(a) * r, (rand() - 0.5) * 0.81 + sin(a * 3 + 1.3 * r) * 0.75, sin(a) * r);
    let x, y;
    do {
      x = rand() * 192;
      y = rand() * 232;
    } while (alpha[4 * (192 * Math.floor(y) + Math.floor(x)) + 3] < 150);
    dest.push((x - 96) * 0.034, (123 - y) * 0.034, (rand() - 0.5) * 0.567);
    const k = 0.3 + rand() ** 3 * 1.35;
    color.push(k * 0.31, k, k * 0.66);
  }
  const geo = new T.BufferGeometry();
  geo.setAttribute('position', new T.Float32BufferAttribute(xyz, 3));
  geo.setAttribute('end', new T.Float32BufferAttribute(dest, 3));
  geo.setAttribute('shade', new T.Float32BufferAttribute(color, 3));
  const m = new T.ShaderMaterial({
    uniforms: { t: { value: 0 } },
    transparent: true,
    blending: T.AdditiveBlending,
    depthWrite: true,
    vertexShader: `attribute vec3 end,shade; uniform float t; varying vec3 v;
 void main(){
 float k=smoothstep(.15,1.67,t+shade.x*.53);
 float a=length(position.xz)*.7+t*1.7;
 vec3 p=position;p.xz=mat2(cos(a),sin(a),-sin(a),cos(a))*p.xz;
 p=mix(p,end,k);
 vec4 eye=modelViewMatrix*vec4(p,1.);
 gl_Position=projectionMatrix*eye;
 gl_PointSize=clamp(81./-eye.z,1.,17.);
 v=shade*(1.3+.8*sin(t*4.+position.x*5.));}`,
    fragmentShader: `varying vec3 v;void main(){float r=length(gl_PointCoord-.5);if(r>.5)discard;gl_FragColor=vec4(v,1.-smoothstep(.19,.5,r));}`,
  });
  root.add(new T.Points(geo, m));
  return (t) => {
    m.uniforms.t.value = t;
    const k = smooth(t, 0, 1.61);
    return {
      tilt: 0.31 * (1 - k),
      r: 10 + 7 * k,
      az: 1.28 * (1 - k) + 0.13 * sin(3 * t),
      x: 960 + k * 391,
      y: 512,
      bloom: 0.71,
    };
  };
}
