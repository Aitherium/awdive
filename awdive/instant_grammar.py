"""Zero-LLM instant command grammar for awdive (<1 ms local dispatch).

Design inspired by walidboulanouar/freefall (`src/freefall/instant.py`),
licensed under the MIT License (Copyright (c) Walid Boulanouar).
Adapted cleanly for awdive's zero-dependency Python/Linux/Wayland stack.

Matched commands return an `InstantMatch` containing canonical awdive action
dicts that still pass through `safety_gate.evaluate_action` before execution.
Any tasky or multi-clause phrasing returns `None` so it routes to the LLM
vision-action planner.
"""
from __future__ import annotations

import math
import re
import shutil
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

REPEAT_WINDOW_S: float = 15.0
DEFAULT_SCROLL_NOTCHES: float = 3.0
LITTLE_SCROLL_NOTCHES: float = 1.0
LOT_SCROLL_NOTCHES: float = 8.0
PAGE_SCROLL_NOTCHES: float = 8.0
HALF_PAGE_NOTCHES: float = 4.0
MAX_SCROLL_NOTCHES: int = 30
MAX_SCROLL_PAGES: int = 10
MAX_TYPE_CHARS: int = 2000
MAX_OPEN_CHARS: int = 60

# Words/punctuation indicating a multi-clause or goal-oriented task for the LLM.
# Allows `http://` / `https://` URLs without tripping on the scheme colon.
_TASKY = re.compile(
    r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b"
    r"|[,;!?]|:(?!//)",
    re.I,
)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
_OPEN_NAME = re.compile(r"^[\w .'+~/-]+$")
_POLITE = re.compile(
    r"^(?:please\s+|(?:hey|hi|ok(?:ay)?|yo)\s+(?:awdive|aither|aether)[,\s]+|awdive[,\s]+|can\s+you\s+|could\s+you\s+|would\s+you\s+|just\s+)+",
    re.I,
)
_PLEASE_SUFFIX = re.compile(r"\splease[.!]*$", re.I)

_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?"
    r"|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    re.I,
)
_NUM_WORDS: Dict[str, int] = {
    "a": 1,
    "one": 1,
    "1": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_PAGE_SCROLL = re.compile(
    r"^(?:scroll|go|move)\s+(up|down)\s+(?:by\s+)?"
    r"(?:(half)\s+(?:a\s+|of\s+a\s+)?|(a|one|two|three|four|five|six|seven|eight|nine|ten|\d{1,2})\s+(?:full\s+|whole\s+|entire\s+)?)"
    r"(?:page|screen)s?$",
    re.I,
)
_PAGE_KEY = re.compile(r"^page\s+(up|down)$", re.I)
_ANOTHER_PAGE = re.compile(
    r"^(?:another|one\s+more|next)\s+(?:full\s+)?(?:page|screen)$|^another(?:\s+one)?$",
    re.I,
)
_REPEAT = re.compile(
    r"^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)"
    r"|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    re.I,
)
_TAB = re.compile(
    r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$",
    re.I,
)
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
_CLICK = re.compile(
    r"^(?:(double|right)[\s-]+)?click(?:\s+(?:here|there|it|that))?$",
    re.I,
)

# Exact-phrasing shortcut table. Longer phrases ("find Foo on this page",
# "go back to inbox") do not match and fall through to the LLM planner.
_SHORTCUT_PHRASES: Dict[str, str] = {
    "find": (
        r"find|find\s+(?:on|in)\s+(?:this\s+|the\s+)?page"
        r"|(?:open|show)\s+(?:the\s+)?find(?:\s+bar)?"
        r"|search\s+(?:on\s+)?(?:this|the)\s+page"
    ),
    "back": r"(?:go\s+)?back|go\s+back\s+a\s+page",
    "forward": r"go\s+forward",  # bare "forward" could refer to forwarding an email
    "reload": r"(?:reload|refresh)(?:\s+(?:the|this)\s+page)?",
    "new_tab": r"(?:open\s+)?(?:a\s+)?new\s+tab",
    "undo": r"undo(?:\s+(?:that|it|this))?",
    "redo": r"redo(?:\s+(?:that|it|this))?",
}
_SHORTCUT = re.compile(
    "^(?:" + "|".join(f"(?P<{name}>{rx})" for name, rx in _SHORTCUT_PHRASES.items()) + ")$",
    re.I,
)

# Browser-only shortcuts: outside a browser (e.g., an IDE or terminal),
# Ctrl+r / Alt+Left / Ctrl+t / Ctrl+f can trigger destructive or unintended
# commands (Run, outdent, etc.). Undo and redo are global.
BROWSER_ONLY = frozenset({"find", "back", "forward", "reload", "new_tab"})

_LINUX_SHORTCUT_COMBOS: Dict[str, str] = {
    "find": "Ctrl+f",
    "back": "Alt+Left",
    "forward": "Alt+Right",
    "reload": "Ctrl+r",
    "new_tab": "Ctrl+t",
    "undo": "Ctrl+z",
    "redo": "Ctrl+Shift+z",
}

# Known browser classes / app names (lowercased, stripped of .exe / .desktop / reverse-DNS prefix).
_BROWSER_NAMES = frozenset(
    {
        "chrome",
        "chromium",
        "chromium-browser",
        "google-chrome",
        "google-chrome-stable",
        "google-chrome-beta",
        "google-chrome-unstable",
        "firefox",
        "firefox-esr",
        "firefox-nightly",
        "firefoxdeveloperedition",
        "msedge",
        "edge",
        "microsoft-edge",
        "arc",
        "orion",
        "zen",
        "zen-browser",
        "zen browser",
        "duckduckgo",
        "librewolf",
        "waterfox",
        "floorp",
        "vivaldi",
        "vivaldi-stable",
        "brave",
        "brave-browser",
        "opera",
        "safari",
        "sigmaos",
        "dia",
        "comet",
        "thorium",
        "thorium-browser",
        "yandex",
        "whale",
        "naver whale",
        "epiphany",
        "gnome-web",
        "gnome web",
        "konqueror",
        "qutebrowser",
        "midori",
        "falkon",
        "ladybird",
        "helium",
        "tor-browser",
        "mullvad-browser",
        "awnix-browser",
    }
)
_BROWSER_FAMILY = re.compile(
    r"^(?:google[\s-]+chrome|chromium|microsoft[\s-]+edge|mozilla[\s-]+firefox|firefox|"
    r"safari|brave(?:[\s-]+browser)?|opera|vivaldi|zen(?:[\s-]+browser)?|awnix[\s-]+browser)"
    r"(?:[\s-].*)?$"
)
_REVERSE_DNS_PREFIX = re.compile(
    r"^(?:org\.mozilla\.|com\.google\.|com\.brave\.|org\.chromium\.|org\.gnome\.|app\.zen_browser\.)"
)

# Canonical Linux key formatting for `press <chord>`.
_MODIFIER_CANON: Dict[str, str] = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "ctl": "Ctrl",
    "alt": "Alt",
    "option": "Alt",
    "opt": "Alt",
    "shift": "Shift",
    "super": "Super",
    "meta": "Super",
    "win": "Super",
    "cmd": "Super",
    "command": "Super",
}

