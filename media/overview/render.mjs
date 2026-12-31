// Render the picture to a master file, without sound.
//   CUT=short|long node render.mjs master.mkv [--draft] [--from 10] [--to 20]
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdir } from 'node:fs/promises';
import { dirname, resolve } from 'node:path';
import { parseArgs } from 'node:util';
import { duration } from './film.mjs';
import { H, W, open } from './studio.mjs';

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: { draft: { type: 'boolean' }, from: { type: 'string' }, to: { type: 'string' } },
});
if (!positionals[0]) throw Error('Usage: node render.mjs master.mkv [--draft] [--from 10] [--to 20]');
await mkdir(dirname(resolve(positionals[0])), { recursive: true });
const FPS = 60;
const [first, last] = [Math.round(Number(values.from ?? 0) * FPS), Math.round(Number(values.to ?? duration) * FPS)];
const step = values.draft ? 2 : 1;

const ffmpeg = spawn('ffmpeg', [
  '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgba', '-s', `${W}x${H}`, '-r', String(FPS / step), '-i', '-',
  '-vf', 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p', '-c:v', 'libx264', '-preset', 'veryfast',
  '-crf', values.draft ? '20' : '7', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', positionals[0],
], { stdio: ['pipe', 'inherit', 'inherit'] });
const ended = once(ffmpeg, 'close');

// Frames may arrive out of order; they are written in order.
const waiting = new Map();
let next = first;
let writing = Promise.resolve();
const onFrame = (n, rgba) => {
  waiting.set(n, rgba);
  writing = writing.then(async () => {
    for (; waiting.has(next); next += step) {
      const frame = waiting.get(next);
      waiting.delete(next);
      if (!ffmpeg.stdin.write(frame)) await once(ffmpeg.stdin, 'drain');
    }
  });
  return writing;
};
const studio = await open({ onFrame });
const began = Date.now();
for (let n = first; n < last; n += 60) {
  // One second of film per call. The page draws the next frame while the last one is sent.
  const batch = studio.page.evaluate(async ([a, b, by, fps]) => {
    let sent = Promise.resolve();
    for (let i = a; i < b; i += by) {
      const ready = window.send(i, i / fps);
      await sent;
      sent = ready;
    }
    await sent;
    window.gc(); // Chrome keeps every frame it sent until then, and runs out of room
  }, [n, Math.min(last, n + 60), step, FPS]);
  await Promise.race([batch, studio.failed]);
  const share = (Math.min(last, n + 60) - first) / (last - first);
  process.stdout.write(`\r${(share * 100).toFixed(0)}%  ${((Date.now() - began) / 1000 / share * (1 - share)).toFixed(0)} s left   `);
}
await writing;
ffmpeg.stdin.end();
const [code] = await ended;
await studio.close();
if (code !== 0) throw Error('FFmpeg stopped');
console.log(`\n${positionals[0]}: ${(last - first) / FPS} s of film in ${((Date.now() - began) / 1000).toFixed(0)} s`);
