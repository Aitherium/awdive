"""Real-time full-duplex local voice I/O (PipeWire VAD + streaming Whisper STT :10004 + barge-in TTS)."""
from __future__ import annotations

import array
import io
import json
import math
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
import wave
from pathlib import Path
from typing import Callable, Optional, Tuple

SAMPLE_RATE = 16000
CHUNK_BYTES = 3200  # 100ms of s16le mono at 16 kHz
SPEECH_RMS_THRESHOLD = 0.015
DEFAULT_PARTIAL_MIN_SPEECH_S = 0.7
DEFAULT_PARTIAL_INTERVAL_S = 0.9
DEFAULT_PARTIAL_WINDOW_S = 6.0

LEXICON_FIXES = [
    (re.compile(r"\b(?:aether\s*os|ether\s*os)\b", re.I), "AitherOS"),
    (re.compile(r"\b(?:aether\s*zero)\b", re.I), "AitherZero"),
    (re.compile(r"\b(?:aether\s*mesh|ether\s*mesh)\b", re.I), "AitherMesh"),
    (re.compile(r"\b(?:aetherium)\b", re.I), "Aitherium"),
    (re.compile(r"\b(?:aether)\b", re.I), "Aither"),
    (re.compile(r"\b(?:uprise\s*os|up\s*rise\s*os|uprise)\b", re.I), "UprizeOS"),
    (re.compile(r"\b(?:on\s*nix|aw\s*nix|awn\s*ix)\b", re.I), "awnix"),
    (re.compile(r"\b(?:aw\s*dive|awe\s*dive|all\s*dive|aither\s*dive|ether\s*dive|sky\s*dive)\b", re.I), "awdive"),
]

HALLUCINATIONS = {
    "thank you.", "thank you", "thanks.", "thanks",
    "thanks for watching.", "thanks for watching",
    "thank you for watching.", "thank you for watching",
    "you", "you.", "bye.", "bye", "goodbye.", "goodbye",
    "[blank_audio]", "(blank audio)", "[silence]", "(silence)",
    "[music]", "(music)", "...", "…", ".", ",",
}

_PUNCT_ONLY_RE = re.compile(r"^[\s.,!?;:\-…]+$")


def _polish_transcript(text: str) -> str:
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return ""
    if clean.lower() in HALLUCINATIONS or _PUNCT_ONLY_RE.match(clean):
        return ""
    for pat, repl in LEXICON_FIXES:
        clean = pat.sub(repl, clean)
    return clean


def _pcm_rms(data: bytes) -> float:
    """Return normalized RMS amplitude in [0.0, 1.0] for 16-bit signed little-endian PCM."""
    usable = len(data) - (len(data) % 2)
    if usable <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(data[:usable])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0