_NAMED_KEY_CANON: Dict[str, str] = {
    "return": "Return",
    "enter": "Return",
    "ret": "Return",
    "escape": "Escape",
    "esc": "Escape",
    "tab": "Tab",
    "space": "Space",
    "spacebar": "Space",
    "backspace": "Backspace",
    "bksp": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "forwarddelete": "Delete",
    "insert": "Insert",
    "ins": "Insert",
    "home": "Home",
    "end": "End",
    "up": "Up",
    "arrowup": "Up",
    "down": "Down",
    "arrowdown": "Down",
    "left": "Left",
    "arrowleft": "Left",
    "right": "Right",
    "arrowright": "Right",
    "pageup": "PageUp",
    "page_up": "PageUp",
    "pgup": "PageUp",
    "pagedown": "PageDown",
    "page_down": "PageDown",
    "pgdn": "PageDown",
    "capslock": "CapsLock",
    "minus": "-",
    "equal": "=",
    "equals": "=",
    "plus": "+",
    "comma": ",",
    "period": ".",
    "slash": "/",
    "backslash": "\\",
    "semicolon": ";",
    "apostrophe": "'",
    "quote": "'",
    "grave": "`",
    "backtick": "`",
    "bracketleft": "[",
    "bracketright": "]",
    **{f"f{i}": f"F{i}" for i in range(1, 13)},
}

_SINGLE_CHAR_KEYS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-=+[];',./\\`")

_MULTIWORD_KEYS = re.compile(
    r"\b(page\s+up|page\s+down|arrow\s+up|arrow\s+down|arrow\s+left|arrow\s+right|caps\s+lock)\b",
    re.I,
)

_GENERIC_OPEN_NOUNS = frozenset(
    {"tab", "window", "it", "this", "that", "up", "a new tab", "new tab"}
)

# Friendly everyday app names resolved to real installed Linux commands so
# phrases like "open files", "open terminal", or "open browser" always work.
FRIENDLY_APP_CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "files": ("awnix-strata-files", "thunar", "nautilus", "dolphin", "nemo", "pcmanfm"),
    "file manager": ("awnix-strata-files", "thunar", "nautilus", "dolphin", "nemo", "pcmanfm"),
    "file explorer": ("awnix-strata-files", "thunar", "nautilus", "dolphin", "nemo", "pcmanfm"),
    "explorer": ("awnix-strata-files", "thunar", "nautilus", "dolphin", "nemo", "pcmanfm"),
    "terminal": ("foot", "kitty", "alacritty", "ghostty", "wezterm", "gnome-terminal", "konsole", "xterm"),
    "console": ("foot", "kitty", "alacritty", "ghostty", "wezterm", "gnome-terminal", "konsole", "xterm"),
    "browser": ("awnix-browser", "chromium", "firefox", "google-chrome", "brave-browser", "zen-browser"),
    "web browser": ("awnix-browser", "chromium", "firefox", "google-chrome", "brave-browser", "zen-browser"),
    "calculator": ("gnome-calculator", "qalculate-gtk", "kcalc", "galculator"),
    "calc": ("gnome-calculator", "qalculate-gtk", "kcalc", "galculator"),
    "settings": ("awnix-settings", "gnome-control-center", "systemsettings"),
    "system settings": ("awnix-settings", "gnome-control-center", "systemsettings"),
    "preferences": ("awnix-settings", "gnome-control-center", "systemsettings"),
    "editor": ("code", "zed", "gnome-text-editor", "mousepad", "kate"),
    "text editor": ("gnome-text-editor", "mousepad", "kate", "code", "zed"),
}

_FRIENDLY_FOLDER_COMMANDS: Dict[str, str] = {
    "home folder": "xdg-open ~",
    "downloads": "xdg-open ~/Downloads",
    "documents": "xdg-open ~/Documents",
    "pictures": "xdg-open ~/Pictures",
    "desktop": "xdg-open ~/Desktop",
}

_FRIENDLY_SETTINGS_TABS: Dict[str, str] = {
    "wifi settings": "wifi",
    "wi-fi settings": "wifi",
    "network settings": "wifi",
    "bluetooth settings": "bluetooth",
    "audio settings": "audio",
    "sound settings": "audio",
    "display settings": "display",
    "screen settings": "display",
}

_ORDINAL_WORDS: Dict[str, int] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
}


def resolve_friendly_app_command(name: str) -> Optional[str]:
    """Resolve an everyday app noun (e.g. 'files', 'terminal') to an installed launcher."""
    low = " ".join((name or "").strip().lower().split())
    if low in _FRIENDLY_FOLDER_COMMANDS:
        return _FRIENDLY_FOLDER_COMMANDS[low]
    candidates = FRIENDLY_APP_CANDIDATES.get(low)
    if not candidates:
        return None
    for cand in candidates:
        if shutil.which(cand):
            return cand
    if low in ("files", "file manager", "file explorer", "explorer"):
        return "xdg-open ~"
    return candidates[0]


@dataclass(frozen=True)
class InstantMatch:
    """Result of a zero-LLM instant grammar match."""

    actions: List[Dict[str, Any]]
    summary: str
    is_scroll: bool = False
    scroll_dy: float = 0.0


