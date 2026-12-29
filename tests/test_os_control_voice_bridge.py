"""Tests for awdive Tier-0 OS Control grammar, 4-tier safety gate parity, and voice_io mic-floor lock."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from _pkg_isolation import ensure_worktree_pkg  # noqa: E402

ensure_worktree_pkg()

from awdive import instant_grammar, safety_gate, voice_io


def test_instant_grammar_matches_os_control_commands_and_preserves_existing() -> None:
    cases = [
        ("Hey Aither, turn volume down", "audio.volume.step", {"delta": -10}),
        ("set volume to 45%", "audio.volume.set", {"percent": 45}),
        ("mute audio", "audio.volume.mute", {"muted": True}),
        ("unmute audio", "audio.volume.mute", {"muted": False}),
        ("mute my mic", "audio.mic.mute", {"muted": True}),
        ("dim screen", "display.brightness.step", {"delta": -15}),
        ("set brightness to 70%", "display.brightness.set", {"percent": 70}),
        ("enable night light", "display.nightlight.set", {"enabled": True}),
        ("switch to HomeOS", "shell.switch", {"tier": "hearth"}),
        ("switch to FAIRIES", "shell.switch", {"tier": "fairies"}),
        ("switch to UprizeOS", "shell.switch", {"tier": "uprizeos"}),
        ("turn on calm mode", "power.calm.set", {"enabled": True}),
        ("enable do not disturb", "power.dnd.set", {"enabled": True}),
        ("turn off wifi", "net.wifi.set", {"enabled": False}),
        ("turn on bluetooth", "net.bluetooth.set", {"enabled": True}),
        ("enable local only mode", "privacy.local_only.set", {"enabled": True}),
        ("lock screen", "power.lock", {}),
        ("reboot system", "power.reboot", {}),
        ("restart awdive service", "service.restart", {"service": "awdive"}),
        ("stop awdive service", "service.stop", {"service": "awdive"}),
        ("undo last setting", "os.undo", {}),
    ]
    for phrase, exp_cid, exp_params in cases:
        m = instant_grammar.match_instant_command(phrase)
        assert m is not None, f"Expected match for {phrase!r}"
        assert len(m.actions) == 1
        act = m.actions[0]
        assert act["type"] == "os_control"
        assert act["control_id"] == exp_cid
        assert act["params"] == exp_params

    # Existing awdive instant grammar commands remain untouched (including app Ctrl+Z undo!)
    m_undo_app = instant_grammar.match_instant_command("undo")
    assert m_undo_app is not None and m_undo_app.actions[0]["type"] == "key"
    m_scroll = instant_grammar.match_instant_command("scroll down 5")
    assert m_scroll is not None and m_scroll.actions[0]["type"] == "scroll"
    m_open = instant_grammar.match_instant_command("open firefox")
    assert m_open is not None and m_open.actions[0]["type"] == "open_app"

    # Multi-clause prose stays None for LLM
    assert instant_grammar.match_instant_command("explain why the volume dropped because of bluetooth") is None


def test_safety_gate_os_control_four_tier_parity() -> None:
    # Low-risk control allowed across all 4 tiers
    for tier in ("hearth", "aitheros", "uprizeos", "fairies"):
        v = safety_gate.evaluate_action(
            {"type": "os_control", "control_id": "audio.volume.set", "params": {"percent": 50}},
            os_tier=tier,
        )
        assert v.decision == "allow"

    # HomeOS (hearth) denies blocked scopes even with confirmations_enabled=False
    for blocked_act in (
        {"type": "os_control", "control_id": "service.stop", "params": {"service": "awdive"}},
        {"type": "os_control", "control_id": "net.firewall.set", "params": {"enabled": False}},
        {"type": "os_control", "control_id": "account.tenant.switch", "params": {"tenant": "acme"}},
        {"type": "os_control", "control_id": "power.gpu_posture.set", "params": {"posture": "heavy-moe"}},
    ):
        v = safety_gate.evaluate_action(blocked_act, os_tier="hearth", confirmations_enabled=False)
        assert v.decision == "deny" and v.rule == "os_control_tier_denied"

    # HomeOS & UprizeOS confirm medium-risk (`power.lock`); AitherOS & FAIRIES allow it directly
    for tier, exp in (("hearth", "confirm"), ("uprizeos", "confirm"), ("aitheros", "allow"), ("fairies", "allow")):
        v = safety_gate.evaluate_action({"type": "os_control", "control_id": "power.lock", "params": {}}, os_tier=tier)
        assert v.decision == exp, f"tier={tier}: got {v}"

    # UprizeOS denies firewall disable even with confirmations disabled
    v_fw = safety_gate.evaluate_action(
        {"type": "os_control", "control_id": "net.firewall.set", "params": {"enabled": False}},
        os_tier="uprizeos",
        confirmations_enabled=False,
    )
    assert v_fw.decision == "deny"

    # High-risk actions (`power.reboot`, `net.wifi.set(False)`) require confirm on AitherOS & FAIRIES
    for act in (
        {"type": "os_control", "control_id": "power.reboot", "params": {}},
        {"type": "os_control", "control_id": "net.wifi.set", "params": {"enabled": False}},
    ):
        for tier in ("aitheros", "fairies"):
            v = safety_gate.evaluate_action(act, os_tier=tier, confirmations_enabled=True)
            assert v.decision == "confirm" and v.rule == "os_control_risk_confirm"


def test_voice_io_mic_floor_lock_and_tier_tts_profile(tmp_path: Path) -> None:
    rt = tmp_path / "rt"
    home = tmp_path / "home"
    rt.mkdir()
    (home / ".config" / "awnix").mkdir(parents=True)
    (home / ".config" / "awnix" / "desktop.json").write_text(
        json.dumps({"ui_shell": "fairies"}), encoding="utf-8"
    )

    vio = voice_io.VoiceIO("http://127.0.0.1:1/stt", "http://127.0.0.1:1/tts")
    vio._mic_rt_dir = rt
    vio._tier_home_dir = home

    # Mic floor lock acquire & release
    vio._acquire_mic_floor_lock(ttl_s=15.0)
    lock_p = rt / "awnix-voice-mic-owner.json"
    ts_p = rt / "awnix-voice-room-active.ts"
    assert lock_p.is_file() and ts_p.is_file()
    doc = json.loads(lock_p.read_text(encoding="utf-8"))
    assert doc["owner"] == "awdive" and doc["pid"] == os.getpid()
    assert (lock_p.stat().st_mode & 0o777) == 0o600
    vio._release_mic_floor_lock()
    assert not lock_p.exists() and not ts_p.exists()

    # Tier TTS profile resolution across all 4 tiers
    expected = {
        "hearth": ("chatterbox:hearth", 0.96),
        "aitheros": ("chatterbox:aither", 1.08),
        "uprizeos": ("chatterbox:vera", 1.02),
        "fairies": ("chatterbox:lyra", 1.04),
    }
    for tid, (exp_v, exp_s) in expected.items():
        (home / ".config" / "awnix" / "desktop.json").write_text(
            json.dumps({"ui_shell": tid}), encoding="utf-8"
        )
        assert vio._resolve_tier_tts_profile() == (exp_v, exp_s)

    # Verify speak() sends resolved tier voice & speed to TTS endpoint
    seen_payloads: List[Dict[str, Any]] = []
    done_ev = threading.Event()

    class _FakeResp:
        def __enter__(self) -> "_FakeResp":
            return self
        def __exit__(self, *args: Any) -> None:
            return None
        def read(self) -> bytes:
            return b""

    def _fake_urlopen(req: Any, timeout: float = 8.0) -> _FakeResp:
        seen_payloads.append(json.loads(req.data.decode("utf-8")))
        done_ev.set()
        return _FakeResp()

    with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen), mock.patch("shutil.which", return_value=None):
        vio.speak("Cluster telemetry nominal.")
        assert done_ev.wait(timeout=2.0)
    assert seen_payloads[0]["voice"] == "chatterbox:lyra"
    assert seen_payloads[0]["speed"] == pytest.approx(1.04)
