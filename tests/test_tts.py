import sys, threading, time, unittest

from app.tts import Speaker, clean_for_speech, split_chunks


class CleaningTests(unittest.TestCase):
    def test_markdown_code_urls_and_emoji_removed(self):
        raw = ("## Title\nSome **bold** and `code` with [a link](http://x.io) and https://y.io/p 😀\n"
               "```py\nsecret()\n```\n- one\n- two")
        out = clean_for_speech(raw)
        for bad in ("##", "**", "`", "http", "secret", "😀", "- one"):
            self.assertNotIn(bad, out)
        for good in ("Title.", "bold", "a link", "link", "Code block omitted.", "one.", "two"):
            self.assertIn(good, out)

    def test_line_breaks_become_sentence_ends_without_doubling_punctuation(self):
        self.assertEqual(clean_for_speech("First line\nSecond line."), "First line. Second line.")

    def test_snake_case_words_survive(self):
        self.assertIn("af_heart", clean_for_speech("Use the af_heart voice"))

    def test_chunking(self):
        chunks = split_chunks("Hi. Ok. This is a longer sentence that stands alone fine. Bye now.")
        self.assertTrue(all(len(c) >= 6 for c in chunks))
        self.assertEqual(" ".join(chunks), "Hi. Ok. This is a longer sentence that stands alone fine. Bye now.")
        long = ("word " * 120).strip() + "."
        parts = split_chunks(long, max_chars=100)
        self.assertTrue(all(len(p) <= 100 for p in parts) and len(parts) > 1)
        self.assertEqual(split_chunks("   "), [])


class FakeEngine:
    def __init__(self): self.calls = []; self.gate = None
    def create(self, text, voice, speed, lang):
        self.calls.append((text, voice, speed, lang))
        if self.gate: self.gate.wait(2)
        return [0.1] * 240, 24000


def make_speaker(engine=None, **tts):
    engine = engine or FakeEngine(); notes = []
    cfg = {"tts": {"enabled": True, "player": f"{sys.executable} -c pass", **tts}}
    return Speaker(cfg, notify=notes.append, engine_factory=lambda m, v: engine), engine, notes


def wait_done(sp, timeout=5):
    end = time.time() + timeout
    while sp.is_speaking() and time.time() < end: time.sleep(0.02)


class SpeakerTests(unittest.TestCase):
    def test_speaks_chunks_in_order_with_voice_speed_and_lang(self):
        sp, eng, _ = make_speaker(voice="bf_emma", speed=1.25)
        self.assertTrue(sp.speak("First sentence is here. Second sentence is also here. Third one comes last."))
        wait_done(sp); sp.shutdown()
        self.assertEqual([c[1:] for c in eng.calls], [("bf_emma", 1.25, "en-gb")] * len(eng.calls))
        self.assertEqual(" ".join(c[0] for c in eng.calls),
                         "First sentence is here. Second sentence is also here. Third one comes last.")

    def test_language_follows_voice_unless_overridden(self):
        sp, eng, _ = make_speaker(voice="jf_alpha"); sp.speak("Konnichiwa there my friend."); wait_done(sp)
        self.assertEqual(eng.calls[0][3], "ja")
        sp, eng, _ = make_speaker(voice="af_heart", lang="fr-fr"); sp.speak("Bonjour tout le monde."); wait_done(sp)
        self.assertEqual(eng.calls[0][3], "fr-fr")

    def test_disabled_does_nothing_but_force_works(self):
        sp, eng, _ = make_speaker(enabled=False)
        self.assertFalse(sp.speak("Hello there, this is text.")); self.assertEqual(eng.calls, [])
        self.assertTrue(sp.speak("Hello there, this is text.", force=True)); wait_done(sp)
        self.assertTrue(eng.calls)

    def test_stop_cancels_remaining_chunks(self):
        eng = FakeEngine(); eng.gate = threading.Event()
        sp, _, _ = make_speaker(eng)
        sp.speak(" ".join(f"Sentence number {i} is long enough to stand alone here." for i in range(6)))
        time.sleep(0.2); sp.stop(); eng.gate.set(); time.sleep(0.3)
        self.assertFalse(sp.is_speaking()); self.assertLess(len(eng.calls), 6)

    def test_new_speech_replaces_old(self):
        sp, eng, _ = make_speaker()
        sp.speak("Old text that should be replaced soon enough."); sp.speak("Brand new text takes over right now.")
        wait_done(sp)
        self.assertEqual(eng.calls[-1][0], "Brand new text takes over right now.")

    def test_missing_player_and_engine_errors_are_reported_once(self):
        sp, _, notes = make_speaker(player="definitely-not-installed-xyz")
        self.assertFalse(sp.speak("Some text to read.")); self.assertFalse(sp.speak("Some more text."))
        self.assertEqual(len(notes), 1); self.assertIn("No audio player", notes[0])
        cfg = {"tts": {"enabled": True, "player": f"{sys.executable} -c pass"}}
        def broken(m, v): raise RuntimeError("model file not found")
        notes = []; sp = Speaker(cfg, notify=notes.append, engine_factory=broken)
        sp.speak("Some text to read."); wait_done(sp); time.sleep(0.2)
        self.assertTrue(any("model file not found" in n for n in notes))
        self.assertTrue(any(n.startswith("Text-to-speech error: model file") for n in notes))

    def test_settings_apply_live(self):
        sp, eng, _ = make_speaker(voice="af_heart")
        sp.config["tts"]["voice"] = "am_adam"; sp.speak("Changed voice sentence goes here."); wait_done(sp)
        self.assertEqual(eng.calls[0][1], "am_adam")

if __name__ == "__main__":
    unittest.main()
