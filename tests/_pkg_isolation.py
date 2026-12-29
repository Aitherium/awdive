"""Package isolation helper for awdive tests: ensures worktree package wins over ~/.local/lib."""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCAL_LIB = (Path.home() / ".local" / "lib").resolve()


def ensure_worktree_pkg(required_rel: str = "awdive/__init__.py") -> Path:
    """Move worktree root (when present) to sys.path[0] and evict stale awdive.* modules."""
    preferred = REPO_ROOT if (REPO_ROOT / required_rel).is_file() else LOCAL_LIB
    pref_str = str(preferred)
    while pref_str in sys.path:
        sys.path.remove(pref_str)
    sys.path.insert(0, pref_str)
    pref_resolved = preferred.resolve()
    for mod_name in list(sys.modules):
        if mod_name == "awdive" or mod_name.startswith("awdive."):
            mod = sys.modules.get(mod_name)
            mod_file = getattr(mod, "__file__", None) or ""
            try:
                is_pref = bool(mod_file) and Path(mod_file).resolve().is_relative_to(pref_resolved)
            except Exception:
                is_pref = False
            if not is_pref:
                sys.modules.pop(mod_name, None)
    return preferred


def preferred_bin_path() -> Path:
    """Return worktree bin/awdive when present, else ~/.local/bin/awdive."""
    wt_bin = REPO_ROOT / "bin" / "awdive"
    if wt_bin.is_file():
        return wt_bin
    return Path.home() / ".local" / "bin" / "awdive"