def _pcm_to_wav(pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw mono s16le PCM bytes in a standard RIFF WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _multipart_wav(wav_bytes: bytes, filename: str = "awdive.wav") -> Tuple[bytes, str]:
    boundary = f"----Awdive{uuid.uuid4().hex}"
    parts = [
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode("utf-8"),
        wav_bytes,
        b"\r\n",
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="model"\r\n\r\n'
        f"whisper-1\r\n".encode("utf-8"),
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class PartialTranscriptDeduplicator:
    """Polishes, filters hallucinations, and deduplicates streaming partial STT transcripts."""

    def __init__(self) -> None:
        self._last_norm: str = ""

    def reset(self) -> None:
        self._last_norm = ""

    def accept(self, raw_text: str) -> Optional[str]:
        """Return polished text if non-empty and changed since the last accepted partial."""
        cleaned = _polish_transcript(raw_text)
        if not cleaned:
            return None
        norm = cleaned.lower()
        if norm == self._last_norm:
            return None
        self._last_norm = norm
        return cleaned


class VoiceIO:
    """Full-duplex PipeWire microphone recorder (VAD + incremental Whisper STT) + barge-in TTS."""

    def __init__(self, stt_url: str, tts_url: str) -> None:
        self.stt_url = stt_url
        self.tts_url = tts_url
        self._rec_proc: Optional[subprocess.Popen] = None
        self._tts_proc: Optional[subprocess.Popen] = None
        self._watch_proc: Optional[subprocess.Popen] = None
        self._rec_thread: Optional[threading.Thread] = None
        self._watch_thread: Optional[threading.Thread] = None
        self._stop_rec = threading.Event()
        self._stop_watch = threading.Event()
        self._listening = False
        self._watching = False
        self._speaking = False
        self._tts_gen = 0
        self._lock = threading.Lock()

    @property
    def is_listening(self) -> bool:
        return self._listening

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            if self._tts_proc is not None:
                if self._tts_proc.poll() is None:
                    return True
                self._tts_proc = None
            return self._speaking

    @property
    def is_watching_barge_in(self) -> bool:
        return self._watching

    def stop_speaking(self) -> None:
        with self._lock:
            self._tts_gen += 1
            self._speaking = False
            p = self._tts_proc
            self._tts_proc = None
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=0.15)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def speak(self, text: str, *, enabled: bool = True) -> None:
        if not enabled:
            return
        clean = " ".join(str(text or "").split()).strip()[:340]
        if not clean:
            return
        self.stop_speaking()
        with self._lock:
            gen = self._tts_gen
            self._speaking = True

        def _worker() -> None:
            my_proc: Optional[subprocess.Popen] = None
            try:
                # 1) Try local warm TTS endpoint (:10004/v1/audio/speech -> pw-play)
                try:
                    req = urllib.request.Request(
                        self.tts_url,
                        data=json.dumps({"model": "tts-1", "voice": "aither", "input": clean}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=8.0) as resp:
                        wav_bytes = resp.read()
                    with self._lock:
                        if gen != self._tts_gen:
                            return
                    if wav_bytes and len(wav_bytes) > 64 and shutil.which("pw-play"):
                        with tempfile.NamedTemporaryFile(prefix="awdive-tts-", suffix=".wav", delete=False) as tf:
                            tf.write(wav_bytes)
                            tmp_path = tf.name
                        try:
                            with self._lock:
                                if gen != self._tts_gen:
                                    return
                                p = subprocess.Popen(
                                    ["pw-play", tmp_path],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                )
                                my_proc = p
                                self._tts_proc = p
                            p.wait(timeout=25)
                        finally:
                            Path(tmp_path).unlink(missing_ok=True)
                        return
                except Exception:
                    pass

                # 2) Fallback: awnix-voice say or espeak-ng
                for cmd in (
                    [str(Path.home() / ".local/bin/awnix-voice"), "say", clean],
                    ["espeak-ng", "-s", "175", clean],
                    ["spd-say", clean],
                ):
                    with self._lock:
                        if gen != self._tts_gen:
                            return
                    if shutil.which(cmd[0]) or Path(cmd[0]).is_file():
                        try:
                            with self._lock:
                                if gen != self._tts_gen:
                                    return
                                p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                                my_proc = p
                                self._tts_proc = p
                            p.wait(timeout=25)
                            return
                        except Exception:
                            pass
            finally:
                with self._lock:
                    if my_proc is not None and self._tts_proc is my_proc:
                        self._tts_proc = None
                    if gen == self._tts_gen:
                        self._speaking = False

        threading.Thread(target=_worker, name="awdive-tts", daemon=True).start()

    def transcribe_wav(self, wav_bytes: bytes, *, timeout: float = 20.0) -> str:
        if len(wav_bytes) < 1200:
            return ""
        body, ctype = _multipart_wav(wav_bytes)
        req = urllib.request.Request(
            self.stt_url,
            data=body,
            headers={"Content-Type": ctype},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
            txt = str(data.get("text") or "")
        except Exception:
            txt = raw
        return _polish_transcript(txt)

    def start_listening(
        self,
        *,
        on_level: Callable[[float], None],
        on_transcript: Callable[[str], None],
        on_done: Callable[[], None],
        on_partial_transcript: Optional[Callable[[str], None]] = None,
        on_barge_in: Optional[Callable[[], None]] = None,
        auto_stop_silence_s: float = 1.15,
        max_duration_s: float = 20.0,
        partial_interval_s: float = DEFAULT_PARTIAL_INTERVAL_S,
        partial_min_speech_s: float = DEFAULT_PARTIAL_MIN_SPEECH_S,
        partial_window_s: float = DEFAULT_PARTIAL_WINDOW_S,
        speech_rms_threshold: float = SPEECH_RMS_THRESHOLD,
        continuous: bool = False,
    ) -> bool:
        if self._listening:
            self.stop_listening()
            return False
        if not shutil.which("pw-record"):
            on_done()
            return False

        # Preserve legacy behavior (silence TTS on mic click) when barge-in callbacks are not wired.
        if on_barge_in is None and not continuous:
            self.stop_speaking()
        self._stop_rec.clear()
        self._listening = True

        def _capture() -> None:
            pcm_chunks = bytearray()
            sample_rate = SAMPLE_RATE
            bytes_per_sec = sample_rate * 2
            chunk_bytes = CHUNK_BYTES  # 100ms of s16le mono
            speech_detected = False
            speech_start_byte = 0
            speech_accum_s = 0.0
            since_last_partial_s = 0.0
            partial_dispatched = False
            silence_s = 0.0
            barge_in_burst_fired = False
            t0 = time.monotonic()

            partial_lock = threading.Lock()
            partial_wakeup = threading.Event()
            partial_stop = threading.Event()
            pending_partial_pcm: list[Optional[bytes]] = [None]
            partial_dedup = PartialTranscriptDeduplicator()
            partial_worker: Optional[threading.Thread] = None

            if on_partial_transcript is not None:
                def _partial_loop() -> None:
                    while not partial_stop.is_set():
                        partial_wakeup.wait(timeout=0.2)
                        partial_wakeup.clear()
                        if partial_stop.is_set():
                            break
                        with partial_lock:
                            pcm_snap = pending_partial_pcm[0]
                            pending_partial_pcm[0] = None
                        if not pcm_snap:
                            continue
                        try:
                            wav_bytes = _pcm_to_wav(pcm_snap, sample_rate)
                            raw_txt = self.transcribe_wav(wav_bytes, timeout=4.0)
                        except Exception:
                            continue
                        if partial_stop.is_set():
                            continue
                        with partial_lock:
                            if partial_stop.is_set():
                                continue
                            clean_txt = partial_dedup.accept(raw_txt)
                        if clean_txt:
                            try:
                                on_partial_transcript(clean_txt)
                            except Exception:
                                pass

                partial_worker = threading.Thread(
                    target=_partial_loop,
                    name="awdive-stt-partial",
                    daemon=True,
                )
                partial_worker.start()

            proc: Optional[subprocess.Popen] = None
            try:
                proc = subprocess.Popen(
                    [
                        "pw-record",
                        "--format=s16",
                        f"--rate={sample_rate}",
                        "--channels=1",
                        "-",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                with self._lock:
                    self._rec_proc = proc

                assert proc.stdout is not None
                while not self._stop_rec.is_set():
                    if (time.monotonic() - t0) >= max_duration_s:
                        break
                    data = proc.stdout.read(chunk_bytes)
                    if not data:
                        break
                    chunk_start_byte = len(pcm_chunks)
                    pcm_chunks.extend(data)
                    chunk_s = len(data) / bytes_per_sec

                    rms = _pcm_rms(data)
                    level = min(1.0, rms * 8.5)
                    try:
                        on_level(level)
                    except Exception:
                        pass

                    if rms > speech_rms_threshold:
                        if not speech_detected:
                            speech_detected = True
                            speech_start_byte = chunk_start_byte
                        silence_s = 0.0
                        speech_accum_s += chunk_s
                        since_last_partial_s += chunk_s

                        # Instant voice-energy barge-in while TTS is playing or in continuous monitor mode
                        if self.is_speaking:
                            self.stop_speaking()
                            barge_in_burst_fired = True
                            if on_barge_in is not None:
                                try:
                                    on_barge_in()
                                except Exception:
                                    pass
                        elif continuous and not barge_in_burst_fired:
                            self.stop_speaking()
                            barge_in_burst_fired = True
                            if on_barge_in is not None:
                                try:
                                    on_barge_in()
                                except Exception:
                                    pass

                        # Non-blocking incremental sliding-window partial STT dispatch
                        if on_partial_transcript is not None and (speech_accum_s + 1e-6) >= partial_min_speech_s:
                            if (not partial_dispatched) or ((since_last_partial_s + 1e-6) >= partial_interval_s):
                                partial_dispatched = True
                                since_last_partial_s = 0.0
                                pre_roll = int(bytes_per_sec * 0.3)
                                max_win = int(bytes_per_sec * max(1.0, partial_window_s))
                                win_start = max(0, speech_start_byte - pre_roll)
                                if len(pcm_chunks) - win_start > max_win:
                                    win_start = len(pcm_chunks) - max_win
                                snapshot = bytes(pcm_chunks[win_start:])
                                with partial_lock:
                                    pending_partial_pcm[0] = snapshot
                                partial_wakeup.set()
                    elif speech_detected:
                        silence_s += chunk_s
                        if silence_s >= 0.4:
                            barge_in_burst_fired = False
                        if not continuous and (silence_s + 1e-6) >= auto_stop_silence_s:
                            break
            except Exception:
                pass
            finally:
                partial_stop.set()
                partial_wakeup.set()
                if partial_worker is not None and partial_worker.is_alive():
                    partial_worker.join(timeout=0.05)

                with self._lock:
                    p = self._rec_proc
                    self._rec_proc = None
                if p and p.poll() is None:
                    try:
                        p.terminate()
                        p.wait(timeout=1.0)
                    except Exception:
                        try:
                            p.kill()
                        except Exception:
                            pass
                if p is not None and p.stdout is not None:
                    try:
                        p.stdout.close()
                    except Exception:
                        pass
                self._listening = False
                try:
                    on_level(0.0)
                except Exception:
                    pass

            # Encode WAV & transcribe if we captured meaningful audio
            if len(pcm_chunks) >= sample_rate * 2 * 0.35:
                try:
                    wav_bytes = _pcm_to_wav(bytes(pcm_chunks), sample_rate)
                    txt = self.transcribe_wav(wav_bytes)
                    if txt:
                        on_transcript(txt)
                except Exception:
                    pass
            try:
                on_done()
            except Exception:
                pass

        self._rec_thread = threading.Thread(target=_capture, name="awdive-mic", daemon=True)
        self._rec_thread.start()
        return True

    def stop_listening(self) -> None:
        self._stop_rec.set()
        with self._lock:
            p = self._rec_proc
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def start_barge_in_watch(
        self,
        on_barge_in: Optional[Callable[[], None]] = None,
        *,
        rms_threshold: float = SPEECH_RMS_THRESHOLD,
        only_while_speaking: bool = False,
        cooldown_s: float = 0.8,
    ) -> bool:
        """Passively listen on PipeWire and immediately interrupt TTS + fire on_barge_in on speech."""
        if not shutil.which("pw-record"):
            return False
        if self._watching:
            self.stop_barge_in_watch()

        self._stop_watch.clear()
        self._watching = True

        def _watch() -> None:
            proc: Optional[subprocess.Popen] = None
            last_trigger = -cooldown_s
            try:
                proc = subprocess.Popen(
                    [
                        "pw-record",
                        "--format=s16",
                        f"--rate={SAMPLE_RATE}",
                        "--channels=1",
                        "-",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                with self._lock:
                    self._watch_proc = proc

                assert proc.stdout is not None
                while not self._stop_watch.is_set():
                    data = proc.stdout.read(CHUNK_BYTES)
                    if not data:
                        break
                    # Yield cleanly when active recording owns the microphone & barge-in path
                    if self._listening:
                        continue
                    rms = _pcm_rms(data)
                    if rms <= rms_threshold:
                        continue
                    if only_while_speaking and not self.is_speaking:
                        continue
                    now = time.monotonic()
                    if (now - last_trigger) < cooldown_s:
                        continue
                    last_trigger = now
                    self.stop_speaking()
                    if on_barge_in is not None:
                        try:
                            on_barge_in()
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                with self._lock:
                    if self._watch_proc is proc:
                        self._watch_proc = None
                    if self._watch_thread is threading.current_thread():
                        self._watching = False
                if proc and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                if proc is not None and proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass

        t = threading.Thread(target=_watch, name="awdive-barge-in", daemon=True)
        with self._lock:
            self._watch_thread = t
        t.start()
        return True

    def stop_barge_in_watch(self) -> None:
        """Stop the passive PipeWire barge-in monitor cleanly."""
        self._stop_watch.set()
        with self._lock:
            p = self._watch_proc
            t = self._watch_thread
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=0.5)
        with self._lock:
            if self._watch_thread is t:
                self._watching = False
