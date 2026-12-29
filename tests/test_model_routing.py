"""Unit tests for awdive Phase 2 model routing, schema v2 migration, 4-tier OS theme, and single-slot grounder dedup."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from awdive import agent_engine, config as awconfig


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, _n: int = -1) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_engine(cfg: dict) -> agent_engine.AwdiveEngine:
    base_cfg = {
        "mode": "drive",
        "speed_tier": "fastest",
        "cursor_speed": "instant",
        "voice_feedback": False,
        "local_first_ms": 1800,
    }
    base_cfg.update(cfg)
    with mock.patch.object(
        agent_engine,
        "probe_vision_backend",
        return_value=(base_cfg.get("vision_url", ""), base_cfg.get("vision_model", "")),
    ), mock.patch.object(
        agent_engine,
        "probe_grounder_backend",
        return_value=(base_cfg.get("grounder_url", ""), base_cfg.get("grounder_model", "")),
    ):
        eng = agent_engine.AwdiveEngine(cfg=base_cfg)
    eng.input = mock.MagicMock()
    return eng


class TestAwdiveConfigMigrationAndTiers(unittest.TestCase):
    def test_v1_to_v2_migration_clears_stale_4b_pin_and_clamps_local_first_ms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_file = Path(td) / "awdive.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
                        "vision_model": "aitherbits-4b-v3-omni",
                        "grounder_url": "http://127.0.0.1:10000/v1/chat/completions",
                        "grounder_model": "aitherbits-4b-v3-omni",
                        "local_first_ms": 8000,
                    }
                ),
                encoding="utf-8",
            )
            loaded = awconfig.load_config(path=cfg_file)
            self.assertEqual(loaded["schema"], awconfig.CONFIG_SCHEMA_VERSION)
            self.assertEqual(loaded["vision_model"], "")
            self.assertEqual(loaded["grounder_url"], "auto")
            self.assertEqual(loaded["grounder_model"], "")
            self.assertEqual(loaded["local_first_ms"], 1800)

            # Persisted v2 file preserves subsequent explicit user opt-in
            persisted = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(persisted["schema"], 2)
            persisted["vision_model"] = "aitherbits-4b-v3-omni"
            persisted["local_first_ms"] = 6000
            cfg_file.write_text(json.dumps(persisted), encoding="utf-8")
            loaded2 = awconfig.load_config(path=cfg_file)
            self.assertEqual(loaded2["vision_model"], "aitherbits-4b-v3-omni")
            self.assertEqual(loaded2["local_first_ms"], 6000)

    def test_load_os_theme_supports_all_four_tiers_and_both_desktop_json_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            aither_desk = home / ".config" / "aither" / "desktop.json"
            awnix_desk = home / ".config" / "awnix" / "desktop.json"
            awnix_desk.parent.mkdir(parents=True, exist_ok=True)
            awnix_desk.write_text(json.dumps({"ui_shell": "fairies"}), encoding="utf-8")
            missing_dg = home / ".config" / "awnix" / "theme" / "missing.json"

            with mock.patch.object(awconfig, "DESKTOP_CFG_PATH", aither_desk), mock.patch.object(
                awconfig, "LEGACY_DESKTOP_CFG_PATH", awnix_desk
            ):
                theme_fairies = awconfig.load_os_theme(
                    darkglass_path=missing_dg, desktop_path=aither_desk
                )
            self.assertEqual(theme_fairies["ui_shell"], "fairies")
            self.assertIn("FAIRIES", theme_fairies["brand_name"])

            # Canonical ~/.config/aither/desktop.json overrides legacy path when present
            aither_desk.parent.mkdir(parents=True, exist_ok=True)
            aither_desk.write_text(json.dumps({"ui_shell": "homeos"}), encoding="utf-8")
            with mock.patch.object(awconfig, "DESKTOP_CFG_PATH", aither_desk), mock.patch.object(
                awconfig, "LEGACY_DESKTOP_CFG_PATH", awnix_desk
            ):
                theme_hearth = awconfig.load_os_theme(
                    darkglass_path=missing_dg, desktop_path=aither_desk
                )
            self.assertEqual(theme_hearth["ui_shell"], "hearth")


class TestAwdiveOmniDiscoveryAndGrounderDedup(unittest.TestCase):
    def setUp(self) -> None:
        agent_engine._ENDPOINT_HEALTH_CACHE.clear()

    def test_probe_vision_backend_prefers_aithercore_14b_omni_on_local_port(self) -> None:
        def _fake_urlopen(url, timeout=2.0, context=None):
            if str(url).startswith("http://127.0.0.1:10000/v1/models"):
                return _FakeHTTPResponse(
                    {"data": [{"id": "aithercore-14b-omni"}, {"id": "aithercore-14b"}]}
                )
            raise OSError("offline")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            url, model = agent_engine.probe_vision_backend({})
        self.assertEqual(url, "http://127.0.0.1:10000/v1/chat/completions")
        self.assertEqual(model, "aithercore-14b-omni")

    def test_probe_grounder_backend_verifies_models_when_model_empty_or_flag_set(self) -> None:
        def _fake_urlopen(url, timeout=1.0, context=None):
            if str(url).endswith("/v1/models"):
                return _FakeHTTPResponse({"data": [{"id": "aithercore-14b-omni"}]})
            raise OSError("offline")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            g_url, g_model = agent_engine.probe_grounder_backend(
                {"grounder_url": "http://127.0.0.1:10000", "grounder_model": ""}
            )
            self.assertEqual(g_url, "http://127.0.0.1:10000/v1/chat/completions")
            self.assertEqual(g_model, "aithercore-14b-omni")

            g_url2, g_model2 = agent_engine.probe_grounder_backend(
                {
                    "grounder_url": "http://127.0.0.1:10000",
                    "grounder_model": "stale-missing-model",
                    "verify_grounder_models": True,
                }
            )
            self.assertEqual(g_url2, "http://127.0.0.1:10000/v1/chat/completions")
            self.assertEqual(g_model2, "aithercore-14b-omni")

    def test_single_slot_grounder_dedup_skips_same_endpoint_and_keeps_distinct_endpoint(self) -> None:
        eng = _make_engine(
            {
                "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
                "vision_model": "aithercore-14b-omni",
                "grounder_url": "http://127.0.0.1:10000/v1/chat/completions",
                "grounder_model": "aithercore-14b-omni",
            }
        )
        eng._vision_url = "http://127.0.0.1:10000/v1/chat/completions"
        eng._vision_model = "aithercore-14b-omni"

        # Same (url, model) -> redundant, skip duplicate click refinement
        self.assertFalse(eng._should_refine_click({"type": "click", "x": 500, "y": 500, "label": "Submit"}))

        # Distinct grounder port -> NOT redundant, refine normally
        eng.cfg["grounder_url"] = "http://127.0.0.1:19995/v1/chat/completions"
        eng.cfg["grounder_model"] = "aitherbits-4b-v3-omni"
        self.assertTrue(eng._should_refine_click({"type": "click", "x": 500, "y": 500, "label": "Submit"}))

    def test_resolve_vision_candidates_does_not_duplicate_discovered_local_10000(self) -> None:
        eng = _make_engine({"vision_url": "", "vision_model": ""})
        eng._vision_url = "http://127.0.0.1:10000/v1/chat/completions"
        eng._vision_model = "aithercore-14b-omni"
        cands = eng._resolve_vision_candidates()
        local_entries = [pair for pair in cands if "127.0.0.1:10000" in pair[0]]
        self.assertEqual(local_entries, [("http://127.0.0.1:10000/v1/chat/completions", "aithercore-14b-omni")])


if __name__ == "__main__":
    unittest.main()