def is_browser(active_app: Optional[str]) -> bool:
    """Return True when `active_app` identifies a known web browser."""
    if not isinstance(active_app, str):
        return False
    name = active_app.strip().lower()
    if not name:
        return False
    name = re.sub(r"\.(?:exe|desktop)$", "", name).strip()
    name = _REVERSE_DNS_PREFIX.sub("", name).strip()
    return name in _BROWSER_NAMES or bool(_BROWSER_FAMILY.match(name))


def _unquote(s: str) -> Optional[str]:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"', "“"):
        return s[1:-1]
    if len(s) >= 2 and s[0] == "“" and s[-1] == "”":
        return s[1:-1]
    if len(s) >= 2 and s[0] == "‘" and s[-1] == "’":
        return s[1:-1]
    return None


def _normalize_key_token(token: str) -> Optional[str]:
    low = token.strip().lower()
    if not low:
        return None
    if low in _MODIFIER_CANON:
        return _MODIFIER_CANON[low]
    if low in _NAMED_KEY_CANON:
        return _NAMED_KEY_CANON[low]
    if len(low) == 1 and low in _SINGLE_CHAR_KEYS:
        return low
    return None


def _parse_press_chord(rest: str) -> Optional[str]:
    chord = re.sub(r"^the\s+", "", rest.strip(), flags=re.I)
    chord = re.sub(r"\s+(?:key|keys)$", "", chord, flags=re.I).strip()
    if not chord:
        return None
    chord = _MULTIWORD_KEYS.sub(lambda m: re.sub(r"\s+", "", m.group(1)), chord)

    # Preserve literal '+' at the end of combos like "ctrl++" or standalone "+".
    trailing_plus = False
    if chord == "+":
        raw_tokens = ["+"]
    else:
        if chord.endswith("++"):
            trailing_plus = True
            chord = chord[:-2]
        elif chord.endswith("+") and len(chord) > 1:
            return None
        # Split on '+' or whitespace; treat '-' as a separator only when '+' is absent
        # and '-' is between two tokens (e.g. "ctrl-c" or "alt-f4", NOT "ctrl+-").
        if "+" in chord:
            raw_tokens = [tok for chunk in chord.split("+") for tok in chunk.split() if tok]
        elif "-" in chord and len(chord) > 1 and not chord.endswith("-") and not chord.startswith("-"):
            raw_tokens = [tok for chunk in chord.split("-") for tok in chunk.split() if tok]
        else:
            raw_tokens = chord.split()
        if trailing_plus:
            raw_tokens.append("+")

    if not raw_tokens or len(raw_tokens) > 5:
        return None

    normalized: List[str] = []
    for tok in raw_tokens:
        canon = _normalize_key_token(tok)
        if canon is None:
            return None
        normalized.append(canon)
    return "+".join(normalized)


def _extract_last_scroll(
    last_scroll: Optional[Union[Tuple[float, float], Tuple[float, float, float], Sequence[float]]],
    now: Optional[float],
) -> Optional[float]:
    """Return previous scroll `dy` if `last_scroll` is within REPEAT_WINDOW_S, else None."""
    if last_scroll is None:
        return None
    try:
        if len(last_scroll) == 2:
            t_prev = float(last_scroll[0])
            dy_prev = float(last_scroll[1])
        elif len(last_scroll) == 3:
            t_prev = float(last_scroll[0])
            dy_prev = float(last_scroll[2])
        else:
            return None
    except (TypeError, ValueError, IndexError):
        return None

    if not (math.isfinite(t_prev) and math.isfinite(dy_prev)) or dy_prev == 0.0:
        return None

    if now is None:
        t_now = time.time() if t_prev > 1e9 else time.monotonic()
    else:
        t_now = float(now)

    elapsed = t_now - t_prev
    if 0.0 <= elapsed <= REPEAT_WINDOW_S:
        return dy_prev
    return None


def _scroll_match(dy: float, summary: str) -> InstantMatch:
    return InstantMatch(
        actions=[{"type": "scroll", "x": 500, "y": 500, "dy": float(dy), "dx": 0}],
        summary=summary,
        is_scroll=True,
        scroll_dy=float(dy),
    )


def _key_match(combo: str, summary: str) -> InstantMatch:
    return InstantMatch(
        actions=[{"type": "key", "keys": combo}],
        summary=summary,
        is_scroll=False,
        scroll_dy=0.0,
    )


