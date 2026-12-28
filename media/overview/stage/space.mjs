// A shared optical bench. Units are local to the model, camera offsets are screen pixels.
import * as T from 'three';
import { RoundedBoxGeometry } from 'three/addons/geometries/RoundedBoxGeometry.js';
import { SVGLoader } from 'three/addons/loaders/SVGLoader.js';
import { c, logo, lin, smooth, ease, mix, PI, sin, cos, tau } from './ink.mjs';
export { T, lin, smooth, ease, mix, PI, sin, cos, tau };
const W = 1920,
  H = 1080;
const render = new T.WebGLRenderer({
  antialias: false,
  preserveDrawingBuffer: true,
  powerPreference: 'high-performance',
});
render.setSize(W, H);
const camera = new T.PerspectiveCamera(33, W / H, 0.08, 140);
const ambient = new T.Scene();
ambient.background = new T.Color(0x161b22);
for (const [x, y, z, w, h, p, color] of [
  [-8, 6, 3, 3, 16, 6, 0xe1ecff],
  [6, 9, -4, 12, 2, 8, 0xffffff],
  [6, 2, 5, 2, 12, 4, 0xaabbd0],
  [0, -3, -9, 16, 3, 5, 0x68ffbd],
  [1, 8, 6, 10, 6, 1.8, 0xe6f4ff],
  [-10, 1, -7, 8, 2, 6, 0x8aaacc],
]) {
  const card = new T.Mesh(
    new T.PlaneGeometry(w, h),
    new T.MeshBasicMaterial({ color: new T.Color(color).multiplyScalar(p) })
  );
  card.position.set(x, y, z);
  card.lookAt(0, 0, 0);
  ambient.add(card);
}
const pm = new T.PMREMGenerator(render),
  env = pm.fromScene(ambient, 0.015).texture;
pm.dispose();
const world = new T.Scene();
world.environment = env;
world.environmentIntensity = 0.72;
world.fog = new T.FogExp2(0x080e14, 0.005);
world.background = new T.Color(0x06090e);
const key = new T.DirectionalLight(0xd2e7ff, 2.1);
key.position.set(-5, 9, 3);
const lamp = new T.PointLight(0x48ffb3, 18, 14);
world.add(key, lamp);
const target = (w, h, samples = 0) =>
  new T.WebGLRenderTarget(w, h, { type: T.HalfFloatType, samples, depthBuffer: samples !== 0 });
