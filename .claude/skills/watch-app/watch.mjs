// Launches a program, takes a picture of it every second, and lays the pictures out in time order.
// Usage: node watch.mjs --help. Needs Node 20 or later, and Playwright with Chromium.
import { spawn, spawnSync } from 'node:child_process';
import { createWriteStream, existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { connect } from 'node:net';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { parseArgs } from 'node:util';

const HELP = `Launch a program, take a picture every second, and lay the pictures out in time order.

  Web page          node watch.mjs --run "npm run dev" --url http://localhost:3000
  Already running   node watch.mjs --url http://localhost:3000
  Desktop program   node watch.mjs --run "python3 app.py" --screen       (Linux, on a private virtual screen)
  Terminal program  node watch.mjs --run "xterm -e ./menu.sh" --screen   (Linux)
  Anything else     node watch.mjs --run "..." --shot "COMMAND {file}"   (your own command that saves a PNG)

  --seconds 10      how long to watch
  --every 1         seconds between pictures, 0.2 at the least
  --size 1280x800   window size; 390x844 is a phone
  --do "JS"         steps to take on a web page while watching, such as "await page.click('#play')"
  --wait 60         seconds to wait for --url to answer
  --out DIR         where to put the pictures; a new temporary folder if left out

Ends with 0 when nothing went wrong, 1 when it saw a problem, 2 when it could not start.`;

const stop = (message) => { throw Object.assign(new Error(message), { expected: true }); };
const cleanup = [];

async function main() {
  let o;
  try {
    o = parseArgs({ options: { run: { type: 'string' }, url: { type: 'string' }, screen: { type: 'boolean' }, shot: { type: 'string' }, do: { type: 'string' }, out: { type: 'string' }, help: { type: 'boolean' },
      seconds: { type: 'string', default: '10' }, every: { type: 'string', default: '1' }, size: { type: 'string', default: '1280x800' }, wait: { type: 'string', default: '60' } } }).values;
  } catch (e) { stop(`${e.message}\n\n${HELP}`); }
  if (o.help) { console.log(HELP); return 0; }
  const seconds = Number(o.seconds), every = Number(o.every), wait = Number(o.wait), [width, height] = o.size.split('x').map(Number);
  if ([o.url, o.screen, o.shot].filter(Boolean).length !== 1) stop('Give exactly one of --url, --screen or --shot. See --help.');
  if (!(seconds > 0) || !(every >= 0.2) || !(wait > 0) || !(width > 0) || !(height > 0)) stop('--seconds, --wait and --size must be above zero, and --every at least 0.2.');
  if (o.screen && !o.run) stop('--screen starts with an empty screen, so it needs --run.');
  if (o.shot && !o.shot.includes('{file}')) stop('--shot needs {file} where the picture should be saved.');
  if (o.do && !o.url) stop('--do only works with --url.');

  let chromium;
  try { ({ chromium } = createRequire(import.meta.url)('playwright')); } catch {
    try { ({ chromium } = createRequire(resolve('package.json'))('playwright')); } catch { stop('Playwright is missing. With the owner\'s approval: npm install --save-dev playwright && npx playwright install chromium'); }
  }

  const out = o.out ? resolve(o.out) : mkdtempSync(join(tmpdir(), 'watch-app-'));
  if (existsSync(join(out, 'frames'))) stop(`${out} already holds pictures. Choose another folder.`);
  mkdirSync(join(out, 'frames'), { recursive: true });
  const file = createWriteStream(join(out, 'log.txt')), began = performance.now(), problems = [], marks = [];
  let zero = null, over = false;
  const at = () => (performance.now() - (zero ?? began)) / 1000;
  /** Notes something in log.txt. A problem is also counted, and marked on the picture that follows it. */
  const note = (text, problem = false) => {
    const t = at(), line = `[${zero === null ? 'before' : `${t.toFixed(1)} s`}] ${problem ? 'PROBLEM ' : ''}${text}`;
    file.write(`${line}\n`);
    if (problem) { problems.push(line); marks.push(t); }
  };

  const env = { ...process.env };
  if (o.screen) {
    if (process.platform !== 'linux') stop('--screen needs Linux. On a Mac use --shot "screencapture -x {file}", which pictures the whole main screen, other windows included.');
    for (const need of ['Xvfb', 'import']) if (spawnSync('which', [need]).status !== 0) stop(`--screen needs ${need === 'Xvfb' ? 'Xvfb' : 'ImageMagick'}.`);
    const x = spawn('Xvfb', ['-displayfd', '3', '-screen', '0', `${width}x${height}x24`, '-nolisten', 'tcp'], { stdio: ['ignore', 'ignore', 'ignore', 'pipe'] });
    cleanup.push(() => x.kill());
    env.DISPLAY = `:${String(await new Promise((ok, no) => { x.stdio[3].once('data', ok); x.once('exit', () => no(new Error('The virtual screen did not start.'))); })).trim()}`;
    delete env.WAYLAND_DISPLAY;
  }

  const where = o.url && !o.url.startsWith('file:') ? new URL(o.url) : null;
  const answers = () => new Promise((done) => {
    const s = connect({ host: where.hostname.replace(/^\[|\]$/g, ''), port: Number(where.port) || (where.protocol === 'https:' ? 443 : 80) });
    s.setTimeout(1000, () => { s.destroy(); done(false); }).once('connect', () => { s.destroy(); done(true); }).once('error', () => done(false));
  });
  // An old copy on the same port would be pictured in place of the program just changed.
  if (o.run && where && await answers()) stop(`Something already answers at ${where.origin}. Stop it, or leave out --run to watch that one.`);

  let ended = false;
  if (o.run) {
    const p = spawn(o.run, { shell: true, detached: true, env, stdio: ['ignore', 'pipe', 'pipe'] }); // its own group, so its children stop with it
    const alive = () => { try { process.kill(-p.pid, 0); return true; } catch { return false; } };
    cleanup.push(async () => {
      over = true;
      for (const [signal, tries] of [['SIGTERM', 30], ['SIGKILL', 10]]) { if (!alive()) return; try { process.kill(-p.pid, signal); } catch { return; } for (let i = 0; i < tries && alive(); i++) await sleep(100); }
    });
    for (const s of [p.stdout, p.stderr]) { let rest = ''; s.setEncoding('utf8').on('data', (d) => { const lines = (rest + d).split('\n'); rest = lines.pop(); for (const l of lines) note(`program: ${l}`); }).on('end', () => rest && note(`program: ${rest}`)); }
    p.on('exit', (code, signal) => { ended = true; if (!over) note(`program ended by itself (${signal ?? `exit ${code}`})`, code !== 0); });
  }
  if (where) {
    while (!(await answers())) {
      if (ended) stop(`The program ended before ${where.origin} answered. Its output is in ${join(out, 'log.txt')}`);
      if (at() > wait) stop(`${where.origin} did not answer within ${wait} s. The program's output is in ${join(out, 'log.txt')}`);
      await sleep(150);
    }
  }

  // Left on, Playwright's own handlers would exit before the program is stopped.
  const browser = await chromium.launch({ handleSIGINT: false, handleSIGTERM: false, handleSIGHUP: false }).catch((e) => stop(`Chromium did not start: ${e.message.split('\n')[0]}`));
  cleanup.push(() => browser.close());
  let page, steps = null;
  if (o.url) {
    page = await browser.newPage({ viewport: { width, height }, ignoreHTTPSErrors: true });
    page.on('pageerror', (e) => note(`page error: ${e.stack || e.message}`, true));
    page.on('crash', () => note('the page crashed', true));
    page.on('console', (m) => note(`console ${m.type()}: ${m.text()}`, m.type() === 'error'));
    page.on('requestfailed', (r) => note(`request failed: ${r.method()} ${r.url()} ${r.failure()?.errorText}`));
    page.on('response', (r) => r.status() >= 400 && note(`HTTP ${r.status()}: ${r.request().method()} ${r.url()}`, r.status() >= 500));
    page.on('dialog', (d) => { note(`dialog dismissed: ${d.message()}`); d.dismiss().catch(() => {}); });
    page.on('popup', (w) => note(`opened another window, which is not pictured: ${w.url()}`));
    await page.goto(o.url, { waitUntil: 'commit' }).catch((e) => stop(`${o.url} did not open: ${e.message.split('\n')[0]}`));
  }
  const take = async (path) => {
    if (o.url) return page.screenshot({ path, timeout: 5000, caret: 'initial' });
    const [command, args] = o.screen ? ['import', ['-display', env.DISPLAY, '-window', 'root', path]] : ['/bin/sh', ['-c', o.shot.replaceAll('{file}', `'${path.replaceAll("'", "'\\''")}'`)]];
    const shot = spawn(command, args, { env, stdio: ['ignore', 'ignore', 'pipe'], timeout: 10000 });
    let said = ''; shot.stderr.on('data', (d) => { said += d; });
    const code = await new Promise((done, no) => shot.on('close', done).on('error', no));
    if (code !== 0 || !existsSync(path)) throw new Error(said.trim() || `the picture command ended with ${code}`);
  };

  zero = performance.now();
  if (o.do) {
    steps = 'running';
    const run = new (async () => {}).constructor('page', o.do);
    page.waitForLoadState('load').then(() => run(page)).then(() => { steps = 'done'; note('steps finished'); }, (e) => { if (!over) { steps = 'failed'; note(`steps failed: ${e.message}`, true); } });
  }
  const frames = [];
  for (let i = 0; i * every <= seconds + 1e-6; i = Math.max(i + 1, Math.ceil(at() / every))) { // a slow picture skips a turn instead of delaying the rest
    await sleep(Math.max(0, (i * every - at()) * 1000));
    const t = at(), path = join(out, 'frames', `${t.toFixed(1).padStart(6, '0')}s.png`), last = ended;
    try { await take(path); frames.push({ t, path }); } catch (e) { note(`no picture: ${/Timeout/.test(e.message) ? 'the page did not respond for 5 s' : e.message.split('\n')[0]}`, true); }
    if (last && !o.url) break;
  }
  if (steps === 'running') note(`steps had not finished after ${seconds} s`, true);
  over = true;
  if (!frames.length) stop(`No picture could be taken. See ${join(out, 'log.txt')}`);

  // Lay the pictures out, and measure how much of each one differs from the one before it.
  const tall = height > width, cols = tall ? 5 : 3, rows = tall ? 2 : 4, per = cols * rows, cell = tall ? 300 : 500;
  const desk = await browser.newPage(), sheets = [], still = [];
  await desk.setContent('<canvas></canvas>');
  for (let s = 0; s < frames.length; s += per) {
    const part = frames.slice(s, s + per);
    for (const [i, f] of part.entries()) {
      const before = frames[s + i - 1]?.t ?? -Infinity, next = frames[s + i + 1]?.t ?? Infinity;
      f.bad = marks.some((m) => m > before && (m <= f.t || next === Infinity));
      f.changed = await desk.evaluate(async ({ src, i, n, t, bad, cols, cell }) => {
        const img = new Image(); img.src = src; await img.decode();
        const w = img.naturalWidth, h = img.naturalHeight, now = new OffscreenCanvas(w, h).getContext('2d', { willReadFrequently: true }); now.drawImage(img, 0, 0);
        const data = now.getImageData(0, 0, w, h).data, old = window.old; let diff = null;
        if (old && old.length === data.length) { diff = 0; for (let k = 0; k < data.length; k += 4) if (data[k] !== old[k] || data[k + 1] !== old[k + 1] || data[k + 2] !== old[k + 2]) diff++; diff /= w * h; }
        window.old = data;
        const c = document.querySelector('canvas'), g = c.getContext('2d'), ch = Math.round((cell * h) / w), pad = 8, cap = 26;
        if (i === 0) { c.width = Math.min(n, cols) * (cell + pad) + pad; c.height = Math.ceil(n / cols) * (ch + cap + pad) + pad; g.fillStyle = '#777'; g.fillRect(0, 0, c.width, c.height); }
        const x = pad + (i % cols) * (cell + pad), y = pad + Math.floor(i / cols) * (ch + cap + pad);
        g.fillStyle = bad ? '#b00020' : '#1f4fbf'; g.fillRect(x, y, cell, cap); g.fillStyle = '#fff'; g.font = '15px sans-serif'; g.textBaseline = 'middle';
        const pct = diff === null ? '' : diff === 0 ? 'no change' : diff < 0.001 ? 'under 0.1% changed' : `${(diff * 100).toFixed(1)}% changed`;
        g.fillText([`${t.toFixed(1)} s`, pct, bad ? 'problem, see log' : ''].filter(Boolean).join('   '), x + 8, y + cap / 2 + 1);
        g.imageSmoothingQuality = 'high'; g.drawImage(img, x, y + cap, cell, ch);
        return diff;
      }, { src: `data:image/png;base64,${readFileSync(f.path).toString('base64')}`, i, n: part.length, t: f.t, bad: f.bad, cols, cell });
      if (f.changed === 0) { const run = still.at(-1); if (run && run[1] === frames[s + i - 1].t) run[1] = f.t; else still.push([frames[s + i - 1].t, f.t]); }
    }
    const path = join(out, `sheet-${sheets.length + 1}.png`);
    writeFileSync(path, Buffer.from((await desk.evaluate(() => document.querySelector('canvas').toDataURL('image/png'))).split(',')[1], 'base64'));
    sheets.push(`  ${path}   ${part[0].t.toFixed(1)} to ${part.at(-1).t.toFixed(1)} s`);
  }

  console.log(`${frames.length} pictures. Look at every sheet:\n${sheets.join('\n')}\nFull size: ${join(out, 'frames')}\nOutput and errors: ${join(out, 'log.txt')}`);
  if (still.length) console.log(`Nothing changed on screen: ${still.map(([a, b]) => `${a.toFixed(1)} to ${b.toFixed(1)} s`).join(', ')}`);
  console.log(problems.length ? `${problems.length} problem${problems.length > 1 ? 's' : ''}:\n${problems.slice(0, 10).map((p) => `  ${p.split('\n')[0]}`).join('\n')}${problems.length > 10 ? '\n  and more in the log' : ''}` : 'No errors were reported. That does not mean the pictures are right.');
  return problems.length ? 1 : 0;
}

const tidy = async () => { while (cleanup.length) await Promise.resolve(cleanup.pop()()).catch(() => {}); };
for (const s of ['SIGINT', 'SIGTERM', 'SIGHUP']) process.on(s, () => tidy().then(() => process.exit(2)));
const code = await main().catch((e) => { console.error(e.expected ? e.message : e); return 2; });
await tidy();
process.exit(code);
