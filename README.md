# VivaAI

<img width="1920" height="1200" alt="image" src="https://github.com/user-attachments/assets/3c0dea39-f8a5-4473-9048-9288c94f6932" />
<img width="832" height="553" alt="image" src="https://github.com/user-attachments/assets/f48e010a-58c2-4c78-82ff-741dd0216257" />
<img width="773" height="202" alt="image" src="https://github.com/user-attachments/assets/9b7f5d55-398f-4dc4-9530-6cd6bd4daa25" />




**Version 0.0.7alpha** (early development: expect rough edges)

A Linux-first Python popup assistant that routes requests between three local LM Studio models depending on the prompt:

- **Runner** — default model, lightweight quick answers and model switching.
- **Basic** — general-purpose tasks and moderate reasoning.
- **Deep** — coding, complex reasoning, and vision-capable models. ###### ***(assumed to be vision capable)***

VivaAI uses LM Studio's native REST API for model loading/unloading and its OpenAI-compatible Chat Completions endpoint for inference.
Has been developed and tested only on CachyOS (Arch), made specifically for my lower end laptop harder so everything is a little biased.

Models I've used during testing:
- **Runner** — LFM3 1.7b (Great, consistent, quick and capable of searches.)
- **Basic** — spark-x2.6-4b (Quick and more consistent than Qwen at the tasks I needed it for)
- **Deep** — Qwen3.5-9b distilled from Qwen 27b (Custom finetune, smart for the size)

## Requirements

- Linux desktop session (X11, or Wayland via XWayland) with Tk support.
- Python 3.10+.
- LM Studio 1-3 models downloaded (3 is intended, 2 would work fine too).
- LM Studio with its local API server enabled.
- LM Studio version supporting `/api/v1/models/load` and `/api/v1/models/unload` (LM Studio 0.4.0+ recommended, not tested on Bionic).

Install Tkinter if missing (Arch shown; Debian/Ubuntu: `python3-tk`):

```bash
sudo pacman -S tk
```

## Setup

1. Clone or extract the project to a permanent folder (if you want to add the launch script as a keybind).
2. Make the launcher executable: `chmod +x assistant.sh`
3. Start the LM Studio local API server, normally at `http://localhost:1234`.
4. On first run a `config.json` is created (see `config.example.json` for the defaults). Open the popup's Settings (Right Alt + ,) and enter the exact model IDs shown by LM Studio for your Runner, Basic and Deep models (model IDs can be found in the library tab under the "LLM" section).
5. Run `./assistant.sh` (first-time launch is a setup, I recommend that you launch it via terminal)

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

## Images / vision

Pasting an image attaches it to your prompt. Any request with an image skips Runner's
routing and goes straight to **Deep**, since it is the assumed vision-capable model. Deep must
be a vision model in LM Studio (e.g. one with its mmproj/vision files). Up to 4 images per
prompt, 20 MB each. Images are sent as base64 data URLs in the standard chat-completions
`image_url` format. Image-only prompts are allowed ("Describe the attached image." is used).

## Tools (web search)

Models can call tools during an answer. Two ship by default:

| Tool | What it does |
| --- | --- |
| `web_search` | DuckDuckGo search (no API key). Returns a few titles, URLs and short snippets. |
| `fetch_page` | Opens a URL and returns only the readable text: scripts, menus and footers are stripped, `<main>`/`<article>` is preferred, and the text is cut to `max_chars` (default 3000). The model can continue with a `start` offset. |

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

Tick **Runner** to let the lightweight model use a tool too (off by default, smaller models can be unreliable but I suggest you try it out with your model first). Access changes apply immediately. Models must support tool calling in LM Studio.
`max_rounds` caps tool calls per answer; after that the model must answer with what it has.
To save context, lower `max_results`, `snippet_chars`, `max_chars` or `max_result_chars`.

**Adding your own tool:** create `app/tools/my_tool.py`, subclass `Tool` (see `app/tools/base.py`),
and end the file with `TOOLS = [MyTool()]`. It is discovered automatically and shows up in Settings.

**Notes:** search works by reading DuckDuckGo's web pages, so it can break if DuckDuckGo changes them or
temporarily blocks you for too many searches (the error is passed to the model; fix lives in
`app/tools/web_search.py`). `fetch_page` refuses localhost, LAN and other private addresses, so a
malicious web page cannot make the model reach LM Studio or devices on your network. Only
read-only tools exist; there is no shell or file access.

## Text-to-speech (Kokoro)

Replies can be read aloud with [Kokoro](https://github.com/thewh1teagle/kokoro-onnx), running
inside the app on the **CPU** (so it does not compete with the LLMs for VRAM). Also I recommend searching up Kokoro voice IDs if you want to change to a different one (personally I use af_aoede). One-time setup:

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

`config.json` contains the server URL/token, model IDs, context length, temperature, maximum output tokens, switching behavior, and four editable prompts. The Settings window edits common options and prompts. Restart after changing model assignments.

## Notes / limitations

- The popup is always-on-top and appears whenever `assistant.sh` is run. A global keyboard shortcut does not come included; configure one in your desktop environment to run this launcher. I placed mine on the Copilot button but that requires a little more setup, just search up how to remap your Copilot button if you haven't.
- Each request is independent: there is no conversation memory (keeps context small, esp. with images).
- Web access is limited to the two tools above; there is no JavaScript rendering, so pages that need it return no text.
- There is a currently limited number of tools (only two), but you could add as many as you want to IF you want to.
- Routing quality depends on Runner's instruction-following. If its JSON is malformed, VivaAI safely displays the raw response.
- It is strongly recommended that you tweak the config and adjust to your models. Consistency, model switching and etc depends solely on your routing prompt.
- LM Studio must already be running in the background; the launcher does not start it.

In the future there will be more tools revolving around local files and a RAG-like system. This is being developed solely for my usecase, distro and hardware.

## Layout

```text
VivaAI/
├── assistant.sh
├── config.json
├── README.md
└── app/
    ├── __init__.py
    ├── attachments.py   # image attachment model (type sniffing, size, data URL)
    ├── clipboard.py     # reads images from the clipboard via xclip / wl-paste
    ├── config.py
    ├── lmstudio.py      # LM Studio REST client
    ├── main.py
    ├── tts.py           # Kokoro text-to-speech (cleanup, chunking, playback)
    ├── orchestrator.py  # routing + model load/unload + image forwarding + tool loop
    ├── ui.py            # terminal-style window, settings, hotkey
    └── tools/
        ├── base.py        # Tool base class
        ├── __init__.py    # discovery + per-model access rules
        ├── _http.py       # safe HTTP helper (blocks private addresses)
        ├── web_search.py  # DuckDuckGo
        └── fetch_page.py  # page -> trimmed readable text
tests/                   # python3 -m unittest discover -s tests -t .
```
