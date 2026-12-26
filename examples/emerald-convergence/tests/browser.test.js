// node --test tests/browser.test.js   (needs Playwright). Time is driven by hand, so 40 seconds of motion runs in a few.
const { test: one, describe, before, after } = require('node:test'), test = one, assert = require('node:assert/strict'), path = require('node:path'), { spawn } = require('node:child_process');
const { chromium } = require('playwright');
const FX = require('../fixtures.js'), URL_ = 'file://' + path.join(__dirname, '..', 'index.html');
let browser; before(async () => { browser = await chromium.launch(); }); after(() => browser.close());

const clock = () => {
  let now = 0, frames = [], timers = [], id = 1; performance.now = () => now;
  window.requestAnimationFrame = (f) => (frames.push([id, f]), id++); window.cancelAnimationFrame = (i) => { frames = frames.filter((x) => x[0] !== i); };
  window.setTimeout = (f, ms = 0) => (timers.push([id, now + ms, f]), id++); window.clearTimeout = (i) => { timers = timers.filter((x) => x[0] !== i); };
  window.pending = () => frames.length;
  window.adv = (s, each) => { for (let k = Math.round(s * 60); k > 0; k--) { now += 1000 / 60; const due = timers.filter((x) => x[1] <= now); timers = timers.filter((x) => x[1] > now); due.forEach((x) => x[2]()); const f = frames; frames = []; f.forEach((x) => x[1](now)); if (each) each(now / 1000); } };
};
async function open(k, { width = 393, height = 760, reduced = false } = {}) {
  const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 2, reducedMotion: reduced ? 'reduce' : 'no-preference' });
  page.errors = []; page.on('pageerror', (e) => page.errors.push(e.message)); await page.addInitScript(clock);
  await page.goto(`${URL_}?case=${k}`); await page.waitForSelector('.ec canvas'); return page;
}
/** Play a whole case, noting every phase shown, how long it stayed, and every height the animation ever had. */
const watch = (page, s) => page.evaluate((s) => {
  const el = document.querySelector('.ec'), out = { phases: [], heights: [], wide: 0, back: false }; let last = '', at = 0, sec = -1;
  adv(s, (t) => {
    if (el.dataset.phase !== last) { if (last) out.phases.at(-1).push(+(t - at).toFixed(2)); last = el.dataset.phase; at = t; out.phases.push([last]); }
    const h = el.getBoundingClientRect().height; if (!out.heights.includes(h)) out.heights.push(h);
    out.wide = Math.max(out.wide, document.documentElement.scrollWidth - innerWidth);
    const c = el.querySelector('.ec-line span').textContent, n = c.includes(':') ? +c.split(':')[0] * 60 + +c.split(':')[1] : parseInt(c); if (n < sec) out.back = true; sec = n;
  }); return out;
}, s);
const seen = (o) => o.phases.map((p) => p[0]);
const line = (page) => page.locator('.ec-line b').textContent();
const FULL = ['thinking', 'debate', 'collaboration', 'consensus', 'checking', 'verified'];
const EXPECT = { one: ['thinking', 'answered'], two: FULL, three: FULL, six: FULL, drop: FULL, lost: FULL, split: ['thinking', 'debate', 'collaboration', 'unresolved'], checkfail: [...FULL.slice(0, 5), 'failed'], cancel: ['thinking', 'debate', 'cancelled'], error: ['thinking', 'failed'] };
const LEAST = { thinking: 1.35, debate: 2.55, collaboration: 2.35, consensus: 1.85, checking: 1.45 };

describe('cases', { concurrency: 3 }, () => { for (const [k, want] of Object.entries(EXPECT)) for (const width of k === 'six' || k === 'three' ? [320, 393] : [360]) test(`${k} at ${width}px`, async () => {
  const p = await open(k, { width }), o = await watch(p, FX.make(k).at(-1).t + 9);
  assert.deepEqual(seen(o), want);
  assert.equal(o.heights.length, 1, `heights ${o.heights}`); assert.ok(o.wide <= 0, 'scrolls sideways'); assert.equal(o.back, false, 'the clock went back');
  for (const [name, secs] of o.phases) if (secs && !['cancel', 'error'].includes(k)) assert.ok(secs >= LEAST[name], `${name} was shown for only ${secs} s`);
  const ids = FX.make(k)[0].data.agents.map((a) => a.label), shown = await p.locator('.ec li').allTextContents();
  assert.equal(shown.length, ids.length); ids.forEach((n, i) => assert.ok(shown[i].replace('✕', '').startsWith(n), shown[i]));
  assert.equal(await p.evaluate(() => [...document.querySelectorAll('.ec li em')].some((e) => e.scrollWidth > e.clientWidth)), false, 'a name is cut off');
  assert.equal(await p.evaluate(() => { const e = document.querySelector('.ec-line b'); return e.scrollWidth > e.clientWidth; }) && k !== 'error', false, 'the status is cut off');
  assert.equal(await p.evaluate(() => pending()), 0, 'still drawing after the end'); assert.deepEqual(p.errors, []); await p.close();
}); });

