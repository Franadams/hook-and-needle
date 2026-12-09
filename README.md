# Hook & Needle

A crochet and sewing planner. Show it a photo of a garment you love and it works out how to make it: the pieces, materials, steps and techniques, and, if no free pattern fits, a pattern of your own. Then it keeps the project moving on a board, with the next step always in view.

**[Try the demo →](https://franadams.github.io/hook-and-needle/)** No sign-in. The board, stash and 3D stitch lessons all work in the demo. The Claude features run in the [full version](#run-the-full-version).

![The home page with an example breakdown of a square-neck puff-sleeve top](docs/home.jpg)

![The project board with Someday, Planning, Making and Finished columns](docs/board.jpg)

## What it does

- **Figure it out.** Add a photo or a description. Claude returns the pattern pieces (drawn as pattern-paper shapes), materials with amounts, steps sized for one sitting, techniques to learn, and search phrases that open YouTube, Ravelry, Pinterest, Reddit and Google. It suggests links to search for, never made-up ones.
- **Patterns.**
  - Sewing: the app drafts the pieces from your own measurements and makes a printable PDF, tiled onto A4 or Letter with a test square.
  - Crochet: patterns are written in two steps. Claude proposes a design you can approve or change, then writes the rows, and the app checks the stitch counts.
- **My projects.** A board (Someday, Planning, Making, Finished) with progress, a row counter, a shopping list, photos, pinned links and "Ask Claude" about any project. Finished projects go on a "Made it" wall.
- **Stash.** Your yarn and fabric. "What can I make?" suggests projects from what you already have.
- **Learn.** 3D lessons for 17 crochet stitches and 10 sewing stitches, with one continuous strand of yarn, soft shadows and optional read-aloud. "Build it in 3D" reads a crochet pattern stitch by stitch and builds the piece.

## Run the full version

You need a Mac (or a Windows or Linux computer with Python 3.9 or newer) and an [Anthropic API key](https://console.anthropic.com/settings/keys). Claude is billed to your Anthropic account by use.

1. Download this project: the green **Code** button, then **Download ZIP**. Unzip it.
2. Double-click **start.command**. The first time, it sets things up, which takes about a minute. Then your browser opens the app.
   - If macOS says it can't verify start.command, click **Done** (not Move to Trash). Then go to **System Settings → Privacy & Security**, scroll down, click **Open Anyway** and enter your Mac password.
   - On a Mac that has never used developer tools, macOS may first ask to install the **Command Line Developer Tools**. Click **Install**, wait for it to finish, then double-click start.command again.
3. Paste your API key into the note in the corner and press **Save key**.

Leave the Terminal window open while you use the app. Close it, or press Ctrl+C in it, to stop.

**Without the Mac launcher** (Linux, or a Mac from Terminal):

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py --open
```

On Windows, in Command Prompt:

```
py -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python server.py --open
```

**Where things are kept:**

- Your API key is in `.env`.
- Your board is in the `data` folder. To back it up, stop the app, then copy the whole `data` folder.

Neither is uploaded to GitHub.

## How it's built

| File | What it is |
| --- | --- |
| `index.html` | The whole app in one file: HTML, CSS and JavaScript, no build step. 3D uses three.js r128, and PDFs use jsPDF. |
| `claude-local.js` | Lets the app run outside claude.ai (see below). |
| `server.py` | A small Python server for the full version, using only the standard library and the official Anthropic SDK. |
| `demo-board.json` | The example projects a new demo visitor starts with. |
| `tests/test_server.py` | Tests that run the server against a fake Anthropic API. |

**Why there's a stand-in file.** The app began as a claude.ai artifact, where the page asks `window.claude` for storage, Claude, read-aloud and downloads. `claude-local.js` provides the same calls everywhere else, so `index.html` runs unchanged:

| | Full version (`server.py`) | Demo (GitHub Pages) |
| --- | --- | --- |
| Storage | SQLite on your computer | Your browser (IndexedDB) |
| Claude | Your API key, through the server | Off |
| Read-aloud | Browser speech | Browser speech |
| Downloads | Ordinary downloads | Ordinary downloads |

**Claude.**

- The server uses Claude Opus 5.5 and streams each answer back to the page as it's written.
- It sets the effort per task: higher for writing a crochet pattern, lower for quick answers.
- It turns on the API's server-side fallback, so a request Claude declines can be retried on another model.

**Security.**

- The API key never reaches the browser.
- The server listens only on `127.0.0.1`.
- It serves only the app's own files.
- It checks the `Host` and `Origin` headers and requires a custom header on every API call. That way, other websites you visit can't use your key or read your board.

**Tests.** After the first run of `start.command`:

```
.venv/bin/python -m unittest discover -s tests -v
```

Built with [Claude Code](https://claude.com/claude-code).