const frame = target(W, H, 4);
frame.depthTexture = new T.DepthTexture(W, H, T.UnsignedIntType);
const ortho = new T.OrthographicCamera();
const plane = new T.Mesh(new T.PlaneGeometry(2, 2));
plane.frustumCulled = false;
const screen = new T.Scene().add(plane);
function shader(source, uniforms) {
  return new T.ShaderMaterial({
    depthTest: false,
    depthWrite: false,
    uniforms: Object.fromEntries(Object.entries(uniforms).map(([k, value]) => [k, { value }])),
    vertexShader: 'varying vec2 v;void main(){v=uv;gl_Position=vec4(position.xy,0.,1.);}',
    fragmentShader: 'varying vec2 v;' + source,
  });
}
const blur = shader(
  `uniform sampler2D img;uniform vec2 axis;uniform float threshold;
void main(){
 vec3 total=vec3(0.);
 for(int j=-5;j<=5;j++){
 vec3 col=texture2D(img,v+axis*float(j)).rgb;
 total+=max(col-threshold,vec3(0.))*exp(-float(j*j)/10.);
 }
 gl_FragColor=vec4(total*.1805,1.);
}`,
  { img: null, axis: new T.Vector2(), threshold: 0 }
);
const levels = [2, 4, 8, 16, 32].map((d) => [target(W / d, Math.ceil(H / d)), target(W / d, Math.ceil(H / d))]);
const finish = shader(
  `uniform sampler2D img,a,b,d,e,f,depth;uniform float power,focus;
float hash(vec2 p){vec3 s=fract(p.xyx*.1031);s+=dot(s,s.yzx+33.33);return fract((s.x+s.y)*s.z);}
void main(){
 float dist=.08*140./(140.-texture2D(depth,v).x*139.92);
 float blur=7.*smoothstep(2.6,10.,abs(dist-focus));
 vec3 col=texture2D(img,v).rgb;
 if(blur>.1){
 for(int i=1;i<=16;i++){float k=float(i);
 vec2 dr=vec2(cos(k*2.39996),sin(k*2.39996))*sqrt(k/16.)*blur/vec2(1920.,1080.);
 col+=texture2D(img,v+dr).rgb;
 }
 col/=17.;
 }
 col*=1.-.78*smoothstep(focus+2.,focus+15.,dist);
 vec3 glow=texture2D(a,v).rgb*.25+texture2D(b,v).rgb*.21+texture2D(d,v).rgb*.22+texture2D(e,v).rgb*.27+texture2D(f,v).rgb*.45;
 col+=glow*power;
 col*=1.-.52*smoothstep(.22,.74,length(v-.5));
 col=pow(max(col,vec3(.0)),vec3(.49));
 col=mix(col,1.-.24/(max(col-.76,0.)+.24)*.24,step(.76,col));
 gl_FragColor=vec4(col+(hash(gl_FragCoord.xy)-.5)*.009,1.);
}`,
  {
    img: frame.texture,
    power: 1,
    focus: 12,
    depth: frame.depthTexture,
    ...Object.fromEntries(levels.map(([a], i) => ['abdef'[i], a.texture])),
  }
);
function pass(m, dest) {
  plane.material = m;
  render.setRenderTarget(dest);
  render.render(screen, ortho);
}
function expose(power) {
  render.setRenderTarget(frame);
  render.render(world, camera);
  let input = frame.texture;
  for (const [a, b] of levels) {
    const u = blur.uniforms;
    u.img.value = input;
    u.axis.value.set(1 / a.width, 0);
    u.threshold.value = input === frame.texture ? 0.72 : 0;
    pass(blur, b);
    u.img.value = b.texture;
    u.axis.value.set(0, 1 / a.height);
    u.threshold.value = 0;
    pass(blur, a);
    input = a.texture;
  }
  finish.uniforms.power.value = power;
  pass(finish, null);
  c.drawImage(render.domElement, 0, 0);
}
export const mint = 0x65ffb0,
  ice = 0xaccafa,
  red = 0xff412e;
export const light = (color = mint, k = 1) =>
  new T.MeshBasicMaterial({ color: new T.Color(color).multiplyScalar(k) });
export const metal = (color = 0x323944, roughness = 0.29, metalness = 0.89) =>
  new T.MeshStandardMaterial({ color, roughness, metalness });
export const graphite = metal(),
  titanium = metal(0x8c99a6, 0.24),
  black = metal(0x12161a, 0.34, 0.65);
export const lit = light(mint, 2.2),
  dim = light(0x2d5a5a),
  white = light(0xe5faff, 2.1);
export function group(parent, x = 0, y = 0, z = 0) {
  const g = new T.Group();
  parent.add(g);
  g.position.set(x, y, z);
  return g;
}
export function mesh(parent, geo, mat, x = 0, y = 0, z = 0) {
  const o = new T.Mesh(geo, mat);
  parent.add(o);
  o.position.set(x, y, z);
  return o;
}
const shapes = new Map();
function shape(key, fn) {
  if (!shapes.has(key)) shapes.set(key, fn());
  return shapes.get(key);
}
export const cube = (p, x, y, z, w, h, d, m = graphite, r = 0) =>
  mesh(
    p,
    shape('box' + [w, h, d, r], () => (r ? new RoundedBoxGeometry(w, h, d, 3, r) : new T.BoxGeometry(w, h, d))),
    m,
    x,
    y,
    z
  );
export const drum = (p, y, r, h, m = graphite) =>
  mesh(
    p,
    shape('disc' + [r, h], () => new T.CylinderGeometry(r, r, h, 128)),
    m,
    0,
    y,
    0
  );