test('green appears only once agreement or a check is real', async () => {
  const green = (p) => p.evaluate(() => { const c = document.querySelector('.ec canvas'), d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data; let n = 0; for (let i = 0; i < d.length; i += 4) if (d[i + 3] > 90 && d[i] < 60 && d[i + 1] > 180 && d[i + 2] < 190) n++; return n; });
  const good = await open('two'), bad = await open('split'); let max = 0;
  for (let i = 0; i < 12; i++) { await bad.evaluate(() => adv(2.5)); max = Math.max(max, await green(bad)); }
  await good.evaluate(() => adv(10)); assert.equal(await green(good), 0); await good.evaluate(() => adv(25)); assert.ok(await green(good) > 60); assert.equal(max, 0);
  assert.equal(await line(bad), 'No agreement'); assert.equal(await bad.locator('.ec').getAttribute('data-tone'), 'amber'); await good.close(); await bad.close();
});
test('reduced motion shows a still picture for each stage', async () => {
  const p = await open('three', { reduced: true }), snap = () => p.evaluate(() => document.querySelector('.ec canvas').toDataURL());
  await p.evaluate(() => adv(5.9)); const a = await snap(); await p.evaluate(() => adv(0.4)); assert.equal(await line(p), 'Thinking independently');
  const quiet = await p.evaluate(() => { let n = 0; const o = CanvasRenderingContext2D.prototype.clearRect; CanvasRenderingContext2D.prototype.clearRect = function (...x) { n++; return o.apply(this, x); }; adv(1); return n; });
  assert.ok(quiet < 20, `${quiet} redraws in a second`); await p.evaluate(() => adv(4)); assert.notEqual(await snap(), a); assert.equal(await line(p), 'Debating');
  await p.evaluate(() => adv(25)); assert.match(await line(p), /^Verified/); assert.deepEqual(p.errors, []); await p.close();
});
test('a screen reader hears each stage, with the agents named', async () => {
  const p = await open('drop'); await p.evaluate(() => { window.said = []; new MutationObserver(() => said.push(document.querySelector('.ec p.ec-say').textContent)).observe(document.querySelector('.ec p.ec-say'), { childList: true }); });
  for (let i = 0; i < 40; i++) await p.evaluate(() => adv(1)); const said = await p.evaluate(() => said);
  assert.ok(said.some((t) => /^Debating\. Claude .*Codex failed/.test(t)), said.join(' | ')); assert.match(said.at(-1), /^Verified/); assert.ok(said.length < 12); await p.close();
});
test('a long answer doesn’t move the animation inside its bubble', async () => {
  const p = await open('one'), top = () => p.evaluate(() => { const b = document.querySelector('.b.in').getBoundingClientRect(), c = document.querySelector('.ec').getBoundingClientRect(); return [c.top - b.top, c.height]; });
  await p.evaluate(() => adv(3)); const a = await top(); await p.evaluate(() => adv(12)); assert.deepEqual(await top(), a); assert.ok((await p.locator('.say').textContent()).length > 100); await p.close();
});
test('frames are cheap enough for 60 a second', async () => {
  const p = await browser.newPage({ viewport: { width: 393, height: 760 }, deviceScaleFactor: 3 }); await p.goto(`${URL_}?case=six`); await p.waitForTimeout(9000);
  const ms = await p.evaluate(() => { const v = run.view, t = performance.now(); for (let i = 0; i < 200; i++) { v.move(1 / 60, false); v.draw(); } v.c.getImageData(0, 0, 1, 1); return (performance.now() - t) / 200; });
  console.log(`six agents debating: ${ms.toFixed(2)} ms a frame`); assert.ok(ms < 8); await p.close();
});
test('live: send, stream, stop and survive an error against the real server', async () => {
  const srv = spawn('python3', ['-B', '-c', `
import sys,time;sys.path[:0]=['.','tests']
import server,agents
def ask(name,prompt,on_text,cancel,timeout=0):
    if 'boom' in prompt: raise agents.AgentError('no quota left')
    for i in range(400 if 'long' in prompt else 8):
        if cancel.is_set(): raise agents.Cancelled
        on_text('word ',False);time.sleep(.05)
    return {'text':'x','tokens':1,'cost':0}
server.Handler.ask=staticmethod(ask);server.Handler.available=staticmethod(lambda n:n=='local');server.save=lambda r:None
s=server.serve(0);print(s.server_address[1],flush=True);s.serve_forever()`], { cwd: path.join(__dirname, '..') });
  try {
    const port = String(await new Promise((r) => srv.stdout.once('data', r))).trim(), p = await browser.newPage({ viewport: { width: 360, height: 700 } }); p.setDefaultTimeout(8000); await p.goto(`http://127.0.0.1:${port}/?case=two`);
    const go = async (t) => { if (await p.getByRole('button', { name: 'Stop' }).count()) await p.getByRole('button', { name: 'Stop' }).click(); await p.fill('#msg', t); await p.press('#msg', 'Enter'); };
    await p.waitForFunction(() => document.querySelector('.ec')); await go('hello'); await p.waitForFunction(() => document.querySelector('.say').textContent.length > 5);
    await p.waitForFunction(() => document.querySelector('.ec-line b').textContent === 'Answered, not checked'); assert.equal((await p.locator('.say').textContent()).length, 40);
    await go('long'); await p.waitForFunction(() => document.querySelector('.say').textContent.length > 5); await p.getByRole('button', { name: 'Stop' }).click(); await p.waitForFunction(() => document.querySelector('.ec-line b').textContent === 'Stopped');
    await go('boom'); await p.waitForFunction(() => /no quota|only agent/.test(document.querySelector('.say').textContent)); assert.equal(await p.locator('.ec').getAttribute('data-tone'), 'amber');
  } finally { srv.kill(); }
});
