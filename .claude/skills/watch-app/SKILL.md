---
name: watch-app
description: Use when building, changing or debugging anything that shows something on a screen, such as a web page, desktop or terminal program, phone app, game or animation, and before saying that a visible change works.
---

# Watch the app

Launch the program, take a picture every second, and look at the pictures before deciding what is wrong. The owner wants this to be the main way agents troubleshoot. Do it first, and again after the fix.

## Steps

1. Run `watch.mjs` from this skill's folder. Do the thing that goes wrong while it is watching, with `--do` on a web page.

   ```bash
   node watch.mjs --run "npm run dev" --url http://localhost:3000 --seconds 15 \
     --do "await page.click('text=Save')"
   ```

2. Open every `sheet-N.png` it lists. The pictures are in time order, each with its time and how much changed. A red bar means something failed just before that picture.
3. For each step, compare what you see with what should be there. Look for blank or half-loaded screens, a screen that stops changing, things that jump, overlap, are cut off or vanish, and wrong text or numbers.
4. Open the full-size picture in `frames/` where something looks wrong, and read `log.txt` at that time.
5. Fix it, run the same command again, and compare the two sheets.
6. Report what the pictures showed before and after. Give the owner the sheet when they would want to see it.

## Which command

| Program | Options |
| :--- | :--- |
| Web page you need to start | `--run "START COMMAND" --url URL` |
| Web page already running, or a file | `--url URL` or `--url file:///full/path/index.html` |
| Desktop program on Linux | `--run "START COMMAND" --screen` |
| Terminal program on Linux | `--run "xterm -e ./menu.sh" --screen` |
| Mac program | `--run "My.app/Contents/MacOS/My" --shot "screencapture -x {file}"` |
| iPhone simulator | `--shot "xcrun simctl io booted screenshot {file}"` |
| Android phone or emulator | `--shot "adb exec-out screencap -p > {file}"` |

The Mac, iPhone and Android rows have not been tried yet. On a Mac the picture is the whole main screen, other windows included, and the terminal needs the Screen Recording permission.

`node watch.mjs --help` lists the rest: `--size 390x844` for a phone-sized page, `--every 0.2` for fast motion, `--seconds`, `--wait` and `--out`.

## What pictures miss

| What is wrong | Use as well |
| :--- | :--- |
| It happens in under a second | `--every 0.2` |
| Nothing looks wrong, such as wasted work, memory growth or wrong saved data | `log.txt`, tests, a profiler |
| The program shows nothing, such as an API or a library | Its tests and its output |

Keep running the project's tests. "No errors were reported" only means that nothing crashed, so still look at the pictures.

## Rules

- Pictures can show private information. They go to a temporary folder. Do not commit them.
- `--run` and `--shot` run any command they are given. Use them only for commands you could run directly, and do not ask for a standing approval of this tool.
- If the program can't be launched here, say so and say what is missing. Do not describe a screen you have not seen.