export function halo(p, y, r, w, m = lit, a = tau) {
  const o = mesh(
    p,
    shape('ring' + [r, w, a], () => new T.TorusGeometry(r, w, 8, 160, a)),
    m,
    0,
    y,
    0
  );
  o.rotation.x = -PI / 2;
  return o;
}
export function orb(p, r, m = white, x = 0, y = 0, z = 0) {
  return mesh(
    p,
    shape('ball' + r, () => new T.SphereGeometry(r, 36, 24)),
    m,
    x,
    y,
    z
  );
}
export function wire(p, points, r, m = lit) {
  const path = new T.CatmullRomCurve3(points.map((q) => new T.Vector3(...q)));
  const o = mesh(p, new T.TubeGeometry(path, Math.max(12, points.length * 6), r, 6, false), m);
  o.path = path;
  return o;
}
export function batch(p, g, m, n, place) {
  const o = new T.InstancedMesh(g, m, n),
    temp = new T.Object3D();
  for (let i = 0; i < n; i++) {
    temp.position.set(0, 0, 0);
    temp.rotation.set(0, 0, 0);
    temp.scale.setScalar(1);
    place(temp, i, o);
    temp.updateMatrix();
    o.setMatrixAt(i, temp.matrix);
  }
  p.add(o);
  return o;
}
const svg = new SVGLoader().parse(await (await fetch('/logo.svg')).text());
const emblem = svg.paths
  .slice(-3)
  .flatMap((path) => SVGLoader.createShapes(path))
  .map((s) => new T.ExtrudeGeometry(s, { depth: 3, bevelSegments: 3, bevelThickness: 0.6, bevelSize: 0.44 }));
export function badge(p, y, size, mat = lit) {
  const g = group(p, 0, y, 0);
  g.rotation.x = -PI / 2;
  g.scale.setScalar(size / 95);
  for (const geo of emblem) {
    const part = mesh(g, geo, mat, -47, 62);
    part.scale.y = -1;
  }
  return g;
}
export function random(seed) {
  let i = seed;
  return () => (i = (Math.imul(i, 1664525) + 1013904223) >>> 0) / 4294967296;
}
const rng = random(33);
const dust = new T.BufferGeometry(),
  pts = [],
  rgb = [];
for (let i = 0; i < 3500; i++) {
  pts.push(rng() * 64 - 32, rng() * 34 - 17, rng() * 64 - 32);
  const k = 0.03 + rng() ** 5 * 0.75;
  rgb.push(k * 0.43, k, k * 0.87);
}
dust.setAttribute('position', new T.Float32BufferAttribute(pts, 3));
dust.setAttribute('color', new T.Float32BufferAttribute(rgb, 3));
const motes = new T.Points(
  dust,
  new T.PointsMaterial({
    vertexColors: true,
    size: 0.026,
    transparent: true,
    opacity: 0.66,
    depthWrite: false,
    blending: T.AdditiveBlending,
  })
);
world.add(motes);
const cache = new Map();
let active;
// Geometry is built once. Each shot computes its pose from its own clock, even on a seek.
export function shoot(build, t, opts = {}) {
  if (!cache.has(build)) {
    const root = new T.Group();
    cache.set(build, { root, animate: build(root) });
  }
  const scene = cache.get(build);
  if (active !== scene) {
    if (active) world.remove(active.root);
    world.add(scene.root);
    active = scene;
  }
  const {
    az = 0.5,
    tilt = 0.42,
    r = 16,
    x = 960,
    y = 540,
    aim = [0, 0, 0],
    source = [1, 3, 2],
    tint = mint,
    intensity = 12,
    bloom = 0.62,
    spin = 0,
    roll = 0,
  } = { ...scene.animate(t, opts), ...opts };
  scene.root.rotation.y = spin;
  camera.position.set(r * cos(tilt) * sin(az) + aim[0], r * sin(tilt) + aim[1], r * cos(tilt) * cos(az) + aim[2]);
  camera.lookAt(...aim);
  camera.rotateZ(roll);
  camera.setViewOffset(W, H, 960 - x, 540 - y, W, H);
  lamp.color.set(tint);
  lamp.position.set(...source);
  lamp.intensity = intensity;
  motes.rotation.y = t * 0.024;
  motes.position.y = sin(0.7 * t) * 0.46;
  finish.uniforms.focus.value = r - 0.28;
  expose(bloom);
}
export function project(obj) {
  const v = obj.getWorldPosition(new T.Vector3()).project(camera);
  return [960 * (1 + v.x), 540 * (1 - v.y)];
}
