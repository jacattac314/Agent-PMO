# Agent PMO film

[Back to the docs index](../README.md)

An 89-second animation that shows what Agent PMO does. It has no sound; the words are on screen.

| File | Use |
| :--- | :--- |
| [agent-pmo.mp4](agent-pmo.mp4) | The video, 1920 by 1080 at 60 frames a second, for posts, slides and talks |
| [index.html](index.html) | A page that plays the film, with a scrubber and a button for each scene |
| [film.js](film.js) | The film itself: `Film.draw(ctx, t)` paints the frame at `t` seconds |
| [render.mjs](render.mjs) | Turns `film.js` into the video |

## What it shows

One emerald line is the request. It runs through every scene.

| Starts at | Scene | Comes from |
| :--- | :--- | :--- |
| 0:00 | Three questions about work spread over several agents and computers | [The problem](../../README.md#the-problem) |
| 0:08 | Work goes to the computer that holds the project, and the kind of work picks the agent | [router.py](../../hermes/router.py), [dispatcher.py](../../hermes/dispatcher.py) |
| 0:17 | Fixed rules allow, hold or deny each action | [policy/engine.py](../../hermes/policy/engine.py) |
| 0:27 | An agent's "done" is checked four ways, fails, goes back with the cause, and passes | [evidence.py](../../hermes/execution/evidence.py) |
| 0:47 | Nothing merges until the owner approves | [worktree.py](../../hermes/worktree.py) |
| 0:56 | One exact command is approved by phone with Face ID | [Hermes Exec](../../hermes_exec/README.md) |
| 1:09 | Three agents share a memory that needs evidence, not agreement | [AGENTS.md](../../AGENTS.md) |
| 1:19 | The three questions, answered | |

## What is not live yet

- The project, test counts and results are samples, and the film says so.
- The approval screen at 0:47 belongs to the private app. This repository has the merge step but does not serve that screen yet.
- One real task has been [built, checked and reviewed](../asana-delivery-findings.md) by agents in the way 0:27 shows. No real task has run since agents were confined to their own copy, which so far is covered only by tests.

## Change it

Edit `film.js`, open `index.html` in a browser to look, then render. Rendering needs Playwright with Chromium, and ffmpeg. It takes about two minutes on four cores.

```bash
node docs/showcase/render.mjs
```

The Geist fonts are under the [SIL Open Font License](fonts/LICENSE).
