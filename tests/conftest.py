"""Pytest session configuration ensuring worktree awdive package isolation."""
from __future__ import annotations

import sys
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from _pkg_isolation import REPO_ROOT, ensure_worktree_pkg  # noqa: E402

ensure_worktree_pkg()
if (REPO_ROOT / "awdive" / "__init__.py").is_file():
    import awdive  # noqa: E402

    assert Path(awdive.__file__).resolve().is_relative_to(REPO_ROOT.resolve()), (
        f"Expected worktree awdive under {REPO_ROOT}, got {awdive.__file__}"
    )
