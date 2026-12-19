"""Unit tests for awdive v1.1 full-duplex streaming voice I/O & barge-in."""
from __future__ import annotations

import array
import importlib.util
import math
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import List, Optional
from unittest import mock

_LIVE_VOICE_IO = Path.home() / ".local" / "lib" / "awdive" / "voice_io.py"
if _LIVE_VOICE_IO.is_file():
    _spec = importlib.util.spec_from_file_location("_live_awnix_voice_io", str(_LIVE_VOICE_IO))
    assert _spec is not None and _spec.loader is not None
    voice_io = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(voice_io)
else:
    _ROOT = Path(__file__).resolve().parents[1]
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from awdive import voice_io  # type: ignore[no-redef]


def _make_pcm_chunk(amplitude: int, duration_s: float = 0.1, sample_rate: int = 16000) -> bytes:
    """Generate a synthetic s16le mono PCM sine-wave (or silence when amplitude=0) chunk."""
    n = int(sample_rate * duration_s)
    if amplitude <= 0:
        return b"\x00\x00" * n
    samples = array.array(
        "h",
        (int(amplitude * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)) for i in range(n)),
    )
    return samples.tobytes()


class _FakeStdout:
    """Thread-safe chunked stdout stream simulating pw-record output."""

    def __init__(self, chunks: List[bytes], delay_s: float = 0.0) -> None:
        self._chunks = list(chunks)
        self._delay_s = delay_s
        self._idx = 0
        self._closed = False
        self._lock = threading.Lock()

    def read(self, _n: int = -1) -> bytes:
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        with self._lock:
            if self._closed or self._idx >= len(self._chunks):
                return b""
            data = self._chunks[self._idx]
            self._idx += 1
            return data

    def close(self) -> None:
        with self._lock:
            self._closed = True


class _FakeProc:
    """Minimal Popen double for pw-record / pw-play subprocesses."""

    def __init__(self, chunks: Optional[List[bytes]] = None, delay_s: float = 0.0) -> None:
        self.stdout = _FakeStdout(chunks or [], delay_s=delay_s) if chunks is not None else None
        self.terminated = False
        self.killed = False
        self._rc: Optional[int] = None

    def poll(self) -> Optional[int]:
        return self._rc

    def terminate(self) -> None:
        self.terminated = True
        self._rc = -15
        if self.stdout is not None:
            self.stdout.close()

    def kill(self) -> None:
        self.killed = True
        self._rc = -9
        if self.stdout is not None:
            self.stdout.close()

    def wait(self, timeout: Optional[float] = None) -> int:
        if self._rc is None:
            self._rc = 0
        return self._rc


