"""Real-time local voice I/O (PipeWire VAD + local Whisper STT :10004 + interruptible TTS)."""
from __future__ import annotations

import array
import io
import json
import math
import os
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

LEXICON_FIXES = [
    (re.compile(r"\b(?:aether\s*os|ether\s*os)\b", re.I), "AitherOS"),
    (re.compile(r"\b(?:aether\s*zero)\b", re.I), "AitherZero"),
    (re.compile(r"\b(?:aether\s*mesh|ether\s*mesh)\b", re.I), "AitherMesh"),
    (re.compile(r"\b(?:aetherium)\b", re.I), "Aitherium"),
    (re.compile(r"\b(?:aether)\b", re.I), "Aither"),
    (re.compile(r"\b(?:uprise\s*os|up\s*rise\s*os|uprise)\b", re.I), "UprizeOS"),
    (re.compile(r"\b(?:on\s*nix|aw\s*nix|awn\s*ix)\b", re.I), "awnix"),
    (re.compile(r"\b(?:aither\s*dive|ether\s*dive|sky\s*dive)\b", re.I), "AitherDive"),
]

HALLUCINATIONS = {
    "thank you.", "thank you", "thanks.", "thanks", "thanks for watching.",
    "you", "bye.", "bye", "[blank_audio]", "(blank audio)", "...", ".",
}


def _polish_transcript(text: str) -> str:
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return ""
    if clean.lower() in HALLUCINATIONS:
        return ""
    for pat, repl in LEXICON_FIXES:
        clean = pat.sub(repl, clean)
    return clean


def _multipart_wav(wav_bytes: bytes, filename: str = "aitherdive.wav") -> Tuple[bytes, str]:
    boundary = f"----AwnixAitherDive{uuid.uuid4().hex}"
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


class VoiceIO:
    """Non-blocking PipeWire microphone recorder (with RMS VAD) + local Whisper STT + TTS."""

    def __init__(self, stt_url: str, tts_url: str) -> None:
        self.stt_url = stt_url
        self.tts_url = tts_url
        self._rec_proc: Optional[subprocess.Popen] = None
        self._tts_proc: Optional[subprocess.Popen] = None
        self._rec_thread: Optional[threading.Thread] = None
        self._stop_rec = threading.Event()
        self._listening = False
        self._lock = threading.Lock()

    @property
    def is_listening(self) -> bool:
        return self._listening

    def stop_speaking(self) -> None:
        with self._lock:
            p = self._tts_proc
            self._tts_proc = None
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def speak(self, text: str, *, enabled: bool = True) -> None:
        if not enabled:
            return
        clean = " ".join(str(text or "").split()).strip()[:340]
        if not clean:
            return
        self.stop_speaking()

        def _worker() -> None:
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
                if wav_bytes and len(wav_bytes) > 64 and shutil.which("pw-play"):
                    with tempfile.NamedTemporaryFile(prefix="aitherdive-tts-", suffix=".wav", delete=False) as tf:
                        tf.write(wav_bytes)
                        tmp_path = tf.name
                    try:
                        p = subprocess.Popen(
                            ["pw-play", tmp_path],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        with self._lock:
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
                if shutil.which(cmd[0]) or Path(cmd[0]).is_file():
                    try:
                        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        with self._lock:
                            self._tts_proc = p
                        p.wait(timeout=25)
                        return
                    except Exception:
                        pass

        threading.Thread(target=_worker, name="aitherdive-tts", daemon=True).start()

    def transcribe_wav(self, wav_bytes: bytes) -> str:
        if len(wav_bytes) < 1200:
            return ""
        body, ctype = _multipart_wav(wav_bytes)
        req = urllib.request.Request(
            self.stt_url,
            data=body,
            headers={"Content-Type": ctype},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20.0) as resp:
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
        auto_stop_silence_s: float = 1.15,
        max_duration_s: float = 20.0,
    ) -> bool:
        if self._listening:
            self.stop_listening()
            return False
        if not shutil.which("pw-record"):
            on_done()
            return False

        self.stop_speaking()
        self._stop_rec.clear()
        self._listening = True

        def _capture() -> None:
            pcm_chunks = bytearray()
            sample_rate = 16000
            chunk_bytes = 3200  # 100ms of s16le mono
            speech_detected = False
            silence_s = 0.0
            t0 = time.monotonic()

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
                    pcm_chunks.extend(data)
                    # Compute normalized RMS level 0..1
                    samples = array.array("h")
                    samples.frombytes(data[: len(data) - (len(data) % 2)])
                    if samples:
                        rms = math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0
                        level = min(1.0, rms * 8.5)
                        try:
                            on_level(level)
                        except Exception:
                            pass
                        if rms > 0.015:
                            speech_detected = True
                            silence_s = 0.0
                        elif speech_detected:
                            silence_s += 0.10
                            if silence_s >= auto_stop_silence_s:
                                break
            except Exception:
                pass
            finally:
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
                self._listening = False
                try:
                    on_level(0.0)
                except Exception:
                    pass

            # Encode WAV & transcribe if we captured meaningful audio
            if len(pcm_chunks) >= sample_rate * 2 * 0.35:
                try:
                    buf = io.BytesIO()
                    with wave.open(buf, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(sample_rate)
                        wf.writeframes(bytes(pcm_chunks))
                    txt = self.transcribe_wav(buf.getvalue())
                    if txt:
                        on_transcript(txt)
                except Exception:
                    pass
            try:
                on_done()
            except Exception:
                pass

        self._rec_thread = threading.Thread(target=_capture, name="aitherdive-mic", daemon=True)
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
