"""Text-to-speech for AI replies, using Kokoro (kokoro-onnx) running in this process.

Everything here runs on the CPU in background threads, so it does not compete with the
LLMs for VRAM and never blocks the window. Flow for one reply:

    clean_for_speech()  strip markdown / code / URLs so they are not read out
    split_chunks()      sentence-sized pieces, so audio starts after the FIRST sentence
    producer thread     synthesizes chunk N+1 ...
    player thread       ... while chunk N is playing (via pw-play / paplay / aplay ...)

kokoro-onnx is imported lazily, so the app starts normally (and everything else works)
when it is not installed. Run ./setup_tts.sh once to install it and fetch the model.
"""
from __future__ import annotations

import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from array import array
from pathlib import Path

from .config import DEFAULTS as CONFIG_DEFAULTS, ROOT

SAMPLE_RATE_FALLBACK = 24000

# First two letters of a Kokoro voice name tell us its language.
VOICE_LANG = {
    "af": "en-us", "am": "en-us", "bf": "en-gb", "bm": "en-gb", "ef": "es", "em": "es",
    "ff": "fr-fr", "hf": "hi", "hm": "hi", "if": "it", "im": "it", "jf": "ja", "jm": "ja",
    "pf": "pt-br", "pm": "pt-br", "zf": "cmn", "zm": "cmn",
}
# Shown in Settings if the real list cannot be read from the voices file.
COMMON_VOICES = ["af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky", "am_adam",
                 "am_michael", "bf_emma", "bf_isabella", "bm_george", "bm_lewis"]

# (executable, arguments placed before the wav path). First one installed wins.
PLAYERS = [
    ("pw-play", ["pw-play"]),
    ("paplay", ["paplay"]),
    ("aplay", ["aplay", "-q"]),
    ("ffplay", ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"]),
    ("play", ["play", "-q"]),
]

DEFAULTS = CONFIG_DEFAULTS["tts"]  # Single source of truth lives in config.py


# ---- text preparation ------------------------------------------------------------

def clean_for_speech(text: str) -> str:
    """Turn a markdown-ish reply into plain text that sounds natural when read aloud."""
    t = text.replace("\r\n", "\n")
    t = re.sub(r"```.*?```", "\n Code block omitted. \n", t, flags=re.S)
    t = re.sub(r"```.*\Z", "\n Code block omitted. \n", t, flags=re.S)   # Unclosed fence.
    t = re.sub(r"`([^`\n]*)`", r"\1", t)                                  # Inline code.
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)                           # Images.
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)                        # [label](url) -> label
    t = re.sub(r"https?://\S+|www\.\S+", "link", t)                       # Bare URLs.
    t = re.sub(r"^\s*\|?[\s:|-]{3,}\|?\s*$", "", t, flags=re.M)           # Table separators.
    t = t.replace("|", ", ")
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)                   # Headings.
    t = re.sub(r"^\s*(?:[-*+•]|\d+[.)])\s+", "", t, flags=re.M)           # List markers.
    t = re.sub(r"^\s*>\s?", "", t, flags=re.M)                            # Block quotes.
    t = re.sub(r"(\*\*|__|\*|~~)", "", t)                                 # Emphasis markers.
    t = re.sub(r"(?<!\w)_|_(?!\w)", "", t)
    t = re.sub(r"[\U0001F000-\U0001FFFF\u2600-\u27BF\uFE0F\u200d]", "", t)  # Emoji.
    # A line break ends a thought: make sure it also ends the sentence.
    t = re.sub(r"([^\s.!?…:;])[ \t]*\n+[ \t]*", r"\1. ", t)
    t = re.sub(r"\s*\n+\s*", " ", t)
    return re.sub(r"[ \t]{2,}", " ", t).strip()


def split_chunks(text: str, max_chars: int = 220, min_chars: int = 40) -> list[str]:
    """Split into sentence-sized chunks. Tiny ones are merged with their neighbour (choppy
    audio sounds bad) and oversized ones are broken at commas/spaces (Kokoro has an input
    length limit)."""
    sentences = [s for s in re.split(r"(?<=[.!?…])\s+", text) if s.strip()]
    pieces: list[str] = []
    for s in sentences:
        while len(s) > max_chars:
            cut = max(s.rfind(sep, 0, max_chars) for sep in (", ", "; ", ": ", " - "))
            if cut < max_chars * 0.4:
                cut = s.rfind(" ", 0, max_chars)
            if cut <= 0:
                cut = max_chars
            pieces.append(s[:cut + 1].strip())
            s = s[cut + 1:].strip()
        if s:
            pieces.append(s)
    chunks: list[str] = []
    for p in pieces:
        if chunks and (len(chunks[-1]) < min_chars) and len(chunks[-1]) + 1 + len(p) <= max_chars:
            chunks[-1] += " " + p
        else:
            chunks.append(p)
    return chunks


