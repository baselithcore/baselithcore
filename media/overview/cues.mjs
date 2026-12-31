// Write the timing the audio scripts read, so sound and picture share a clock.
// CUT=long writes the one of the long version.
import { writeFileSync } from 'node:fs';
import { cues, cut, duration, shots } from './film.mjs';

const data = {
  duration,
  shots: shots.map(({ name, start, title }) => [name, start, title]),
  pans: shots.filter((shot) => shot.travel).map((shot) => shot.start),
  cues,
};
writeFileSync(new URL(`./audio/${cut}.json`, import.meta.url), JSON.stringify(data, null, 1) + '\n');
