# InkBridge

[![ci](https://github.com/roofone/inkbridge/actions/workflows/ci.yml/badge.svg)](https://github.com/roofone/inkbridge/actions/workflows/ci.yml)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

**Write on paper-like e-ink. Find it, act on it and edit it in Notion.**

InkBridge is a two-way sync between a [Ratta Supernote](https://supernote.com) e-ink tablet and
Notion. An AI model reads the handwriting. Ordinary code decides what may be written, checks it, and
keeps a way back.

Handwritten notes are easy to make and hard to use: they can't be searched, their to-dos go
nowhere, and a printed page you mark up has to be typed in again. InkBridge closes that loop, and
you keep the pen.

![A printed Notion page with red pen marks: a date replaced, a bullet struck out, a box ticked, a number changed and a margin note](docs/images/pen-edits.png)

*Mark up a Notion page on the tablet and InkBridge turns each mark into an edit of the right block.
This is the image the model is given: new ink in red, on a made-up page.*

It runs every day on its owner's home server. It is self-hosted, built for one person's setup and
shared as is, and not affiliated with Ratta or Notion.

[What it does](#what-it-does) · [How it uses AI](#how-it-uses-ai) · [How it works](#how-it-works) ·
[Try it without a tablet](#try-it-without-a-tablet) · [Install](#install)

## What it does

**Handwriting becomes something you can use**

- New and changed pages are published to Notion, each with a transcript and the original scan.
- Hand-drawn checkboxes become rows in a Tasks database, and Todoist tasks if you like, with
  completion synced both ways.
- Meeting notes are sorted by the symbol in the margin: □ action, \* decision, ? open question,
  → follow-up.
- Appointments you write ("Dentist Jan 5, 2pm") can go on your Google calendar.

**Notion comes to the tablet, and your pen edits go back**

- Pages you choose arrive as PDFs sized for the screen, or at the end of the matching notebook.
- Cross out, correct, tick or add a line by hand and the Notion page changes. Every applied edit is
  logged and can be undone.
- A weekly review gathers what is still open across your notebooks. Tick or strike a line and the
  original closes too.

**Pages tidy themselves up when you ask**

- Draw a circled **c** in the corner to have the page rewritten neatly where you wrote it, a circled
  **r** to have it reorganized under headings, or a circled **u** to go back.
- A circled **?** asks the model for up to three short notes: another page that answers a line, two pages
  that disagree, or a looked-up fact with its source.
- A [tablet plugin](tablet-plugin/README.md) (trial) puts the four marks on toolbar buttons.

![Left: notes in a handwriting font on ruled paper. Right: a close-up with each pen stroke in its own color and its points in white](docs/images/pen-strokes.png)

*Clean pages are real pen strokes, not a picture, so you can still lasso, move and erase them. Each
color on the right is one stroke. This sample is typed text in an open font; InkBridge can
[build a font from your own handwriting](docs/templates/README.md).*

## How it uses AI

AI does the jobs that need judgment. Each has a narrow task, a way to say "not sure", and checks
in code before anything is written.

| The model's job | What keeps it honest |
| --- | --- |
| Transcribe a page | Unsure words are marked `[?]` and unreadable ones `[illegible]`. A page with unreadable words isn't rewritten by clean-up |
| Turn pen marks into edits | Answers follow a JSON schema and name a printed block. Unsure edits show `[?]`; an unsure delete only strikes the text through; a block you changed meanwhile is never overwritten |
| Sort ink into text, drawings and marks | Ink that the model doesn't account for stays exactly as drawn |
| Reorganize a page | Code looks for points that went missing and asks once more, naming them |
| Write notes on a page | The quoted line must be on the page, and each note must cite a page the model was shown or a web source. Anything else is dropped |
| Find appointments | Events already added are recognized, so each goes on the calendar once. Nothing is ever deleted |

Four choices run through all of it:

- **Review by exception.** Nobody works through an approval queue for long. Edits go on the page,
  doubtful ones carry a `[?]` where you will read them, and undo is always there.
- **Private notes stay out of web searches.** The call that reads your notebook has no tools. It can
  only hand over a question, which it is told to word without private names, and a second call
  searches with nothing but that question.
- **Prompts are tested on real pages.** A development-only replay runs the current prompts on an
  archived page in memory and shows the result, without touching the notebook or its record.
- **Pay only for change.** Pages are hashed, so an unchanged page costs no model call.

InkBridge currently runs on Anthropic's Claude models. The approach isn't tied to them: each job sits
behind a small class, so another vision model could be added there, though none has been yet.

[docs/AI.md](docs/AI.md) covers each model call, its checks and what can still go wrong.

## How it works

```mermaid
flowchart LR
    T["Supernote tablet"] <--> D["Google Drive"]
    D -->|"changed notebooks and pen marks"| E["InkBridge<br/>checks, conflicts, undo"]
    E -->|"PDFs, filed and clean pages"| D
    E <-->|"images and text in,<br/>proposals out"| C["AI model"]
    E <-->|"pages, tasks, edits"| N["Notion"]
    E <--> S[("SQLite<br/>sync state")]
    E <-.->|optional| O["Todoist, Google Calendar"]
```

One Python service polls Drive, works out what changed page by page, and keeps its state in SQLite. It
ships as a Home Assistant app or a Docker container. The parts that took the most care:

- **Writing an undocumented file format.** The tablet redraws a page from its stroke records, so clean
  pages are written as strokes. The result is parsed back, and every other page must be unchanged
  before it is uploaded.
- **Syncing without losing work.** Pages keep their identity when they are moved or renamed, and an edit
  on both sides is flagged instead of overwritten.

More in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/SYNC_PROTOCOL.md](docs/SYNC_PROTOCOL.md) and
the [decision records](docs/adr), which say why each choice was made.

## Does it change my notebooks?

Not by default: notebooks are only read. Two options let InkBridge write to them, and both need
you to grant it full Google Drive access first.

| Option | What it writes | Safeguards |
| --- | --- | --- |
| `clean_up` | Replaces the ink on pages you mark, or adds a clean copy after them (`clean_keep_original`). Adds short AI notes to pages with a circled ? | Waits until the notebook has been left alone, keeps the original first (in Notion, or for notes as a pinned Drive version), and checks that your other ink is unchanged |
| `send_to_notebooks` | Adds pages at the end of a notebook, and the weekly review as a new one | Never edits existing pages, and pins Drive's previous version so you can go back |

These write an unofficial file format. Keep your own backup, and try them on a test notebook first.

## What you need

- A Supernote that syncs to Google Drive. InkBridge is tested only on the A5 X2 Manta. Other models
  may sync to Notion, but PDFs are sized for the Manta and only Manta notebooks accept added pages.
- A Notion workspace and an internal integration token.
- A Google Cloud project, for a service account and, to send pages, an OAuth client.
- An [Anthropic API key](https://console.anthropic.com/settings/keys) for handwriting
  transcription, pen edits, clean-up and notes. You pay per use.
- Something that is always on: Home Assistant, or any machine with Docker.

Setup has many steps, most of them in Google Cloud.

**Privacy:** page images go to Anthropic for transcription, and transcripts and page images are
stored in your Notion. To keep images away from Anthropic, set the transcriber to `native` (the
tablet's recognized text only) or `off`, turn off `annotations`, and leave clean-up off. Some
features also send page text (notes, appointments, choosing a notebook). See
[docs/SECURITY.md](docs/SECURITY.md).

## Install

Follow [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). It covers both routes:

- **Home Assistant:** add `https://github.com/roofone/inkbridge` as an app (add-on) repository and
  install InkBridge from the store.
- **Docker:** clone the repository and run it with `docker compose`.

## Try it without a tablet

You need Python 3.13. This makes a synthetic notebook, then reads and renders it, with no accounts
or keys:

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,server]"

inkbridge sample --out samples/sample.note
inkbridge inspect samples/sample.note        # page IDs, headings, keywords
inkbridge render samples/sample.note --out out/
```

To publish to Notion from your machine, copy `.env.example` to `.env` and fill it in, then:

```bash
inkbridge notion-setup       # adds InkBridge's columns to your database
inkbridge sync --limit 1     # publishes one page; run it again and it skips that page
inkbridge watch --port 8080  # keeps running; /status shows progress
```

## Known limits

- Transcription makes mistakes, more so with messy writing. A "Writing preferences" page in Notion
  lets you describe your handwriting and the names you use.
- Sync is not instant. InkBridge checks Drive every 30 minutes by default, and the tablet has to
  upload first.
- Clean-up skips landscape pages, pages with text boxes or extra layers, and text it can't read.

## Development

```bash
ruff check .
pytest -q          # 500+ unit tests, no network
pytest -m live     # end to end against a real Notion database; needs credentials
```

```
backend/inkbridge/
  adapters/     Supernote files, Google Drive, Google Calendar, Notion, Todoist
  ai/           transcription, page layout, pen marks, notes, appointments, notebook matching
  fonts/        builds a font from your handwriting
  rendering/    page images, tablet PDFs, pen strokes
  storage/      SQLite sync state
  sync/         change detection, sending, pen edits, filing, clean-up, the poll loop
  api/          status page and Google Drive sign-in
docs/           deployment, architecture, AI, security, decision records (docs/adr)
inkbridge/      Home Assistant app manifest and changelog
tablet-plugin/  toolbar buttons for the tablet (React Native)
tests/          unit tests on synthetic notebooks, plus live tests
```

InkBridge was designed by its owner and built with [Claude Code](https://claude.com/claude-code): the
owner sets the goals, makes the product decisions and tests on a real tablet, and Claude Code writes the code.
It reads and writes `.note` files with the
[supernote](https://github.com/allenporter/supernote) library.

## License

[Apache License 2.0](LICENSE)
