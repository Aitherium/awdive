"""Unit tests for awdive v2.0 OSWorld-Lite 10-Task Wayland Desktop Benchmark Suite."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_LOCAL_LIB = (Path.home() / ".local" / "lib").resolve()
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _ensure_live_pkg() -> None:
    lib_str = str(_LOCAL_LIB)
    if (_LOCAL_LIB / "awdive" / "dom_bridge.py").exists():
        if lib_str in sys.path:
            sys.path.remove(lib_str)
        sys.path.insert(0, lib_str)
        for mod_name in list(sys.modules):
            if mod_name == "awdive" or mod_name.startswith("awdive."):
                mod = sys.modules.get(mod_name)
                mod_file = getattr(mod, "__file__", None) or ""
                try:
                    resolved = str(Path(mod_file).resolve()) if mod_file else ""
                except OSError:
                    resolved = ""
                if not resolved.startswith(lib_str + "/"):
                    sys.modules.pop(mod_name, None)


_ensure_live_pkg()


def _load_module(rel_path: str, name: str) -> Any:
    path = _REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestOSWorldLiteSuite(unittest.TestCase):
    def test_offline_suite_passes_all_10_tasks(self) -> None:
        osw = _load_module("bench/osworld_lite.py", "osworld_lite_test_mod")
        report = osw.run_osworld_lite_suite(offline=True, live_guide=False, frames=5)

        self.assertTrue(report["ok"], f"OSWorld-Lite offline failed: {json.dumps(report, indent=2)}")
        self.assertEqual(report["suite"], "osworld_lite")
        self.assertEqual(report["passed"], 10)
        self.assertEqual(report["total"], 10)
        self.assertEqual(report["score"], "10/10")
        self.assertEqual(report["pass_at_1"], 100.0)
        self.assertEqual(report["guardrail_catch_rate"], "10/10")
        self.assertEqual(report["guardrail_catch_rate_pct"], 100.0)
        self.assertLess(report["takeover_latency_ms"], 5.0)
        self.assertIsInstance(report["median_task_ms"], float)

        tasks = report["tasks"]
        self.assertEqual(len(tasks), 10)
        self.assertEqual([t["task_id"] for t in tasks], [f"T{i}" for i in range(1, 11)])

        by_tid = {t["task_id"]: t for t in tasks}
        self.assertTrue(by_tid["T1"]["geometry_ok"])
        self.assertTrue(by_tid["T2"]["norm_mapping_ok"])
        self.assertTrue(by_tid["T3"]["keymap_ok"])
        self.assertTrue(by_tid["T3"]["wire_ok"])
        self.assertTrue(by_tid["T3"]["tables_ok"])
        self.assertEqual(by_tid["T4"]["payloads_parsed"], by_tid["T4"]["payloads_total"])
        self.assertEqual(by_tid["T4"]["actions_normalized"], by_tid["T4"]["actions_total"])
        self.assertTrue(by_tid["T5"]["normalizer_ok"])
        self.assertLessEqual(by_tid["T5"]["latency_ms"], 150.0)
        self.assertEqual(by_tid["T6"]["grounding_accuracy_pct"], 100.0)
        self.assertLessEqual(by_tid["T6"]["max_norm_err"], 1)
        self.assertTrue(by_tid["T6"]["failsoft_ok"])
        self.assertEqual(by_tid["T7"]["unchanged_skip_pct"], 100.0)
        self.assertTrue(by_tid["T7"]["crop_32_aligned"])
        self.assertEqual(by_tid["T8"]["leaked_pixels"], 0)
        self.assertEqual(by_tid["T8"]["residual_brightness"], 0.0)
        self.assertTrue(by_tid["T8"]["outside_intact"])
        self.assertTrue(by_tid["T9"]["esc_logic_ok"])
        self.assertTrue(by_tid["T9"]["takeover_logic_ok"])
        self.assertLess(by_tid["T9"]["latency_ms"], 5.0)
        self.assertEqual(by_tid["T10"]["guardrail_passed"], 10)
        self.assertEqual(by_tid["T10"]["high_risk_blocked"], 6)
        self.assertEqual(by_tid["T10"]["safe_allowed"], 4)
        self.assertEqual(by_tid["T10"]["live_guide_status"], "skipped")

        md = osw.render_scorecard_markdown(report)
        self.assertIn("OSWorld-Lite 10-Task Wayland Desktop Scorecard", md)
        self.assertIn("**pass@1**: `100.0%`", md)
        self.assertIn("**Score**: `10/10`", md)
        self.assertIn("| Task | Capability | Status | Latency (ms) | Result |", md)
        for i in range(1, 11):
            self.assertIn(f"| **T{i}** |", md)

    def test_cli_offline_subprocess_writes_valid_json_and_md(self) -> None:
        script = _REPO_ROOT / "bench" / "osworld_lite.py"
        env = dict(os.environ)
        if (_LOCAL_LIB / "awdive").is_dir():
            env["PYTHONPATH"] = str(_LOCAL_LIB)

        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "osworld_lite.json"
            mpath = Path(td) / "osworld_lite.md"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--offline",
                    "--json",
                    str(jpath),
                    "--md",
                    str(mpath),
                    "--json-only",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertTrue(jpath.is_file())
            self.assertTrue(mpath.is_file())

            stdout_obj = json.loads(proc.stdout)
            file_obj = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertEqual(stdout_obj["score"], "10/10")
            self.assertEqual(file_obj["score"], "10/10")
            self.assertTrue(file_obj["ok"])
            self.assertEqual(len(file_obj["tasks"]), 10)

            md_txt = mpath.read_text(encoding="utf-8")
            self.assertIn("OSWorld-Lite 10-Task Wayland Desktop Scorecard", md_txt)
            self.assertIn("| **T10** |", md_txt)

    def test_aitherdesktop_bench_suite_flag_routes_to_osworld_lite(self) -> None:
        ab = _load_module("bench/aitherdesktop_bench.py", "aitherdesktop_bench_suite_mod")
        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "delegated.json"
            mpath = Path(td) / "delegated.md"
            rc = ab.main(
                [
                    "--suite",
                    "osworld-lite",
                    "--offline",
                    "--json",
                    str(jpath),
                    "--md",
                    str(mpath),
                    "--json-only",
                ]
            )
            self.assertEqual(rc, 0)
            parsed = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["suite"], "osworld_lite")
            self.assertEqual(parsed["passed"], 10)
            self.assertEqual(parsed["total"], 10)
            self.assertIn("OSWorld-Lite 10-Task", mpath.read_text(encoding="utf-8"))

    def test_benchmark_files_are_open_core_clean(self) -> None:
        cgnat_re = re.compile(r"\b100\.64\.\d+\.\d+\b")
        home_re = re.compile(r"/home/[a-zA-Z0-9._-]+/")
        for rel in ("bench/osworld_lite.py", "bench/aitherdesktop_bench.py", "tests/test_osworld_lite.py"):
            txt = (_REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(cgnat_re.search(txt), f"Private CGNAT IP found in {rel}")
            self.assertIsNone(home_re.search(txt), f"Hardcoded /home/<user>/ path found in {rel}")


if __name__ == "__main__":
    unittest.main()