class TestLexiconAndHallucinations(unittest.TestCase):
    def test_lexicon_polish(self) -> None:
        cases = [
            ("launch aether dive on uprise os", "launch awdive on UprizeOS"),
            ("check ether os and aether mesh status", "check AitherOS and AitherMesh status"),
            ("deploy aether zero on aw nix", "deploy AitherZero on awnix"),
            ("open aetherium via ether dive", "open Aitherium via awdive"),
            ("sky dive into on nix desktop", "awdive into awnix desktop"),
            ("   talk   to   aether   now  ", "talk to Aither now"),
            ("switch to up rise os", "switch to UprizeOS"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(voice_io._polish_transcript(raw), expected)

    def test_silence_hallucination_filtering(self) -> None:
        hallucinations = [
            "",
            "   ",
            "Thank you.",
            "thank you",
            "Thanks for watching.",
            "Thank you for watching.",
            "you",
            "you.",
            "bye.",
            "Goodbye.",
            "[BLANK_AUDIO]",
            "(blank audio)",
            "[silence]",
            "(silence)",
            "[music]",
            "...",
            "…",
            ". . .",
        ]
        for raw in hallucinations:
            with self.subTest(raw=raw):
                self.assertEqual(voice_io._polish_transcript(raw), "")


class TestPartialTranscriptDeduplication(unittest.TestCase):
    def test_deduplicator_filters_duplicates_and_hallucinations(self) -> None:
        dedup = voice_io.PartialTranscriptDeduplicator()
        self.assertIsNone(dedup.accept("Thank you."))
        self.assertIsNone(dedup.accept("[BLANK_AUDIO]"))
        self.assertEqual(dedup.accept("open aether dive"), "open awdive")
        # Exact, case, whitespace, and lexicon-equivalent duplicates must be suppressed
        self.assertIsNone(dedup.accept("open awdive"))
        self.assertIsNone(dedup.accept("  OPEN   awdive "))
        self.assertIsNone(dedup.accept("open ether dive"))
        # Hallucination in the middle must NOT clear deduplication state
        self.assertIsNone(dedup.accept("thanks."))
        self.assertIsNone(dedup.accept("open awdive"))
        # Extended phrase emits cleanly
        self.assertEqual(dedup.accept("open aether dive settings"), "open awdive settings")
        # Reset allows re-emitting
        dedup.reset()
        self.assertEqual(dedup.accept("open awdive settings"), "open awdive settings")

    def test_streaming_partial_transcription_and_dedup(self) -> None:
        # 2.5s of speech (25 chunks @ 100ms) followed by 1.3s silence (13 chunks @ 100ms)
        speech_chunk = _make_pcm_chunk(amplitude=6000, duration_s=0.1)
        silence_chunk = _make_pcm_chunk(amplitude=0, duration_s=0.1)
        chunks = [speech_chunk] * 25 + [silence_chunk] * 13
        fake_rec = _FakeProc(chunks=chunks, delay_s=0.01)

        # Responses: 1st partial, 2nd partial (duplicate!), 3rd partial (new!), final transcript
        responses = [
            "open aether dive",
            "open awdive",          # unchanged -> deduplicated
            "open aether dive settings",
            "open aether dive settings now",
        ]
        call_idx = {"n": 0}
        wav_sizes: List[int] = []

        vio = voice_io.VoiceIO("http://127.0.0.1:10004/v1/audio/transcriptions", "http://127.0.0.1:10004/v1/audio/speech")

        def fake_transcribe(wav_bytes: bytes, *, timeout: float = 20.0) -> str:
            wav_sizes.append(len(wav_bytes))
            i = call_idx["n"]
            call_idx["n"] += 1
            raw = responses[min(i, len(responses) - 1)]
            return voice_io._polish_transcript(raw)

        partials: List[str] = []
        finals: List[str] = []
        levels: List[float] = []
        done_ev = threading.Event()

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_rec), \
             mock.patch.object(vio, "transcribe_wav", side_effect=fake_transcribe):
            started = vio.start_listening(
                on_level=levels.append,
                on_transcript=finals.append,
                on_done=done_ev.set,
                on_partial_transcript=partials.append,
                auto_stop_silence_s=1.15,
                partial_min_speech_s=0.7,
                partial_interval_s=0.9,
                partial_window_s=2.0,
            )
            self.assertTrue(started)
            self.assertTrue(done_ev.wait(timeout=5.0), "start_listening did not finish in time")

        self.assertFalse(vio.is_listening)
        # Should have emitted two distinct partials (duplicate suppressed)
        self.assertEqual(partials, ["open awdive", "open awdive settings"])
        # Final transcript delivered cleanly
        self.assertEqual(finals, ["open awdive settings now"])
        # Sliding window cap (2.0s = 64000 PCM bytes + 44 byte WAV header) respected on partial calls
        self.assertGreaterEqual(len(wav_sizes), 4)
        for sz in wav_sizes[:-1]:
            self.assertLessEqual(sz, 16000 * 2 * 2 + 128)


class TestBargeInAndTTSInterruption(unittest.TestCase):
    def test_instant_barge_in_during_start_listening_interrupts_tts(self) -> None:
        # 0.3s silence (should NOT barge in), then 0.3s speech (MUST barge in immediately), then 0.5s silence
        silence = _make_pcm_chunk(0, 0.1)
        speech = _make_pcm_chunk(7000, 0.1)
        fake_rec = _FakeProc(chunks=[silence] * 3 + [speech] * 3 + [silence] * 5, delay_s=0.005)
        fake_tts = _FakeProc()

        vio = voice_io.VoiceIO("http://127.0.0.1:10004/v1/audio/transcriptions", "http://127.0.0.1:10004/v1/audio/speech")
        # Simulate active TTS playback
        with vio._lock:
            vio._tts_proc = fake_tts
            vio._speaking = True
        self.assertTrue(vio.is_speaking)

        barge_events: List[float] = []
        done_ev = threading.Event()
        tts_was_stopped_before_cb = {"ok": False}

        def on_barge_in() -> None:
            tts_was_stopped_before_cb["ok"] = (not vio.is_speaking) and fake_tts.terminated
            barge_events.append(time.monotonic())

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_rec), \
             mock.patch.object(vio, "transcribe_wav", return_value="stop that"):
            started = vio.start_listening(
                on_level=lambda _lv: None,
                on_transcript=lambda _t: None,
                on_done=done_ev.set,
                on_barge_in=on_barge_in,
                auto_stop_silence_s=0.4,
            )
            self.assertTrue(started)
            self.assertTrue(done_ev.wait(timeout=5.0))

        self.assertEqual(len(barge_events), 1)
        self.assertTrue(fake_tts.terminated)
        self.assertFalse(vio.is_speaking)
        self.assertTrue(tts_was_stopped_before_cb["ok"])

    def test_backwards_compatible_start_listening_signature(self) -> None:
        silence = _make_pcm_chunk(0, 0.1)
        speech = _make_pcm_chunk(6000, 0.1)
        fake_rec = _FakeProc(chunks=[speech] * 4 + [silence] * 5)
        fake_tts = _FakeProc()

        vio = voice_io.VoiceIO("http://127.0.0.1:10004/v1/audio/transcriptions", "http://127.0.0.1:10004/v1/audio/speech")
        with vio._lock:
            vio._tts_proc = fake_tts
            vio._speaking = True

        transcripts: List[str] = []
        done_ev = threading.Event()

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_rec), \
             mock.patch.object(vio, "transcribe_wav", return_value="hello world"):
            ok = vio.start_listening(
                on_level=lambda _lv: None,
                on_transcript=transcripts.append,
                on_done=done_ev.set,
                auto_stop_silence_s=0.4,
            )
            self.assertTrue(ok)
            self.assertTrue(done_ev.wait(timeout=5.0))

        # Legacy mode still silences TTS on start_listening entry
        self.assertTrue(fake_tts.terminated)
        self.assertEqual(transcripts, ["hello world"])

    def test_continuous_monitor_mode_barge_in_rearms_after_silence(self) -> None:
        silence = _make_pcm_chunk(0, 0.1)
        speech = _make_pcm_chunk(7000, 0.1)
        # Burst 1 (0.3s speech) -> 0.5s silence (re-arms) -> Burst 2 (0.3s speech) -> EOF
        fake_rec = _FakeProc(chunks=[speech] * 3 + [silence] * 5 + [speech] * 3, delay_s=0.005)

        vio = voice_io.VoiceIO("http://127.0.0.1:10004/v1/audio/transcriptions", "http://127.0.0.1:10004/v1/audio/speech")
        barge_hits: List[int] = []
        done_ev = threading.Event()

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_rec), \
             mock.patch.object(vio, "transcribe_wav", return_value=""):
            ok = vio.start_listening(
                on_level=lambda _lv: None,
                on_transcript=lambda _t: None,
                on_done=done_ev.set,
                on_barge_in=lambda: barge_hits.append(1),
                continuous=True,
                auto_stop_silence_s=0.3,
            )
            self.assertTrue(ok)
            self.assertTrue(done_ev.wait(timeout=5.0))

        self.assertEqual(len(barge_hits), 2)

    def test_passive_barge_in_watch_triggers_and_stops_cleanly(self) -> None:
        silence = _make_pcm_chunk(0, 0.1)
        speech = _make_pcm_chunk(8000, 0.1)
        fake_watch_proc = _FakeProc(chunks=[silence] * 2 + [speech] * 2 + [silence] * 10, delay_s=0.005)
        fake_tts = _FakeProc()

        vio = voice_io.VoiceIO("http://127.0.0.1:10004/v1/audio/transcriptions", "http://127.0.0.1:10004/v1/audio/speech")
        with vio._lock:
            vio._tts_proc = fake_tts
            vio._speaking = True

        triggered = threading.Event()
        trigger_count = {"n": 0}

        def on_barge() -> None:
            trigger_count["n"] += 1
            triggered.set()
            # Calling stop_barge_in_watch from inside callback must NOT deadlock
            vio.stop_barge_in_watch()

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_watch_proc):
            ok = vio.start_barge_in_watch(on_barge, cooldown_s=0.5)
            self.assertTrue(ok)
            self.assertTrue(triggered.wait(timeout=3.0), "Passive barge-in watch did not fire")
            # Wait briefly for thread teardown
            vio.stop_barge_in_watch()

        self.assertEqual(trigger_count["n"], 1)
        self.assertTrue(fake_tts.terminated)
        self.assertFalse(vio.is_speaking)
        self.assertFalse(vio.is_watching_barge_in)

    def test_passive_barge_in_watch_does_not_block_normal_recording(self) -> None:
        silence = _make_pcm_chunk(0, 0.1)
        speech = _make_pcm_chunk(8000, 0.1)
        # Watcher keeps reading while active recording runs; watcher must yield and not fire during _listening
        watch_proc = _FakeProc(chunks=[speech] * 15, delay_s=0.01)
        rec_proc = _FakeProc(chunks=[speech] * 4 + [silence] * 5, delay_s=0.005)

        vio = voice_io.VoiceIO("http://127.0.0.1:10004/v1/audio/transcriptions", "http://127.0.0.1:10004/v1/audio/speech")
        watch_triggers: List[int] = []
        finals: List[str] = []
        done_ev = threading.Event()

        procs = [rec_proc, watch_proc]

        def popen_side_effect(*_args, **_kwargs):
            return procs.pop(0)

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", side_effect=popen_side_effect), \
             mock.patch.object(vio, "transcribe_wav", return_value="recorded cleanly"):
            # Start normal recording first, then start passive watcher concurrently
            self.assertTrue(
                vio.start_listening(
                    on_level=lambda _lv: None,
                    on_transcript=finals.append,
                    on_done=done_ev.set,
                    auto_stop_silence_s=0.4,
                )
            )
            self.assertTrue(vio.start_barge_in_watch(lambda: watch_triggers.append(1), only_while_speaking=True))
            self.assertTrue(done_ev.wait(timeout=5.0))
            vio.stop_barge_in_watch()

        self.assertEqual(finals, ["recorded cleanly"])
        self.assertEqual(watch_triggers, [])