def match_instant_command(
    text: str,
    *,
    active_app: str = "",
    last_scroll: Optional[Tuple[float, float]] = None,
    now: Optional[float] = None,
) -> Optional[InstantMatch]:
    """Match `text` against the <1 ms local instant command grammar.

    Returns an `InstantMatch` if the input is an unambiguous direct desktop
    command, or `None` to route it to the multimodal LLM planner.
    """
    if not isinstance(text, str):
        return None
    raw_stripped = text.strip()
    if not raw_stripped or "\n" in raw_stripped or "\r" in raw_stripped:
        return None
    if len(raw_stripped) > MAX_TYPE_CHARS + 32:
        return None

    request = _POLITE.sub("", raw_stripped)
    please = _PLEASE_SUFFIX.search(request)
    if please:
        request = request[: please.start()].rstrip()
        if request.endswith(","):
            request = request[:-1].rstrip()

    s = request.replace("’", "'").rstrip(" .!").strip()
    if not s:
        return None
    low = s.lower()

    verb_match = re.match(r"^(\S+)(?:\s+(.*))?$", s, re.S)
    if verb_match is None:
        return None
    verb = verb_match.group(1).lower()
    rest = (verb_match.group(2) or "").strip()

    # 1. Exact shortcuts (undo is global; browser shortcuts require is_browser).
    # Quoted text is never treated as a shortcut ("search 'undo'").
    if not any(q in s for q in "\"'“”‘«»"):
        m_sc = _SHORTCUT.match(low)
        if m_sc and m_sc.lastgroup:
            name = m_sc.lastgroup
            if name in BROWSER_ONLY and not is_browser(active_app):
                # Do not fall through to `open <app>` for "open a new tab" / "open find bar".
                return None
            combo = _LINUX_SHORTCUT_COMBOS[name]
            return _key_match(combo, f"instant shortcut: {name} ({combo})")

    # 2. `type <text>`
    if verb == "type" and rest:
        quoted = _unquote(rest)
        if quoted is not None:
            body = quoted
        else:
            body = rest
            if _ARTICLE.match(body) or _TASKY.search(body):
                return None
        if not body or len(body) > MAX_TYPE_CHARS or "\n" in body or "\r" in body or not body.isprintable():
            return None
        return InstantMatch(
            actions=[{"type": "type", "text": body, "submit": False}],
            summary=f"instant type: {body[:40]!r}",
            is_scroll=False,
            scroll_dy=0.0,
        )

    # 3. `open <app>`
    if verb == "open" and rest:
        raw_name = re.sub(r"^(?:the|my)\s+", "", rest, flags=re.I).strip()
        raw_name = re.sub(r"\s+(?:app|application)$", "", raw_name, flags=re.I).strip()
        if raw_name.lower() in _FRIENDLY_FOLDER_COMMANDS:
            cmd_f = _FRIENDLY_FOLDER_COMMANDS[raw_name.lower()]
            return InstantMatch(
                actions=[{"type": "open_app", "command": cmd_f}],
                summary=f"instant open: {raw_name} ({cmd_f})",
                is_scroll=False,
                scroll_dy=0.0,
            )
        name = re.sub(r"\s+folder$", "", raw_name, flags=re.I).strip()
        if name.lower().startswith("control center"):
            return match_os_control_command(text)
        os_open = match_os_control_command(text)
        if os_open is not None:
            return os_open
        if (
            not name
            or len(name) > MAX_OPEN_CHARS
            or len(name.split()) > 4
            or not _OPEN_NAME.match(name)
            or _ARTICLE.match(name)
            or _TASKY.search(name)
            or name.lower() in _GENERIC_OPEN_NOUNS
        ):
            return None
        low_name = " ".join(name.lower().split())
        if low_name in _FRIENDLY_SETTINGS_TABS:
            tab = _FRIENDLY_SETTINGS_TABS[low_name]
            return _os_match("control_center.show", {"tab": tab}, raw_stripped, f"instant os_control control_center.show ({tab})")
        friendly_cmd = resolve_friendly_app_command(low_name)
        if friendly_cmd is not None:
            return InstantMatch(
                actions=[{"type": "open_app", "command": friendly_cmd}],
                summary=f"instant open: {name} ({friendly_cmd})",
                is_scroll=False,
                scroll_dy=0.0,
            )
        return InstantMatch(
            actions=[{"type": "open_app", "command": name}],
            summary=f"instant open: {name}",
            is_scroll=False,
            scroll_dy=0.0,
        )

    # 4. `scroll up|down [N | a little | a lot | more]`
    m_scroll = _SCROLL.match(low)
    if m_scroll:
        direction = m_scroll.group(1)
        sign = 1.0 if direction == "down" else -1.0
        notches = DEFAULT_SCROLL_NOTCHES
        if m_scroll.group(2):
            n = int(m_scroll.group(2))
            if not 1 <= n <= MAX_SCROLL_NOTCHES:
                return None
            notches = float(n)
        elif m_scroll.group(3):
            qual = m_scroll.group(3)
            if "lot" in qual:
                notches = LOT_SCROLL_NOTCHES
            elif qual == "more":
                notches = DEFAULT_SCROLL_NOTCHES
            else:
                notches = LITTLE_SCROLL_NOTCHES
        dy = sign * notches
        return _scroll_match(dy, f"instant scroll {direction} ({dy:g})")

    # 5. `scroll|go|move up|down [half page | N pages]`
    m_ps = _PAGE_SCROLL.match(low)
    if m_ps:
        direction = m_ps.group(1)
        sign = 1.0 if direction == "down" else -1.0
        if m_ps.group(2):
            dy = sign * HALF_PAGE_NOTCHES
            return _scroll_match(dy, f"instant scroll {direction} half page ({dy:g})")
        n_tok = m_ps.group(3)
        pages = _NUM_WORDS.get(n_tok) or int(n_tok)
        if not 1 <= pages <= MAX_SCROLL_PAGES:
            return None
        dy = sign * float(pages) * PAGE_SCROLL_NOTCHES
        return _scroll_match(dy, f"instant scroll {direction} {pages} page(s) ({dy:g})")

    # 6. `page up|down`
    m_pk = _PAGE_KEY.match(low)
    if m_pk:
        direction = m_pk.group(1)
        dy = PAGE_SCROLL_NOTCHES if direction == "down" else -PAGE_SCROLL_NOTCHES
        return _scroll_match(dy, f"instant page {direction} ({dy:g})")

    # 7. `another page` / `one more page` / `another`
    if _ANOTHER_PAGE.match(low):
        prev_dy = _extract_last_scroll(last_scroll, now)
        if prev_dy is not None:
            return _scroll_match(prev_dy, f"instant repeat scroll ({prev_dy:g})")
        if low.startswith("another") and "page" not in low and "screen" not in low:
            return None
        return _scroll_match(PAGE_SCROLL_NOTCHES, f"instant scroll down 1 page ({PAGE_SCROLL_NOTCHES:g})")

    # 8. `next tab` / `prev tab` / `previous tab`
    m_tab = _TAB.match(low)
    if m_tab:
        is_next = m_tab.group(1) == "next"
        combo = "Ctrl+Tab" if is_next else "Ctrl+Shift+Tab"
        return _key_match(combo, f"instant {'next' if is_next else 'previous'} tab ({combo})")

    # 9. `zoom in|out`
    m_zoom = _ZOOM.match(low)
    if m_zoom:
        zoom_in = m_zoom.group(1) == "in"
        combo = "Ctrl+=" if zoom_in else "Ctrl+-"
        return _key_match(combo, f"instant zoom {'in' if zoom_in else 'out'} ({combo})")

    # 10. `press <chord>`
    if verb == "press" and rest:
        combo = _parse_press_chord(rest)
        if combo is None:
            return None
        return _key_match(combo, f"instant press {combo}")

    # 11. `click` / `double click` / `right click` at current cursor
    m_click = _CLICK.match(low)
    if m_click:
        modifier = m_click.group(1)
        if modifier == "double":
            return InstantMatch(
                actions=[{"type": "click", "button": "left", "clicks": 2, "at_cursor": True}],
                summary="instant double click at cursor",
                is_scroll=False,
                scroll_dy=0.0,
            )
        if modifier == "right":
            return InstantMatch(
                actions=[{"type": "click", "button": "right", "clicks": 1, "at_cursor": True}],
                summary="instant right click at cursor",
                is_scroll=False,
                scroll_dy=0.0,
            )
        return InstantMatch(
            actions=[{"type": "click", "button": "left", "clicks": 1, "at_cursor": True}],
            summary="instant click at cursor",
            is_scroll=False,
            scroll_dy=0.0,
        )

    # 12. `again` / `a little more` within REPEAT_WINDOW_S of `last_scroll`
    m_rep = _REPEAT.match(low)
    if m_rep:
        prev_dy = _extract_last_scroll(last_scroll, now)
        if prev_dy is not None:
            if m_rep.group(2):
                scaled = math.copysign(max(1.0, round(abs(prev_dy) * 0.5, 2)), prev_dy)
                return _scroll_match(scaled, f"instant scroll a little more ({scaled:g})")
            return _scroll_match(prev_dy, f"instant repeat scroll ({prev_dy:g})")

    # 13. Unified Tier-0 OS Configuration & Control commands (<5ms, zero-LLM)
    os_match = match_os_control_command(text)
    if os_match is not None:
        return os_match

    return None


