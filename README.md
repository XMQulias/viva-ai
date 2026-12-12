<img width="1920" height="1200" alt="image" src="https://github.com/user-attachments/assets/3c0dea39-f8a5-4473-9048-9288c94f6932" />
<img width="832" height="553" alt="image" src="https://github.com/user-attachments/assets/f48e010a-58c2-4c78-82ff-741dd0216257" />
<img width="1920" height="1200" alt="Screenshot_20261212_095642" src="https://github.com/user-attachments/assets/831618ec-3e4d-4eef-864d-09389b288c23" />
(In the image above, a 4b model was used as Basic.)

# VivaAI

**Version 0.0.9alpha**

A Linux-first Python popup assistant that routes requests between three local LM Studio models you assign:

- **Runner** — default model, lightweight answers and request classification.
- **Basic** — general-purpose tasks and moderate reasoning.
- **Deep** — advanced coding, complex reasoning, and vision-capable models.

VivaAI uses LM Studio's native REST API for model loading/unloading and its OpenAI-compatible Chat Completions endpoint for inference.
It is your responsibility to download your own models of your choice, ranging from fast (runner) to slow (deep).

## Requirements

- Linux desktop session (X11 or Wayland) with Tk support.
- Python 3.10+.
- LM Studio with its local API server enabled.
- LM Studio version supporting `/api/v1/models/load` and `/api/v1/models/unload` (LM Studio 0.4.0+ recommended).

Install Tkinter if missing (Arch shown; Debian/Ubuntu: `python3-tk`):

```bash
sudo pacman -S tk
```

## Setup

1. Clone or extract the project to a permanent folder.
2. Make the launcher executable: `chmod +x assistant.sh`
3. Start the LM Studio local API server, normally at `http://localhost:1234`.
4. On first run a `config.json` is created (it is git-ignored, so your model IDs, API token and prompts stay private; see `config.example.json` for the defaults). Open the popup's Settings (Right Alt + ,) and enter the exact model IDs shown by LM Studio for Runner, Basic and Deep.
5. Run `./assistant.sh`.

No pip packages are required; this uses Python's standard library and Tkinter.

Image paste needs no extra tools: the app reads the clipboard itself through libX11
(Tk runs on X11, or via XWayland on a Wayland session). `wl-clipboard` (provides `wl-paste`;
`sudo pacman -S wl-clipboard`) and `xclip` are used as optional fallbacks only if installed.

## Using it

| Action | Keys |
| --- | --- |
| Send | `Enter` |
| New line in prompt | `Shift+Enter` |
| Attach image from clipboard | `Ctrl+V` (when the clipboard has an image and no text; screenshots from Spectacle work) |
| Force image paste | `Ctrl+Shift+V` (use if an app copies text next to the image) |
| Remove last attachment | `Backspace` on an empty prompt, or click the `[image ...]` chip |
| Open settings | `Right Alt + ,` (works with AltGr layouts too) |
| Clear prompt / quit | `Esc` (first press clears, second quits) |

The shortcut works while the assistant window is focused; it is not a system-wide hotkey.

## Commands

Words starting with `/` at the beginning of a prompt change how that prompt is handled. They can be
combined in any order, and they are removed before the model sees your request.

