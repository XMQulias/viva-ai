<img width="1920" height="1200" alt="image" src="https://github.com/user-attachments/assets/3c0dea39-f8a5-4473-9048-9288c94f6932" />
<img width="832" height="553" alt="image" src="https://github.com/user-attachments/assets/f48e010a-58c2-4c78-82ff-741dd0216257" />
<img width="1920" height="1200" alt="Screenshot_20261212_095642" src="https://github.com/user-attachments/assets/831618ec-3e4d-4eef-864d-09389b288c23" />
(In the image above, a 4b model was used as Basic.)

# Viva Agent

#### Quick note
I wanted a local agent but am broke and other similar harnesses depended on paid APIs or were too heavy for smaller models, so I made my own that runs entirely on a laptop without a GPU.
It is very biased; adapted to me and my models.

Everything was done and created under two assumptions:
1. Small LLMs are dumb,
2. They are easily overwhelmed.

So I tried to cut down as much work as possible for the AI and to avoid overflowing it with useless data. Prompts and context matters, good tune means high consistency and efficency.

**Version 0.1.0beta** (Currently only tested and used on CachyOS but SHOULD work on other distros as well.)

A Linux-first Python popup assistant that routes requests between three local LM Studio models:

- **Runner** — default model, lightweight answers for conversation. (1-2b used in testing)
- **Basic** — general-purpose tasks and moderate reasoning. (4b used in testing)
- **Deep** — advanced coding, complex reasoning, and vision-capable models. (9b used in testing)

VivaAI uses LM Studio's native REST API for model loading/unloading and its OpenAI-compatible Chat Completions endpoint for inference.

## Requirements

- Linux desktop session (X11, or Wayland via XWayland) with Tk support.
- Python 3.10+.
- LM Studio with its local API server enabled.
- LM Studio version supporting `/api/v1/models/load` and `/api/v1/models/unload` (LM Studio 0.4.0+ recommended).
- Your own models.

Install Tkinter if missing (Arch shown; Debian/Ubuntu: `python3-tk`):

```bash
sudo pacman -S tk
```

## Setup

1. Clone or extract the project to a permanent folder.
2. Make the launcher executable: `chmod +x assistant.sh`
3. Start the LM Studio local API server, normally at `http://localhost:1234`.
4. On first run a `config.json` is created (see `config.example.json` for the defaults). Open the popup's Settings (Right Alt + ,) and enter the exact model IDs shown by LM Studio for Runner, Basic and Deep.
5. Run `./assistant.sh`.
7. Optional; run `./setup-tts.sh` to setup a TTS model.
**8.** MAKE SURE to configure the app to suit your uses and your models, the default config can only get you so far.

No pip packages are required; this uses Python's standard library and Tkinter.

Image paste needs no extra tools: the app reads the clipboard itself through libX11
(Tk runs on X11, or via XWayland on a Wayland session). `wl-clipboard` (provides `wl-paste`;
`sudo pacman -S wl-clipboard`) and `xclip` are used as optional fallbacks only if installed.

**Note: "Reminders" is an optional background feature that uses less than ~50MB, you can disable it in settings or by using the command.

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

You can make a keybind to launch the script (or rebind the useless Copilot key to utilize it) but that is not covered here, just do a quick search.

## Commands

Words starting with `/` at the beginning of a prompt change how that prompt is handled. They can be
combined in any order, and they are removed before the model sees your request.

