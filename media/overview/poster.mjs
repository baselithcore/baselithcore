// The two stills: one for the docs player, one with a play mark for the README.
//   node poster.mjs [docs.jpg readme.jpg]
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { open } from './studio.mjs';

const HOMES = [
  '../../mkdocs-site/docs/public/video/baselithcore-overview-poster.jpg',
  '../baselithcore-overview-poster.jpg',
];
const release = process.env.CUT === 'release';
if (release) HOMES.splice(0, 2, '../../mkdocs-site/docs/public/video/baselithcore-agent-intelligence-poster.jpg');
const files =
  process.argv.length > 2
    ? process.argv.slice(2)
    : HOMES.map((path) => fileURLToPath(new URL(path, import.meta.url)));

const studio = await open({ cut: release ? 'release' : 'short' });
for (const [i, name] of ['docs', 'readme'].slice(0, HOMES.length).entries()) {
  const url = await studio.page.evaluate(async (which) => {
    await window.still(which);
    return document.querySelector('canvas').toDataURL('image/png');
  }, name);
  execFileSync('ffmpeg', ['-v', 'error', '-y', '-f', 'png_pipe', '-i', '-', '-q:v', '3', files[i]], {
    input: Buffer.from(url.split(',')[1], 'base64'),
  });
}
await studio.close();