| Command | What it does |
| --- | --- |
| `/ws <request>` | Opens the [Workspace](#workspace-file-access) for this request and sends it **straight to Basic**, skipping Runner. (With a pasted image it goes to Deep, which is the only model that can see images.) |
| `/mem [<request>]` | Turns [session memory](#session-memory) **on** until the app is closed. Typed alone, it only switches memory on. |
| `/nomem [<request>]` | Turns session memory off and forgets everything remembered. |
| `/forget [<request>]` | Forgets what was remembered so far; memory stays on if it was on. |

Examples: `/ws summarise notes.md` · `/ws /mem let's draft a plan in plan.md` · `/forget new topic: ...`

Parsing stops at the first word that is not a command, so `/etc/hosts explain this` is an ordinary prompt.
A command typed alone (like `/mem`) answers on the status line without opening a window.
Triggers can be renamed (comma-separated aliases are fine, e.g. `/ws, /workspace`) and `/ws` can target Deep
instead of Basic, in Settings under *Commands* (or `config.json` → `commands`). To add a command, see
`app/commands.py`: one small class plus one line in `COMMANDS`; it appears in Settings automatically.

## Images / vision

Pasting an image attaches it to your prompt. Any request with an image skips Runner's
routing and goes straight to **Deep**, since it is the only vision-capable model. Deep must
be a vision model in LM Studio (e.g. one with its mmproj/vision files). Up to 4 images per
prompt, 20 MB each. Images are sent as base64 data URLs in the standard chat-completions
`image_url` format. Image-only prompts are allowed ("Describe the attached image." is used).

## Tools

Models can call tools during an answer. Two web tools and a window tool ship by default (file access is a separate, on-demand group: see *Workspace* below):

| Tool | What it does |
| --- | --- |
| `web_search` | DuckDuckGo search (no API key). Returns a few titles, URLs and short snippets. |
| `fetch_page` | Opens a URL and returns only the readable text: scripts, menus and footers are stripped, `<main>`/`<article>` is preferred, and the text is cut to `max_chars` (default 3000). The model can continue with a `start` offset. |
| `show_window` | Opens a small window on your screen showing a workspace file or some text (see [Windows](#windows-show_window)). |

**Who can use what** is set per tool and per model, in Settings (Right Alt + ,) under *Tools*, or
in `config.json`:

```json
"tools": {
  "max_rounds": 4,
  "max_result_chars": 4000,
  "access": {
    "web_search": {"runner": false, "basic": true, "deep": true}
  },
  "settings": {
    "web_search": {"max_results": 5, "snippet_chars": 250, "region": "wt-wt"},
    "fetch_page": {"max_chars": 3000}
  }
}
```

Tick **Runner** to let the lightweight model use a tool too (off by default, since small models are
unreliable at tool calling; the router prompt may need a tweak so it still returns its JSON after a
search, recommended that you try it on your own with your own models). Access changes apply immediately. Models must support tool calling in LM Studio.
`max_rounds` caps tool calls per answer; after that the model must answer with what it has.
To save context, lower `max_results`, `snippet_chars`, `max_chars` or `max_result_chars`.

**Adding your own tool:** create `app/tools/my_tool.py`, subclass `Tool` (see `app/tools/base.py`),
and end the file with `TOOLS = [MyTool()]`. It is discovered automatically and shows up in Settings. To keep a group of tools out of the model's
context until needed, copy the pattern in `app/tools/workspace.py` (a gateway tool with `unlocks = "name"` plus
member tools with `group = "name"`).

**Notes:** search works by reading DuckDuckGo's web pages, so it can break if DuckDuckGo changes them or
temporarily blocks you for too many searches (the error is passed to the model; fix lives in
`app/tools/web_search.py`). `fetch_page` refuses localhost, LAN and other private addresses, so a
malicious web page cannot make the model reach LM Studio or devices on your network. The web
tools are read-only. File access exists only inside the Workspace folder (below); there is no shell
and nothing can execute anything.

## Windows (`show_window`)

An optional tool that lets Basic or Deep put something on your screen: a file from the [Workspace](#workspace-file-access)
(text, `.png` or `.gif`) or a piece of text. Ask for it naturally ("show me notes.md", "open the log") or with
`/ws show me ...` so the workspace is already open. What a window shows is only for you: it is never sent back to the model.

- **Bare on purpose:** no buttons, no scrollbar. The window **fits its content** (up to a size limit and never more
  than most of the screen). `Esc` closes the focused window and hands the keyboard back to the prompt, the mouse wheel and
  arrow / PgUp / PgDn / Home / End keys scroll long content (the title then says `· scroll`), `Ctrl+C` copies a selection.
- **One by one:** if several windows are requested they open in sequence, a second apart, each stepping diagonally
  from the centre of the screen.
- **No clutter:** showing the same file again refreshes its window in place instead of opening another; at most `max_open`
  windows exist (the oldest closes first); and a model that tries to queue dozens is stopped after `max_open` waiting.
- **Big images** are shrunk to fit the screen (PNG and GIF only; Tk reads nothing else without extra libraries).
- **Off for a model?** Untick it under *Tools* in Settings. Runner cannot use it by default and is told to hand such
  requests to Basic or Deep.

All of these are editable in Settings under `show_window` (or `config.json` → `tools` → `settings` → `show_window`):

| Setting | Default | Meaning |
| --- | --- | --- |
| `delay_ms` | 1000 | Pause between windows opened together. |
| `max_open` | 6 | Most windows open and waiting at once. |
| `auto_close_s` | 0 | Close each window after this many seconds (0 = never). |
| `max_chars` | 20000 | Longest text shown; the rest is cut with a note. |
| `max_width_chars` / `max_height_lines` | 100 / 35 | Largest window size (also capped by the screen). |
| `cascade_px` | 28 | Diagonal offset between windows (0 = same spot). |
| `wrap` | 1 | 1 wraps long lines, 0 keeps them on one line. |
| `reuse` | 1 | 1 refreshes a window when the same file is shown again. |
| `take_focus` | 1 | 1 gives new windows the keyboard (so `Esc` closes them). With 0, click a window first. |

## Workspace (file access)

A folder inside the project (`workspace/`, git-ignored, created on first use) where **Basic** and **Deep**
can read, create, edit and delete files with no restrictions. It is built for small models, so the file tools
cost nothing until they are needed:

1. Models are offered one extra tool, `open_workspace` ("call this first if the request involves files").
2. When a model calls it, the request **restarts from scratch** with the file tools added and the folder's
   contents listed in the system prompt. The model never sees its tools change mid-answer and does not
   carry its earlier reasoning along. Results of tools it already used (for example a web search) are
   passed on so they are not repeated, and the tool-round budget starts over.
3. The next request starts locked again, so ordinary questions never pay for the file tools.

| Tool (after opening) | What it does |
| --- | --- |
| `list_files` | Lists files and folders (recursively), optionally in a subfolder. |
| `read_file` | Reads a text file. Long files are paged with a `start` offset. Binary files are refused. |
| `write_file` | Creates or replaces a file; folders are created automatically. `append=true` adds to the end, so long files can be written in parts (a single answer is limited by *Maximum output tokens*). |
| `delete_file` | Deletes a file or an *empty* folder. |

Paths are relative to the workspace. Common small-model habits (`/notes.md`, `./notes.md`, `workspace/notes.md`)
are accepted. Anything that resolves outside the folder (`../`, absolute paths elsewhere, symlinks pointing out) is refused,
so the model cannot reach the rest of your system. Inside the folder it can change or delete anything, so keep
only files there that you are happy for a model to modify.

Runner has no file access by default; it is told (in code, not in your editable prompts) to delegate file
requests to Basic or Deep. Access is set per model in Settings under `open_workspace`, which is the only
file-related entry shown there; the file tools follow it. Its settings:

| Setting | Meaning |
| --- | --- |
| `folder` | Workspace location: relative to the project folder, or an absolute path. `/` and your home folder are refused. |
| `max_read_chars` | Most text `read_file` returns per call (keep it below *max result chars*). |
| `max_write_kb` | Largest single `write_file` call. |
| `max_list` | Most entries shown when listing. |

## Session memory

Off by default: each request is independent, which suits small models and keeps context small. Turn it on
with `/mem` (or "Start every session with memory on" in Settings) and the model sees your recent exchanges
with every request until you close the app.

- **Sticky:** `/mem` once and every later prompt remembers, no need to repeat it. `/nomem` switches it off
  and wipes it; `/forget` wipes it but keeps it on. The status line shows `Memory on · N exchanges`.
- **RAM only:** nothing is written to disk; closing the app forgets everything.
- **Only what matters:** your request (without its `/commands`) and the final answer. No tool results,
  reasoning or image data (an image is remembered only as `[1 image attached]`).
- **Capped:** the newest exchanges are kept up to *Most exchanges remembered* (default 10) and
  *Most characters remembered* (default 6000, roughly 1500 tokens; keep it well below your context length).
  One very long answer is shortened to half the budget rather than pushing everything else out.
- **Works with every route:** Runner, Basic, Deep, `/ws`, and workspace restarts all receive the history. For
  Runner's routing step it is shown in the router's own JSON format, so a small model keeps returning valid JSON.

| Setting (`config.json` → `memory`) | Meaning |
| --- | --- |
| `default_on` | Start every session with memory on (read at startup). |
| `max_turns` / `max_chars` | The caps above; changes apply immediately. |

## Text-to-speech (Kokoro)

Replies can be read aloud with [Kokoro](https://github.com/thewh1teagle/kokoro-onnx), running
inside the app on the **CPU** (so it does not compete with the LLMs for VRAM). One-time setup:

```bash
./setup_tts.sh          # full-quality model (~330 MB); or: ./setup_tts.sh fp16 / int8 (smaller)
```

This creates `./.venv` (Arch blocks system-wide pip), installs `kokoro-onnx`, and downloads the
model into `models/kokoro/`; `assistant.sh` then uses the venv automatically. It also needs an audio
player, normally already present: `pw-play` (package `pipewire`) or `paplay` (package `libpulse`).
Then open Settings (Right Alt + ,) -> *Text-to-speech*, tick **Enable speech**, pick a voice and press
**Test voice**. Without the setup, everything else works normally and speech just reports what is missing.

| Setting | Meaning |
| --- | --- |
| Enable speech | Master switch |
| Speak replies automatically | Off = read only on demand with `Ctrl+S` in the response window |
| Stop speaking when the response window is closed | On by default |
| Voice | Any Kokoro voice, e.g. `af_heart`, `bf_emma`, `am_adam` (all voices are listed in Settings) |
| Speed / Volume | 0.5-2.0 / 0-2 |
| Language | `auto` follows the voice's prefix (`af_`/`am_` American, `bf_`/`bm_` British, `jf_` Japanese, ...) |

Keys: `Ctrl+S` read/stop (response window), `Ctrl+.` stop (anywhere), `Esc` in the main window stops
speech first. Replies are cleaned before speaking (code blocks, URLs, markdown and emoji are not read out)
and spoken sentence by sentence, so audio starts after the first sentence. Kokoro only covers some languages, so check its voice list.

## Model switching

Runner is loaded at startup. It either answers directly or returns a structured JSON routing decision. For delegated tasks, VivaAI can unload Runner, load Basic or Deep, generate the answer, unload that delegated model, and restore Runner.

Only model instances created and tracked by this process are unloaded. Separately loaded models are not deliberately unloaded.

## Configuration

`config.json` contains the server URL/token, model IDs, context length, temperature, maximum output tokens, switching behavior, four editable prompts, tool, command, memory and speech settings. The Settings window edits common options and prompts. Restart after changing model assignments.

## Notes / limitations

- The popup is always-on-top and appears whenever `assistant.sh` is run. A global keyboard shortcut is not registered automatically; configure one in your desktop environment to run this launcher.
- Each request is independent unless you turn on session memory (`/mem`); memory is capped and lives only until the app closes.
- Web access is limited to the two tools above; there is no JavaScript rendering, so pages that need it return no text.
- Routing quality depends on Runner's instruction-following. If its JSON is malformed, VivaAI safely displays the raw response.
- Model switching can take time. Use context lengths appropriate for your available RAM/VRAM.
- LM Studio must already be running; the launcher does not start it.
- Launch "setup_tts.sh" through a terminal so that you can monitor the progress.
- You need to download your own models.
- Was not tested on Bionic.

## Layout

```text
VivaAI/
├── assistant.sh
├── config.json
├── README.md
├── make_update.py        # builds update packages from two versions (see Updates)
├── NUTSHELL.txt         # project summary for new chat sessions: keep it current
└── app/
    ├── __init__.py
    ├── attachments.py   # image attachment model (type sniffing, size, data URL)
    ├── clipboard.py     # reads images from the clipboard via xclip / wl-paste
    ├── commands.py      # /ws /mem /nomem /forget: parsing + the command classes
    ├── config.py
    ├── lmstudio.py      # LM Studio REST client
    ├── main.py
    ├── memory.py        # optional session memory (RAM only, capped)
    ├── tts.py           # Kokoro text-to-speech (cleanup, chunking, playback)
    ├── orchestrator.py  # routing + model load/unload + image forwarding + tool loop
    ├── presenter.py     # thread-safe hand-over of "show this window" requests from tools to the UI
    ├── updater.py       # installs update packages at startup; --check / --apply / --rollback
    ├── viewer.py        # opens the windows tools ask for: sizing, one-by-one queue, Tk windows
    ├── ui.py            # terminal-style window, settings, hotkey
    └── tools/
        ├── base.py        # Tool base class
        ├── __init__.py    # discovery + per-model access rules
        ├── _http.py       # safe HTTP helper (blocks private addresses)
        ├── web_search.py  # DuckDuckGo
        ├── fetch_page.py  # page -> trimmed readable text
        ├── show_window.py # shows a workspace file or text to the user in a small window
        └── workspace.py   # open_workspace gateway + list/read/write/delete file tools
workspace/               # the model's files (created on first use, git-ignored)
updates/                 # drop update packages here; also applied/, failed/, backups/, update.log (git-ignored)
tests/                   # python3 -m unittest discover -s tests -t .
```
