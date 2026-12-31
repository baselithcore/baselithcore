import { shots, cut } from '../film.mjs';
import { c, layer, smooth, box, G } from './ink.mjs';
import { beam } from './optics.mjs';
import * as identity from '../scenes/identity.mjs';
import * as platform from '../scenes/platform.mjs';
import * as state from '../scenes/state.mjs';
import * as run from '../scenes/run.mjs';
import * as evidence from '../scenes/evidence.mjs';
const release = cut === 'release' ? await import('../scenes/release.mjs') : {};
const overview = cut === 'short' ? await import('../scenes/overview.mjs') : {};
const scenes = { ...release, ...overview, ...identity, ...platform, ...state, ...run, ...evidence };
await Promise.all(['500 40px "Geist Mono"', '550 40px Geist', '700 40px Geist'].map((f) => document.fonts.load(f)));
window.render = (t) => {
  const i = shots.findLastIndex((s) => s.start <= t);
  const shot = shots[i],
    next = shots[i + 1],
    u = t - shot.start;
  const out = next?.travel ? smooth(t, next.start - 0.21, 0.21) : 0;
  const enter = shot.travel ? 1 - smooth(u, 0, 0.24) : 0;
  const zoom = 1 + 0.09 * out + 0.043 * enter;
  layer(() => scenes[shot.name](u), 960 * (1 - zoom), 540 * (1 - zoom), 0, zoom);
  if (out + enter > 0) {
    box(0, 0, 1920, 1080, 'rgba(3,8,11,' + 0.78 * (out + enter) + ')');
    beam(960, 544, 1400, G, 0.54 * (out + enter));
  }
};
window.still = (name) => (cut === 'release' ? release.cover() : identity.poster(name === 'readme'));
window.send = async (n, t) => {
  window.render(t);
  const { data } = c.getImageData(0, 0, 1920, 1080);
  const r = await fetch('/frame/' + n, { method: 'POST', body: new Blob([data]) });
  if (!r.ok) throw Error('Frame ' + n + ' failed');
};
window.ready = true;
