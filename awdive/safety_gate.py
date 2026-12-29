"""Three-tier safety gate for awdive actions (allow / confirm / deny).

Design inspired by walidboulanouar/freefall (`src/freefall/safety/gate.py`),
licensed under the MIT License (Copyright (c) Walid Boulanouar).
Adapted cleanly for awdive's zero-dependency Python/Linux/Wayland stack.

Evaluation order:
  0. Safe fast-path: `annotate`, `clear_annotations`, `wait`, `done`, `move`
     (and `el_focus`) return `allow`.
  1. Tier 1 — Hard Deny (`deny`, NEVER bypassed even if confirmations_enabled=False):
     dangerous shell commands in `type` / `el_type` / `open_app` (`rm -rf`,
     `sudo`, `mkfs`, `dd if=`, fork bomb `:(){`, `curl|wget` piped or
     substituted into `sh`/`bash`/`zsh`/`fish`/`eval`/`source`, `chmod -R 777 /`).
  2. Tier 2 — Always Confirm (`confirm`):
     - Close/quit combos (`Ctrl+q`, `Alt+f4`, `Ctrl+w`, `Ctrl+f4`): STILL
       confirm even when `confirmations_enabled=False` so unsaved work is protected.
     - Send / destructive combos (`Ctrl+return`, `Shift+delete`).
     - Embedded line breaks (`\\n`, `\\r`, Unicode line separators) inside `type` text.
     - Explicit `high_risk: true` or `type == "confirm"`.
     - Destructive/external action patterns (`delete`, `remove`, `send email/message`,
       `pay`, `checkout`, `purchase`, `publish`, `force push`, `shutdown`, `reboot`,
       `format`, etc.).
  3. Tier 3 — Element-Name Risk Floor (`confirm`):
     if `target_element` (`name` / `label` / `title` / `description` / `dialog`)
     contains risky terms (`delete`, `remove`, `send`, `submit`, `pay`, `buy`,
     `checkout`, `confirm`, `erase`, `uninstall`, `publish`, `transfer`) AND
     does NOT match a safe back-out word (`cancel`, `back`, `dismiss`, `no`),
     force `confirm`.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Literal, Optional, Sequence

Decision = Literal["allow", "confirm", "deny"]

SAFE_FAST_PATH_TYPES: FrozenSet[str] = frozenset(
    {"annotate", "clear_annotations", "wait", "done", "move", "el_focus"}
)
TEXT_COMMAND_TYPES: FrozenSet[str] = frozenset({"type", "el_type", "open_app"})
MUTATING_TYPES: FrozenSet[str] = frozenset(
    {"click", "type", "el_type", "el_press", "key", "open_app", "drag"}
)

# Line-break characters that can act as Return and submit/send mid-text.
LINE_BREAKS: FrozenSet[str] = frozenset("\n\r\x03\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
_BREAKS_RX = "".join(re.escape(ch) for ch in sorted(LINE_BREAKS))
_CONTINUATION = re.compile(rf"\\[{_BREAKS_RX}]")

# Tier 1: Remote script execution (pipe / process substitution / command substitution).
_SHELL = r"(?:(?:ba|z|da|k|a|c|tc|mk|ya)?sh|fish)\b"
_FETCH = r"\b(?:curl|wget)\b"
_WRAP = (
    r"(?:env|command|exec|nohup|xargs|busybox|nice|setsid|time|stdbuf|timeout|sudo|doas|"
    r"unbuffer)"
)
_PIPE = r"(?<!\|)(?<!\|\s)\|(?!\|)&?"
_PATH = r"[^\s|;&()<>`]*/"
_TARGET = (
    rf"[({{]?\s*(?:(?:{_PATH})?{_WRAP}\b[^|;&()\r\n]*?\s)?"
    rf"(?:(?:{_PATH})?{_SHELL}|\$\{{?SHELL\b)"
)
_OPEN = r"(?:\$\(|<\(|(?<![\w\]])=\(|`)"
_STARTER = rf"(?:\b{_SHELL}|\beval\b|\bsource\b|(?:^|(?<=[\s;&|(]))\.(?=\s))"
_BETWEEN = (
    rf"(?:(?!{_OPEN}|{_STARTER})[^;&|\r\n]"
    r"|(?:\$\(|<\(|(?<![\w\]])=\()[^)]*+\)|`[^`]*+`)*?"
)
_REMOTE_SCRIPT = (
    rf"{_FETCH}(?:(?!{_FETCH})[^\r\n])*?(?:{_PIPE}|>\()\s*+{_TARGET}"
    rf"|{_STARTER}{_BETWEEN}{_OPEN}[^)`]*?{_FETCH}"
)

_RM_RF = (
    r"\brm\s+(?:"
    r"-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*|"
    r"-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*|"
    r"(?:-[a-zA-Z]*r[a-zA-Z]*|--recursive)\s+(?:-[a-zA-Z]*f[a-zA-Z]*|--force)|"
    r"(?:-[a-zA-Z]*f[a-zA-Z]*|--force)\s+(?:-[a-zA-Z]*r[a-zA-Z]*|--recursive)"
    r")(?:\s|$|[;|&])"
)
_CHMOD_777_ROOT = (
    r"\bchmod\s+(?:"
    r"(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive)\s+0?777\s+/\*?(?:\s|$|[;|&])|"
    r"0?777\s+(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive)\s+/\*?(?:\s|$|[;|&])"
    r")"
)

DENY_SHELL_PATTERNS = re.compile(
    rf"({_RM_RF}|\bsudo\b|\bmkfs(?:\.[a-z0-9]+)?\b|\bdd\s+if=|:\(\)\s*\{{|"
    rf"{_CHMOD_777_ROOT}|{_REMOTE_SCRIPT})",
    re.I | re.M,
)

# Tier 2: Key combos (canonical lowercase key names).
CLOSE_COMBOS: Sequence[FrozenSet[str]] = (
    frozenset({"ctrl", "q"}),
    frozenset({"alt", "f4"}),
    frozenset({"ctrl", "w"}),
    frozenset({"ctrl", "f4"}),
)
SEND_COMBOS: Sequence[FrozenSet[str]] = (
    frozenset({"ctrl", "return"}),
)
DESTRUCTIVE_COMBOS: Sequence[FrozenSet[str]] = (
    frozenset({"shift", "delete"}),
)

_KEY_ALIASES: Dict[str, str] = {
    "control": "ctrl",
    "ctl": "ctrl",
    "ctrl_l": "ctrl",
    "ctrl_r": "ctrl",
    "rightcontrol": "ctrl",
    "option": "alt",
    "opt": "alt",
    "alt_l": "alt",
    "alt_r": "alt",
    "rightoption": "alt",
    "shift_l": "shift",
    "shift_r": "shift",
    "rightshift": "shift",
    "cmd": "super",
    "command": "super",
    "meta": "super",
    "win": "super",
    "super_l": "super",
    "enter": "return",
    "ret": "return",
    "kp_enter": "return",
    "del": "delete",
    "forwarddelete": "delete",
}

# Tier 2: Destructive / external action patterns.
DESTRUCTIVE_ACTION_PATTERNS = re.compile(
    r"\b("
    r"delet(?:e|es|ing|ion)|remov(?:e|es|ing|al)|eras(?:e|es|ing|ure)|"
    r"purge|wipe|format|uninstall(?:s|ing)?|destroy|"
    r"send\s+(?:an?\s+|the\s+)?(?:email|mail|message|reply|dm|tweet|post)|"
    r"submit\s+order|place\s+(?:an?\s+|the\s+|your\s+)?order|"
    r"pay(?:\s+now)?|checkout|purchas(?:e|es|ing)|confirm\s+payment|transfer\s+funds|"
    r"publish(?:es|ing)?|deploy\s+prod|force[\s-]+push|reset\s+--hard|"
    r"shutdown|reboot|poweroff"
    r")\b",
    re.I,
)

# Tier 3: Element-name risk floor and safe back-out words.
ELEMENT_RISKY_TERMS = re.compile(
    r"\b("
    r"delet(?:e|es|ing|ion)|remov(?:e|es|ing|al)|"
    r"send(?:s|ing)?|submit(?:s|ting)?|"
    r"pay(?:s|ing|ments?)?|buy(?:s|ing)?|checkout|purchas(?:e|es|ing)|"
    r"confirm(?:s|ing|ation)?|eras(?:e|es|ing|ure)|uninstall(?:s|ing)?|"
    r"publish(?:es|ing)?|transfer(?:s|ring)?"
    r")\b",
    re.I,
)

# Risky cancel phrases that are NOT safe back-outs (e.g. "Cancel subscription").
_RISKY_CANCEL = re.compile(
    r"\bcancel(?:s|ing|ling)?\s+(?:my\s+|the\s+|your\s+)?(?:subscriptions?|membership|plan|account|order)\b",
    re.I,
)

SAFE_BACKOUT_TERMS = re.compile(
    r"\b(cancel|back|dismiss|no|not\s+now|never\s+mind|don'?t)\b",
    re.I,
)

_INVISIBLE_CHARS = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0]"
)
_LOOKALIKES = str.maketrans(
    {
        "а": "a", "в": "b", "е": "e", "ё": "e", "і": "i", "ї": "i",
        "ј": "j", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p",
        "с": "c", "т": "t", "у": "y", "х": "x", "ѕ": "s", "ԁ": "d",
        "ԛ": "q", "ԝ": "w", "һ": "h", "ӏ": "l", "α": "a", "β": "b",
        "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o",
        "ρ": "p", "τ": "t", "υ": "u", "χ": "x", "ϲ": "c", "ϳ": "j",
    }
)


@dataclass(frozen=True)
class SafetyVerdict:
    """Decision returned by `evaluate_action`."""

    decision: Decision
    reason: str = ""
    rule: str = ""


def _join_continuations(text: str) -> str:
    return _CONTINUATION.sub("", re.sub(r"\\\r\n", "", text))


def normalize_for_deny(text: str) -> str:
    """Undo common shell obfuscation for Tier 1 deny inspection only."""
    out = re.sub(r"\$\{IFS\}|\$IFS", " ", text)
    out = re.sub(r"\\\r?\n", " ", out)
    out = re.sub(r"\$'([\w./-]*)'", r"\1", out)
    out = re.sub(r"""(['"])([\w./-]*)\1""", r"\2", out)
    return re.sub(r"\\(?=[A-Za-z0-9])", "", out)


def has_line_break(text: str) -> bool:
    """Return True if `text` contains any newline, CR, or Unicode line separator."""
    return any(ch in LINE_BREAKS for ch in text)


def _matches_dangerous_shell(text: str) -> Optional[str]:
    if not text:
        return None
    joined = _join_continuations(text)
    candidates = [normalize_for_deny(text)]
    if joined != text:
        candidates.append(normalize_for_deny(joined))
    for cand in candidates:
        m = DENY_SHELL_PATTERNS.search(cand)
        if m:
            return m.group(0).strip()
    return None


def _parse_combo_keys(raw: Any) -> FrozenSet[str]:
    if isinstance(raw, (list, tuple, set, frozenset)):
        tokens: Iterable[str] = (str(x) for x in raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return frozenset()
        if "+" in s:
            tokens = [p for p in s.split("+") if p.strip()]
        elif "-" in s and len(s) > 1 and not s.endswith("-") and not s.startswith("-"):
            tokens = [p for p in s.split("-") if p.strip()]
        else:
            tokens = s.split()
    else:
        return frozenset()

    keys = set()
    for tok in tokens:
        low = tok.strip().lower()
        if not low:
            continue
        keys.add(_KEY_ALIASES.get(low, low))
    return frozenset(keys)


def _normalize_text_readings(text: str) -> List[str]:
    base = _INVISIBLE_CHARS.sub("", unicodedata.normalize("NFKC", text)).casefold().replace("_", " ")
    decomposed = unicodedata.normalize("NFD", base)
    stripped = unicodedata.normalize("NFC", "".join(c for c in decomposed if unicodedata.category(c) != "Mn"))
    return [base, stripped, base.translate(_LOOKALIKES), stripped.translate(_LOOKALIKES)]


def _is_safe_backout(text: str) -> bool:
    if not text or not text.strip():
        return False
    for reading in _normalize_text_readings(text):
        if _RISKY_CANCEL.search(reading):
            return False
    return any(SAFE_BACKOUT_TERMS.search(r) for r in _normalize_text_readings(text))


def _contains_element_risk(text: str) -> Optional[str]:
    if not text or not text.strip():
        return None
    for reading in _normalize_text_readings(text):
        m = ELEMENT_RISKY_TERMS.search(reading)
        if m:
            return m.group(0)
    return None


def _normalize_action_dict(action: Any) -> Dict[str, Any]:
    if not isinstance(action, dict):
        return {}
    if isinstance(action.get("type"), str) and action["type"].strip():
        return action
    if isinstance(action.get("action"), str) and action["action"].strip():
        merged = {k: v for k, v in action.items() if k != "action"}
        merged["type"] = action["action"].strip().lower()
        return merged
    return action


_OS_CONTROL_RISK_ORDER: Dict[str, int] = {"low": 0, "medium": 1, "high": 2, "deny": 3}

_OS_TIER_SAFETY_POLICY: Dict[str, Dict[str, Any]] = {
    "hearth": {
        "confirm_risk_min": "medium",
        "blocked_scopes": {"services_stop", "firewall", "firewall_disable", "tenant", "cluster", "gpu_posture"},
    },
    "aitheros": {
        "confirm_risk_min": "high",
        "blocked_scopes": set(),
    },
    "uprizeos": {
        "confirm_risk_min": "medium",
        "blocked_scopes": {"firewall", "firewall_disable"},
    },
    "fairies": {
        "confirm_risk_min": "high",
        "blocked_scopes": set(),
    },
}

_OS_CONTROL_HIGH_RISK: FrozenSet[str] = frozenset({
    "power.reboot",
    "power.poweroff",
    "power.sleep",
    "service.stop",
    "account.tenant.switch",
    "net.firewall.set",
})

_OS_CONTROL_MEDIUM_RISK: FrozenSet[str] = frozenset({
    "power.lock",
    "power.gpu_posture.set",
    "service.restart",
    "service.start",
    "window.close",
})


def _os_control_scope(control_id: str, params: Dict[str, Any]) -> str:
    cid = str(control_id or "").strip().lower()
    if cid == "service.stop":
        return "services_stop"
    if cid.startswith("net.firewall"):
        return "firewall_disable" if params.get("enabled") is False else "firewall"
    if cid.startswith("account.tenant"):
        return "tenant"
    if cid == "power.gpu_posture.set":
        return "gpu_posture"
    if cid.startswith("cluster."):
        return "cluster"
    return cid.split(".", 1)[0] if "." in cid else cid


def _os_control_risk(control_id: str, params: Dict[str, Any]) -> str:
    cid = str(control_id or "").strip().lower()
    if cid in _OS_CONTROL_HIGH_RISK:
        return "high"
    if cid in ("net.wifi.set", "net.mesh.set") and params.get("enabled") is False:
        return "high"
    if cid == "privacy.local_only.set" and params.get("enabled") is False:
        return "high"
    if cid in _OS_CONTROL_MEDIUM_RISK:
        return "medium"
    return "low"


def _evaluate_os_control_action(
    act: Dict[str, Any],
    *,
    os_tier: Optional[str] = None,
    confirmations_enabled: bool = True,
) -> SafetyVerdict:
    cid = str(act.get("control_id") or "").strip().lower()
    if not cid:
        return SafetyVerdict(
            decision="deny",
            reason="os_control action missing control_id",
            rule="os_control_invalid",
        )
    params = act.get("params") if isinstance(act.get("params"), dict) else {}
    tier_raw = str(os_tier or act.get("os_tier") or act.get("tier") or "aitheros").strip().lower()
    tier_aliases = {
        "home": "hearth",
        "homeos": "hearth",
        "hearth": "hearth",
        "aither": "aitheros",
        "aitheros": "aitheros",
        "pro": "aitheros",
        "uprize": "uprizeos",
        "uprizeos": "uprizeos",
        "enterprise": "uprizeos",
        "fairies": "fairies",
        "hpc": "fairies",
        "cluster": "fairies",
    }
    tier = tier_aliases.get(tier_raw, "aitheros")
    pol = _OS_TIER_SAFETY_POLICY.get(tier, _OS_TIER_SAFETY_POLICY["aitheros"])
    scope = _os_control_scope(cid, params)
    if scope in pol["blocked_scopes"]:
        return SafetyVerdict(
            decision="deny",
            reason=f"OS control '{cid}' (scope '{scope}') is blocked under OS tier '{tier}'",
            rule="os_control_tier_denied",
        )
    risk = _os_control_risk(cid, params)
    if _OS_CONTROL_RISK_ORDER[risk] >= _OS_CONTROL_RISK_ORDER[pol["confirm_risk_min"]]:
        if confirmations_enabled:
            return SafetyVerdict(
                decision="confirm",
                reason=f"OS control '{cid}' ({risk} risk) requires confirmation in tier '{tier}'",
                rule="os_control_risk_confirm",
            )
        return SafetyVerdict(
            decision="allow",
            reason=f"confirmations disabled for os_control '{cid}' ({risk} risk)",
            rule="confirmations_disabled",
        )
    return SafetyVerdict(
        decision="allow",
        reason=f"os_control '{cid}' ({risk} risk) allowed in tier '{tier}'",
        rule="os_control_allow",
    )


def evaluate_action(
    action: Dict[str, Any],
    *,
    target_element: Optional[Dict[str, Any]] = None,
    confirmations_enabled: bool = True,
    os_tier: Optional[str] = None,
) -> SafetyVerdict:
    """Evaluate an awdive action against the 3-tier safety gate.

    Returns `SafetyVerdict(decision, reason, rule)` where `decision` is one of
    `"allow"`, `"confirm"`, or `"deny"`.
    """
    act = _normalize_action_dict(action)
    kind = str(act.get("type") or "").strip().lower()

    # 0. Safe fast-path: non-mutating / visual-only actions.
    if kind in SAFE_FAST_PATH_TYPES:
        return SafetyVerdict(
            decision="allow",
            reason=f"safe fast-path for {kind}",
            rule="safe_fast_path",
        )

    # 0b. Unified OS Control actions (`os_control`) — 4-tier scope + risk gate.
    if kind == "os_control":
        return _evaluate_os_control_action(
            act,
            os_tier=os_tier,
            confirmations_enabled=confirmations_enabled,
        )

    # 1. Tier 1 — Hard Deny (NEVER bypassed even if confirmations_enabled=False).
    if kind in TEXT_COMMAND_TYPES:
        payloads = [
            str(act.get(field) or "")
            for field in ("text", "command", "cmd")
            if act.get(field)
        ]
        for payload in payloads:
            matched = _matches_dangerous_shell(payload)
            if matched is not None:
                return SafetyVerdict(
                    decision="deny",
                    reason=f"Blocked dangerous shell command ({matched})",
                    rule="hard_deny_shell",
                )

    # 2. Tier 2 — Always Confirm.
    # 2a. Key combos: CLOSE_COMBOS always confirm even when confirmations_enabled=False.
    if kind == "key":
        keys = _parse_combo_keys(act.get("keys") if act.get("keys") is not None else act.get("key"))
        if keys:
            combo_str = "+".join(sorted(keys))
            for close_set in CLOSE_COMBOS:
                if close_set <= keys:
                    return SafetyVerdict(
                        decision="confirm",
                        reason=f"Close/quit key combo requires confirmation ({combo_str})",
                        rule="close_combo",
                    )
            for send_set in SEND_COMBOS:
                if send_set <= keys:
                    if confirmations_enabled:
                        return SafetyVerdict(
                            decision="confirm",
                            reason=f"Send key combo requires confirmation ({combo_str})",
                            rule="send_combo",
                        )
                    return SafetyVerdict(
                        decision="allow",
                        reason=f"confirmations disabled for send combo ({combo_str})",
                        rule="confirmations_disabled",
                    )
            for dest_set in DESTRUCTIVE_COMBOS:
                if dest_set <= keys:
                    if confirmations_enabled:
                        return SafetyVerdict(
                            decision="confirm",
                            reason=f"Destructive key combo requires confirmation ({combo_str})",
                            rule="destructive_combo",
                        )
                    return SafetyVerdict(
                        decision="allow",
                        reason=f"confirmations disabled for destructive combo ({combo_str})",
                        rule="confirmations_disabled",
                    )

    # 2b. Embedded newline / CR inside `type` / `el_type` text.
    if kind in ("type", "el_type"):
        text_val = str(act.get("text") or "")
        if has_line_break(text_val):
            if confirmations_enabled:
                return SafetyVerdict(
                    decision="confirm",
                    reason="Embedded line break in typed text may submit or send unexpectedly",
                    rule="embedded_newline",
                )
            return SafetyVerdict(
                decision="allow",
                reason="confirmations disabled for embedded line break",
                rule="confirmations_disabled",
            )

    # 2c. Explicit `high_risk: true` or `type == "confirm"`.
    if kind == "confirm" or bool(act.get("high_risk")):
        reason = str(act.get("reason") or f"Explicit high-risk confirmation required ({kind or 'action'})")
        if confirmations_enabled:
            return SafetyVerdict(
                decision="confirm",
                reason=reason,
                rule="explicit_high_risk",
            )
        return SafetyVerdict(
            decision="allow",
            reason="confirmations disabled for explicit high_risk",
            rule="confirmations_disabled",
        )

    # Resolve target element (explicit parameter takes precedence over inline dict).
    elem: Optional[Dict[str, Any]] = target_element if isinstance(target_element, dict) else None
    if elem is None and isinstance(act.get("target_element"), dict):
        elem = act["target_element"]

    # 2d. Destructive / external action patterns on action fields.
    if kind in MUTATING_TYPES:
        label_text = str(act.get("label") or "")
        is_backout_click = kind in ("click", "el_press") and _is_safe_backout(label_text)
        if not is_backout_click:
            hay = " ".join(
                str(act.get(k) or "")
                for k in ("label", "reason", "text", "command", "cmd", "keys", "target")
            )
            for reading in _normalize_text_readings(hay):
                m_dest = DESTRUCTIVE_ACTION_PATTERNS.search(reading)
                if m_dest:
                    if confirmations_enabled:
                        return SafetyVerdict(
                            decision="confirm",
                            reason=f"Destructive/external action detected ({m_dest.group(0)})",
                            rule="destructive_pattern",
                        )
                    return SafetyVerdict(
                        decision="allow",
                        reason=f"confirmations disabled for destructive pattern ({m_dest.group(0)})",
                        rule="confirmations_disabled",
                    )

    # 3. Tier 3 — Element-Name Risk Floor.
    if elem is not None:
        primary_fields = [
            str(elem.get(k) or "").strip()
            for k in ("name", "label", "title")
            if elem.get(k)
        ]
        primary_joined = " ".join(primary_fields)
        if primary_joined and _is_safe_backout(primary_joined):
            return SafetyVerdict(
                decision="allow",
                reason=f"safe back-out element ({primary_joined[:40]})",
                rule="safe_backout",
            )

        check_fields = list(primary_fields)
        for extra_key in ("description", "help", "dialog"):
            if elem.get(extra_key):
                check_fields.append(str(elem.get(extra_key) or "").strip())

        for field_val in check_fields:
            matched_term = _contains_element_risk(field_val)
            if matched_term is not None:
                if confirmations_enabled:
                    return SafetyVerdict(
                        decision="confirm",
                        reason=f"Target element matches risk floor ({matched_term}: {field_val[:60]})",
                        rule="element_risk_floor",
                    )
                return SafetyVerdict(
                    decision="allow",
                    reason=f"confirmations disabled for element risk floor ({matched_term})",
                    rule="confirmations_disabled",
                )

    return SafetyVerdict(
        decision="allow",
        reason="action passed safety gate",
        rule="default_allow",
    )