def to_wav(path: str, samples, sample_rate: int, volume: float) -> None:
    """Write float samples (-1..1) as 16-bit mono WAV. Uses numpy when present (it always
    is when kokoro-onnx is installed); the pure-Python path keeps tests dependency-free."""
    volume = max(0.0, min(2.0, float(volume)))
    try:
        import numpy as np
        pcm = (np.clip(np.asarray(samples, dtype=np.float32) * volume, -1.0, 1.0) * 32767)
        data = pcm.astype("<i2").tobytes()
    except ImportError:
        pcm = array("h", (int(max(-1.0, min(1.0, s * volume)) * 32767) for s in samples))
        if sys.byteorder == "big":
            pcm.byteswap()
        data = pcm.tobytes()
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sample_rate))
        w.writeframes(data)


def find_player(preference: str = "auto") -> list[str] | None:
    """Command (as a list) that plays a wav file passed as its last argument, or None."""
    preference = (preference or "auto").strip()
    if preference != "auto":
        parts = shlex.split(preference)
        return parts if parts and shutil.which(parts[0]) else None
    for exe, cmd in PLAYERS:
        if shutil.which(exe):
            return cmd
    return None


# ---- the speaker -----------------------------------------------------------------

class _Job:
    """One reply being spoken. Setting `stop` cancels both of its threads."""
    def __init__(self):
        self.stop = threading.Event()
        self.audio: queue.Queue = queue.Queue(maxsize=2)  # Synthesized wav paths, in order.
        self.proc: subprocess.Popen | None = None


