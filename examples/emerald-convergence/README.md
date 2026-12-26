# Emerald Convergence

The multi-agent animation for Hermes, plus a small project that runs real agents through it.

Each agent is one strand. Every strand is the Emerald V10 loop, with its shape function copied unchanged. The picture follows execution events, so it can't show work that didn't happen.

## Run it

```bash
python3 server.py
```

Open `http://127.0.0.1:8799` and choose **Run the practice project**. It needs Python 3.10 or later and at least one agent from `agents.json`. Agents that aren't installed are left out.

The practice project asks every agent to write the same league table function. They review each other's code and revise. Hermes runs 13 checks on every version and puts the results and sizes on the ballot, then the agents vote for up to two rounds. If every running agent picks the same solution, the checks run on it again before it counts as verified. The standings score each agent's first draft and final version with the same checks.

The checks come before the vote for a reason. In the first four contests here with more than one agent, that evidence wasn't on the ballot, and all four ended split although every solution worked. Those runs are in `recordings/` with the later ones. The latest, `00f0ba3d63d5`, had the evidence and agreed in the first round. One run is a good sign, not proof.

## What the motion means

| You see | It comes from |
| :--- | :--- |
| Coils grow | Output that agent has written so far |
| A strand speeds up and glows | Output is arriving now |
| Strands weave past each other | A debate is under way |
| Light runs along one strand | That agent's review just landed |
| Strands fall into step | Finished revisions and matching votes |
| One emerald loop | Every running agent voted for the same solution |
| Emerald fills from the left | Checks passed so far |
| Checkmark | Every check ran and passed |
| Amber | No agreement, a failed check, a failed run or a lost connection |

Each stage stays up for at least 1.4 to 2.6 seconds, so the picture can trail the run by a few seconds. Stops and failed runs show at once.

A consensus that the recorded votes don't support, or a pass that the check results don't support, shows as "No agreement" and never as success.

## Add it to Hermes

1. Copy `emerald-convergence.js` into `static/` and load it with a script tag.
2. Put an empty `div` at the top of the incoming bubble, then create the view and pass it events:

```js
const view = new EmeraldConvergence.View(div);
EmeraldConvergence.follow(view, `/chat/runs/${runId}/stream`);
```

If Hermes already has its own stream reader, call `view.push(event)` for each event instead of `follow`. Call `view.destroy()` when the bubble is removed.

Events look like `{"id": 7, "t": 12.4, "event": "agent.delta", "data": {...}}`, where `t` is seconds since the run started.

| Event | Data |
| :--- | :--- |
| `run.started` | `agents`: list of `id`, `label`, `family` |
| `agent.started`, `agent.finished` | `agent`, `stage`: `draft`, `review`, `revise`, `vote` or `answer` |
| `agent.delta` | `agent`, `chars`, `thinking` (lengths, not text) |
| `agent.failed` | `agent`, `reason` |
| `debate.started`, `collaboration.started` | none |
| `candidate.checked` | `agent`, `passed`, `total`, `size` (recorded, not drawn) |
| `agent.vote` | `agent`, `choice` |
| `consensus.reached`, `consensus.failed` | `choice` or `reason` |
| `verify.started`, `check.result`, `verify.passed`, `verify.failed` | `total`, `ok`, `passed` |
| `run.finished`, `run.cancelled`, `run.failed` | `reason` for a failure |

A plain chat reply needs only `run.started`, `agent.started`, `agent.delta`, `agent.finished` and `run.finished`. It ends as "Answered, not checked".

## Tests

```bash
node --test tests/state.test.js
python3 -m unittest discover tests
node --test tests/browser.test.js
```

The browser tests need Playwright. Stand-in agents and `fixtures.js` are used only for tests and for the "Test events" menu, which says that no agent ran.

## Limits

- Only the `claude` command has been run for real here. The `gemini`, `codex`, `grok`, `muse` and `local` entries in `agents.json` are untested against the real tools, so check each command before relying on it.
- Agent code is filtered and run in a separate process with time limits. That isn't a sandbox. Run contests only with agents you trust.
- Each contest makes 12 to 15 calls with three agents, and they count against your plans.
