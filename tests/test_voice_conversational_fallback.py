"""Tests for awdive voice transcript conversational fallback vs GUI computer-use routing."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from _pkg_isolation import ensure_worktree_pkg  # noqa: E402

ensure_worktree_pkg()

from awdive import daemon as daemon_mod  # noqa: E402
from tests.test_hud_click_audit import _make_headless_daemon  # noqa: E402


@pytest.mark.parametrize(
    "utterance",
    [
        "Click the search bar",
        "Can you click the submit button?",
        "Double click on settings",
        "Right click the icon",
        "Type hello world",
        "Scroll down",
        "Please scroll up 5",
        "Open Firefox",
        "Open the settings menu",
        "Navigate to github.com",
        "Press enter",
        "Drag the file to the folder",
        "Drive my screen to open YouTube",
        "Guide me to audio settings",
        "Highlight the login button",
        "Hey Aither, use awdive to click play",
        "Switch to terminal",
        "Close this window",
    ],
)
def test_gui_computer_use_classifier_identifies_screen_actions(utterance: str) -> None:
    assert daemon_mod.is_gui_computer_use_request(utterance) is True


@pytest.mark.parametrize(
    "utterance",
    [
        "What's my GPU temperature?",
        "What window is open on my screen right now?",
        "Ask Demiurge to check the cluster status",
        "Check my calendar for tomorrow",
        "Explain how TinyASR works",
        "Summarize the latest pull request",
        "Tell me a joke",
        "Hey Aither, what's the weather like?",
        "How do I click and drag in Blender?",
        "Tell me how to open settings",
        "Ask Demiurge to click the deploy button",
        "Good morning Aither",
        "What is 2 plus 2?",
        "List my reminders",
    ],
)
def test_gui_computer_use_classifier_routes_questions_to_conversational_chat(utterance: str) -> None:
    assert daemon_mod.is_gui_computer_use_request(utterance) is False


def test_on_voice_transcript_routes_conversational_question_to_aitherd_and_speaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tok_file = tmp_path / "daemon-token"
    tok_file.write_text("test-local-token-xyz\n", encoding="utf-8")
    monkeypatch.setenv("AITHER_DAEMON_TOKEN_PATH", str(tok_file))
    monkeypatch.delenv("AITHER_DAEMON_TOKEN", raising=False)

    d = _make_headless_daemon(tmp_path)
    d._mic_session_gen = 3
    d.cfg["voice_feedback"] = True

    seen_reqs: List[Dict[str, Any]] = []
    spoken: List[str] = []
    d.voice.speak = lambda txt, **kw: spoken.append(txt)  # type: ignore[method-assign]

    class _FakeResp:
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(
                {
                    "response": "Your RTX 5070 GPU temperature is 42 degrees Celsius.",
                    "model": "aithercore-14b-omni",
                    "tool_calls": ["shell_exec"],
                }
            ).encode("utf-8")

    def _fake_urlopen(req: Any, timeout: float = 0.0) -> _FakeResp:
        seen_reqs.append(
            {
                "url": req.full_url,
                "token": req.get_header("X-aither-local-token"),
                "timeout": timeout,
                "body": json.loads(req.data.decode("utf-8")),
            }
        )
        return _FakeResp()

    with mock.patch.object(daemon_mod.urllib.request, "urlopen", side_effect=_fake_urlopen):
        d._on_voice_transcript("What's my GPU temperature?", gen=3)
        th = getattr(d, "_voice_chat_thread", None)
        assert th is not None
        th.join(timeout=3.0)

    # Non-GUI question MUST NOT launch awdive VLM GUI task
    d.engine.start_task.assert_not_called()
    assert len(seen_reqs) == 1
    assert seen_reqs[0]["url"] == "http://127.0.0.1:10001/chat"
    assert seen_reqs[0]["token"] == "test-local-token-xyz"
    assert seen_reqs[0]["timeout"] >= 60.0
    assert "[Voice mode on HomeOS — reply in 1-3 concise spoken sentences.]" in seen_reqs[0]["body"]["message"]
    assert "What's my GPU temperature?" in seen_reqs[0]["body"]["message"]
    assert spoken == ["Your RTX 5070 GPU temperature is 42 degrees Celsius."]
    assert "42 degrees Celsius" in d.hud._status_lbl.get_text()


def test_on_voice_transcript_keeps_gui_requests_on_engine_start_task(tmp_path: Path) -> None:
    d = _make_headless_daemon(tmp_path)
    d._mic_session_gen = 7
    d._on_voice_transcript("Click the search bar", gen=7)
    d.engine.start_task.assert_called_once_with("Click the search bar")


def test_dispatch_command_voice_transcript_handles_conversational_and_gui_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tok_file = tmp_path / "daemon-token"
    tok_file.write_text("tok-abc", encoding="utf-8")
    monkeypatch.setenv("AITHER_DAEMON_TOKEN_PATH", str(tok_file))
    monkeypatch.delenv("AITHER_DAEMON_TOKEN", raising=False)

    d = _make_headless_daemon(tmp_path)

    # 1. GUI dry-run routes to gui_drive without launching engine
    r_gui = d.dispatch_command({"action": "voice_transcript", "text": "Open Firefox", "dry_run": True})
    assert r_gui["ok"] is True
    assert r_gui["route"] == "gui_drive"
    d.engine.start_task.assert_not_called()

    # 2. Conversational sync route queries :10001/chat and returns crisp reply
    class _FakeResp:
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"response": "Two plus two is four.", "model": "test"}).encode("utf-8")

    with mock.patch.object(daemon_mod.urllib.request, "urlopen", return_value=_FakeResp()):
        r_chat = d.dispatch_command({"action": "voice_transcript", "text": "What is 2 plus 2?", "sync": True, "speak": False})
    assert r_chat["ok"] is True
    assert r_chat["route"] == "conversational"
    assert r_chat["reply"] == "Two plus two is four."
    d.engine.start_task.assert_not_called()
