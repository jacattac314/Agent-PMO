/* Made-up event streams for tests and for looking at states on demand. No agent runs here, and every screen that uses them says so. */
(function (root, make) { const api = make(); if (typeof module === 'object' && module.exports) module.exports = api; else root.EC_FIXTURES = api; })(typeof self === 'undefined' ? this : self, function () {
  const ALL = ['claude', 'gemini', 'codex', 'grok', 'local', 'muse'], LABEL = { claude: 'Claude', gemini: 'Gemini', codex: 'Codex', grok: 'Grok', local: 'Local', muse: 'Muse' };
  function build(ids, plan) {
    const out = []; let t = 0;
    const at = (when, event, data = {}) => out.push({ t: when, event, data });
    at(0, 'run.started', { run: 'test', goal: 'Test events', agents: ids.map((id) => ({ id, label: LABEL[id], family: id })) });
    const write = (id, stage, from, secs, chars) => {
      at(from, 'agent.started', { agent: id, stage });
      for (let k = 1.2; k < secs; k += 0.25) at(from + k, 'agent.delta', { agent: id, chars: Math.round(chars * 0.25 / (secs - 1.2)) });
      at(from + secs, 'agent.finished', { agent: id, stage });
    };
    const stage = (name, who, secs, chars) => { who.forEach((id, i) => write(id, name, t, secs + i * 0.7, chars)); t += secs + who.length * 0.7; };
    plan({ at: (e, d) => at(t, e, d), wait: (s) => (t += s), stage, write: (id, s, secs, chars) => write(id, s, t, secs, chars), ids });
    out.sort((a, b) => a.t - b.t);
    out.forEach((e, i) => { e.id = i + 1; });
    return out;
  }
  const checks = (r, fail) => { r.at('verify.started', { total: 13 }); for (let i = 1; i <= 13; i++) { r.wait(0.12); r.at('check.result', { ok: i !== fail, done: i, total: 13 }); } r.wait(0.1); r.at(fail ? 'verify.failed' : 'verify.passed', { passed: fail ? 12 : 13, total: 13 }); r.wait(0.1); r.at('run.finished', {}); };
  const argue = (r) => { r.at('debate.started'); r.stage('review', r.ids, 4, 900); r.at('collaboration.started'); r.stage('revise', r.ids, 4, 1500); r.stage('vote', r.ids, 1.6, 80); };
  const agree = (r) => { r.ids.forEach((id) => r.at('agent.vote', { agent: id, choice: r.ids[0] })); r.at('consensus.reached', { choice: r.ids[0] }); r.wait(0.3); checks(r); };
  const full = (r) => { r.stage('draft', r.ids, 5, 2200); argue(r); agree(r); };
  const talk = 'The mini-table only counts matches between the teams that are level on points. Everything else is ignored at that step, then overall goal difference decides.';
  const CASES = {
    one: ['One agent, streamed reply', () => build(['claude'], (r) => { const w = talk.split(/(?<= )/); r.write('claude', 'answer', w.length * 0.12 + 2, 1500); r.wait(1.4); w.forEach((x) => { r.wait(0.12); r.at('reply.delta', { text: x }); }); r.wait(1); r.at('run.finished', {}); })],
    two: ['Two agents', () => build(['claude', 'gemini'], full)],
    three: ['Three agents', () => build(['claude', 'gemini', 'codex'], full)],
    six: ['Six agents', () => build(ALL, full)],
    split: ['Agents disagree', () => build(['claude', 'gemini', 'codex'], (r) => { r.stage('draft', r.ids, 4, 2000); argue(r); r.ids.forEach((id) => r.at('agent.vote', { agent: id, choice: id })); r.at('consensus.failed', { reason: 'three different votes' }); r.wait(0.2); r.at('run.finished', {}); })],
    checkfail: ['Agreed, but a check fails', () => build(['claude', 'local'], (r) => { r.stage('draft', r.ids, 4, 2000); argue(r); r.ids.forEach((id) => r.at('agent.vote', { agent: id, choice: 'claude' })); r.at('consensus.reached', { choice: 'claude' }); r.wait(0.3); checks(r, 7); })],
    drop: ['One agent fails', () => build(['claude', 'codex', 'local'], (r) => { r.write('codex', 'draft', 1.5, 0); r.wait(1.6); r.at('agent.failed', { agent: 'codex', reason: 'temporarily unavailable' }); r.ids = ['claude', 'local']; r.stage('draft', r.ids, 5, 2200); argue(r); agree(r); })],
    cancel: ['Stopped by you', () => build(['claude', 'gemini', 'grok'], (r) => { r.stage('draft', r.ids, 4, 2000); r.at('debate.started'); r.ids.forEach((id) => r.write(id, 'review', 6, 900)); r.wait(3.2); r.at('run.cancelled', {}); })],
    error: ['The run fails', () => build(['claude'], (r) => { r.write('claude', 'answer', 1.8, 60); r.wait(1.9); r.at('agent.failed', { agent: 'claude', reason: 'timed out' }); r.at('run.failed', { reason: 'the only agent timed out' }); })],
    lost: ['Connection drops, then returns', () => build(['gemini', 'local'], (r) => { r.stage('draft', r.ids, 3, 1500); r.at('stream.lost', {}); r.wait(3); r.at('stream.open', {}); argue(r); agree(r); })],
  };
  return { CASES, ALL, make: (k) => CASES[k][1]() };
});