# ---------------------------------------------------------------------------
# Tier-0 OS Control Grammar (bridges to awnix_os_control with standalone fallback)
# ---------------------------------------------------------------------------

_OS_WAKE_PREFIX = re.compile(
    r"^\s*(?:(?:hey|hi|ok(?:ay)?|yo)\s+)?(?:aither|aether|awdive|fairy|vera|lyra)\b[\s,.:;-]*",
    re.I,
)
_OS_POLITE = re.compile(
    r"^(?:please\s+|can\s+you\s+(?:please\s+)?|could\s+you\s+(?:please\s+)?|just\s+|go\s+ahead\s+and\s+)+",
    re.I,
)
_OS_MULTI_CLAUSE = re.compile(r"\b(?:because|however|explain|summarize|write\s+a|tell\s+me\s+about)\b", re.I)

_OS_TIER_MAP: Dict[str, str] = {
    "homeos": "hearth",
    "home os": "hearth",
    "home": "hearth",
    "hearth": "hearth",
    "family": "hearth",
    "aitheros": "aitheros",
    "aither os": "aitheros",
    "aither": "aitheros",
    "pro": "aitheros",
    "workstation": "aitheros",
    "uprizeos": "uprizeos",
    "uprize os": "uprizeos",
    "uprize": "uprizeos",
    "uprise": "uprizeos",
    "enterprise": "uprizeos",
    "spatial": "uprizeos",
    "fairies": "fairies",
    "fairiesos": "fairies",
    "fairies os": "fairies",
    "hpc": "fairies",
    "cluster": "fairies",
}


def _os_match(control_id: str, params: Dict[str, Any], utterance: str, summary: str) -> InstantMatch:
    return InstantMatch(
        actions=[
            {
                "type": "os_control",
                "control_id": control_id,
                "params": params,
                "utterance": utterance,
            }
        ],
        summary=summary,
        is_scroll=False,
        scroll_dy=0.0,
    )


