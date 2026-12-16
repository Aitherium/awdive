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
    r"^(?:please\s+|hey\s+awdive[,\s]+|awdive[,\s]+|can\s+you\s+|could\s+you\s+)+",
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
}
_SHORTCUT = re.compile(
    "^(?:" + "|".join(f"(?P<{name}>{rx})" for name, rx in _SHORTCUT_PHRASES.items()) + ")$",
    re.I,
)

# Browser-only shortcuts: outside a browser (e.g., an IDE or terminal),
# Ctrl+r / Alt+Left / Ctrl+t / Ctrl+f can trigger destructive or unintended
# commands (Run, outdent, etc.). Undo is global.
BROWSER_ONLY = frozenset({"find", "back", "forward", "reload", "new_tab"})

_LINUX_SHORTCUT_COMBOS: Dict[str, str] = {
    "find": "Ctrl+f",
    "back": "Alt+Left",
    "forward": "Alt+Right",
    "reload": "Ctrl+r",
    "new_tab": "Ctrl+t",
    "undo": "Ctrl+z",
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
        name = re.sub(r"^(?:the|my)\s+", "", rest, flags=re.I).strip()
        name = re.sub(r"\s+(?:app|application)$", "", name, flags=re.I).strip()
        name = re.sub(r"\s+folder$", "", name, flags=re.I).strip()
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

    return None
