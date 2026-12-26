/* The Agent PMO film. Film.draw(ctx, t) paints the frame at t seconds onto a 1920 by 1080 canvas and keeps no state,
 * so the page and render.mjs show exactly the same frames.
 *
 * One emerald line is the request. It runs through every scene, and the camera follows it from left to right.
 */
(function () {
  'use strict';

  const W = 1920, H = 1080;
  const C = {
    bg: '#0B0C0E', card: '#15181D', rule: '#343A43', text: '#F3F4F6', muted: '#A0A7B1', em: '#00F590', ink: '#06150E',
    amber: '#E8B04B', red: '#F87171', claude: '#E5A078', codex: '#A99CFF', gemini: '#68D5FF', local: '#45BDB5',
  };
  const SCENES = [
    { id: 'questions', at: 0, name: 'Three questions' },
    { id: 'route', at: 8, name: 'Route the work' },
    { id: 'rules', at: 17.5, name: 'Apply the rules' },
    { id: 'checks', at: 27, name: 'Check the work' },
    { id: 'merge', at: 47.5, name: 'Ask before merging' },
    { id: 'phone', at: 56.5, name: 'Command by phone' },
    { id: 'memory', at: 69, name: 'Share one memory' },
    { id: 'answers', at: 79, name: 'Three answers' },
  ];
  const DURATION = 89;

  /* ---------- time ---------- */

  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const mix = (a, b, k) => a + (b - a) * k;
  const seg = (t, a, b) => clamp((t - a) / (b - a), 0, 1);
  const inOut = (k) => (k < 0.5 ? 4 * k * k * k : 1 - Math.pow(-2 * k + 2, 3) / 2);
  const out = (k) => 1 - Math.pow(1 - k, 4);
  const ease = (t, a, b) => inOut(seg(t, a, b));
  const pop = (t, a, d = 0.45) => out(seg(t, a, a + d));
  /** 1 between a and b, with short fades at both ends. */
  const during = (t, a, b, d = 0.35) => Math.min(seg(t, a, a + d), 1 - seg(t, b, b + d));

  /* ---------- drawing ---------- */

  let g; // the canvas context, set by draw()

  const alpha = (a, fn) => { if (a <= 0.003) return; const old = g.globalAlpha; g.globalAlpha = old * a; fn(); g.globalAlpha = old; };
  const font = (size, weight = 400, mono) => `${weight} ${size}px ${mono ? '"Geist Mono", ui-monospace, monospace' : 'Geist, system-ui, sans-serif'}`;

  function text(str, x, y, o = {}) {
    const size = o.size || 36;
    g.font = font(size, o.weight, o.mono);
    g.letterSpacing = `${(o.track == null ? (size > 60 ? -0.035 : -0.01) : o.track) * size}px`;
    g.textAlign = o.align || 'left';
    g.textBaseline = 'alphabetic';
    g.fillStyle = o.color || C.text;
    alpha(o.alpha == null ? 1 : o.alpha, () => g.fillText(str, x, y));
    return g.measureText(str).width;
  }

  /** Big lines at the top left. Each rises out of its own baseline, and leaves the same way. */
  function title(lines, t, from, to = 1e9, y = 188, size = 88) {
    lines.forEach((line, i) => {
      const a = from + i * 0.1, k = out(seg(t, a, a + 0.75)), gone = Math.pow(seg(t, to + i * 0.05, to + i * 0.05 + 0.32), 2);
      if (k <= 0 || gone >= 1) return;
      const base = y + i * size * 1.1;
      g.save();
      g.beginPath();
      g.rect(100, base - size, 1720, size * 1.28);
      g.clip();
      text(line, 120, base + (1 - k) * size * 1.3 - gone * size * 1.3, { size, weight: 600 });
      g.restore();
    });
  }

  function box(x, y, w, h, r, fill, stroke, width = 3) {
    g.beginPath();
    g.roundRect(x, y, w, h, r);
    if (fill) { g.fillStyle = fill; g.fill(); }
    if (stroke) { g.strokeStyle = stroke; g.lineWidth = width; g.stroke(); }
  }
  function dot(x, y, r, color) { g.beginPath(); g.arc(x, y, r, 0, Math.PI * 2); g.fillStyle = color; g.fill(); }

  /* A path is an SVG path string, sampled once into points an equal distance apart. */
  const sampled = new Map();
  function points(d) {
    if (!sampled.has(d)) {
      const el = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      el.setAttribute('d', d);
      const len = el.getTotalLength(), n = Math.max(2, Math.ceil(len / 5)), list = [];
      for (let i = 0; i <= n; i++) { const p = el.getPointAtLength((len * i) / n); list.push([p.x, p.y]); }
      sampled.set(d, list);
    }
    return sampled.get(d);
  }
  function at(d, k) {
    const p = points(d), f = clamp(k, 0, 1) * (p.length - 1), i = Math.min(p.length - 2, Math.floor(f));
    return [mix(p[i][0], p[i + 1][0], f - i), mix(p[i][1], p[i + 1][1], f - i)];
  }
  /** Draw a path from its start as far as k, and return where it ends. */
  function line(d, k = 1, color = C.em, width = 7) {
    const p = points(d), end = at(d, k);
    if (k <= 0) return end;
    g.beginPath();
    g.moveTo(p[0][0], p[0][1]);
    for (let i = 1; i <= Math.floor(k * (p.length - 1)); i++) g.lineTo(p[i][0], p[i][1]);
    g.lineTo(end[0], end[1]);
    g.strokeStyle = color; g.lineWidth = width; g.lineCap = 'round'; g.lineJoin = 'round';
    g.stroke();
    return end;
  }
  /** The bright tip of the line. */
  function tip([x, y], t, color = C.em) {
    if (x < 1 || x > W - 1) return; // the next scene is drawing it
    const k = (t * 0.9) % 1;
    alpha(0.45 * (1 - k), () => dot(x, y, 13 + 24 * k, color));
    dot(x, y, 13, color);
  }
  /** A rounded box whose outline is drawn from the middle of its left side to the middle of its right side, both ways at once. */
  function traced(x, y, w, h, r, k, color, width) {
    const m = y + h / 2;
    line(`M${x},${m} V${y + r} Q${x},${y} ${x + r},${y} H${x + w - r} Q${x + w},${y} ${x + w},${y + r} V${m}`, k, color, width);
    line(`M${x},${m} V${y + h - r} Q${x},${y + h} ${x + r},${y + h} H${x + w - r} Q${x + w},${y + h} ${x + w},${y + h - r} V${m}`, k, color, width);
  }

  /** The Hermes loop, copied from examples/emerald-convergence/emerald-convergence.js. */
  function v10(u, span, amount, ph) {
    const s = span / 100, env = Math.pow(Math.sin(Math.PI * u), 1.35), edge = Math.min(1, u * 15, (1 - u) * 15), tap = edge * edge * (3 - 2 * edge),
      h = (1.5 + 10 * env) * tap * amount * s, w = (3.7 + 2.8 * env) * tap * amount * s, a = u * 20 * Math.PI + ph;
    return [span * u + w * Math.sin(a), -h * (1 - Math.cos(a))];
  }
  function coil(x, y, span, amount, t, color, width = 6) {
    g.beginPath();
    for (let i = 0; i <= 900; i++) { const p = v10(i / 900, span, amount, t * 9); i ? g.lineTo(x + p[0], y + p[1]) : g.moveTo(x + p[0], y + p[1]); }
    g.strokeStyle = color; g.lineWidth = width; g.lineJoin = 'round'; g.lineCap = 'round';
    g.stroke();
  }

  function tick(x, y, r, k, color, width) {
    line(`M${x - r * 0.45},${y + r * 0.02} L${x - r * 0.12},${y + r * 0.36} L${x + r * 0.48},${y - r * 0.34}`, k, color, width || r * 0.2);
  }
  function cross(x, y, r, k, color) {
    const d = r * 0.36;
    line(`M${x - d},${y - d} L${x + d},${y + d}`, seg(k, 0, 0.5), color, r * 0.2);
    line(`M${x + d},${y - d} L${x - d},${y + d}`, seg(k, 0.5, 1), color, r * 0.2);
  }

  /* ---------- 0: three questions ---------- */

  const ASK = ['What’s running, and where?', 'What’s waiting on me?', 'Did “done” mean anything passed?'];
  const STRANDS = [
    { c: 'claude', name: 'Claude', on: 'Mac Studio', f: 0.0042, q: 0.4, w: 0.8, x: 330 },
    { c: 'codex', name: 'Codex', on: 'MacBook', f: 0.0054, q: 2.3, w: -0.95, x: 800 },
    { c: 'gemini', name: 'Gemini', on: 'Mac Studio', f: 0.0035, q: 4.2, w: 1.1, x: 1240 },
    { c: 'local', name: 'Local model', on: 'Laptop', f: 0.0047, q: 5.5, w: -0.7, x: 1650 },
  ];
  const rgb = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
  const blend = (a, b, k) => { const p = rgb(a), q = rgb(b); return `rgb(${p.map((v, i) => Math.round(mix(v, q[i], k))).join(',')})`; };

  function questions(t) {
    const m = ease(t, 5.1, 6.7);
    const Y = (s, x) => 760 + (1 - m) * (Math.sin(x * s.f + t * s.w + s.q) * 150 + Math.sin(x * s.f * 2.3 - t * s.w * 0.7 + s.q * 2) * 62);
    for (const s of STRANDS) {
      g.beginPath();
      for (let x = -40; x <= W; x += 10) { const y = Y(s, x); x > -40 ? g.lineTo(x, y) : g.moveTo(x, y); }
      g.strokeStyle = blend(C[s.c], C.em, m); g.lineWidth = 7; g.lineCap = 'butt';
      g.stroke();
    }
    alpha(1 - seg(t, 4.8, 5.2), () => {
      for (const s of STRANDS) {
        const y = Y(s, s.x);
        g.font = font(30, 600); g.letterSpacing = '-0.3px';
        const a = g.measureText(s.name).width;
        g.font = font(30);
        const w = a + g.measureText(s.on).width + 78;
        box(s.x - w / 2, y - 32, w, 64, 32, C.bg, C[s.c], 3);
        text(s.name, s.x - w / 2 + 30, y + 11, { size: 30, weight: 600 });
        text(s.on, s.x - w / 2 + 44 + a, y + 11, { size: 30, color: C.muted });
      }
    });
    title([ASK[0]], t, -2, 5, 188);
    title([ASK[1]], t, 1.5, 5.05, 290);
    title([ASK[2]], t, 3, 5.1, 392);
    title(['Agent PMO', 'answers all three.'], t, 5.7);
  }

  /* ---------- 1: route ---------- */

  function device(kind, x, y, color) {
    g.strokeStyle = color; g.lineWidth = 5; g.lineJoin = 'round'; g.lineCap = 'round';
    g.beginPath();
    if (kind === 'studio') { g.roundRect(x, y - 18, 78, 40, 10); g.moveTo(x + 14, y + 6); g.lineTo(x + 24, y + 6); g.moveTo(x + 34, y + 6); g.lineTo(x + 44, y + 6); }
    else { g.roundRect(x + 10, y - 30, 58, 42, 6); g.moveTo(x, y + 24); g.lineTo(x + 78, y + 24); }
    g.stroke();
  }
  const DEVICES = [['Mac Studio', 'Agent-PMO', 'studio', 430], ['MacBook', 'Demo Project', 'laptop', 640], ['Windows laptop', 'Export tool', 'laptop', 850]];
  const AGENTS = [['Claude', 'design, security', 'claude', 400], ['Codex', 'fix, test', 'codex', 560], ['Gemini', 'research, images', 'gemini', 720], ['Local model', 'private, routine', 'local', 880]];

  function route(t) {
    title(['Work goes to the computer', 'that holds the project.'], t, 0.2, 5.2);
    title(['The kind of work', 'picks the agent.'], t, 5.5);

    // The faint lines are every way the request could go
    DEVICES.forEach(([, , , y]) => line(`M820,760 C930,760 900,${y} 1010,${y}`, ease(t, 2.5, 3.1), C.rule, 4));
    AGENTS.forEach(([, , , y]) => line(`M1400,640 C1460,640 1440,${y} 1500,${y}`, ease(t, 5.5, 6.1), C.rule, 4));

    let head = line('M0,760 H120', seg(t, -0.5, 0.2));
    traced(120, 700, 700, 120, 38, ease(t, 0.2, 1), C.em, 5);
    const ask = 'Fix the date test in Demo Project', typed = ask.slice(0, Math.round(ask.length * seg(t, 0.9, 2.3)));
    const width = (s) => { g.font = font(40); g.letterSpacing = '-0.4px'; return g.measureText(s).width; };
    const under = (from, to, k, color) => { const a = 160 + width(ask.slice(0, from)), b = 160 + width(ask.slice(0, to)); if (k > 0) line(`M${a},792 H${b}`, k, color, 5); };
    text(typed, 160, 774, { size: 40 });
    if (t > 0.7 && t < 2.6 && (t * 2) % 1 < 0.6) { g.fillStyle = C.em; g.fillRect(164 + width(typed), 736, 4, 48); }
    under(21, 33, ease(t, 2.8, 3.2), C.em);
    under(0, 3, ease(t, 5.7, 6), C.codex);
    under(8 + 5, 17, ease(t, 5.8, 6.1), C.codex);

    DEVICES.forEach(([name, project, kind, y], i) => {
      const on = i === 1 ? ease(t, 3.7, 4) : 0, dim = i === 1 ? 1 : mix(1, 0.4, ease(t, 3.7, 4.1));
      alpha(pop(t, 2.7 + i * 0.12) * dim, () => {
        device(kind, 1040, y - 2, on > 0.5 ? C.em : C.muted);
        text(name, 1146, y - 6, { size: 38, weight: 600 });
        text(project, 1146, y + 36, { size: 31, color: on > 0.5 ? C.em : C.muted });
      });
    });
    if (t > 3.1) head = line('M820,760 C930,760 900,640 1010,640', ease(t, 3.1, 3.7));
    if (t > 3.7) traced(1010, 565, 390, 150, 34, ease(t, 3.7, 4.3), C.em, 5);
    if (t > 4.2) head = [1400, 640];

    AGENTS.forEach(([name, words, c, y], i) => {
      const dim = i === 1 ? 1 : mix(1, 0.4, ease(t, 6.8, 7.2));
      alpha(pop(t, 5.8 + i * 0.12) * dim, () => {
        text(name, 1532, y - 6, { size: 38, weight: 600, color: C[c] });
        text(words, 1532, y + 36, { size: 31, color: C.muted });
      });
    });
    if (t > 6.2) head = line('M1400,640 C1460,640 1440,560 1500,560', ease(t, 6.2, 6.8));
    if (t > 6.8) traced(1500, 492, 300, 136, 34, ease(t, 6.8, 7.3), C.codex, 5);
    if (t > 7.2) head = line('M1800,560 C1860,560 1860,600 1920,600', ease(t, 8.6, 9.3));
    if (t < 0.2 || (t > 3.1 && t < 3.7) || (t > 4.2 && t < 6.8) || t > 7.2) tip(head, t);
  }

  /* ---------- 2: rules ---------- */

  const LANES = [
    { y: 440, ask: 'Run the tests', say: 'Runs', why: 'On the low-risk list', c: 'em' },
    { y: 590, ask: 'Edit files in its own copy', say: 'Runs', why: 'Stays inside the copy', c: 'em' },
    { y: 740, ask: 'Push to GitHub', say: 'Waits for you', why: 'Agents can’t approve it', c: 'amber' },
    { y: 890, ask: 'Open a folder outside the project', say: 'Denied', why: 'Not an allowed folder', c: 'red' },
  ];
  function rules(t) {
    title(['Fixed rules decide what runs.', 'The model doesn’t.'], t, 0.2);
    const X = 1060, grow = ease(t, 0, 0.7);
    if (t > -0.2 && t < 0.7) tip([1, 600], t);
    // The gate: solid posts, with a shutter where each lane meets it
    g.fillStyle = C.text;
    const posts = [370, ...LANES.flatMap((l) => [l.y - 38, l.y + 38]), 960];
    for (let i = 0; i < posts.length; i += 2) g.fillRect(X - 9, posts[i], 18, (posts[i + 1] - posts[i]) * grow);

    LANES.forEach((l, i) => {
      const a = 0.7 + i * 1.45, hit = a + 0.85, color = C[l.c], ok = l.c === 'em', shut = `M0,600 C70,600 60,${l.y} 130,${l.y} H${X - 24}`;
      line(shut, ease(t, -0.2, 0.7), C.rule, 4);
      alpha(pop(t, a - 0.35), () => text(l.ask, 150, l.y - 24, { size: 40, weight: 500 }));
      const open = ok ? ease(t, hit - 0.12, hit + 0.12) : 0, half = 36 * (1 - open), warn = seg(t, hit, hit + 0.1);
      g.fillStyle = ok || !warn ? '#6E7681' : color;
      if (grow === 1 && half > 0.5) g.fillRect(X - 9, l.y - half, 18, half * 2);
      if (t > a) {
        const p = line(shut, inOut(seg(t, a, hit)), warn && !ok ? color : C.em);
        if (!ok || t < hit) tip(p, t, warn && !ok ? color : C.em);
      }
      if (ok && t > hit) {
        line(`M${X - 24},${l.y} H1660`, ease(t, hit, hit + 0.55));
        const p = line(`M1660,${l.y} C1800,${l.y} 1780,620 1920,620`, ease(t, 8.3, 9.1));
        if (t > hit + 0.55) tip(p, t);
      }
      const k = pop(t, hit + 0.1);
      alpha(k, () => {
        text(l.say, X + 70 - (1 - k) * 30, l.y - 24, { size: 46, weight: 600, color });
        text(l.why, X + 70 - (1 - k) * 30, l.y + 44, { size: 30, color: C.muted });
      });
    });
  }

  /* ---------- 3: checks ---------- */

  const ROWS = [
    ['The code really changed', '2 files changed', 450],
    ['The tests pass when re-run', '12 passed', 590],
    ['The commit exists', 'On its own branch', 730],
    ['A different agent reviewed it', 'Claude read the change', 870],
  ];
  const PASS1 = [9.1, 10.5], PASS2 = [15.6, 16.3, 17, 17.7];
  const TO_FIRST = 'M840,690 C940,690 900,450 1006,450', BACK = 'M1006,590 C920,590 940,962 820,962 H660 Q620,962 620,922 V884';

  function checks(t) {
    title(['Each agent works', 'in its own copy.'], t, 0.2, 4.7);
    title(['Then it says it’s done.', 'That isn’t proof.'], t, 5, 7.3);
    title(['So Agent PMO checks', 'the work itself.'], t, 7.6, 11);
    title(['A failed check sends it back', 'with the cause.'], t, 11.3, 17.6);
    title(['Verified means', 'all four checks passed.'], t, 17.9);

    // The copy, and the agent working inside it
    const second = t > 12.8;
    line('M0,620 C70,620 50,690 120,690', ease(t, -0.4, 0.4));
    if (t > 0.3) traced(120, 390, 720, 494, 40, ease(t, 0.3, 1.1), C.codex, 4);
    const work = second ? ease(t, 12.9, 14.7) : ease(t, 1, 4.4), busy = second ? t < 14.7 : t < 4.6;
    alpha(pop(t, 0.8), () => {
      text(second ? 'Attempt 2, a new approach' : 'Codex’s copy of Demo Project', 160, 452, { size: 34, weight: 600, color: second ? C.text : C.codex });
    });
    if (t > 0.9) {
      line('M120,690 H164', 1, C.codex, 6);
      coil(160, 690, 640, 0.12 + 0.88 * work, busy ? t : second ? 14.7 : 4.6, C.codex);
      line('M796,690 H840', seg(t, 1, 1.2), C.codex, 6);
    }
    alpha(during(t, 1.4, 4.6), () => text('It can’t push or write outside this copy.', 160, 822, { size: 32, color: C.muted }));
    const said = second ? pop(t, 14.7) : during(t, 4.9, 11.5, 0.3), up = second ? 1 : pop(t, 4.9);
    alpha(said, () => {
      box(160, 760 + (1 - up) * 20, 432, 84, 28, C.codex);
      text('“Done. All tests pass.”', 190, 814 + (1 - up) * 20, { size: 36, weight: 600, color: '#120C2E' });
    });

    // The original, which nothing touches while the agent works
    alpha(during(t, 1.6, 7.1), () => {
      box(1080, 390, 720, 494, 40, null, C.rule, 4);
      text('The real Demo Project', 1120, 452, { size: 34, weight: 600, color: C.muted });
      line('M1080,690 H1800', 1, '#6E7681', 6);
      [1260, 1440, 1620].forEach((x) => dot(x, 690, 14, '#A0A7B1'));
      text('Nothing here has changed.', 1120, 822, { size: 32, color: C.muted });
    });

    // Four checks, each one a stop on the line
    const redo = t > 12.8, hits = redo ? PASS2 : PASS1;
    if (t > 7.6) line(TO_FIRST, redo ? 1 : 0, C.rule, 4);
    ROWS.forEach(([name, note, y], i) => {
      const k = pop(t, 7.7 + i * 0.13), hit = hits[i], failed = !redo && i === 1, done = hit != null && t > hit, color = failed ? C.red : C.em;
      alpha(k, () => {
        if (i) line(`M1040,${y - 106} V${y - 34}`, 1, C.rule, 4);
        dot(1040, y, 34, C.bg);
        box(1006, y - 34, 68, 68, 34, null, done ? color : C.rule, 5);
        text(name, 1112, y + (done ? -2 : 13), { size: 40, weight: 500, color: done || !redo || t > hit - 0.7 ? C.text : C.muted });
      });
      if (!done) return;
      const s = pop(t, hit, 0.35);
      dot(1040, y, 36 * s, color);
      failed ? cross(1040, y, 34, seg(t, hit + 0.08, hit + 0.35), '#2A0808') : tick(1040, y, 34, seg(t, hit + 0.08, hit + 0.35), C.ink);
      alpha(s, () => text(failed ? '11 passed, 1 failed' : note, 1112, y + 40, { size: 30, color: failed ? C.red : C.muted }));
    });

    if (t > 8.4 && t < 12.8) {
      let p = line(TO_FIRST, ease(t, 8.4, 9.1));
      if (t > 9.3) p = line('M1040,484 V556', ease(t, 9.3, 9.7));
      if (t < 9.1) tip(p, t);
      if (t > 9.7 && t < PASS1[1]) alpha(0.9, () => { g.beginPath(); g.arc(1040, 590, 34, t * 7, t * 7 + 1.7); g.strokeStyle = C.em; g.lineWidth = 7; g.stroke(); });
    }
    if (t > 11.3 && t < 14.9) {
      const fade = 1 - seg(t, 14.5, 14.9);
      alpha(fade, () => {
        const p = line(BACK, ease(t, 11.3, 12.7), C.amber);
        if (t < 12.8) tip(p, t, C.amber);
        alpha(pop(t, 12), () => text('Cause: day and month swapped', 594, 936, { size: 32, weight: 500, color: C.amber, align: 'right' }));
      });
    }
    if (t > 14.9) {
      const p = line(TO_FIRST, ease(t, 14.9, PASS2[0]));
      if (t < PASS2[0]) tip(p, t);
      for (let i = 1; i < 4; i++) line(`M1040,${ROWS[i][2] - 106} V${ROWS[i][2] - 34}`, ease(t, PASS2[i] - 0.5, PASS2[i]));
      if (t > 18.9) tip(line('M1040,904 C1040,968 1070,968 1130,968 H1640 C1800,968 1760,700 1920,700', ease(t, 18.9, 20.1)), t);
    }
  }

  /* ---------- the phone, shared by scenes 4 and 5 ---------- */

  const PH = { x: 1210, y: 70, w: 460, h: 940 };
  function mark(x, y, s, color, width, k = 1, tall = s) {
    // The app icon's own curve
    const q = (a, b) => `${x + a * s},${y + (b - 90) * tall}`;
    return line(`M${q(28, 90)} C${q(42, 52)} ${q(62, 52)} ${q(72, 90)} C${q(82, 128)} ${q(102, 128)} ${q(112, 90)} C${q(122, 52)} ${q(142, 52)} ${q(152, 90)}`, k, color, width);
  }
  function button(label, y, h, fill, color, press = 0) {
    const d = press * 5;
    box(34 + d, y + d, PH.w - 68 - 2 * d, h - 2 * d, 24, fill, fill ? null : C.rule, 3);
    text(label, PH.w / 2, y + h / 2 + 11, { size: 32, weight: 600, color, align: 'center' });
  }
  function touch(x, y, t, when) {
    const k = seg(t, when, when + 0.5);
    alpha(during(t, when - 0.45, when + 0.25, 0.2) * 0.5, () => dot(x, y, 34 - 8 * during(t, when - 0.08, when + 0.05, 0.08), '#FFFFFF'));
    if (k > 0 && k < 1) alpha(0.5 * (1 - k), () => { g.beginPath(); g.arc(x, y, 34 + 70 * k, 0, 7); g.strokeStyle = '#FFFFFF'; g.lineWidth = 4; g.stroke(); });
  }
  function phone(x, screen) {
    g.save();
    g.translate(x, PH.y);
    box(0, 0, PH.w, PH.h, 78, '#000000', '#59616D', 5);
    box(14, 14, PH.w - 28, PH.h - 28, 65, C.bg);
    g.save();
    g.beginPath(); g.roundRect(14, 14, PH.w - 28, PH.h - 28, 65); g.clip();
    mark(20, 128, 0.44, C.em, 5);
    text('Hermes', 104, 140, { size: 34, weight: 600 });
    screen();
    g.restore();
    box(PH.w / 2 - 62, 34, 124, 36, 18, '#000000');
    g.restore();
  }

  /* ---------- 4: merge ---------- */

  const TAP = 4.6;
  function merge(t) {
    title(['Nothing merges', 'until you say so.'], t, 0.2);
    line('M0,900 H1920', ease(t, -0.4, 1), '#6E7681', 7);
    [240, 470, 700].forEach((x, i) => { if (t > 0.2 + i * 0.15) dot(x, 900, 14, '#A0A7B1'); });
    alpha(pop(t, 0.5), () => text('main', 120, 962, { size: 36, weight: 500, color: C.muted }));
    alpha(pop(t, 0.6), () => text('Codex’s copy', 120, 658, { size: 36, weight: 500, color: C.text }));
    let head = line('M0,700 H900', ease(t, -0.4, 1.5));
    [330, 610].forEach((x) => { if (head[0] > x) { dot(x, 700, 15, C.em); dot(x, 700, 7, C.bg); } });
    const waits = t > 1.5 && t < TAP + 0.25;
    alpha(during(t, 1.7, TAP + 0.1), () => text('Waiting for you', 900, 658, { size: 36, weight: 600, color: C.amber, align: 'right' }));
    if (t > TAP + 0.25) {
      head = line('M900,700 C1010,700 1000,900 1110,900', ease(t, TAP + 0.25, TAP + 1));
      if (t > TAP + 1) head = line('M1110,900 H1920', ease(t, TAP + 1, 8.6));
      if (t > TAP + 0.95) { dot(1110, 900, 22, C.em); dot(1110, 900, 10, C.bg); }
      alpha(pop(t, TAP + 1), () => text('Merged', 1088, 962, { size: 36, weight: 600, color: C.em, align: 'right' }));
    }
    tip(head, t, waits ? C.amber : C.em);
  }
  function mergeScreen(t) {
    const done = ease(t, TAP + 0.25, TAP + 0.7);
    alpha(1 - done, () => {
      text('Needs your approval', 38, 226, { size: 32, weight: 600, color: C.amber });
      box(26, 254, PH.w - 52, 434, 34, C.card);
      text('Fix the date test', 56, 320, { size: 38, weight: 600 });
      text('Demo Project, by Codex', 56, 366, { size: 29, color: C.muted });
      tick(70, 420, 24, 1, C.em, 5);
      text('4 of 4 checks passed', 98, 431, { size: 30 });
      g.save(); g.translate(0, 0);
      button('Approve & Merge', 468, 92, C.em, C.ink, during(t, TAP - 0.06, TAP + 0.1, 0.06));
      button('Discard', 576, 84, null, C.text);
      g.restore();
    });
    alpha(done, () => {
      text('Verified', 38, 226, { size: 32, weight: 600, color: C.em });
      box(26, 254, PH.w - 52, 142, 34, C.card);
      dot(84, 325, 28, C.em); tick(84, 325, 28, seg(t, TAP + 0.5, TAP + 0.8), C.ink);
      text('Fix the date test', 130, 318, { size: 34, weight: 600 });
      text('Merged into main', 130, 358, { size: 28, color: C.muted });
    });
    const y = mix(764, 476, done);
    text('Up next', 38, y, { size: 32, weight: 600, color: C.muted });
    ['Update the export guide', 'Check broken links'].forEach((s, i) => text(s, 38, y + 58 + i * 54, { size: 30 }));
    touch(PH.w / 2 + 60, 520, t, TAP);
  }

  /* ---------- 5: phone command ---------- */

  const SAY = ['git', 'status', 'on', 'Agent-PMO'], FACE = 6.2, OK = 7.6;
  function phoneScene(t) {
    title(['Say a command. Approve', 'exactly that command.'], t, 0.3, 7.9);
    title(['Then the real result', 'comes back.'], t, 8.2);
    line('M0,900 C80,900 40,560 120,560', ease(t, -0.4, 0.5));
    // The line becomes the voice
    const loud = during(t, 0.7, 2.9, 0.3), reach = ease(t, 0.4, 1.2);
    if (t > 0.4) {
      g.beginPath();
      for (let x = 120; x <= 120 + 900 * reach; x += 4) {
        const u = (x - 120) / 900, env = Math.pow(Math.sin(Math.PI * u), 0.8) * (0.45 + 0.55 * Math.abs(Math.sin(u * 9 + t * 5)));
        g.lineTo(x, 560 + Math.sin(x * 0.115 - t * 22) * 74 * env * loud);
      }
      g.strokeStyle = C.em; g.lineWidth = 7; g.lineJoin = 'round'; g.lineCap = 'round'; g.stroke();
    }
    let x = 120;
    SAY.forEach((w, i) => {
      const s = (i ? '' : '“') + w + (i === 3 ? '”' : '');
      alpha(pop(t, 0.9 + i * 0.42, 0.3), () => text(s, x, 440, { size: 60, weight: 500 }));
      g.font = font(60, 500); g.letterSpacing = '-0.6px';
      x += g.measureText(s + ' ').width;
    });
    const to = line('M1020,560 H1210', ease(t, 2.9, 3.3));
    if (t > 1.2 && t < 3.3) tip(to, t);
    alpha(pop(t, 3.9), () => text('Your approval covers', 120, 700, { size: 34, color: C.muted }));
    ['The program and every argument', 'The folder, the device and you', 'One run, within two minutes'].forEach((s, i) => {
      const k = pop(t, 4.2 + i * 0.35);
      alpha(k, () => { tick(138, 762 + i * 66, 26, seg(t, 4.2 + i * 0.35, 4.6 + i * 0.35), C.em, 5); text(s, 176, 775 + i * 66, { size: 40, weight: 500 }); });
    });
    if (t > 11.2) tip(line('M1670,560 C1800,560 1780,650 1920,650', ease(t, 11.2, 12.2)), t);
  }
  function wrap(str, x, y, max, o) {
    g.font = font(o.size, o.weight); g.letterSpacing = `${-0.01 * o.size}px`;
    let row = '', n = 0;
    for (const w of str.split(' ')) {
      if (row && g.measureText(`${row} ${w}`).width > max) { text(row, x, y + n * o.size * 1.25, o); row = w; n++; g.font = font(o.size, o.weight); } else row = row ? `${row} ${w}` : w;
    }
    text(row, x, y + n * o.size * 1.25, o);
  }
  function phoneScreen(t) {
    // Asking
    alpha(1 - seg(t, 3.1, 3.4), () => {
      text('What should I run?', 38, 232, { size: 32, color: C.muted });
      box(30, 258, PH.w - 60, 92, 24, C.card, C.rule, 3);
      const n = SAY.filter((_, i) => t > 0.9 + i * 0.42).length;
      text(SAY.slice(0, n).join(' '), 52, 315, { size: 30 });
      button('Ask', 372, 88, C.em, C.ink, during(t, 2.85, 3, 0.06));
    });
    // The approval card
    const card = pop(t, 3.4) * (1 - seg(t, FACE + 0.05, FACE + 0.35));
    alpha(card, () => {
      box(24, 196, PH.w - 48, 610, 34, C.card, C.em, 3);
      text('Approve this', 50, 262, { size: 38, weight: 600 });
      text('command?', 50, 308, { size: 38, weight: 600 });
      box(46, 334, PH.w - 92, 138, 18, C.bg, C.rule, 2);
      ['git --no-optional-locks', '-c core.fsmonitor=false', 'status --short --branch'].forEach((s, i) => text(s, 62, 373 + i * 38, { size: 24, mono: true, color: C.em, track: -0.03 }));
      [['Device', 'Mac Studio'], ['Folder', 'Agent-PMO'], ['Expires', `in ${120 - Math.floor(clamp(t - 3.4, 0, 60))} seconds`]].forEach(([a, b], i) => {
        text(a, 50, 518 + i * 44, { size: 29, color: C.muted });
        text(b, 178, 518 + i * 44, { size: 29 });
      });
      const s = during(t, FACE - 0.1, FACE + 0.05, 0.06);
      box(46 + s * 4, 634 + s * 4, PH.w - 92 - s * 8, 88 - s * 8, 22, C.em);
      text('Approve with Face ID', PH.w / 2, 689, { size: 31, weight: 600, color: C.ink, align: 'center' });
      text('Deny', PH.w / 2, 773, { size: 31, weight: 500, align: 'center' });
    });
    touch(PH.w / 2 + 70, 682, t, FACE);
    // The face check
    alpha(during(t, FACE + 0.35, OK + 0.45, 0.2), () => {
      const cx = PH.w / 2, cy = 450, ok = t > OK, c = C.em, r = 96;
      if (!ok) {
        for (const [sx, sy] of [[-1, -1], [1, -1], [1, 1], [-1, 1]]) line(`M${cx + sx * r},${cy + sy * 46} V${cy + sy * 72} Q${cx + sx * r},${cy + sy * r} ${cx + sx * 72},${cy + sy * r} H${cx + sx * 46}`, 1, c, 9);
        line(`M${cx - 36},${cy - 34} V${cy - 12}`, 1, c, 9); line(`M${cx + 36},${cy - 34} V${cy - 12}`, 1, c, 9);
        line(`M${cx + 3},${cy - 34} V${cy + 12} H${cx - 9}`, 1, c, 8); line(`M${cx - 36},${cy + 38} Q${cx},${cy + 66} ${cx + 36},${cy + 38}`, 1, c, 9);
        const y = cy + Math.sin((t - FACE) * 5) * 84;
        alpha(0.55, () => line(`M${cx - 122},${y} H${cx + 122}`, 1, c, 4));
      } else { dot(cx, cy, 96 * pop(t, OK, 0.3), c); tick(cx, cy, 90, seg(t, OK + 0.08, OK + 0.35), C.ink); }
      text(ok ? 'Approved once' : 'Checking it’s you', cx, 632, { size: 34, weight: 500, align: 'center' });
    });
    // The result, in the words Hermes builds from real output
    alpha(pop(t, OK + 0.75), () => {
      text('git status', 38, 232, { size: 32, mono: true, color: C.em });
      wrap('Agent-PMO is on main. No changes.', 38, 304, PH.w - 80, { size: 46, weight: 600 });
      box(30, 470, PH.w - 60, 92, 18, C.card);
      text('## main...origin/main', 52, 526, { size: 27, mono: true, color: C.muted });
    });
  }

  /* ---------- 6: memory ---------- */

  const TEAM = [['Claude', 'claude', 480], ['Gemini', 'gemini', 650], ['ChatGPT', 'codex', 820]];
  const SENT = [[0, 1, 'claim'], [0, 2.8, 'evidence'], [1, 4.6, 'evidence'], [2, 6.6, '“I agree”']], TRIP = 0.9;
  const LEVELS = ['Reported', 'Tested', 'Verified'];
  function memory(t) {
    title(['Three agents', 'share one memory.'], t, 0.3, 6.1);
    title(['Agreeing isn’t enough.', 'It takes evidence.'], t, 6.4);
    const level = SENT.slice(0, 3).filter(([, a]) => t > a + TRIP).length, when = level ? SENT[level - 1][1] + TRIP : 0;
    TEAM.forEach(([name, c, y], i) => {
      const lane = `M0,650 C70,650 60,${y} 130,${y} H1000`;
      const hot = SENT.some(([who, a]) => who === i && t > a - 0.3 && t < a + TRIP);
      line(lane, ease(t, -0.3, 0.8), C[c], hot ? 7 : 5);
      alpha(pop(t, 0.4 + i * 0.1), () => text(name, 150, y - 28, { size: 40, weight: 600, color: C[c] }));
      SENT.filter(([who]) => who === i).forEach(([, a, label]) => {
        const k = seg(t, a, a + TRIP);
        if (k <= 0 || (k >= 1 && i !== 2)) return;
        const empty = i === 2, x = mix(330, empty ? 850 : 900, inOut(k));
        g.font = font(32, 600); g.letterSpacing = '-0.3px';
        const w = g.measureText(label).width + 56;
        const ink = blend(C[c], '#6E7681', empty ? seg(t, a + TRIP, a + TRIP + 0.4) : 0);
        alpha(Math.min(1, k * 6), () => {
          box(x - w / 2, y - 34, w, 68, 34, empty ? C.bg : ink, ink, 4);
          text(label, x, y + 11, { size: 32, weight: 600, color: empty ? ink : C.bg, align: 'center' });
        });
      });
    });
    const good = level === 3;
    box(1000, 400, 800, 500, 44, C.card, good ? C.em : C.rule, good ? 6 : 3);
    alpha(pop(t, SENT[0][1] + TRIP), () => {
      text('The export swapped', 1060, 494, { size: 52, weight: 600 });
      text('the day and the month.', 1060, 556, { size: 52, weight: 600 });
    });
    if (level === 0) alpha(pop(t, 0.6), () => text('No record yet', 1060, 494, { size: 52, weight: 500, color: '#6E7681' }));
    LEVELS.forEach((s, i) => {
      const x = 1060 + i * 230, k = i < level ? ease(t, SENT[i][1] + TRIP, SENT[i][1] + TRIP + 0.4) : 0, c = good ? C.em : C.text;
      box(x, 664, 214, 16, 8, C.rule);
      if (k > 0) box(x, 664, Math.max(16, 214 * k), 16, 8, c);
      text(s, x, 728, { size: 36, weight: 600, color: i < level ? c : '#6E7681' });
    });
    const why = ['', 'Nobody has shown evidence yet.', 'One agent has evidence.', 'Two agents each have evidence.'][level];
    alpha(level ? pop(t, when) : 0, () => text(why, 1060, 826, { size: 38, color: C.muted }));
    if (t > 8.6) tip(line('M1800,650 C1880,650 1840,950 1920,950', ease(t, 8.7, 9.7)), t);
  }

  /* ---------- 7: three answers ---------- */

  const ANSWERS = ['The export guide, on the MacBook', 'Nothing right now', '4 of 4 checks passed'];
  const FLOOD = 5;
  function answers(t) {
    ASK.forEach((q, i) => {
      const y = 178 + i * 256, a = 0.3 + i * 0.9;
      alpha(pop(t, a), () => text(q, 120, y, { size: 46, color: C.muted }));
      title([ANSWERS[i]], t, a + 0.35, 1e9, y + 104, 96);
    });
    tip(line('M0,950 H1920', ease(t, -0.3, FLOOD + 0.2) * 0.5), t);
    const k = Math.pow(seg(t, FLOOD, FLOOD + 0.75), 2);
    if (k > 0) { g.save(); dot(960, 950, 13 + 1500 * k, C.em); g.restore(); }
    if (t < FLOOD + 0.6) return;
    title2('Agent PMO', 116, 330, 230, t, FLOOD + 0.7);
    alpha(pop(t, FLOOD + 1.3), () => text('Work goes in. Verified work comes out.', 128, 448, { size: 60, weight: 500, color: C.ink }));
    const end = mark(-433, 716, 14, C.ink, 40, ease(t, FLOOD + 0.8, FLOOD + 2.3), 5);
    if (t > FLOOD + 2.2) dot(end[0], end[1], 40 * pop(t, FLOOD + 2.2, 0.3), C.ink);
    alpha(pop(t, FLOOD + 2.2), () => {
      text('github.com/jacattac314/Agent-PMO', 128, 1006, { size: 44, weight: 600, color: C.ink });
      text('Shown with a sample project and sample results', W - 120, 1006, { size: 30, color: C.ink, align: 'right' });
    });
  }
  function title2(str, x, y, size, t, from) {
    const k = out(seg(t, from, from + 0.8));
    g.save();
    g.beginPath(); g.rect(0, y - size, W, size * 1.24); g.clip();
    text(str, x, y + (1 - k) * size * 1.3, { size, weight: 600, color: C.ink, track: -0.05 });
    g.restore();
  }

  /* ---------- the camera ---------- */

  const DRAW = [questions, route, rules, checks, merge, phoneScene, memory, answers];
  const PAN = 0.65;

  function draw(ctx, time) {
    g = ctx;
    const t = clamp(time, 0, DURATION);
    let cam = 0;
    for (let i = 1; i < SCENES.length; i++) cam += ease(t, SCENES[i].at - PAN, SCENES[i].at + PAN);
    g.save();
    g.fillStyle = C.bg;
    g.fillRect(0, 0, W, H);
    DRAW.forEach((scene, i) => {
      if (Math.abs(i - cam) >= 1) return;
      g.save();
      g.translate((i - cam) * W, 0);
      scene(t - SCENES[i].at);
      g.restore();
    });
    // The phone stays put while the camera moves from merging to commands
    if (cam > 3 && cam < 6) {
      const local = clamp(cam, 4, 5), swap = ease(t, SCENES[5].at - 0.3, SCENES[5].at + 0.3);
      phone((local - cam) * W + PH.x, () => {
        alpha(1 - swap, () => mergeScreen(t - SCENES[4].at));
        alpha(swap, () => phoneScreen(t - SCENES[5].at));
      });
    }
    alpha(Math.min(seg(t, 8.4, 8.9), 1 - seg(t, 78.6, 79)) * 0.9, () => text('Sample project and results', 120, 1048, { size: 26, color: C.muted }));
    g.restore();
  }

  const api = { W, H, DURATION, SCENES, draw };
  if (typeof window !== 'undefined') window.Film = api;
})();
