"""Real-time full-duplex local voice I/O (PipeWire VAD + WebSocket/HTTP Whisper STT + barge-in TTS)."""
from __future__ import annotations

import array
import io
import json
import math
import os
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

try:
    from websockets.exceptions import ConnectionClosedOK as _WsClosedOK
    from websockets.sync.client import connect as _ws_connect
except Exception:  # pragma: no cover - optional runtime dependency
    _WsClosedOK = None  # type: ignore[assignment]
    _ws_connect = None  # type: ignore[assignment]

SAMPLE_RATE = 16000
CHUNK_BYTES = 3200  # 100ms of s16le mono at 16 kHz (snappy <100ms RMS barge-in ticks)
STREAM_FRAME_MS = 250
STREAM_FRAME_BYTES = int(SAMPLE_RATE * 2 * STREAM_FRAME_MS / 1000)  # 8000 bytes = 250ms PCM frame
SPEECH_RMS_THRESHOLD = 0.015
DEFAULT_PARTIAL_MIN_SPEECH_S = 0.45
DEFAULT_PARTIAL_INTERVAL_S = 0.45
DEFAULT_PARTIAL_WINDOW_S = 6.0
STT_WS_ENV_VAR = "AWDIVE_STT_WS_URL"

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


def _parse_ws_stt_message(raw: Union[str, bytes]) -> Tuple[str, bool]:
    """Parse a streaming STT WebSocket server message into (raw_text, is_final)."""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace").strip()
    else:
        text = str(raw or "").strip()
    if not text:
        return ("", False)
    try:
        obj = json.loads(text)
    except Exception:
        return (text, False)
    if not isinstance(obj, dict):
        return (str(obj), False)

    transcript = ""
    for key in ("text", "partial", "transcript", "delta"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            transcript = val
            break
    if not transcript and isinstance(obj.get("alternatives"), list):
        for alt in obj["alternatives"]:
            if isinstance(alt, dict):
                cand = alt.get("transcript") or alt.get("text")
                if isinstance(cand, str) and cand.strip():
                    transcript = cand
                    break

    msg_type = str(obj.get("type") or "").strip().lower()
    if "is_final" in obj:
        is_final = bool(obj["is_final"])
    elif "final" in obj:
        is_final = bool(obj["final"])
    elif msg_type in ("final", "completed", "done", "transcript"):
        is_final = True
    elif msg_type in ("partial", "interim", "delta"):
        is_final = False
    else:
        is_final = False
    return (transcript, is_final)


class StreamingSTTSession:
    """Low-latency WebSocket streaming PCM STT session (250ms s16le 16kHz binary frames).

    Buffers incoming 100ms PipeWire chunks and transmits 250ms (8000-byte) raw PCM frames
    directly while asynchronously receiving partial and final transcripts. Fails fast on
    connection or transport errors so VoiceIO transparently falls back to HTTP Whisper.
    """

    def __init__(
        self,
        ws_url: str,
        *,
        on_partial: Optional[Callable[[str], None]] = None,
        dedup: Optional[PartialTranscriptDeduplicator] = None,
        dedup_lock: Optional[threading.Lock] = None,
        frame_bytes: int = STREAM_FRAME_BYTES,
        connect_timeout_s: float = 0.8,
        recv_timeout_s: float = 0.15,
        ws_connector: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.ws_url = str(ws_url or "").strip()
        self._on_partial = on_partial
        self._dedup = dedup or PartialTranscriptDeduplicator()
        self._dedup_lock = dedup_lock or threading.Lock()
        self.frame_bytes = max(320, int(frame_bytes))
        self.connect_timeout_s = max(0.1, float(connect_timeout_s))
        self.recv_timeout_s = max(0.05, float(recv_timeout_s))
        self._ws_connector = ws_connector

        self._ws_cm: Any = None
        self._ws: Any = None
        self._pcm_buf = bytearray()
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop = threading.Event()
        self._finishing = threading.Event()
        self._final_event = threading.Event()
        self._recv_thread: Optional[threading.Thread] = None

        self._failed = False
        self._closed = False
        self._latest_text = ""
        self._final_texts: List[str] = []
        self.frames_sent = 0
        self.bytes_sent = 0

    @property
    def failed(self) -> bool:
        return self._failed

    @property
    def active(self) -> bool:
        return self._ws is not None and not self._failed and not self._closed

    def connect(self) -> bool:
        if not self.ws_url.startswith(("ws://", "wss://")):
            self._failed = True
            return False
        connector = self._ws_connector if self._ws_connector is not None else _ws_connect
        if connector is None:
            self._failed = True
            return False
        try:
            conn = connector(
                self.ws_url,
                open_timeout=self.connect_timeout_s,
                close_timeout=0.5,
            )
            if hasattr(conn, "__enter__") and hasattr(conn, "__exit__"):
                self._ws_cm = conn
                ws = conn.__enter__()
            else:
                self._ws_cm = None
                ws = conn
        except Exception:
            self._ws_cm = None
            self._failed = True
            return False

        self._ws = ws
        self._recv_thread = threading.Thread(
            target=self._recv_loop,
            name="awdive-stt-ws-recv",
            daemon=True,
        )
        self._recv_thread.start()
        return True

    def _recv_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        while not self._stop.is_set():
            try:
                msg = ws.recv(timeout=self.recv_timeout_s)
            except TimeoutError:
                continue
            except Exception as exc:
                if _WsClosedOK is not None and isinstance(exc, _WsClosedOK):
                    break
                if isinstance(exc, (EOFError, StopIteration)):
                    break
                if not self._finishing.is_set() and not self._stop.is_set():
                    self._failed = True
                break

            if msg is None:
                break

            raw_txt, is_final = _parse_ws_stt_message(msg)
            if not raw_txt:
                continue
            polished = _polish_transcript(raw_txt)
            if not polished:
                continue

            with self._state_lock:
                self._latest_text = polished
                if is_final:
                    self._final_texts.append(polished)
                    self._final_event.set()

            if self._on_partial is not None and not self._stop.is_set():
                with self._dedup_lock:
                    emit = self._dedup.accept(raw_txt)
                if emit:
                    try:
                        self._on_partial(emit)
                    except Exception:
                        pass

    def send_pcm(self, data: bytes) -> bool:
        """Buffer PCM audio and transmit complete 250ms (8000-byte) binary frames."""
        if not data:
            return self.active
        if not self.active:
            return False
        self._pcm_buf.extend(data)
        while len(self._pcm_buf) >= self.frame_bytes:
            frame = bytes(self._pcm_buf[: self.frame_bytes])
            del self._pcm_buf[: self.frame_bytes]
            try:
                with self._send_lock:
                    if self._ws is None or self._closed:
                        return False
                    self._ws.send(frame)
                self.frames_sent += 1
                self.bytes_sent += len(frame)
            except Exception:
                self._failed = True
                self.close()
                return False
        return True

    def finish(self, wait_timeout_s: float = 0.6) -> str:
        """Flush trailing PCM, send EOF marker, wait briefly for final transcript, and close."""
        self._finishing.set()
        if self._ws is not None and not self._failed and not self._closed:
            try:
                with self._send_lock:
                    if self._pcm_buf:
                        tail = bytes(self._pcm_buf)
                        self._pcm_buf.clear()
                        self._ws.send(tail)
                        self.frames_sent += 1
                        self.bytes_sent += len(tail)
                    self._ws.send(json.dumps({"type": "eof", "eof": True}))
            except Exception:
                self._failed = True

            if not self._failed and not self._final_event.is_set():
                self._final_event.wait(timeout=max(0.05, float(wait_timeout_s)))

        self.close()
        if self._recv_thread is not None and self._recv_thread.is_alive():
            self._recv_thread.join(timeout=0.3)

        with self._state_lock:
            if self._final_texts:
                return _polish_transcript(" ".join(self._final_texts))
            if not self._failed and self._latest_text:
                return self._latest_text
        return ""

    def close(self) -> None:
        self._stop.set()
        self._closed = True
        ws_cm = self._ws_cm
        ws = self._ws
        self._ws_cm = None
        self._ws = None
        if ws_cm is not None:
            try:
                ws_cm.__exit__(None, None, None)
                return
            except Exception:
                pass
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


class VoiceIO:
    """Full-duplex PipeWire microphone recorder (VAD + WebSocket/HTTP Whisper STT) + barge-in TTS."""

    def __init__(
        self,
        stt_url: str,
        tts_url: str,
        stt_ws_url: Optional[str] = None,
        *,
        partial_interval_s: float = DEFAULT_PARTIAL_INTERVAL_S,
        ws_connect_timeout_s: float = 0.8,
        ws_connector: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.stt_url = stt_url
        self.tts_url = tts_url
        self._explicit_stt_ws_url = stt_ws_url
        self.default_partial_interval_s = max(0.15, float(partial_interval_s))
        self.ws_connect_timeout_s = max(0.1, float(ws_connect_timeout_s))
        self._ws_connector = ws_connector
        self._mic_rt_dir: Optional[Path] = None
        self._tier_home_dir: Optional[Path] = None
        self.last_stt_transport: str = "http"
        self.last_error: str = ""
        self._rec_proc: Optional[subprocess.Popen] = None
        self._tts_proc: Optional[subprocess.Popen] = None
        self._watch_proc: Optional[subprocess.Popen] = None
        self._rec_thread: Optional[threading.Thread] = None
        self._watch_thread: Optional[threading.Thread] = None
        self._stop_rec = threading.Event()
        self._cancel_rec = threading.Event()
        self._stop_watch = threading.Event()
        self._listening = False
        self._watching = False
        self._speaking = False
        self._tts_gen = 0
        self._listen_gen = 0
        self._lock = threading.Lock()

    @property
    def stt_ws_url(self) -> str:
        """Return configured WebSocket streaming STT URL (explicit arg or AWDIVE_STT_WS_URL env)."""
        if self._explicit_stt_ws_url is not None:
            return str(self._explicit_stt_ws_url).strip()
        return str(os.environ.get(STT_WS_ENV_VAR) or "").strip()

    @stt_ws_url.setter
    def stt_ws_url(self, value: Optional[str]) -> None:
        self._explicit_stt_ws_url = value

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

    def _mic_runtime_dir(self) -> Path:
        if self._mic_rt_dir is not None:
            return self._mic_rt_dir
        raw = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        return Path(raw)

    def _acquire_mic_floor_lock(self, ttl_s: float = 20.0) -> None:
        """Claim shared AitherOS mic-floor lock so fairy-voice yields during awdive capture."""
        try:
            rt = self._mic_runtime_dir()
            rt.mkdir(parents=True, exist_ok=True)
            now = time.time()
            rec = {
                "owner": "awdive",
                "pid": os.getpid(),
                "acquired_at": now,
                "expires_at": now + max(5.0, float(ttl_s)),
            }
            lock_p = rt / "awnix-voice-mic-owner.json"
            tmp_p = rt / f".awnix-voice-mic-owner.{os.getpid()}.tmp"
            tmp_p.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            os.chmod(tmp_p, 0o600)
            os.replace(tmp_p, lock_p)
            (rt / "awnix-voice-room-active.ts").write_text(f"{now:.3f}\n", encoding="utf-8")
        except Exception:
            pass

    def _release_mic_floor_lock(self) -> None:
        """Release shared mic-floor lock if still held by awdive."""
        try:
            rt = self._mic_runtime_dir()
            lock_p = rt / "awnix-voice-mic-owner.json"
            if lock_p.is_file():
                cur = json.loads(lock_p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(cur, dict) and str(cur.get("owner") or "") == "awdive":
                    lock_p.unlink(missing_ok=True)
                    (rt / "awnix-voice-room-active.ts").unlink(missing_ok=True)
        except Exception:
            pass

    def _resolve_tier_tts_profile(self) -> Tuple[str, float]:
        """Resolve (voice_id, speed) from active OS tier configs (newest mtime wins)."""
        tier_defaults = {
            "hearth": ("chatterbox:hearth", 0.96),
            "aitheros": ("chatterbox:aither", 1.08),
            "uprizeos": ("chatterbox:vera", 1.02),
            "fairies": ("chatterbox:lyra", 1.04),
        }
        aliases = {
            "home": "hearth",
            "homeos": "hearth",
            "home os": "hearth",
            "hearth": "hearth",
            "family": "hearth",
            "seed": "hearth",
            "aither-hearth": "hearth",
            "hearth-family": "hearth",
            "aither": "aitheros",
            "aitheros": "aitheros",
            "aither os": "aitheros",
            "classic": "aitheros",
            "pro": "aitheros",
            "workstation": "aitheros",
            "uprize": "uprizeos",
            "uprizeos": "uprizeos",
            "uprize os": "uprizeos",
            "uprise": "uprizeos",
            "enterprise": "uprizeos",
            "activity": "uprizeos",
            "spatial": "uprizeos",
            "fairies": "fairies",
            "fairiesos": "fairies",
            "fairies os": "fairies",
            "fairies.space": "fairies",
            "hpc": "fairies",
            "cluster": "fairies",
            "server": "fairies",
        }
        try:
            h = Path(self._tier_home_dir) if self._tier_home_dir is not None else Path.home()
            env_tf = (
                str(os.environ.get("AWSETTINGS_OS_TIER_FILE") or "").strip()
                if self._tier_home_dir is None
                else ""
            )
            tf = Path(env_tf).expanduser() if env_tf else (h / ".aither" / "os-tier.json")
            sources = (
                (3, "tier", tf),
                (2, "desktop", h / ".config" / "aither" / "desktop.json"),
                (1, "desktop", h / ".config" / "awnix" / "desktop.json"),
            )
            candidates: List[Tuple[int, int, str, Path]] = []
            for prio, kind, cand in sources:
                try:
                    if cand.is_file():
                        candidates.append((cand.stat().st_mtime_ns, prio, kind, cand))
                except OSError:
                    continue
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            for _mt_ns, _prio, kind, cand in candidates:
                try:
                    doc = json.loads(cand.read_text(encoding="utf-8", errors="replace"))
                    if not isinstance(doc, dict):
                        continue
                    if kind == "tier":
                        raw = doc.get("tier") or doc.get("os_tier") or doc.get("ui_shell")
                    else:
                        raw = doc.get("ui_shell") or doc.get("tier") or doc.get("ui_mode")
                    if raw:
                        key = re.sub(r"\s+", " ", str(raw).strip().lower())
                        tid = aliases.get(key, "aitheros")
                        return tier_defaults[tid]
                except (OSError, ValueError):
                    continue
        except Exception:
            pass
        return ("aither", 1.0)

    def speak(
        self,
        text: str,
        *,
        enabled: bool = True,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        exaggeration: Optional[float] = None,
    ) -> None:
        if not enabled:
            return
        clean = " ".join(str(text or "").split()).strip()[:340]
        if not clean:
            return
        self.stop_speaking()
        with self._lock:
            gen = self._tts_gen
            self._speaking = True
        tier_voice, tier_speed = self._resolve_tier_tts_profile()
        eff_voice = str(voice or tier_voice or "aither")
        eff_speed = max(0.5, min(2.0, float(speed if speed is not None else tier_speed)))

        def _worker() -> None:
            my_proc: Optional[subprocess.Popen] = None
            try:
                # 1) Try local warm TTS endpoint (:10004/v1/audio/speech -> pw-play)
                try:
                    tts_body: Dict[str, Any] = {
                        "model": "tts-1",
                        "voice": eff_voice,
                        "speed": eff_speed,
                        "input": clean,
                    }
                    if exaggeration is not None:
                        tts_body["exaggeration"] = float(exaggeration)
                    req = urllib.request.Request(
                        self.tts_url,
                        data=json.dumps(tts_body).encode("utf-8"),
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

    @staticmethod
    def _read_pipe_chunk(
        stream: Any,
        size: int,
        stop_event: threading.Event,
        *,
        timeout_s: float = 0.15,
    ) -> Optional[bytes]:
        """Read up to `size` bytes from `stream`, waking promptly when `stop_event` is set.

        Returns:
            bytes (>0) on data, b"" on EOF, or None when cancelled via `stop_event`.
        """
        if stop_event.is_set():
            return None
        fd: Optional[int] = None
        fileno_fn = getattr(stream, "fileno", None)
        if callable(fileno_fn):
            try:
                cand = fileno_fn()
                if isinstance(cand, int) and cand >= 0:
                    fd = cand
            except Exception:
                fd = None

        if fd is None:
            # Non-FD stream double (e.g. unit test _FakeStdout)
            try:
                data = stream.read(size)
            except Exception:
                return b""
            return None if stop_event.is_set() else data

        while not stop_event.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], timeout_s)
            except (OSError, ValueError):
                return b""
            if stop_event.is_set():
                return None
            if not ready:
                continue
            try:
                return os.read(fd, size)
            except OSError:
                return b""
        return None

    def diagnose_mic_availability(self) -> Tuple[bool, str]:
        """Fast non-blocking preflight check returning (available, plain_english_guidance)."""
        if not shutil.which("pw-record"):
            return (
                False,
                "Microphone unavailable — PipeWire audio capture (pw-record) isn't installed. Type your command below.",
            )
        return (True, "")

    def start_listening(
        self,
        *,
        on_level: Callable[[float], None],
        on_transcript: Callable[[str], None],
        on_done: Callable[[], None],
        on_partial_transcript: Optional[Callable[[str], None]] = None,
        on_barge_in: Optional[Callable[[], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        auto_stop_silence_s: float = 1.0,
        max_duration_s: float = 20.0,
        partial_interval_s: float = DEFAULT_PARTIAL_INTERVAL_S,
        partial_min_speech_s: float = DEFAULT_PARTIAL_MIN_SPEECH_S,
        partial_window_s: float = DEFAULT_PARTIAL_WINDOW_S,
        speech_rms_threshold: float = SPEECH_RMS_THRESHOLD,
        continuous: bool = False,
        stt_ws_url: Optional[str] = None,
        stream_frame_bytes: int = STREAM_FRAME_BYTES,
    ) -> bool:
        if self._listening:
            self.stop_listening(cancel=True)
            return False
        self.last_error = ""
        mic_ok, mic_msg = self.diagnose_mic_availability()
        if not mic_ok:
            self.last_error = mic_msg
            if on_error is not None:
                try:
                    on_error(mic_msg)
                except Exception:
                    pass
            on_done()
            return False

        # Preserve legacy behavior (silence TTS on mic click) when barge-in callbacks are not wired.
        if on_barge_in is None and not continuous:
            self.stop_speaking()
        with self._lock:
            self._stop_rec.clear()
            self._cancel_rec.clear()
            self._listen_gen += 1
            my_gen = self._listen_gen
            self._listening = True

        effective_partial_interval_s = (
            self.default_partial_interval_s
            if (partial_interval_s == DEFAULT_PARTIAL_INTERVAL_S and self.default_partial_interval_s != DEFAULT_PARTIAL_INTERVAL_S)
            else max(0.1, float(partial_interval_s))
        )
        target_ws_url = str(stt_ws_url).strip() if stt_ws_url is not None else self.stt_ws_url

        def _is_stale() -> bool:
            return self._stop_rec.is_set() or self._cancel_rec.is_set() or (self._listen_gen != my_gen)

        def _capture() -> None:
            pcm_chunks = bytearray()
            sample_rate = SAMPLE_RATE
            bytes_per_sec = sample_rate * 2
            chunk_bytes = CHUNK_BYTES  # 100ms of s16le mono for <100ms RMS barge-in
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

            ws_session: Optional[StreamingSTTSession] = None
            ws_active = False
            transport = "http"

            if target_ws_url:
                cand = StreamingSTTSession(
                    target_ws_url,
                    on_partial=on_partial_transcript,
                    dedup=partial_dedup,
                    dedup_lock=partial_lock,
                    frame_bytes=stream_frame_bytes,
                    connect_timeout_s=self.ws_connect_timeout_s,
                    ws_connector=self._ws_connector,
                )
                if cand.connect():
                    ws_session = cand
                    ws_active = True
                    transport = "ws"
                else:
                    transport = "ws->http-fallback"

            if on_partial_transcript is not None:
                def _partial_loop() -> None:
                    while not partial_stop.is_set() and not _is_stale():
                        partial_wakeup.wait(timeout=0.15)
                        partial_wakeup.clear()
                        if partial_stop.is_set() or _is_stale():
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
                        if partial_stop.is_set() or _is_stale():
                            continue
                        with partial_lock:
                            if partial_stop.is_set() or _is_stale():
                                continue
                            clean_txt = partial_dedup.accept(raw_txt)
                        if clean_txt and not _is_stale():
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
            last_lock_refresh = 0.0
            capture_err_msg = ""
            hit_max_duration = False

            def _emit_err(msg: str) -> None:
                clean_err = " ".join(str(msg or "").split()).strip()
                if not clean_err:
                    return
                self.last_error = clean_err
                if on_error is not None:
                    try:
                        on_error(clean_err)
                    except Exception:
                        pass

            try:
                if _is_stale():
                    return
                self._acquire_mic_floor_lock(ttl_s=max(12.0, float(max_duration_s) + 5.0))
                last_lock_refresh = time.monotonic()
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
                    if self._listen_gen != my_gen or self._stop_rec.is_set():
                        # Cancelled while Popen was starting
                        self._rec_proc = None
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        return
                    self._rec_proc = proc

                assert proc.stdout is not None
                while not self._stop_rec.is_set() and self._listen_gen == my_gen:
                    now_loop = time.monotonic()
                    if (now_loop - t0) >= max_duration_s:
                        hit_max_duration = True
                        break
                    if (now_loop - last_lock_refresh) >= 4.0:
                        self._acquire_mic_floor_lock(ttl_s=max(12.0, float(max_duration_s) + 5.0))
                        last_lock_refresh = now_loop
                    data = self._read_pipe_chunk(proc.stdout, chunk_bytes, self._stop_rec, timeout_s=0.08)
                    if not data:
                        break
                    chunk_start_byte = len(pcm_chunks)
                    pcm_chunks.extend(data)
                    chunk_s = len(data) / bytes_per_sec

                    # Stream 250ms PCM frames directly when WebSocket STT is active;
                    # drop seamlessly back to HTTP sliding-window partials on any WS error.
                    if ws_active and ws_session is not None:
                        if not ws_session.send_pcm(data) or ws_session.failed:
                            ws_active = False
                            transport = "ws->http-fallback"

                    rms = _pcm_rms(data)
                    level = min(1.0, rms * 8.5)
                    if not _is_stale():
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

                        # Non-blocking incremental sliding-window partial STT dispatch (HTTP engine)
                        if (
                            not ws_active
                            and on_partial_transcript is not None
                            and (speech_accum_s + 1e-6) >= partial_min_speech_s
                        ):
                            if (not partial_dispatched) or (
                                (since_last_partial_s + 1e-6) >= effective_partial_interval_s
                            ):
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
            except OSError:
                capture_err_msg = "Couldn't open microphone — check your audio input or PipeWire service."
            except Exception:
                capture_err_msg = "Microphone capture interrupted — check your input device or type below."
            finally:
                partial_stop.set()
                partial_wakeup.set()
                if partial_worker is not None and partial_worker.is_alive():
                    partial_worker.join(timeout=0.05)

                proc_rc: Optional[int] = None
                if proc is not None:
                    try:
                        proc_rc = proc.poll()
                    except Exception:
                        proc_rc = None

                with self._lock:
                    if proc is not None and self._rec_proc is proc:
                        self._rec_proc = None
                    if self._listen_gen == my_gen:
                        self._listening = False
                if proc and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.25)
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
                self._release_mic_floor_lock()

            # If user explicitly cancelled/stopped recording, skip Whisper transcription and ghost commands.
            cancelled = self._cancel_rec.is_set() or (self._listen_gen != my_gen)
            if cancelled:
                if ws_session is not None:
                    ws_session.close()
                try:
                    on_done()
                except Exception:
                    pass
                return

            if capture_err_msg:
                if ws_session is not None:
                    ws_session.close()
                _emit_err(capture_err_msg)
                try:
                    on_done()
                except Exception:
                    pass
                return

            if len(pcm_chunks) == 0 and proc_rc not in (None, 0):
                if ws_session is not None:
                    ws_session.close()
                _emit_err("Microphone unavailable — check audio input device or PipeWire permissions.")
                try:
                    on_done()
                except Exception:
                    pass
                return

            # Finalize transcript via WebSocket if active, else transparently fall back to HTTP Whisper
            final_txt = ""
            stt_failed = False
            if ws_active and ws_session is not None and not ws_session.failed:
                try:
                    final_txt = ws_session.finish()
                except Exception:
                    final_txt = ""
                    stt_failed = True
                if not final_txt and len(pcm_chunks) >= sample_rate * 2 * 0.35:
                    transport = "ws->http-fallback"
            elif ws_session is not None:
                ws_session.close()

            if not final_txt and not self._cancel_rec.is_set() and self._listen_gen == my_gen and len(pcm_chunks) >= sample_rate * 2 * 0.35:
                try:
                    wav_bytes = _pcm_to_wav(bytes(pcm_chunks), sample_rate)
                    final_txt = self.transcribe_wav(wav_bytes)
                    stt_failed = False
                except Exception:
                    final_txt = ""
                    stt_failed = True

            self.last_stt_transport = transport
            if final_txt and not self._cancel_rec.is_set() and self._listen_gen == my_gen:
                try:
                    on_transcript(final_txt)
                except Exception:
                    pass
            elif stt_failed and speech_detected and not self._cancel_rec.is_set() and self._listen_gen == my_gen:
                _emit_err("Voice transcription offline — local speech service isn't responding. Type your command instead.")
            elif (
                not continuous
                and not speech_detected
                and hit_max_duration
                and not self._cancel_rec.is_set()
                and self._listen_gen == my_gen
            ):
                _emit_err("No voice heard — check if your microphone is muted and try again.")
            try:
                on_done()
            except Exception:
                pass

        self._rec_thread = threading.Thread(target=_capture, name="awdive-mic", daemon=True)
        self._rec_thread.start()
        return True

    def stop_listening(self, *, cancel: bool = True) -> None:
        with self._lock:
            self._stop_rec.set()
            if cancel:
                self._cancel_rec.set()
            self._listen_gen += 1
            self._listening = False
            p = self._rec_proc
            self._rec_proc = None
        if p is not None:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=0.12)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
            if p.stdout is not None:
                try:
                    p.stdout.close()
                except Exception:
                    pass
        self._release_mic_floor_lock()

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
                    data = self._read_pipe_chunk(proc.stdout, CHUNK_BYTES, self._stop_watch, timeout_s=0.15)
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
