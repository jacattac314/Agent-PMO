// Renders film.js to agent-pmo.mp4: node docs/showcase/render.mjs [fps] [workers]
// Needs Playwright with Chromium, and ffmpeg. Each worker draws its own stretch of frames, then the pieces are joined.
import { spawn, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { cpus, tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const { chromium } = createRequire(import.meta.url)('playwright');
const here = fileURLToPath(new URL('.', import.meta.url));
const fps = Number(process.argv[2] || 60), workers = Number(process.argv[3] || Math.max(1, cpus().length - 1));
const font = (file) => `url(data:font/woff2;base64,${readFileSync(join(here, 'fonts', file)).toString('base64')})`;
const tmp = mkdtempSync(join(tmpdir(), 'agent-pmo-film-'));

async function open(browser) {
  const page = await browser.newPage();
  await page.setContent(`<style>@font-face{font-family:Geist;src:${font('geist.woff2')};font-weight:100 900}
    @font-face{font-family:"Geist Mono";src:${font('geist-mono.woff2')};font-weight:100 900}</style><canvas width="1920" height="1080"></canvas>`);
  await page.addScriptTag({ path: join(here, 'film.js') });
  const total = await page.evaluate(async () => {
    const loaded = await Promise.all(['400 40px Geist', '500 40px Geist', '600 40px Geist', '400 40px "Geist Mono"'].map((f) => document.fonts.load(f)));
    if (loaded.some((f) => !f.length)) throw new Error('A font did not load');
    window.ctx = document.querySelector('canvas').getContext('2d');
    return window.Film.DURATION;
  });
  return { page, total };
}

async function stretch(n) {
  const browser = await chromium.launch();
  try {
    const { page, total } = await open(browser);
    const frames = Math.round(total * fps), from = Math.floor((frames * n) / workers), to = Math.floor((frames * (n + 1)) / workers);
    const file = join(tmp, `${n}.mp4`);
    const ff = spawn('ffmpeg', ['-y', '-loglevel', 'error', '-f', 'image2pipe', '-c:v', 'mjpeg', '-framerate', String(fps), '-i', '-',
      '-vf', 'scale=in_range=full:out_range=tv:out_color_matrix=bt709,format=yuv420p', '-c:v', 'libx264', '-preset', 'medium', '-crf', '19', '-tune', 'animation',
      '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-threads', '1', file], { stdio: ['pipe', 'inherit', 'inherit'] });
    const closed = new Promise((ok, bad) => ff.on('close', (code) => (code ? bad(new Error(`ffmpeg stopped with ${code}`)) : ok())));
    for (let i = from; i < to; i++) {
      const jpeg = await page.evaluate((t) => { window.Film.draw(window.ctx, t); return document.querySelector('canvas').toDataURL('image/jpeg', 1).slice(23); }, i / fps);
      if (!ff.stdin.write(Buffer.from(jpeg, 'base64'))) await new Promise((ok) => ff.stdin.once('drain', ok));
    }
    ff.stdin.end();
    await closed;
    return file;
  } finally { await browser.close(); }
}

try {
  const files = await Promise.all(Array.from({ length: workers }, (_, n) => stretch(n)));
  const list = join(tmp, 'list.txt');
  writeFileSync(list, files.map((f) => `file '${f}'`).join('\n'));
  const done = spawnSync('ffmpeg', ['-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', list, '-c', 'copy', '-movflags', '+faststart', join(here, 'agent-pmo.mp4')], { stdio: 'inherit' });
  if (done.status) throw new Error('Joining the pieces failed');
  console.log(`Wrote ${join(here, 'agent-pmo.mp4')}`);
} finally { rmSync(tmp, { recursive: true, force: true }); }