| Command | What it does |
| --- | --- |
| `/ws <request>` | Opens the [Workspace](#workspace-file-access) for this request and sends it **straight to Basic**, skipping Runner. (With a pasted image it goes to Deep, which is the only model that can see images.) |
| `/mem [<request>]` | Turns [session memory](#session-memory) **on** until the app is closed. Typed alone, it only switches memory on. |
| `/nomem [<request>]` | Turns session memory off and forgets everything remembered. |
| `/forget [<request>]` | Forgets what was remembered so far; memory stays on if it was on. |
| `/remind <request>` | Opens the [reminder tools](#reminders) for this request and sends it straight to Basic, e.g. `/remind in 10 minutes stretch`. |
| `/reminders` | Shows waiting reminders and scheduled tasks in a window. `/reminders off` stops the background reminder service and keeps it off; `/reminders on` starts it again. No model is used. |
| `/cancel <number>` | Cancels a waiting reminder or scheduled task (numbers are shown by `/reminders`). |
| `/list [folder]`, `/show <file>` | Workspace by hand: list files, show a text file in a window. |
| `/write <file> <text>`, `/overwrite <file> <text>` | Create a NEW file (never replaces) / create or replace a file. |
| `/move <from> <to>`, `/remove <path>` | Move or rename inside the workspace / delete a file or empty folder (`recursive` setting allows full folders). |
| `/snooze [10m]` | Repeats the reminder that fired last after a pause (default pause in Settings). |

Examples: `/ws summarise notes.md` · `/ws /mem let's draft a plan in plan.md` · `/forget new topic: ...`

## Telegram remote access

VivaAI can optionally be texted through a Telegram bot while it continues running locally on
your computer. Telegram is only another interface: messages are passed to the same Orchestrator,
so the existing local LM Studio models, tools and session memory are used.

1. Create a bot with [@BotFather](https://t.me/BotFather) using `/newbot`, then copy its token.
2. Find your numeric Telegram user ID using [@userinfobot](https://t.me/userinfobot).
3. Open VivaAI Settings (Right Alt + ,), scroll to **Telegram**, enable the bot, paste the token,
   and enter your user ID in the allowed-ID field. Multiple IDs can be comma-separated.
4. Save and restart VivaAI, then open your bot's private chat and send `/start`.

The bot uses Telegram's long-polling API, so it does not need a public IP, webhook, port forwarding
or an inbound firewall rule. Your computer must remain powered on, connected to the internet, and
VivaAI must remain running. The bot accepts messages only from the configured user IDs and only
in private chats. `/start` and `/help` are handled by the bot; other text, including VivaAI commands
such as `/ws` and `/remind`, is sent to the existing assistant.

Telegram requests share VivaAI's single assistant instance and session memory with the desktop
interface. Requests are processed in a small queue. The bot token is stored in your local,
git-ignored `config.json`; never share it. **This feature is not fully local:** messages and replies
travel through Telegram's servers, so do not send sensitive information through Telegram.

Parsing stops at the first word that is not a command, so `/etc/hosts explain this` is an ordinary prompt.
A command typed alone (like `/mem`) answers on the status line without opening a window.
Triggers can be renamed (comma-separated aliases are fine, e.g. `/ws, /workspace`) and `/ws` can target Deep
instead of Basic, in Settings under *Commands* (or `config.json` → `commands`). To add a command, see
`app/commands.py`: one small class plus one line in `COMMANDS`; it appears in Settings automatically.

## Images / vision

Pasting an image attaches it to your prompt. Any request with an image skips Runner's
routing and goes straight to **Deep**, since it is the assumed vision-capable model. Deep must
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
| `open_reminders` | Gateway to `set_reminder` / `list_reminders` / `cancel_reminder` (see [Reminders](#reminders)). |
| `schedule_task` | **Self-activation**: the AI schedules a prompt for itself. Off by default, with safeguards (see [Scheduled tasks](#scheduled-tasks-self-activation)). |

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
search). Access changes apply immediately. Models must support tool calling in LM Studio.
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

#### Fake tools (experimental)

I had an issue where Runners would spend time pointlessly thinking and thinking instead of passing the request to the next model. This is because 2b and bellow models are stupid and are keen on overthinking. Fake tools solved that wasted time by tricking the dumb AI into delegating to Basic. Sounds like a really weird and stupid solution but this drastically lowered reasoning amount and boosted actual work being done. These are entirely optional can be disabled and customized; open_tools is the only fake one enabled by default (only one you really need).
## Windows (`show_window`)

## Clock

Every model is told the current date and time (models cannot know it), as the last line of its system prompt:
`Current date and time: Saturday 12 December 2026, 19:35 (UTC+01:00).` Settings → *Clock* turns it off or changes the
format (Python `strftime` codes, `config.json` → `clock`).

## Reminders

Ask naturally ("remind me in 20 minutes to check the oven", "every weekday at 9 remind me to stand up") or use
`/remind in 20 minutes check the oven`. The model only names a time; code does the date math (`in 30 minutes`, `15:30`, `3pm`,
`tomorrow 09:00`, `monday 14:30`, `2026-12-13 15:00`) and the exact time it understood is echoed back so a mistake is visible.
Like the Workspace, the tools stay hidden until needed (`open_reminders` unlocks `set_reminder`, `list_reminders`, `cancel_reminder`).

- **Works while the assistant is closed.** A tiny background service (`app/daemon.py`: standard library only, no model, no
  window) is started whenever the assistant starts and **keeps running after you close it**. It wakes up at each due time and
  opens a window with the message, using the same bare windows as [`show_window`](#windows-show_window) (`Esc` closes).
- **Pre-recorded speech.** If text-to-speech is enabled, the message is recorded when the reminder is set, so at the due time the
  service only plays a sound file: no model loads in the background.
- **Repeating reminders** (`daily`, `weekdays`, `weekly`) and **missed ones**: if the computer was off, the reminder still appears
  when the service next runs, marked `(missed: was due ...)`.
- **Control:** `/reminders` lists everything, `/cancel 3` removes #3, `/snooze 10m` repeats the last one later,
  **`/reminders off`** stops the service and keeps it off (even across assistant restarts) until **`/reminders on`**. While it is
  off, models are told they cannot set reminders. `python3 -m app.daemon --status | --stop | --once` does the same from a terminal.
- After an update the assistant replaces a service that is still running old code. Data lives in `reminders/` (git-ignored and
  never touched by update packages): `store.json`, `audio/`, `log.txt`, `daemon.log`.

Settings → *Reminders and scheduled tasks* (`config.json` → `reminders`): `start_with_app`, `play_audio`, `take_focus`, `auto_close_s`,
`poll_seconds`, `cascade_px`, `snooze_minutes`, `folder`, `launch_app_for_tasks`. The tool's own limits (`max_pending`, `max_message_chars`,
`record_audio`, `min_lead_s`) are under `open_reminders` in the tools list.

## Scheduled tasks (self-activation)

`schedule_task` lets a model schedule **a prompt for itself**: at the time, the service shows a countdown, then wakes the assistant
(starting it if it is closed), loads the model, runs the prompt and shows the answer in a window (read aloud if speech is on). Use
case: "tomorrow at 8 search the web for tech news and show me a summary". Because an AI that can start itself is the riskiest thing
in this project, every safeguard below is a setting and the tool is **off until you turn it on**:

| Safeguard | Default | Setting (under `schedule_task`) |
| --- | --- | --- |
| Master switch (while off the tool is not even offered to a model) | **off** | `enabled` |
| Which models may use it | **none** ticked | the access boxes in Settings → Tools |
| Runner may use it, if ticked | **no** (experimental) | `allow_runner` |
| Refuse when the same request already used web content (a web page can contain instructions aimed at the model) | **on** (turning it off is experimental) | `block_after_web`, `taint_tools` |
| What a scheduled run may do: only these tools, and no scheduling inside a task (no chains) | `web_search,show_window` | `task_tools` |
| Limits: waiting tasks, lead time, how far ahead, tasks per day, gap between tasks, prompt length | 5, 1 min, 14 days, 5, 10 min, 600 chars | `max_pending` `min_lead_min` `horizon_days` `max_per_day` `min_gap_min` `max_prompt_chars` |
| You see a countdown first, `Esc` cancels (no buttons) | 15 s | `confirm_seconds` |
| Computer was off: tasks overdue beyond this are dropped, never run late | 30 min | `grace_min` |
| Which model runs it | `basic` | `model` |
| No session memory in or out; marked as scheduled so the model knows nobody is typing; never repeating | always | (fixed) |

The settings are checked again when the task runs, against the current values: switching the master switch off or unticking the
scheduling model cancels waiting tasks. `/reminders` shows who scheduled each task and whether web content was involved;
`/cancel <number>` removes one (a model can never cancel a task). **Known limit:** the web-taint rule only sees tools used in the
same request; web content a model repeated in an earlier answer and which is still in session memory is not tracked.

I strongly advice you customize this to your own liking, at your own risk.

## Workspace (sandbox file access)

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

## Notes / limitations

- The popup is always-on-top and appears whenever `assistant.sh` is run. A global keyboard shortcut is not registered automatically; configure one in your desktop environment to run this launcher.
- Each request is independent unless you turn on session memory (`/mem`); memory is capped and lives only until the app closes.
- Web access is limited to the two tools above; there is no JavaScript rendering, so pages that need it return no text.
- Routing quality depends on Runner's instruction-following. If its JSON is malformed, VivaAI safely displays the raw response.
- Model switching can take time. Use context lengths appropriate for your available RAM/VRAM.
- LM Studio must already be running; the launcher does not start it.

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
    ├── clock.py         # the current date and time line for every system prompt
    ├── workspace_commands.py  # /list /show /write /overwrite /move /remove (by hand, no model)
    ├── commands.py      # /ws /mem /nomem /forget /remind /reminders /cancel /snooze: parsing + classes
    ├── daemon.py        # the background reminder service (stdlib only; outlives the assistant)
    ├── config.py
    ├── lmstudio.py      # LM Studio REST client
    ├── main.py
    ├── memory.py        # optional session memory (RAM only, capped)
    ├── tts.py           # Kokoro text-to-speech (cleanup, chunking, playback)
    ├── orchestrator.py  # routing + model load/unload + image forwarding + tool loop
    ├── presenter.py     # thread-safe hand-over of "show this window" requests from tools to the UI
    ├── reminder_window.py # short-lived process: shows due reminders, plays speech, task countdown
    ├── reminders.py     # store, time parsing, service helpers for reminders and scheduled tasks
    ├── theme.py         # colours shared by the main window and reminder windows
    ├── updater.py       # installs update packages at startup; --check / --apply / --rollback
    ├── viewer.py        # opens the windows tools ask for: sizing, one-by-one queue, Tk windows
    ├── ui.py            # terminal-style window, settings, hotkey
    └── tools/
        ├── base.py        # Tool base class
        ├── __init__.py    # discovery + per-model access rules
        ├── _http.py       # safe HTTP helper (blocks private addresses)
        ├── web_search.py  # DuckDuckGo
        ├── fetch_page.py  # page -> trimmed readable text
        ├── reminders.py   # open_reminders gateway + set/list/cancel reminder
        ├── schedule_task.py # self-activation tool (off by default, many safeguards)
        ├── show_window.py # shows a workspace file or text to the user in a small window
        └── workspace.py   # open_workspace gateway + list/read/write/delete file tools
workspace/               # the model's files (created on first use, git-ignored)
reminders/               # reminders, scheduled tasks, recorded speech, service logs (created on use, git-ignored)
updates/                 # drop update packages here; also applied/, failed/, backups/, update.log (git-ignored)
tests/                   # python3 -m unittest discover -s tests -t .
```
tests/                   # python3 -m unittest discover -s tests -t .
```
