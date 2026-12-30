// A contact sheet, to look at moments of the film without rendering it.
//   CUT=short|long node sheet.mjs sheet.png 0.5 1.5 2.5 …
import { execFileSync } from 'node:child_process';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { open } from './studio.mjs';

const [out, ...times] = process.argv.slice(2);
const columns = Number(process.env.COLS ?? Math.min(3, times.length));
const wide = Number(process.env.WIDE ?? 640);
const folder = await mkdtemp(join(tmpdir(), 'sheet-'));
const studio = await open();
for (const [i, t] of times.entries()) {
  const url = await studio.page.evaluate((at) => {
    window.render(at);
    return document.querySelector('canvas').toDataURL('image/png');
  }, Number(t));
  await writeFile(join(folder, `${String(i).padStart(4, '0')}.png`), Buffer.from(url.split(',')[1], 'base64'));
}
await studio.close();
execFileSync('ffmpeg', ['-v', 'error', '-y', '-i', join(folder, '%04d.png'), '-vf', `scale=${wide}:-2,tile=${columns}x${Math.ceil(times.length / columns)}`, '-frames:v', '1', out]);
await rm(folder, { recursive: true });
