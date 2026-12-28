// The studio: a local server for the sources, and the installed Chrome to draw
// on a canvas. Used by the renderer, the posters and the contact sheets.
import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { extname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

export const W = 1920;
export const H = 1080;
const HERE = fileURLToPath(new URL('.', import.meta.url));
const TYPES = {
  '.mjs': 'text/javascript',
  '.js': 'text/javascript',
  '.html': 'text/html',
  '.woff2': 'font/woff2',
  '.svg': 'image/svg+xml',
};

/** Open the film in Chrome. `onFrame(n, rgba)` receives what the page sends. */
export async function open({ cut = process.env.CUT || 'short', onFrame = async () => {} } = {}) {
  const server = createServer(async (request, response) => {
    const { pathname } = new URL(request.url, 'http://studio');
    try {
      if (request.method === 'POST') {
        const parts = [];
        for await (const part of request) parts.push(part);
        await onFrame(Number(pathname.split('/').pop()), Buffer.concat(parts));
        return response.writeHead(204).end();
      }
      const body = await readFile(pathname === '/logo.svg' ? join(HERE, '../logo-black.svg') : join(HERE, pathname));
      response.writeHead(200, { 'content-type': TYPES[extname(pathname)] ?? 'application/octet-stream' }).end(body);
    } catch {
      response.writeHead(404).end();
    }
  });
  // Chrome keeps spare connections; one that the server had closed would lose a frame.
  server.keepAliveTimeout = server.requestTimeout = 0;
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const browser = await chromium.launch({
    channel: 'chrome',
    args: ['--use-angle=metal', '--enable-gpu', '--ignore-gpu-blocklist', '--js-flags=--expose-gc'],
  });
  const page = await browser.newPage({ viewport: { width: W, height: H } });
  const failed = new Promise((_, reject) => page.on('pageerror', reject));
  failed.catch(() => {});
  await page.goto(`http://127.0.0.1:${server.address().port}/stage/index.html?cut=${cut}`);
  await Promise.race([page.waitForFunction(() => window.ready, null, { timeout: 20000 }), failed]);
  return {
    page,
    failed,
    async close() {
      await browser.close();
      server.close();
    },
  };
}