def match_os_control_command(text: str) -> Optional[InstantMatch]:
    """Match deterministic OS settings/hardware/tier/power/privacy voice commands (<1ms)."""
    raw = " ".join((text or "").strip().split())
    if not raw or len(raw) > 160 or _OS_MULTI_CLAUSE.search(raw):
        return None
    s = _OS_WAKE_PREFIX.sub("", raw).strip()
    s = _OS_POLITE.sub("", s).strip()
    s = re.sub(r"[\s,]+please[.!?]*$", "", s, flags=re.I).strip()
    low = s.rstrip(".!?").strip().lower()
    if not low:
        return None

    # Agent lifecycle controls (pause / resume / stop)
    if re.match(
        r"^(?:pause(?:\s+(?:awdive|aither|agent|diving|this|now))?|hold\s+on|take\s+over|let\s+me\s+take\s+over)$",
        low,
    ):
        return _os_match("agent.pause", {}, raw, "instant os_control agent.pause")
    if re.match(
        r"^(?:resume(?:\s+(?:awdive|aither|agent|diving|now))?|unpause|continue(?:\s+(?:awdive|diving))?)$",
        low,
    ):
        return _os_match("agent.resume", {}, raw, "instant os_control agent.resume")
    if re.match(
        r"^(?:stop(?:\s+(?:awdive|aither|agent|diving|now))?|abort(?:\s+(?:awdive|task|run))?)$",
        low,
    ):
        return _os_match("agent.stop", {}, raw, "instant os_control agent.stop")

    # Workspace switching ("switch workspace", "next workspace", "workspace 2", "go to workspace three")
    m_ws_num = re.match(
        r"^(?:(?:switch|go|move|jump)\s+(?:to\s+)?(?:the\s+)?)?"
        r"(?:workspace\s+(?:number\s+)?(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)|"
        r"(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+workspace)$",
        low,
    )
    if m_ws_num:
        tok = (m_ws_num.group(1) or m_ws_num.group(2) or "").lower()
        ws_id = _NUM_WORDS.get(tok) or _ORDINAL_WORDS.get(tok) or (int(tok) if tok.isdigit() else 0)
        if 1 <= ws_id <= 10:
            return _os_match("workspace.switch", {"workspace": ws_id}, raw, f"instant os_control workspace.switch ({ws_id})")

    m_ws_rel = re.match(
        r"^(?:(?:switch|go|move|cycle)\s+(?:to\s+)?(?:the\s+)?)?"
        r"(?:(next|right|forward)\s+workspaces?|(prev(?:ious)?|left|last|back)\s+workspaces?|"
        r"workspace\s+(next|right|prev(?:ious)?|left)|"
        r"(?:switch|next|change)\s+workspaces?)$",
        low,
    )
    if m_ws_rel:
        is_prev = bool(m_ws_rel.group(2)) or (
            bool(m_ws_rel.group(3)) and m_ws_rel.group(3) in ("prev", "previous", "left")
        )
        delta = -1 if is_prev else 1
        return _os_match("workspace.switch", {"delta": delta}, raw, f"instant os_control workspace.switch ({delta:+d})")

    # Undo last OS control
    if re.match(r"^(?:undo(?:\s+(?:that|last(?:\s+(?:setting|change|os\s+control))?))?|revert\s+(?:that|last\s+setting))$", low):
        return _os_match("os.undo", {}, raw, "instant os_control os.undo")

    # OS tier switching (HomeOS / AitherOS / UprizeOS / FAIRIES)
    m_tier = re.match(
        r"^(?:switch|change|go|move|enter|open)\s+(?:to\s+)?(?:the\s+)?"
        r"(home\s*os|home|hearth|family|aither\s*os|aither|pro|workstation|"
        r"uprize\s*os|uprize|uprise|enterprise|spatial|fairies\s*os|fairies|hpc|cluster)"
        r"(?:\s+(?:mode|tier|shell|desktop|os))?$",
        low,
    )
    if m_tier:
        tgt = _OS_TIER_MAP.get(re.sub(r"\s+", " ", m_tier.group(1).strip()))
        if tgt:
            return _os_match("shell.switch", {"tier": tgt}, raw, f"instant os_control shell.switch ({tgt})")

    # Audio volume / mute / mic / TTS silence
    if re.match(r"^(?:stop\s+talking|be\s+quiet|quiet|shush|silence\s+voice)$", low):
        return _os_match("audio.tts.stop", {}, raw, "instant os_control audio.tts.stop")

    m_vol_set = re.match(
        r"^(?:set|change|put)\s+(?:the\s+)?volume\s+(?:to\s+)?(\d{1,3})\s*%?(?:\s+percent)?$|^volume\s+(?:to\s+)?(\d{1,3})\s*%?$",
        low,
    )
    if m_vol_set:
        pct = max(0, min(150, int(m_vol_set.group(1) or m_vol_set.group(2))))
        return _os_match("audio.volume.set", {"percent": pct}, raw, f"instant os_control audio.volume.set ({pct}%)")

    m_vol_step = re.match(
        r"^(?:turn\s+(?:the\s+)?(?:volume|sound|audio)\s+(up|down)|"
        r"turn\s+(up|down)\s+(?:the\s+)?(?:volume|sound|audio)|"
        r"(?:volume|sound)\s+(up|down)|"
        r"(?:(?:a\s+(?:little|bit)\s+)?(louder|quieter|softer)|"
        r"(raise|increase|lower|decrease)\s+(?:the\s+)?(?:volume|sound)|"
        r"(too\s+loud)))"
        r"(?:\s+(?:by\s+)?(\d{1,2})\s*%?)?$",
        low,
    )
    if m_vol_step:
        tok = (
            m_vol_step.group(1)
            or m_vol_step.group(2)
            or m_vol_step.group(3)
            or m_vol_step.group(4)
            or m_vol_step.group(5)
            or m_vol_step.group(6)
            or ""
        )
        step = int(m_vol_step.group(7)) if m_vol_step.group(7) else 10
        delta = step if tok in ("up", "louder", "raise", "increase") else -step
        return _os_match("audio.volume.step", {"delta": delta}, raw, f"instant os_control audio.volume.step ({delta:+d}%)")

    if re.match(r"^toggle\s+(?:the\s+)?(?:audio\s+|sound\s+)?mute$", low):
        return _os_match("audio.volume.mute", {"toggle": True}, raw, "instant os_control audio.volume.mute (toggle)")
    if re.match(
        r"^(?:mute(?:\s+(?:it|the\s+|my\s+)?(?:audio|sound|volume|speakers?))?|mute\s+it|"
        r"turn\s+off\s+(?:the\s+)?(?:audio|sound|volume)|silence\s+audio)$",
        low,
    ):
        return _os_match("audio.volume.mute", {"muted": True}, raw, "instant os_control audio.volume.mute (on)")
    if re.match(
        r"^(?:unmute(?:\s+(?:it|the\s+|my\s+)?(?:audio|sound|volume|speakers?))?|unmute\s+it|"
        r"turn\s+on\s+(?:the\s+)?(?:audio|sound|volume)|restore\s+sound)$",
        low,
    ):
        return _os_match("audio.volume.mute", {"muted": False}, raw, "instant os_control audio.volume.mute (off)")
    if re.match(
        r"^(?:mute\s+(?:the\s+|my\s+)?mic(?:rophone)?|mic(?:rophone)?\s+(?:mute|off)|"
        r"turn\s+off\s+(?:the\s+|my\s+)?mic(?:rophone)?)$",
        low,
    ):
        return _os_match("audio.mic.mute", {"muted": True}, raw, "instant os_control audio.mic.mute (on)")
    if re.match(
        r"^(?:unmute\s+(?:the\s+|my\s+)?mic(?:rophone)?|mic(?:rophone)?\s+(?:unmute|on)|"
        r"turn\s+on\s+(?:the\s+|my\s+)?mic(?:rophone)?)$",
        low,
    ):
        return _os_match("audio.mic.mute", {"muted": False}, raw, "instant os_control audio.mic.mute (off)")

    # Display brightness / night light / theme / XR
    m_br_set = re.match(
        r"^(?:set|change)\s+(?:the\s+)?(?:screen\s+)?brightness\s+(?:to\s+)?(\d{1,3})\s*%?(?:\s+percent)?$|^brightness\s+(?:to\s+)?(\d{1,3})\s*%?$",
        low,
    )
    if m_br_set:
        pct = max(5, min(100, int(m_br_set.group(1) or m_br_set.group(2))))
        return _os_match("display.brightness.set", {"percent": pct}, raw, f"instant os_control display.brightness.set ({pct}%)")

    m_br_step = re.match(
        r"^(?:(dim|darken|lower|decrease)\s+(?:the\s+)?(?:screen|display|brightness)|"
        r"(brighten|raise|increase)\s+(?:the\s+)?(?:screen|display|brightness)|"
        r"turn\s+(up|down)\s+(?:the\s+)?(?:screen\s+)?brightness|"
        r"turn\s+(?:the\s+)?(?:screen\s+)?brightness\s+(up|down)|"
        r"make\s+(?:the\s+screen|the\s+display|it)\s+(?:a\s+(?:little|bit)\s+)?(dimmer|darker|brighter)|"
        r"(?:screen|display)\s+(dimmer|darker|brighter)|"
        r"brightness\s+(up|down)|"
        r"(too\s+bright|too\s+dark))(?:\s+(?:by\s+)?(\d{1,2})\s*%?)?$",
        low,
    )
    if m_br_step:
        step = int(m_br_step.group(9)) if m_br_step.group(9) else 15
        is_up = bool(
            m_br_step.group(2)
            or m_br_step.group(3) == "up"
            or m_br_step.group(4) == "up"
            or m_br_step.group(5) == "brighter"
            or m_br_step.group(6) == "brighter"
            or m_br_step.group(7) == "up"
            or m_br_step.group(8) == "too dark"
        )
        delta = step if is_up else -step
        return _os_match("display.brightness.step", {"delta": delta}, raw, f"instant os_control display.brightness.step ({delta:+d}%)")

    m_nl = re.match(
        r"^(?:(turn\s+on|enable|activate|start)|(turn\s+off|disable|deactivate|stop)|(toggle))\s+(?:the\s+)?(?:night\s*light|warm\s+screen|blue\s+light\s+filter)$|"
        r"^(?:night\s*light)\s+(on|off|toggle)$",
        low,
    )
    if m_nl:
        if m_nl.group(1) or m_nl.group(4) == "on":
            return _os_match("display.nightlight.set", {"enabled": True}, raw, "instant os_control display.nightlight.set (on)")
        if m_nl.group(2) or m_nl.group(4) == "off":
            return _os_match("display.nightlight.set", {"enabled": False}, raw, "instant os_control display.nightlight.set (off)")
        return _os_match("display.nightlight.set", {"toggle": True}, raw, "instant os_control display.nightlight.set (toggle)")

    # Calm / DND / Privacy local-only
    m_calm = re.match(
        r"^(?:(turn\s+on|enable|enter|start)|(turn\s+off|disable|exit|stop))\s+calm(?:\s+mode)?$|"
        r"^calm(?:\s+mode)?\s+(on|off)$",
        low,
    )
    if m_calm:
        en = bool(m_calm.group(1) or m_calm.group(3) == "on")
        return _os_match("power.calm.set", {"enabled": en}, raw, f"instant os_control power.calm.set ({'on' if en else 'off'})")

    m_dnd = re.match(
        r"^(?:(turn\s+on|enable|start)|(turn\s+off|disable|stop))\s+(?:do\s+not\s+disturb|dnd)$|"
        r"^(?:do\s+not\s+disturb|dnd)\s+(on|off)$",
        low,
    )
    if m_dnd:
        en = bool(m_dnd.group(1) or m_dnd.group(3) == "on")
        return _os_match("power.dnd.set", {"enabled": en}, raw, f"instant os_control power.dnd.set ({'on' if en else 'off'})")

    m_priv = re.match(
        r"^(?:(turn\s+on|enable|activate)|(turn\s+off|disable|deactivate))\s+(?:local[- ]only|offline|private)(?:\s+mode)?$|"
        r"^(?:local[- ]only|offline)\s+mode\s+(on|off)$",
        low,
    )
    if m_priv:
        en = bool(m_priv.group(1) or m_priv.group(3) == "on")
        return _os_match("privacy.local_only.set", {"enabled": en}, raw, f"instant os_control privacy.local_only.set ({'on' if en else 'off'})")

    # Connectivity: Wi-Fi & Bluetooth
    m_wifi = re.match(
        r"^(?:(turn\s+on|enable)|(turn\s+off|disable))\s+(?:the\s+)?wi[- ]?fi$|^wi[- ]?fi\s+(on|off)$",
        low,
    )
    if m_wifi:
        en = bool(m_wifi.group(1) or m_wifi.group(3) == "on")
        return _os_match("net.wifi.set", {"enabled": en}, raw, f"instant os_control net.wifi.set ({'on' if en else 'off'})")

    m_bt = re.match(
        r"^(?:(turn\s+on|enable)|(turn\s+off|disable))\s+(?:the\s+)?bluetooth$|^bluetooth\s+(on|off)$",
        low,
    )
    if m_bt:
        en = bool(m_bt.group(1) or m_bt.group(3) == "on")
        return _os_match("net.bluetooth.set", {"enabled": en}, raw, f"instant os_control net.bluetooth.set ({'on' if en else 'off'})")

    # Power (lock / sleep / reboot / shutdown)
    if re.match(r"^lock(?:\s+(?:the\s+)?(?:screen|computer|workstation|desktop))$", low):
        return _os_match("power.lock", {}, raw, "instant os_control power.lock")
    if re.match(r"^(?:sleep|suspend)(?:\s+(?:the\s+)?(?:computer|system|laptop|workstation))?$|^put\s+(?:the\s+)?(?:computer|system)\s+to\s+sleep$", low):
        return _os_match("power.sleep", {}, raw, "instant os_control power.sleep")
    if re.match(r"^(?:reboot|restart)\s+(?:the\s+)?(?:computer|system|machine|laptop|pc)$|^reboot$", low):
        return _os_match("power.reboot", {}, raw, "instant os_control power.reboot")
    if re.match(r"^(?:shut\s*down|power\s*off)\s+(?:the\s+)?(?:computer|system|machine|laptop|pc)$", low):
        return _os_match("power.poweroff", {}, raw, "instant os_control power.poweroff")

    # Services (restart / stop / start)
    m_svc = re.match(r"^(restart|stop|start)\s+(?:the\s+)?([a-z0-9._ -]{2,32}?)\s+service$", low)
    if m_svc:
        verb_s, svc_name = m_svc.group(1), m_svc.group(2).strip()
        cid_s = f"service.{verb_s}"
        return _os_match(cid_s, {"service": svc_name}, raw, f"instant os_control {cid_s} ({svc_name})")

    # Shell layout & theme
    m_layout = re.match(
        r"^(?:enter|switch\s+to|enable|set|use)\s+(zen|minimal|command)\s+(?:mode|layout)$",
        low,
    )
    if m_layout:
        lm_raw = m_layout.group(1).lower()
        lm = "minimal" if lm_raw in ("zen", "minimal") else "command"
        return _os_match("shell.layout.set", {"layout_mode": lm}, raw, f"instant os_control shell.layout.set ({lm})")

    m_theme = re.match(
        r"^(?:switch|set|change)\s+(?:the\s+)?(?:os\s+)?theme\s+(?:to\s+)?([a-z0-9_-]{2,24})$",
        low,
    )
    if m_theme:
        th = m_theme.group(1).lower()
        return _os_match("shell.theme.set", {"theme": th}, raw, f"instant os_control shell.theme.set ({th})")

    # Action Bar / MMO Hotbar (hotbar.*)
    m_hb_step = re.match(
        r"^(?:(next|forward|cycle)|(prev(?:ious)?|back))\s+(?:hotbar|action\s*bar)\s+layer$|"
        r"^(?:cycle|switch)\s+(?:the\s+)?(?:hotbar|action\s*bar)\s+layer(?:\s+(next|prev(?:ious)?))?$",
        low,
    )
    if m_hb_step:
        is_prev = bool(m_hb_step.group(2)) or bool(m_hb_step.group(3) and m_hb_step.group(3).startswith("prev"))
        delta = -1 if is_prev else 1
        return _os_match("hotbar.layer.step", {"delta": delta}, raw, f"instant os_control hotbar.layer.step ({delta:+d})")

    m_hb_layer = re.match(
        r"^(?:(?:switch|set|select|go)\s+(?:to\s+)?(?:the\s+)?)?(?:hotbar|action\s*bar)\s+layer\s+([1-6]|dock|apps|skills|spirits)$",
        low,
    )
    if m_hb_layer:
        layer_val = m_hb_layer.group(1).lower()
        return _os_match("hotbar.layer.set", {"layer": layer_val}, raw, f"instant os_control hotbar.layer.set ({layer_val})")

    m_hb_slot = re.match(
        r"^(?:(?:activate|press|select|trigger|use)\s+(?:the\s+)?)?(?:hotbar|action\s*bar)\s+slot\s+(\d{1,2})$",
        low,
    )
    if m_hb_slot:
        slot_num = max(1, min(10, int(m_hb_slot.group(1))))
        return _os_match("hotbar.slot.activate", {"slot": slot_num}, raw, f"instant os_control hotbar.slot.activate ({slot_num})")

    m_hb_adapt = re.match(
        r"^(?:(enable|turn\s+on|activate)|(disable|turn\s+off|deactivate)|(toggle))\s+(?:the\s+)?adaptive\s+(?:action\s*bar|hotbar)$",
        low,
    )
    if m_hb_adapt:
        if m_hb_adapt.group(3):
            return _os_match("hotbar.adaptive.set", {"toggle": True}, raw, "instant os_control hotbar.adaptive.set (toggle)")
        en = bool(m_hb_adapt.group(1))
        return _os_match("hotbar.adaptive.set", {"enabled": en}, raw, f"instant os_control hotbar.adaptive.set ({'on' if en else 'off'})")

    m_hb_dock = re.match(
        r"^dock\s+(?:the\s+)?(?:hotbar|action\s*bar)\s+(bottom|top|left|right|auto)$",
        low,
    )
    if m_hb_dock:
        pos = m_hb_dock.group(1).lower()
        return _os_match("hotbar.dock", {"position": pos}, raw, f"instant os_control hotbar.dock ({pos})")

    if re.match(r"^dock\s+(?:the\s+)?(?:active\s+|current\s+)?window$", low):
        return _os_match("hotbar.dock", {"target": "active_window"}, raw, "instant os_control hotbar.dock (active_window)")

    m_hb_recall = re.match(r"^recall\s+(?:(all)\s+)?windows?$", low)
    if m_hb_recall:
        recall_all = bool(m_hb_recall.group(1))
        return _os_match("hotbar.recall", {"all": recall_all}, raw, f"instant os_control hotbar.recall (all={recall_all})")

    # Context Management (context.*)
    if re.match(r"^(?:pin|freeze)\s+(?:the\s+|active\s+|current\s+)?context$", low):
        return _os_match("context.pin", {"active": True, "frozen": True}, raw, "instant os_control context.pin")
    if re.match(r"^(?:unpin|unfreeze)\s+(?:the\s+)?context$", low):
        return _os_match("context.pin", {"clear": True}, raw, "instant os_control context.pin (clear)")
    if re.match(r"^(?:clear|reset)\s+(?:the\s+)?context$", low):
        return _os_match("context.reset", {"clear_pins": True}, raw, "instant os_control context.reset")
    if re.match(r"^(?:(?:show|get|read|inspect)\s+|what(?:\s+is|\'s)\s+(?:my\s+|the\s+)?)context$", low):
        return _os_match("context.show", {}, raw, "instant os_control context.show")

    # Model Route Selection (model.*)
    m_mod_preset = re.match(
        r"^(?:use|switch\s+to|select|set)\s+(?:the\s+)?(fast|quick|balanced|reasoning|deep|vision|auto)\s+model(?:\s+route)?$",
        low,
    )
    if m_mod_preset:
        tgt = m_mod_preset.group(1).lower()
        if tgt == "quick":
            tgt = "fast"
        elif tgt == "deep":
            tgt = "reasoning"
        return _os_match("model.route.set", {"target": tgt}, raw, f"instant os_control model.route.set ({tgt})")

    m_mod_named = re.match(
        r"^(?:switch|set|change)\s+(?:the\s+)?model(?:\s+route)?\s+(?:to\s+)?([a-z0-9._:/-]{2,48})$",
        low,
    )
    if m_mod_named:
        tgt = m_mod_named.group(1).strip()
        return _os_match("model.route.set", {"target": tgt}, raw, f"instant os_control model.route.set ({tgt})")

    if re.match(r"^(?:(?:show|get)\s+|what(?:\s+is|\'s)\s+(?:the\s+)?)(?:active\s+model|model\s+route)$", low):
        return _os_match("model.route.show", {}, raw, "instant os_control model.route.show")

    # Control Center (control_center.*)
    m_cc_show = re.match(
        r"^(?:open|show|toggle)\s+(?:the\s+)?control\s+center"
        r"(?:\s+(?:on|to)?\s*(?:the\s+)?(?:tab\s+)?(wifi|bluetooth|audio|display|gaming|aither|fleet|fairies|local_ai|local ai|system)(?:\s+tab)?)?$",
        low,
    )
    if m_cc_show:
        tab = re.sub(r"\s+", "_", str(m_cc_show.group(1) or "").strip().lower())
        params: Dict[str, Any] = {"tab": tab} if tab else {}
        return _os_match("control_center.show", params, raw, f"instant os_control control_center.show ({tab or 'default'})")

    if re.match(r"^(?:close|hide)\s+(?:the\s+)?control\s+center$", low):
        return _os_match("control_center.hide", {}, raw, "instant os_control control_center.hide")

    return None
