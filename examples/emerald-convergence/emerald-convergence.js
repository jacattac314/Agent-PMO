/* Emerald Convergence: the multi-agent signature for Hermes.
 *
 * Every strand is the Emerald V10 loop. Its shape function is copied unchanged below (`v10`); only the line it rides on moves.
 * Nothing here runs on a script. `reduce` turns real execution events into state, and the drawing follows that state:
 *
 *   coil height     output an agent has written in this stage
 *   coil speed      whether output is arriving right now
 *   phase spread    how far apart the agents are (it closes as they finish revising and as votes agree)
 *   merged emerald  a consensus the recorded votes support
 *   bright fill     checks passed so far
 *   checkmark       a passed verification, and nothing else
 *
 * No dependencies. Use it as <script src> (window.EmeraldConvergence) or with require() in tests.
 */
(function (root, make) {
  const api = make();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.EmeraldConvergence = api;
})(typeof self === 'undefined' ? this : self, function () {
  'use strict';

  const COLORS = {
    emerald: '#00F590', claude: '#E5A078', gemini: '#68D5FF', codex: '#A99CFF', grok: '#DEE4EC', local: '#45BDB5', muse: '#D88BAE',
    amber: '#E8B04B', quiet: '#8A93A0',
  };
  const NAMES = { claude: 'Claude', gemini: 'Gemini', codex: 'Codex', grok: 'Grok', local: 'Local', muse: 'Muse' };

  /* ---------- state ---------- */

  const ORDER = ['idle', 'thinking', 'debate', 'collaboration', 'consensus', 'checking'];
  const ENDED = new Set(['verified', 'answered', 'unresolved', 'failed', 'cancelled']);

  const initial = () => ({
    phase: 'idle', agents: {}, order: [], votes: {}, choice: null, agreed: false, checks: { done: 0, passed: 0, total: 0 },
    turn: null, turns: 0, startedAt: null, endedAt: null, at: 0, reason: '', offline: false, lastId: 0,
  });
  const active = (s) => s.order.filter((id) => s.agents[id].status !== 'failed');

  function agent(id, a, at) {
    const family = COLORS[a.family] ? a.family : COLORS[id] ? id : 'grok';
    return { id, family, shade: a.shade || 0, label: a.label || NAMES[id] || id, status: 'waiting', stage: '', chars: 0, stageChars: 0, lastAt: at, finished: 0 };
  }

  /** One event in, new state out. Pure, so the whole behaviour can be tested without a screen. */
  function reduce(prev, ev) {
    const d = ev.data || {}, at = ev.t == null ? prev.at : ev.t;
    if (ev.event === 'stream.lost') return ENDED.has(prev.phase) ? prev : { ...prev, offline: true };
    if (ev.event === 'stream.open') return { ...prev, offline: false };
    if (ev.event === 'run.started') {
      const s = { ...initial(), phase: 'thinking', startedAt: at, at, lastId: ev.id || 0 };
      for (const a of d.agents || []) { s.agents[a.id] = agent(a.id, a, at); s.order.push(a.id); }
      return s;
    }
    if (prev.phase === 'idle') return prev;
    if (ev.id && ev.id <= prev.lastId) return prev; // a reconnect can resend events
    const s = { ...prev, at, offline: false, lastId: ev.id || prev.lastId };
    if (ENDED.has(prev.phase)) return s;
    const set = (id, patch) => {
      const old = s.agents[id];
      if (!old) s.order = [...s.order, id];
      s.agents = { ...s.agents, [id]: { ...(old || agent(id, d, at)), ...patch } };
    };
    const go = (p) => { if (ORDER.indexOf(p) > ORDER.indexOf(s.phase)) s.phase = p; };
    const end = (p, reason) => { s.phase = p; s.reason = reason || ''; s.endedAt = at; };

    switch (ev.event) {
      case 'agent.started':
        if (d.agent) set(d.agent, { status: 'working', stage: d.stage || '', stageChars: 0, lastAt: at });
        break;
      case 'agent.delta': {
        const a = s.agents[d.agent], n = (d.chars || 0) + (d.thinking || 0);
        if (a && a.status !== 'failed') set(d.agent, { status: 'working', chars: a.chars + n, stageChars: a.stageChars + n, lastAt: at });
        break;
      }
      case 'agent.finished': {
        const a = s.agents[d.agent];
        if (a && a.status !== 'failed') set(d.agent, { status: 'done', lastAt: at, finished: a.finished + 1 });
        if (a && a.stage === 'review') { s.turn = d.agent; s.turns++; } // its argument has landed
        break;
      }
      case 'agent.failed':
        if (d.agent) set(d.agent, { status: 'failed', reason: d.reason || '', lastAt: at });
        break;
      case 'debate.started': if (active(s).length > 1) go('debate'); break;
      case 'collaboration.started': if (active(s).length > 1) go('collaboration'); break;
      case 'agent.vote': s.votes = { ...s.votes, [d.agent]: d.choice }; break;
      case 'consensus.reached': {
        // Believe the votes, not the announcement: every agent still running has to have named the same choice
        const ids = active(s), picks = new Set(ids.map((id) => s.votes[id]));
        if (ids.length > 1 && picks.size === 1 && !picks.has(undefined)) { s.agreed = true; s.choice = d.choice || [...picks][0]; go('consensus'); }
        else end('unresolved', 'the recorded votes don’t agree');
        break;
      }
      case 'consensus.failed': end('unresolved', d.reason || 'the agents didn’t agree'); break;
      case 'verify.started':
        s.checks = { done: 0, passed: 0, total: d.total || 0 };
        if (d.choice) s.choice = d.choice;
        if (s.agreed || active(s).length === 1) go('checking');
        break;
      case 'check.result':
        s.checks = { total: d.total || s.checks.total, done: s.checks.done + 1, passed: s.checks.passed + (d.ok ? 1 : 0) };
        break;
      case 'verify.passed': {
        const c = s.checks, counted = c.total > 0 && c.done === c.total && c.passed === c.total;
        if (s.phase === 'checking' && counted) end('verified');
        else end('unresolved', 'the check results don’t support a pass');
        break;
      }
      case 'verify.failed': end('failed', d.total ? `${d.passed} of ${d.total} checks passed` : 'the checks failed'); break;
      case 'run.finished': end('answered'); break;
      case 'run.cancelled': end('cancelled'); break;
      case 'run.failed': end('failed', d.reason || 'the run stopped'); break;
    }
    return s;
  }

  /** 0 when the agents are fully apart, 1 when they move as one. Measured from finished work and votes, never from time. */
  function agreement(s) {
    if (s.agreed || s.phase === 'verified') return 1;
    if (s.phase !== 'collaboration') return 0;
    const ids = active(s);
    if (ids.length < 2) return 0;
    const count = {};
    for (const id of ids) if (s.votes[id]) count[s.votes[id]] = (count[s.votes[id]] || 0) + 1;
    const top = Math.max(0, ...Object.values(count)) / ids.length;
    const revising = ids.filter((id) => s.agents[id].stage === 'vote' || (s.agents[id].stage === 'revise' && s.agents[id].status === 'done')).length / ids.length;
    return Math.min(0.9, 0.15 + 0.4 * revising + 0.35 * top); // the last step is left for a real consensus
  }

  const WORK = { draft: 'writing', review: 'reviewing', revise: 'revising', vote: 'voting', answer: 'writing' };
  function describe(s) {
    const ids = active(s), n = ids.length, c = s.checks;
    if (s.offline) return 'Connection lost. Reconnecting';
    switch (s.phase) {
      case 'thinking': return n > 1 ? 'Thinking independently' : 'Thinking';
      case 'debate': return 'Debating';
      case 'collaboration': return ids.some((id) => s.agents[id].stage === 'vote') ? 'Voting' : 'Working together';
      case 'consensus': return 'Agreed';
      case 'checking': return c.total ? `Checking ${c.done} of ${c.total}` : 'Checking';
      case 'verified': return `Verified, ${c.passed} of ${c.total} checks`;
      case 'answered': return 'Answered, not checked';
      case 'unresolved': return 'No agreement';
      case 'failed': return c.total && c.done === c.total && c.passed < c.total ? `Not verified, ${c.passed} of ${c.total} checks` : s.reason ? `Not finished: ${s.reason}` : 'Not finished';
      case 'cancelled': return 'Stopped';
      default: return 'Ready';
    }
  }
  function agentWord(s, id) {
    const a = s.agents[id];
    if (a.status === 'failed') return 'failed';
    if (ENDED.has(s.phase)) return s.votes[id] && !s.agreed ? `chose ${(s.agents[s.votes[id]] || {}).label || s.votes[id]}` : a.status === 'working' ? 'stopped' : 'done';
    if (a.status === 'working') return WORK[a.stage] || 'working';
    return a.status === 'done' ? 'done' : 'waiting';
  }
  const spoken = (s) => `${describe(s)}. ` + s.order.map((id) => `${s.agents[id].label} ${agentWord(s, id)}`).join(', ');

  /* ---------- the V10 loop ---------- */

  /** Emerald V10 signature(): 10 twirls above the baseline, tallest mid-span, positive phase, scaled as a whole. Do not edit. */
  function v10(u, span, amount, ph) {
    const s = span / 100, env = Math.pow(Math.sin(Math.PI * u), 1.35), edge = Math.min(1, u * 15, (1 - u) * 15), tap = edge * edge * (3 - 2 * edge),
      h = (1.5 + 10 * env) * tap * amount * s, w = (3.7 + 2.8 * env) * tap * amount * s, a = u * 20 * Math.PI + ph;
    return [span * u + w * Math.sin(a), -h * (1 - Math.cos(a))];
  }
  const V10_SPEED = 28; // radians a second, as in V10

  /* ---------- drawing ---------- */

  const clamp = (v, a, b) => Math.max(a, Math.min(b, v)), mix = (a, b, t) => a + (b - a) * t, smooth = (t) => { t = clamp(t, 0, 1); return t * t * (3 - 2 * t); };
  const rgb = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
  const css = (c, a) => `rgba(${c[0] | 0},${c[1] | 0},${c[2] | 0},${a})`;
  const tint = (c, k) => c.map((v) => (k > 0 ? mix(v, 255, k * 0.42) : v * (1 + k * 0.3)));
  // Least time each state stays on screen, so a fast stage can still be read. Bad news and stops never wait.
  const DWELL = { thinking: 1.4, debate: 2.6, collaboration: 2.4, consensus: 1.9, checking: 1.5 };
  const CHECK = [[-13, 0], [-4, 9], [15, -12]];
  const checkAt = (u) => {
    const a = Math.hypot(9, 9), b = Math.hypot(19, 21), d = u * (a + b), p = d < a ? [0, 1, d / a] : [1, 2, (d - a) / b];
    return [mix(CHECK[p[0]][0], CHECK[p[1]][0], p[2]), mix(CHECK[p[0]][1], CHECK[p[1]][1], p[2])];
  };

  const STYLE = `.ec{--ec-h:84px;display:block;width:100%;contain:layout paint;font:12px/16px -apple-system,BlinkMacSystemFont,"Inter",sans-serif;color:#C9D1DB}
.ec canvas{display:block;width:100%;height:var(--ec-h)}
.ec-line{display:flex;justify-content:space-between;gap:10px;height:16px;margin-top:4px;white-space:nowrap}
.ec-line b{font-weight:600;overflow:hidden;text-overflow:ellipsis;color:#EEF2F6}.ec-line span{font-variant-numeric:tabular-nums;color:#8A93A0}
.ec[data-tone=amber] .ec-line b{color:#E8B04B}.ec[data-tone=good] .ec-line b{color:#00F590}
.ec ul{display:grid;grid-template-columns:repeat(var(--ec-cols),minmax(0,1fr));grid-auto-rows:16px;gap:0 8px;height:calc(16px*var(--ec-rows));margin:4px 0 0;padding:0;list-style:none;font-size:11px;overflow:hidden}
.ec li{position:relative;display:flex;align-items:center;gap:5px;min-width:0;white-space:nowrap}.ec li i{flex:none;width:12px;height:2px;border-radius:1px;background:var(--c)}
.ec li em{font-style:normal;overflow:hidden;text-overflow:ellipsis;color:#C9D1DB}.ec li[data-s=failed] i{height:auto;background:none;color:#E8B04B;font-style:normal;font-size:11px}
.ec li[data-s=failed] em{color:#E8B04B}.ec-say{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}`;

  class View {
    /** el: an empty element inside the incoming bubble. Its height is fixed once the run starts, whatever happens later. */
    constructor(el, opts = {}) {
      this.el = el; this.o = opts; this.s = initial(); this.shown = 'idle'; this.queue = []; this.since = 0; this.clock = 0; this.L = new Map();
      this.m = { weave: 0, sync: 0, merge: 0, em: 0, check: 0, dim: 1, flat: 0, fill: 0, turn: 0, amber: 0 };
      const doc = el.ownerDocument, win = (this.win = doc.defaultView);
      if (!doc.getElementById('ec-style')) { const st = doc.createElement('style'); st.id = 'ec-style'; st.textContent = STYLE; doc.head.append(st); }
      el.classList.add('ec'); el.setAttribute('role', 'group'); el.setAttribute('aria-label', 'Agent activity');
      el.innerHTML = '<canvas aria-hidden="true"></canvas><div class="ec-line" aria-hidden="true"><b></b><span></span></div><ul aria-label="Agents"></ul><p class="ec-say" role="status"></p>';
      [this.cv, this.line, this.ul, this.say] = el.children; this.c = this.cv.getContext('2d');
      this.rm = win.matchMedia('(prefers-reduced-motion: reduce)');
      this.wake = () => { this.last = null; if (!this.raf && !this.dead) this.raf = win.requestAnimationFrame((t) => this.frame(t)); };
      this.ro = new win.ResizeObserver(() => { this.size(); this.wake(); }); this.ro.observe(this.cv);
      this.rm.addEventListener('change', this.wake); doc.addEventListener('visibilitychange', this.wake);
      this.size();
    }

    size() {
      const w = this.cv.clientWidth || 240, h = this.cv.clientHeight || 84, r = Math.min(3, this.win.devicePixelRatio || 1);
      if (this.w === w && this.h === h && this.r === r) return;
      this.w = w; this.h = h; this.r = r; this.cv.width = Math.round(w * r); this.cv.height = Math.round(h * r);
    }

    push(ev) {
      const before = this.s;
      this.s = reduce(before, ev);
      if (this.s === before) return this.s;
      if (ev.event === 'run.started') {
        this.L.clear(); this.queue = []; this.shown = 'thinking'; this.since = this.clock; this.t0 = null; this.rows = null; this.fromChecks = false;
        for (const k in this.m) this.m[k] = k === 'dim' ? 1 : 0;
      } else if (this.s.phase !== before.phase) {
        // Failures and stops show at once. Good news waits its turn, so it never overtakes the stage it came from.
        if (this.s.phase === 'failed' && before.phase !== 'checking' || this.s.phase === 'cancelled') { this.queue = []; this.go(this.s.phase); }
        else this.queue.push(this.s.phase);
      }
      if (this.s.turns > before.turns) this.m.turn = 1;
      this.t0 = this.t0 ?? this.win.performance.now() - (this.s.at - this.s.startedAt) * 1000 / (this.o.rate || 1);
      this.words(); this.wake();
      return this.s;
    }

    go(p) { this.shown = p; this.since = this.clock; this.words(); }

    /** The state being drawn. It may trail the real one by a moment, so its words trail with it and the two never disagree. */
    view() { return this.shown === this.s.phase ? this.s : { ...this.s, phase: this.shown, agreed: this.s.agreed && ['consensus', 'checking', 'verified', 'failed'].includes(this.shown) }; }

    words() {
      const v = this.view(), text = describe(v), n = v.order.length, d = this.el.ownerDocument;
      if (!this.rows && n) { // decided once, so the bubble never changes height during a run
        this.rows = n > 3 ? 2 : 1; this.el.style.setProperty('--ec-rows', this.rows); this.el.style.setProperty('--ec-cols', Math.max(2, Math.min(3, n)));
      }
      if (this.rows && n > this.rows * 3) this.el.style.setProperty('--ec-cols', Math.ceil(n / this.rows));
      if (this.line.firstChild.textContent !== text) this.line.firstChild.textContent = text;
      this.el.dataset.phase = this.shown;
      this.el.dataset.tone = v.offline || v.phase === 'unresolved' || v.phase === 'failed' ? 'amber' : v.phase === 'verified' || v.phase === 'consensus' ? 'good' : '';
      v.order.forEach((id, i) => {
        const a = v.agents[id], word = agentWord(v, id); let li = this.ul.children[i];
        if (!li) { li = d.createElement('li'); li.innerHTML = '<i aria-hidden="true"></i><em></em><span class="ec-say"></span>'; this.ul.append(li); }
        const label = `${a.label} ${word}`;
        if (li.dataset.l !== label) { li.dataset.l = label; li.children[1].textContent = a.label; li.children[0].textContent = a.status === 'failed' ? '✕' : ''; li.lastChild.textContent = ' ' + word; li.title = a.reason ? `${label}: ${a.reason}` : label; li.dataset.s = a.status; li.style.setProperty('--c', css(this.color(a), 1)); }
      });
      while (this.ul.children.length > n) this.ul.lastChild.remove();
      const said = text.startsWith('Checking') ? 'Checking' : text; // one announcement for the stage, not one per check
      if (this.said !== said) { this.said = said; this.say.textContent = text.startsWith('Checking') ? said : spoken(v); }
    }

    color(a) { return tint(rgb(COLORS[a.family]), a.shade); }

    frame(now) {
      this.raf = 0;
      const doc = this.el.ownerDocument;
      if (this.dead || doc.hidden) return;
      const still = this.rm.matches, dt = still ? 9 : this.last == null ? 0.016 : clamp((now - this.last) / 1000, 0, 0.05);
      this.last = now; this.clock += still ? 0 : dt;
      while (this.queue.length && (still || this.clock - this.since >= (DWELL[this.shown] || 0))) this.go(this.queue.shift());
      const ran = this.t0 == null ? 0 : ((this.win.performance.now() - this.t0) / 1000) * (this.o.rate || 1);
      const seconds = this.s.endedAt == null ? ran : this.s.endedAt - this.s.startedAt;
      const clock = seconds < 60 ? `${Math.floor(seconds)} s` : `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`;
      if (this.line.lastChild.textContent !== clock) this.line.lastChild.textContent = clock;
      const moving = this.move(dt, still);
      this.draw();
      if (!still && moving) this.raf = this.win.requestAnimationFrame((t) => this.frame(t));
      else if (still && !ENDED.has(this.s.phase) && this.s.phase !== 'idle') this.tick = this.tick || this.win.setTimeout(() => { this.tick = 0; this.wake(); }, 1000); // only the clock moves
    }

    /** Ease every measure toward what the state says. Returns false once a finished run has come to rest. */
    move(dt, still) {
      const s = this.view(), p = s.phase, m = this.m, ended = ENDED.has(p), ids = s.order, live = active(s), n = live.length;
      const to = (o, k, v, rate) => { o[k] += (v - o[k]) * (still ? 1 : 1 - Math.exp(-dt * rate)); };
      const merged = s.agreed || p === 'verified';
      to(m, 'weave', p === 'debate' ? 1 : p === 'collaboration' ? 0.55 * (1 - agreement(s)) : p === 'unresolved' ? 0.35 : 0, 1.6);
      to(m, 'sync', agreement(s), merged ? 2.4 : 1.1);
      to(m, 'merge', merged ? 1 : 0, 1.9);
      to(m, 'em', merged ? 1 : 0, 1.5);
      to(m, 'amber', p === 'unresolved' || p === 'failed' ? 1 : 0, 3);
      to(m, 'dim', p === 'cancelled' ? 0.38 : p === 'unresolved' || p === 'failed' ? 0.62 : s.offline ? 0.45 : 1, 3);
      to(m, 'flat', p === 'answered' || p === 'cancelled' ? 1 : p === 'failed' ? 0.85 : p === 'unresolved' ? 0.35 : 0, 2.4);
      to(m, 'fill', p === 'checking' || p === 'failed' ? s.checks.passed / (s.checks.total || 1) : p === 'verified' ? 1 : 0, 2.2);
      m.check = p === 'verified' ? (still ? 1 : Math.min(1, m.check + dt / 1.5)) : 0;
      m.turn = still ? 0 : Math.max(0, m.turn - dt / 2.2);
      const frozen = s.offline || p === 'unresolved' || p === 'failed' || p === 'cancelled' || p === 'answered';
      let base = null;
      ids.forEach((id, i) => {
        const a = s.agents[id];
        let g = this.L.get(id);
        if (!g) this.L.set(id, (g = { ph: i * 2.399, lane: null, amt: 0, speed: 9, alive: 1, pulse: 0, seen: a.chars }));
        const lane = n < 2 || a.status === 'failed' ? (n ? i - (ids.length - 1) / 2 : 0) : live.indexOf(id) - (n - 1) / 2;
        g.lane = g.lane == null ? lane : g.lane; to(g, 'lane', lane, 2);
        if (a.chars > g.seen) { g.seen = a.chars; g.hot = this.clock; }
        const writing = a.status === 'working' && this.clock - (g.hot ?? -9) < 0.9;
        // Output on a log scale: the first words lift the coil visibly and a long answer still has room to grow
        const grown = clamp(Math.log2(1 + a.chars / 40) / 8, 0, 1);
        to(g, 'amt', a.status === 'failed' ? 0 : merged ? 1 : 0.45 + 0.55 * grown, 2.2);
        to(g, 'pulse', writing ? 1 : 0, 5);
        to(g, 'alive', a.status === 'failed' ? 0 : 1, 4);
        to(g, 'speed', frozen ? 0 : merged ? V10_SPEED : a.status === 'working' ? (writing ? 17 : 9) : 5, frozen ? 3 : 2);
        if (!still) g.ph += g.speed * dt;
        // As agreement rises each strand is drawn to the first one's phase, by the shorter way round
        if (a.status !== 'failed') {
          if (base == null) base = g; else {
            const gap = Math.atan2(Math.sin(base.ph - g.ph), Math.cos(base.ph - g.ph)), pull = Math.pow(m.sync, 2);
            g.ph += gap * (still ? pull : 1 - Math.exp(-dt * 6 * pull)); g.speed = mix(g.speed, base.speed, still ? pull : 1 - Math.exp(-dt * 6 * pull));
          }
        }
      });
      if (!ended || this.queue.length) return true;
      if (this.clock - this.since < 4.5) return true;
      return false;
    }

    /** Points of one strand, plus how near the viewer each point is (0 back, 1 front). */
    path(id, i, n) {
      const m = this.m, g = this.L.get(id), pad = 8, W = this.w - pad * 2, N = 300, out = new Array(N + 1);
      const s = W / 100, room = this.h - 10, one = n < 2 ? 1 : m.merge;
      // Agents share the height. Each keeps coils big enough to be true V10 loops, and the lanes sit in what is left over.
      const full = Math.min(1, room / (23 * s)), apart = full * (n > 3 ? 0.52 : 0.64), amount = mix(apart, full, one) * g.amt * (1 - m.flat);
      const lift = 11.5 * s * amount, mid = this.h / 2, spread = room - 23 * s * apart, off = (n > 1 ? (g.lane / (n - 1)) * spread : 0) * (1 - m.merge);
      const ph = g.ph, k = smooth(m.check), turnBy = this.clock * 0.85 + (g.lane + (n - 1) / 2) * ((2 * Math.PI) / Math.max(2, n));
      for (let j = 0; j <= N; j++) {
        const u = j / N, [x, y] = v10(u, W, amount * (1 - smooth(k * 1.7)), ph);
        // In a debate the lanes themselves turn about each other, so the strands pass in front and behind but keep their own coils
        const a = u * 2 * Math.PI + turnBy, calm = smooth(Math.min(u, 1 - u) * 3.2), wv = m.weave * calm;
        const axis = mix(off, Math.sin(a) * spread * 0.5, wv * g.alive);
        let X = pad + x, Y = mid + lift * (1 - smooth(k * 1.7)) + axis + y;
        if (k > 0) { const q = smooth(k * 1.6 - 0.6), c = checkAt(u), z = Math.min(1.5, this.h / 48); X = mix(X, this.w / 2 + c[0] * z, q); Y = mix(Y, mid + c[1] * z, q); }
        out[j] = [X, Y, wv > 0.02 ? mix(1, 0.5 + 0.5 * Math.cos(a), wv) : 1];
      }
      return out;
    }

    trace(P, a, b) { const c = this.c; c.beginPath(); c.moveTo(P[a][0], P[a][1]); for (let j = a + 1; j <= b; j++) c.lineTo(P[j][0], P[j][1]); }

    ink(P, col, alpha, a, b, glow, width) {
      const c = this.c; this.trace(P, a, b);
      if (glow > 0.01) { c.lineWidth = 4.5; c.strokeStyle = css(col, 0.1 * alpha * glow); c.stroke(); }
      c.lineWidth = width; c.strokeStyle = css(col, alpha); c.stroke();
    }

    draw() {
      const c = this.c, m = this.m, s = this.view(), ids = s.order;
      c.setTransform(this.r, 0, 0, this.r, 0, 0); c.clearRect(0, 0, this.w, this.h); c.lineJoin = 'round';
      if (!ids.length) return;
      const n = Math.max(1, active(s).length), all = ids.length, green = rgb(COLORS.emerald), amber = rgb(COLORS.amber), N = 300;
      const S = ids.map((id, i) => ({ id, g: this.L.get(id), a: s.agents[id], P: this.path(id, i, Math.max(n, all > n ? all : n)), col: this.color(s.agents[id]) }));
      const fade = 1 - smooth(m.em * 1.15), width = all > 4 ? 1.15 : 1.35;
      const strand = (q, a, b, depth) => {
        const talk = m.turn > 0 && s.turn === q.id ? Math.sin(Math.PI * m.turn) : 0;
        const alpha = m.dim * fade * mix(0.42, 1, q.g.alive) * mix(0.4, 1, depth) * mix(0.8, 1, q.g.pulse);
        this.ink(q.P, mix3(q.col, [255, 255, 255], talk * 0.3), alpha, a, b, (0.6 + 0.7 * q.g.pulse + talk) * depth, width);
      };
      if (fade > 0.01) {
        if (m.weave > 0.03 && all > 1) {
          c.lineCap = 'butt'; const step = 6;
          for (let a = 0; a < N; a += step) [...S].sort((x, y) => x.P[a + 3][2] - y.P[a + 3][2]).forEach((q) => strand(q, a, Math.min(N, a + step), q.P[a + 3][2]));
        } else { c.lineCap = 'round'; for (const q of S) { if (q.a.status === 'failed') c.setLineDash([3, 4]); strand(q, 0, N, 1); c.setLineDash([]); } }
        for (const q of S) { // a dot ends each line, as in Emerald; a failed or unresolved line ends in amber
          const e = q.P[N], bad = q.a.status === 'failed' ? 1 : m.amber; c.beginPath(); c.arc(e[0], e[1], 2.1, 0, 7); c.fillStyle = css(mix3(q.col, amber, bad), Math.max(m.dim, bad) * fade); c.fill();
        }
      }
      const said = m.turn > 0 && m.turn < 1 && S.find((q) => q.id === s.turn);
      if (said && fade > 0.01) { // a review landing: light runs the length of the strand that made the argument
        const h = Math.round((1 - m.turn) * (N + 90)); c.lineCap = 'round';
        for (let k = 0; k < 6; k++) { const a = clamp(h - 15 * (k + 1), 0, N), b = clamp(h - 15 * k, 0, N); if (b > a) this.ink(said.P, mix3(said.col, [255, 255, 255], 0.55 * (1 - k / 6)), fade * (1 - k / 6), a, b, 1, 1.7); }
      }
      const lead = S.find((q) => q.a.status !== 'failed') || S[0];
      if (m.em > 0.01 && lead) {
        c.lineCap = 'round'; const up = smooth(m.em * 1.2), bad = m.amber;
        const col = mix3(green, amber, bad), checking = this.shown === 'checking' || this.shown === 'verified' || this.shown === 'failed';
        this.base = this.base ?? 1; this.base += ((checking && m.check < 0.05 ? 0.34 : 1) - this.base) * 0.12;
        this.ink(lead.P, col, up * mix(this.base, 1, smooth(m.check * 2)) * m.dim, 0, N, 1.2, mix(1.5, 2.6, smooth(m.check)));
        if (m.fill > 0.004 && m.check < 0.5) this.ink(lead.P, col, up * m.dim, 0, Math.max(1, Math.round(N * m.fill)), 1.3, 1.5);
        const e = lead.P[N]; c.beginPath(); c.arc(e[0], e[1], mix(2.4, 1.3, smooth(m.check)), 0, 7); c.fillStyle = css(col, up); c.fill();
      } else this.base = 1;
      if (all === 1 && !m.em && this.shown === 'checking' && m.fill > 0.004) this.ink(lead.P, green, m.dim, 0, Math.max(1, Math.round(N * m.fill)), 1.2, 1.5);
    }

    destroy() {
      this.dead = true; this.win.cancelAnimationFrame(this.raf); this.win.clearTimeout(this.tick); this.ro.disconnect();
      this.rm.removeEventListener('change', this.wake); this.el.ownerDocument.removeEventListener('visibilitychange', this.wake);
    }
  }
  const mix3 = (a, b, t) => [mix(a[0], b[0], t), mix(a[1], b[1], t), mix(a[2], b[2], t)];

  /** Follow a live run over Server-Sent Events. Returns a function that stops following. */
  function follow(view, url, onEvent) {
    const src = new view.win.EventSource(url);
    src.onopen = () => view.push({ event: 'stream.open' });
    src.onerror = () => view.push({ event: 'stream.lost' });
    src.onmessage = (m) => {
      const ev = JSON.parse(m.data); view.push(ev); if (onEvent) onEvent(ev);
      if (['run.finished', 'run.failed', 'run.cancelled'].includes(ev.event)) src.close();
    };
    return () => src.close();
  }

  const outcome = (events) => events.reduce(reduce, initial()).phase;

  return { View, outcome, reduce, initial, agreement, describe, spoken, agentWord, follow, v10, COLORS, DWELL };
});
