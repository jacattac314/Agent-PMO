// node --test .claude/skills/watch-app/watch.test.mjs   (needs Playwright; about 15 seconds)
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const tool = fileURLToPath(new URL('./watch.mjs', import.meta.url)), dir = mkdtempSync(join(tmpdir(), 'watch-test-'));
after(() => rmSync(dir, { recursive: true, force: true }));
const start = (name, ...args) => {
  const p = spawn(process.execPath, [tool, ...args, '--out', join(dir, name)], { cwd: dir }); let said = '';
  for (const s of [p.stdout, p.stderr]) s.on('data', (d) => { said += d; });
  return { p, done: new Promise((ok) => p.on('close', (code) => ok({ code, said }))) };
};
const watch = (...args) => start(...args).done;
const log = (name) => readFileSync(join(dir, name, 'log.txt'), 'utf8');
const page = (name, html) => { writeFileSync(join(dir, name), html); return `file://${join(dir, name)}`; };
const server = (port, reply) => `"${process.execPath}" -e "require('http').createServer((q,r)=>r.end(${reply})).listen(${port},'127.0.0.1')"`;
const port = () => new Promise((ok) => { const s = createServer().listen(0, '127.0.0.1', () => { const { port: n } = s.address(); s.close(() => ok(n)); }); });
const running = (text) => spawnSync('pgrep', ['-f', text]).status === 0;

describe('watch', { concurrency: 4 }, () => {
  test('shows a page that breaks and then stands still', async () => {
    const url = page('breaks.html', '<h1 id=n>0</h1><button id=b>Go</button><script>let k=0;const i=setInterval(()=>{n.textContent=++k},100);b.onclick=()=>{clearInterval(i);setTimeout(()=>{null.x},100)}</script>');
    const r = await watch('breaks', '--url', url, '--seconds', '4', '--do', "await page.waitForTimeout(1500); await page.click('#b')");
    assert.equal(r.code, 1, r.said); assert.match(r.said, /5 pictures/); assert.match(r.said, /Nothing changed on screen: 2\.\d to 4\.\d s/);
    assert.match(log('breaks'), /PROBLEM page error: TypeError/); assert.ok(existsSync(join(dir, 'breaks', 'sheet-1.png')));
  });
  test('says so when a page locks up', async () => {
    const r = await watch('locks', '--url', page('locks.html', '<h1>Hi</h1><script>setTimeout(()=>{for(;;);},700)</script>'), '--seconds', '2');
    assert.equal(r.code, 1, r.said); assert.match(r.said, /did not respond/);
  });
  test('starts the program, waits for it, and stops it afterwards', async () => {
    const n = await port(), r = await watch('serves', '--run', server(n, "'hello'"), '--url', `http://127.0.0.1:${n}/`, '--seconds', '1');
    assert.equal(r.code, 0, r.said); assert.equal(running(`listen\\(${n},`), false);
  });
  test('will not picture an old copy on the same port', async () => {
    const s = createServer((c) => c.end()).listen(0, '127.0.0.1'); await new Promise((ok) => s.on('listening', ok));
    const { port: n } = s.address(), r = await watch('busy', '--run', server(n, "'new'"), '--url', `http://127.0.0.1:${n}/`); s.close();
    assert.equal(r.code, 2); assert.match(r.said, /already answers/);
  });
  test('reports a program that ends before it answers', async () => {
    const r = await watch('dies', '--run', 'echo bad config >&2; exit 3', '--url', `http://127.0.0.1:${await port()}/`);
    assert.equal(r.code, 2); assert.match(r.said, /ended before/); assert.match(log('dies'), /bad config[\s\S]*exit 3/);
  });
  test('stops the program when interrupted', async () => {
    const n = await port(), w = start('stops', '--run', server(n, "'hello'"), '--url', `http://127.0.0.1:${n}/`, '--seconds', '60');
    while (!existsSync(join(dir, 'stops', 'frames', '0001.0s.png'))) await new Promise((ok) => setTimeout(ok, 100));
    w.p.kill('SIGINT'); await w.done; assert.equal(running(`listen\\(${n},`), false);
  });
  const screen = process.platform === 'linux' && ['Xvfb', 'import', 'xterm'].every((c) => spawnSync('which', [c]).status === 0);
  test('pictures a terminal program on its own screen', { skip: !screen && 'needs Linux with Xvfb, ImageMagick and xterm' }, async () => {
    const r = await watch('term', '--run', "xterm -e 'for i in 1 2 3; do echo step $i; sleep 1; done; sleep 9'", '--screen', '--seconds', '5');
    assert.equal(r.code, 0, r.said); assert.match(r.said, /6 pictures/); assert.match(r.said, /Nothing changed on screen/);
  });
});
