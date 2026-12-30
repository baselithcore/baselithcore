// Join a rendered picture and its mix into the MP4 that the docs serve.
//   CUT=short|long|release node export.mjs master.mkv mix.wav|original.mp4 [film.mp4]
import { extname } from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { cut, duration } from './film.mjs';

const [
  picture,
  sound,
  out = fileURLToPath(
    new URL(
      `../../mkdocs-site/docs/public/video/baselithcore-${cut === 'release' ? 'agent-intelligence' : cut === 'long' ? 'overview-long' : 'overview'}.mp4`,
      import.meta.url
    )
  ),
] = process.argv.slice(2);
if (!sound) throw Error('Usage: node export.mjs master.mkv mix.wav|original.mp4 [film.mp4]');
const audio = ['.mp4', '.m4a'].includes(extname(sound).toLowerCase())
  ? ['-c:a', 'copy']
  : ['-c:a', 'aac', '-b:a', '160k'];
const { status } = spawnSync(
  'ffmpeg',
  [
    '-v',
    'error',
    '-y',
    '-i',
    picture,
    '-i',
    sound,
    '-map',
    '0:v',
    '-map',
    '1:a',
    '-t',
    String(duration),
    '-c:v',
    'libx264',
    '-preset',
    process.env.CRF ? 'slow' : 'medium',
    '-crf',
    process.env.CRF ?? '24',
    ...(process.env.CRF ? [] : ['-maxrate', '5800k', '-bufsize', '11600k']),
    '-tune',
    'animation',
    '-g',
    '120',
    '-pix_fmt',
    'yuv420p',
    '-x264-params',
    'colorprim=bt709:transfer=bt709:colormatrix=bt709',
    ...audio,
    '-metadata',
    cut === 'release' ? 'title=BaselithCore · Agent Intelligence' : 'title=BaselithCore overview',
    '-metadata:s:a:0',
    'language=eng',
    '-movflags',
    '+faststart',
    out,
  ],
  { stdio: 'inherit' }
);
if (status !== 0) throw Error('FFmpeg stopped');
console.log(out);
