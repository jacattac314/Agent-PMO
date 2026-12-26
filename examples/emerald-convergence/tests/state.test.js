const test = require('node:test'), assert = require('node:assert/strict');
const EC = require('../emerald-convergence.js'), FX = require('../fixtures.js');
const play = (events, until = Infinity) => events.filter((e) => e.t <= until).reduce(EC.reduce, EC.initial());
const phases = (events) => { let s = EC.initial(); const out = []; for (const e of events) { s = EC.reduce(s, e); if (s.phase !== out.at(-1)) out.push(s.phase); } return out; };
const start = (...ids) => ({ event: 'run.started', t: 0, data: { agents: ids.map((id) => ({ id })) } });
const ev = (event, data = {}, t = 1) => ({ event, t, data });
const from = (...list) => list.reduce(EC.reduce, EC.initial());

test('the loop is the V10 formula, point for point', () => {
  // the original, as written in the Agents page, at x=0 y=0
  const emSig = (span, amount, ph, u) => { const s = span / 100, env = Math.pow(Math.sin(Math.PI * u), 1.35), edge = Math.min(1, u * 15, (1 - u) * 15), tap = edge * edge * (3 - 2 * edge), h = (1.5 + 10 * env) * tap * amount * s, w = (3.7 + 2.8 * env) * tap * amount * s, a = u * 20 * Math.PI + ph; return [span * u + w * Math.sin(a), 0 - h * (1 - Math.cos(a))]; };
  for (const span of [104, 228]) for (const amount of [0.4, 1]) for (const ph of [0, 2.4]) for (let k = 0; k <= 180; k++) assert.deepEqual(EC.v10(k / 180, span, amount, ph).map((v) => v + 0), emSig(span, amount, ph, k / 180).map((v) => v + 0));
});
for (const k of ['two', 'three', 'six', 'drop', 'lost']) test(`${k}: every stage happens in order and ends verified`, () => assert.deepEqual(phases(FX.make(k)), ['thinking', 'debate', 'collaboration', 'consensus', 'checking', 'verified']));
test('one agent answers without any claim of agreement or checking', () => { assert.deepEqual(phases(FX.make('one')), ['thinking', 'answered']); assert.equal(EC.describe(play(FX.make('one'))), 'Answered, not checked'); });
test('disagreement never becomes consensus', () => { const s = play(FX.make('split')); assert.equal(s.phase, 'unresolved'); assert.equal(s.agreed, false); assert.equal(EC.describe(s), 'No agreement'); });
test('a failed check never becomes verified', () => { const s = play(FX.make('checkfail')); assert.equal(s.phase, 'failed'); assert.match(EC.describe(s), /12 of 13/); });
test('stopping and failing end the run, and later events change nothing', () => {
  for (const [k, p] of [['cancel', 'cancelled'], ['error', 'failed']]) { const s = play(FX.make(k)); assert.equal(s.phase, p); assert.equal(from(...FX.make(k), ev('verify.passed', {}, 99), ev('consensus.reached', {}, 99)).phase, p); }
});
test('a claimed consensus the votes don’t support is refused', () => {
  assert.equal(from(start('claude', 'gemini'), ev('consensus.reached')).phase, 'unresolved');
  assert.equal(from(start('claude', 'gemini'), ev('agent.vote', { agent: 'claude', choice: 'claude' }), ev('consensus.reached')).phase, 'unresolved');
  assert.equal(from(start('claude'), ev('agent.vote', { agent: 'claude', choice: 'claude' }), ev('consensus.reached')).phase, 'unresolved');
});
test('a claimed pass the checks don’t support is refused', () => {
  assert.equal(from(start('claude'), ev('verify.passed')).phase, 'unresolved');
  assert.equal(from(start('claude'), ev('verify.started', { total: 2 }), ev('check.result', { ok: true }), ev('verify.passed')).phase, 'unresolved');
  assert.equal(from(start('claude'), ev('verify.started', { total: 1 }), ev('check.result', { ok: false }), ev('verify.passed')).phase, 'unresolved');
  assert.equal(from(start('claude', 'gemini'), ev('verify.started', { total: 1 }), ev('check.result', { ok: true }), ev('verify.passed')).phase, 'unresolved');
});
test('only agents that took part appear', () => assert.deepEqual(play(FX.make('two')).order, ['claude', 'gemini']));
test('a failed agent stays listed and stops counting', () => { const s = play(FX.make('drop')); assert.equal(s.agents.codex.status, 'failed'); assert.match(EC.spoken(s), /Codex failed/); });
test('agreement comes from work and votes, not from time', () => {
  const base = from(start('claude', 'gemini'), ev('debate.started'), ev('collaboration.started'));
  assert.equal(EC.agreement(base), EC.agreement(EC.reduce(base, ev('agent.delta', { agent: 'claude', chars: 9 }, 500))));
  const one = EC.reduce(base, ev('agent.vote', { agent: 'claude', choice: 'x' })), both = EC.reduce(one, ev('agent.vote', { agent: 'gemini', choice: 'x' })), split = EC.reduce(one, ev('agent.vote', { agent: 'gemini', choice: 'y' }));
  assert.ok(EC.agreement(both) > EC.agreement(split)); assert.ok(EC.agreement(both) < 1);
});
test('events resent after a reconnect are not counted twice', () => {
  const all = FX.make('two').filter((e) => !e.event.startsWith('stream')), twice = all.flatMap((e, i) => (i % 9 === 8 ? [e, ...all.slice(i - 4, i + 1)] : [e]));
  assert.deepEqual(play(twice), play(all));
});
test('a lost connection says so and recovers', () => {
  const s = from(start('claude'), ev('stream.lost')); assert.equal(EC.describe(s), 'Connection lost. Reconnecting'); assert.equal(EC.reduce(s, ev('stream.open')).offline, false);
});
test('unknown events and events before a run are harmless', () => { assert.equal(from(ev('verify.passed')).phase, 'idle'); assert.equal(from(start('claude'), ev('job_updated', { x: 1 })).phase, 'thinking'); });