class Speaker:
    """Owns the Kokoro engine and the currently running speech job.

    `config` is the live config dict, so Settings changes apply to the next sentence
    synthesized without restarting. `notify(text)` reports problems/progress (it is
    called from background threads; the UI forwards it through its event queue).
    """

    def __init__(self, config, notify=lambda text: None, engine_factory=None):
        self.config = config
        self.notify = notify
        self._engine_factory = engine_factory or self._load_kokoro
        self._engine = None
        self._engine_key = None            # (model, voices) the loaded engine came from
        self._engine_lock = threading.Lock()   # One synthesis at a time; guards loading
        self._job: _Job | None = None
        self._tmp = Path(tempfile.mkdtemp(prefix="vivaai-tts-"))
        self._warned: set[str] = set()

    # -- settings ---------------------------------------------------------------

    def settings(self, **overrides) -> dict:
        merged = {**DEFAULTS, **(self.config.get("tts") or {})}
        merged.update({k: v for k, v in overrides.items() if v is not None})
        return merged

    @property
    def enabled(self) -> bool:
        return bool(self.settings()["enabled"])

    def is_speaking(self) -> bool:
        job = self._job
        return bool(job and not job.stop.is_set() and
                    any(t.is_alive() for t in getattr(job, "threads", [])))

    # -- engine -----------------------------------------------------------------

    @staticmethod
    def _resolve(path: str) -> Path:
        p = Path(path).expanduser()
        return p if p.is_absolute() else ROOT / p

    def _load_kokoro(self, model: Path, voices: Path):
        try:
            from kokoro_onnx import Kokoro
        except ImportError:
            raise RuntimeError("needs kokoro-onnx: run ./setup_tts.sh, then use ./assistant.sh") from None
        for what, p in (("model", model), ("voices", voices)):
            if not p.is_file():
                raise RuntimeError(f"Kokoro {what} file not found ({p.name}). Check Settings or run ./setup_tts.sh")
        return Kokoro(str(model), str(voices))

    def _get_engine(self, s: dict):
        key = (s["model_path"], s["voices_path"])
        with self._engine_lock:
            if self._engine is None or self._engine_key != key:
                self.notify("Loading voice model…")
                self._engine = self._engine_factory(self._resolve(s["model_path"]),
                                                    self._resolve(s["voices_path"]))
                self._engine_key = key
        return self._engine

    def list_voices(self) -> list[str]:
        """Voice names from the voices file (cheap), else a short built-in list."""
        s = self.settings()
        try:
            import numpy as np
            names = list(np.load(self._resolve(s["voices_path"]), allow_pickle=True).files)
            return sorted(names) or COMMON_VOICES
        except Exception:
            return COMMON_VOICES

    # -- speaking ---------------------------------------------------------------

    def speak(self, text: str, force: bool = False, **overrides) -> bool:
        """Start reading `text`, replacing anything already being read. Returns False if
        nothing was started (disabled, empty text, no audio player...). `force` ignores the
        enabled switch (used by the Settings "Test voice" button)."""
        self.stop()
        s = self.settings(**overrides)
        if not (s["enabled"] or force):
            return False
        chunks = split_chunks(clean_for_speech(text))
        if not chunks:
            return False
        player = find_player(s["player"])
        if player is None:
            self._warn_once("player", "No audio player found. Install pipewire (pw-play) or "
                                      "pulseaudio-utils (paplay), or set one in Settings.")
            return False
        job = _Job()
        job.threads = [
            threading.Thread(target=self._produce, args=(job, chunks, s), daemon=True),
            threading.Thread(target=self._play, args=(job, player), daemon=True),
        ]
        self._job = job
        for t in job.threads:
            t.start()
        return True

    def render(self, text: str, path: str, **overrides) -> bool:
        """Synthesize `text` into ONE wav file, for pre-recorded reminders (played later by a
        process that never loads Kokoro). Blocking, so call it from a thread. Returns False if
        speech is disabled or nothing could be produced."""
        s = self.settings(**overrides)
        chunks = split_chunks(clean_for_speech(text))
        if not (s["enabled"] and chunks):
            return False
        try:
            engine = self._get_engine(s)
            voice = str(s["voice"]).strip()
            lang = s["lang"] if s["lang"] != "auto" else VOICE_LANG.get(voice[:2], "en-us")
            speed = max(0.5, min(2.0, float(s["speed"])))
            parts, rate = [], None
            for chunk in chunks:
                with self._engine_lock:
                    samples, chunk_rate = engine.create(chunk, voice=voice, speed=speed, lang=lang)
                parts.append(samples)
                rate = rate or chunk_rate
            try:
                import numpy as np
                joined = np.concatenate([np.asarray(p, dtype=np.float32) for p in parts])
            except ImportError:
                joined = [x for p in parts for x in p]
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            to_wav(path, joined, rate or SAMPLE_RATE_FALLBACK, s["volume"])
            return True
        except Exception as exc:
            self.notify(f"Text-to-speech error: {exc}"[:300])
            return False

    def stop(self) -> None:
        """Stop speaking immediately (safe to call any time, from any thread)."""
        job, self._job = self._job, None
        if job is None:
            return
        job.stop.set()
        proc = job.proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def shutdown(self) -> None:
        self.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:   # Don't nag on every reply.
            self._warned.add(key)
            self.notify(message)

    def _produce(self, job: _Job, chunks: list[str], s: dict) -> None:
        """Synthesis thread: text chunks -> wav files, kept at most 2 ahead of playback."""
        try:
            engine = self._get_engine(s)
            voice = str(s["voice"]).strip()
            lang = s["lang"] if s["lang"] != "auto" else VOICE_LANG.get(voice[:2], "en-us")
            speed = max(0.5, min(2.0, float(s["speed"])))
            for i, chunk in enumerate(chunks):
                if job.stop.is_set():
                    return
                with self._engine_lock:  # A cancelled older job may still be mid-synthesis.
                    if job.stop.is_set():
                        return
                    samples, rate = engine.create(chunk, voice=voice, speed=speed, lang=lang)
                path = str(self._tmp / f"{id(job)}-{i}.wav")
                to_wav(path, samples, rate or SAMPLE_RATE_FALLBACK, s["volume"])
                while not job.stop.is_set():
                    try:
                        job.audio.put(path, timeout=0.1)
                        break
                    except queue.Full:
                        continue
        except Exception as exc:
            if not job.stop.is_set():
                self.notify(f"Text-to-speech error: {exc}"[:300])
        finally:
            while not job.stop.is_set():  # Tell the player there is nothing more to come.
                try:
                    job.audio.put(None, timeout=0.1)
                    break
                except queue.Full:
                    continue

    def _play(self, job: _Job, player: list[str]) -> None:
        """Playback thread: plays wav files in order until the end marker or a stop."""
        while not job.stop.is_set():
            try:
                path = job.audio.get(timeout=0.1)
            except queue.Empty:
                continue
            if path is None:
                break
            try:
                if not job.stop.is_set():
                    job.proc = subprocess.Popen(player + [path], stdout=subprocess.DEVNULL,
                                                stderr=subprocess.DEVNULL)
                    job.proc.wait()
            except OSError as exc:
                self.notify(f"Could not play audio: {exc}")
                break
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
        job.stop.set()  # Finished (or aborted): lets is_speaking() report False.
