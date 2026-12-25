"use strict";
const $ = (id) => document.getElementById(id);
const toBytes = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
const toB64 = (b) => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
let current = null;
let busy = false;

async function api(path, body) {
  const res = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) { show("locked"); throw new Error("Locked. Unlock with Face ID to continue."); }
  if (!res.ok) throw new Error(data.say || (typeof data.detail === "string" && data.detail) || "Something went wrong. Nothing ran.");
  return data;
}

function show(...ids) {
  for (const id of ["locked", "ask", "card", "result"]) $(id).hidden = !ids.includes(id);
}

// The page says whether speech started, because a silent phone looks the same as blocked speech.
let utterance = null;
function speak(text) {
  const voice = (message) => { $("voice").textContent = message; };
  if (!("speechSynthesis" in window)) return voice("This browser can't speak.");
  // WebKit can lose an utterance queued right after cancel(), so cancel only a reply that hasn't finished.
  if (utterance) speechSynthesis.cancel();
  const u = utterance = new SpeechSynthesisUtterance(text);
  const report = (message) => { if (u === utterance) { clearTimeout(timer); voice(message); } };
  const timer = setTimeout(() => report("Speech didn't start. Tap Speak again."), 2500);
  u.onstart = () => report("Speaking…");
  const finish = (message) => { report(message); if (u === utterance) utterance = null; };
  u.onend = () => finish("Spoken. Heard nothing? Turn off silent mode and turn up the volume.");
  u.onerror = (ev) => finish(`Speech failed (${ev.error}). Tap Speak again.`);
  voice("");
  speechSynthesis.speak(u);
}

// Shell quoting, so the line shown is unambiguous about where each argument ends.
const quote = (a) => (/^[\w@%+=:,./-]+$/.test(a) ? a : "'" + a.replace(/'/g, "'\\''") + "'");

function showCard(req) {
  current = req;
  const e = JSON.parse(req.envelope);
  // One element per argument, so a line can only break between arguments and never inside a flag.
  $("cmd").replaceChildren(...e.argv.flatMap((a) => {
    const arg = document.createElement("span");
    arg.textContent = quote(a);
    return [arg, " "];
  }));
  $("note").textContent = e.note;
  $("device").textContent = e.device;
  $("cwd").textContent = e.cwd;
  $("raw").textContent = JSON.stringify(e, null, 2);
  tick();
  show("card");
}

function tick() {
  if (!current || busy) return;
  const left = JSON.parse(current.envelope).expires_at - Math.floor(Date.now() / 1000);
  $("expires").textContent = left > 0 ? `in ${left} seconds` : "expired";
  $("approve").disabled = left <= 0;
  $("deny").textContent = left > 0 ? "Deny" : "Close";
}

function showResult(req) {
  current = null;
  $("say").textContent = req.say;
  $("say").className = req.state === "done" ? "" : "bad";
  $("output").textContent = req.output;
  $("output").hidden = !req.output;
  show("ask", "result");
  speak(req.say);
}

async function sign(challenge, rpId, passkeys) {
  const cred = await navigator.credentials.get({ publicKey: {
    challenge, rpId, userVerification: "required", timeout: 60000,
    allowCredentials: passkeys.map((id) => ({ type: "public-key", id: toBytes(id) })),
  } });
  const r = cred.response;
  return { id: cred.id, rawId: toB64(cred.rawId), type: cred.type, response: {
    clientDataJSON: toB64(r.clientDataJSON), authenticatorData: toB64(r.authenticatorData), signature: toB64(r.signature),
    userHandle: r.userHandle ? toB64(r.userHandle) : null,
  } };
}

function on(id, event, fn) {
  $(id).addEventListener(event, async (ev) => {
    ev.preventDefault();
    if (busy) return;
    busy = true;
    $("error").textContent = "";
    try { await fn(); } catch (err) {
      $("error").textContent = err.name === "NotAllowedError" ? "Face ID didn't go through. Nothing ran." : err.message;
    } finally { busy = false; tick(); }
  });
}

on("enroll", "submit", async () => {
  const code = $("code").value.trim();
  const o = await api("/v1/enroll/options", { code });
  const cred = await navigator.credentials.create({ publicKey: {
    ...o, challenge: toBytes(o.challenge), user: { ...o.user, id: toBytes(o.user.id) }, excludeCredentials: [],
  } });
  await api("/v1/enroll", { code, credential: { id: cred.id, rawId: toB64(cred.rawId), type: cred.type, response: {
    clientDataJSON: toB64(cred.response.clientDataJSON), attestationObject: toB64(cred.response.attestationObject),
  } } });
  show("ask");
});

on("unlock", "click", async () => {
  const o = await api("/v1/login/options", {});
  await api("/v1/login", { credential: await sign(toBytes(o.challenge), o.rp_id, o.passkeys) });
  show("ask");
});

on("ask", "submit", async () => {
  const text = $("text").value.trim();
  if (!text) return;
  // Clear the last result first, so a refusal shows right under the button and not below old output.
  $("text").blur();
  show("ask");
  showCard(await api("/v1/requests", { text }));
});

on("approve", "click", async () => {
  // iOS only allows speech that starts inside a tap, so open the channel now and use it for the result.
  if ("speechSynthesis" in window) speechSynthesis.speak(new SpeechSynthesisUtterance(""));
  // Sign the hash of the exact text shown on the card, computed here rather than taken from the server.
  const text = new TextEncoder().encode("hermes-exec-v1\n" + current.envelope);
  const credential = await sign(await crypto.subtle.digest("SHA-256", text), current.rp_id, current.passkeys);
  showResult(await api(`/v1/requests/${current.id}/approve`, { credential }));
});

on("deny", "click", async () => {
  await api(`/v1/requests/${current.id}/deny`, {});
  current = null;
  show("ask");
});

on("again", "click", async () => speak($("say").textContent));

// Picks up requests made elsewhere, such as from a Watch Shortcut.
async function poll() {
  if (busy || current || document.hidden || $("ask").hidden) return;
  try {
    const [next] = await api("/v1/requests");
    if (next && !busy && !current) showCard(next);
  } catch { /* the next action reports it */ }
}

setInterval(tick, 1000);
setInterval(poll, 2000);
api("/v1/requests").then(([next]) => (next ? showCard(next) : show("ask")), () => show("locked"));