class TestMicStopAndCancelRegression(unittest.TestCase):
    def test_stop_listening_unblocks_silent_os_pipe_and_never_relits_level(self) -> None:
        import os

        r_fd, w_fd = os.pipe()
        r_file = os.fdopen(r_fd, "rb", buffering=0)

        class _PipeProc:
            def __init__(self) -> None:
                self.stdout = r_file
                self.terminated = False
                self._rc: Optional[int] = None

            def poll(self) -> Optional[int]:
                return self._rc

            def terminate(self) -> None:
                self.terminated = True
                self._rc = -15

            def kill(self) -> None:
                self._rc = -9

            def wait(self, timeout: Optional[float] = None) -> int:
                return -15 if self._rc is None else self._rc

        pipe_proc = _PipeProc()
        vio = voice_io.VoiceIO("http://127.0.0.1:10004/v1/audio/transcriptions", "http://127.0.0.1:10004/v1/audio/speech")

        levels_after_stop: List[float] = []
        stopped_flag = {"stopped": False}
        transcripts: List[str] = []
        done_ev = threading.Event()
        transcribe_called = {"n": 0}

        def on_level(lv: float) -> None:
            if stopped_flag["stopped"]:
                levels_after_stop.append(lv)

        def fake_transcribe(_wav: bytes, *, timeout: float = 20.0) -> str:
            transcribe_called["n"] += 1
            return "ghost command"

        try:
            with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
                 mock.patch.object(voice_io.subprocess, "Popen", return_value=pipe_proc), \
                 mock.patch.object(vio, "transcribe_wav", side_effect=fake_transcribe):
                started = vio.start_listening(
                    on_level=on_level,
                    on_transcript=transcripts.append,
                    on_done=done_ev.set,
                )
                self.assertTrue(started)
                self.assertTrue(vio.is_listening)
                time.sleep(0.05)

                t0 = time.monotonic()
                stopped_flag["stopped"] = True
                vio.stop_listening()
                self.assertFalse(vio.is_listening)
                self.assertTrue(done_ev.wait(timeout=0.8), "capture thread did not exit promptly on silent pipe")
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.5)
        finally:
            try:
                os.close(w_fd)
            except OSError:
                pass
            try:
                r_file.close()
            except Exception:
                pass

        self.assertTrue(pipe_proc.terminated)
        self.assertEqual(levels_after_stop, [], "on_level must never fire after stop_listening()")
        self.assertEqual(transcribe_called["n"], 0, "manual cancel must not invoke Whisper transcription")
        self.assertEqual(transcripts, [])

    def test_daemon_mic_toggle_off_ignores_stale_level_and_resets_status(self) -> None:
        try:
            from tests.test_takeover_submap import _make_test_daemon
        except ModuleNotFoundError:
            from test_takeover_submap import _make_test_daemon

        class _LiveHUD:
            def __init__(self) -> None:
                self.visible = True
                self.mic_states: List[tuple[bool, float]] = []
                self._listening = False
                self._status_text = "Ready · Press Ctrl+Space anytime"
                self._status_lbl = self

            @property
            def is_mic_active(self) -> bool:
                return self._listening

            def set_text(self, t: str) -> None:
                self._status_text = t

            def get_text(self) -> str:
                return self._status_text

            def set_mic_state(self, listening: bool, level: float = 0.0) -> None:
                self._listening = bool(listening)
                self.mic_states.append((bool(listening), float(level)))

            def get_visible(self) -> bool:
                return self.visible

            def present(self) -> None:
                self.visible = True

            def hide(self) -> None:
                self.visible = False

        class _ToggleVoice:
            def __init__(self) -> None:
                self.is_listening = False
                self.on_level = None
                self.on_done = None
                self.stop_calls = 0

            def start_listening(self, **kw) -> bool:
                self.is_listening = True
                self.on_level = kw["on_level"]
                self.on_done = kw["on_done"]
                return True

            def stop_listening(self) -> None:
                self.stop_calls += 1
                self.is_listening = False

            def stop_speaking(self) -> None:
                pass

        hud = _LiveHUD()
        voice = _ToggleVoice()
        daemon = _make_test_daemon(voice=voice)
        daemon.hud = hud

        # Toggle ON
        self.assertTrue(daemon._handle_mic_toggle())
        self.assertTrue(voice.is_listening)
        self.assertTrue(hud.is_mic_active)
        self.assertIn("Listening", hud._status_text)

        # Toggle OFF
        self.assertFalse(daemon._handle_mic_toggle())
        self.assertFalse(voice.is_listening)
        self.assertFalse(hud.is_mic_active)
        self.assertIn("Ready", hud._status_text)

        # Stale on_level(0.0) from exiting thread must NOT re-light the mic button!
        assert voice.on_level is not None
        voice.on_level(0.0)
        self.assertFalse(hud.is_mic_active)
        self.assertEqual(hud.mic_states[-1], (False, 0.0))

        # Voice toggle via dispatch_command ON -> hide stops recording
        resp_on = daemon.dispatch_command({"action": "voice"})
        self.assertTrue(resp_on["ok"])
        self.assertTrue(resp_on["listening"])
        self.assertTrue(voice.is_listening)

        resp_hide = daemon.dispatch_command({"action": "hide"})
        self.assertTrue(resp_hide["ok"])
        self.assertFalse(resp_hide["listening"])
        self.assertFalse(voice.is_listening)
        self.assertFalse(hud.is_mic_active)

    def test_hud_show_and_focus_idle_callback_returns_false(self) -> None:
        live_hud = Path.home() / ".local" / "lib" / "awdive" / "overlay_hud.py"
        hud_path = live_hud if live_hud.is_file() else (Path(__file__).resolve().parents[1] / "awdive" / "overlay_hud.py")
        hud_src = hud_path.read_text(encoding="utf-8")
        self.assertNotIn("GLib.idle_add(self._entry.grab_focus)", hud_src)
        self.assertIn("self._entry.grab_focus(), False", hud_src)


if __name__ == "__main__":
    unittest.main()
