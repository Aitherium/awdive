"""Fast budgeted AT-SPI 2.0 interactive widget collector and pointer-free invoker for Wayland/Hyprland.

Inspects the focused application's accessible widget tree within a strict time
budget (<=120 ms) and returns normalized 0..1000 bounding boxes with stable
1-based element IDs for pointer-free Background Mode:
    [{"id": 1, "role": str, "name": str, "x": int, "y": int, "w": int, "h": int}, ...]

Always fails soft (returns [] or {"ok": False, "error": ...}) if AT-SPI is
unavailable, times out, or the focused application does not expose an
accessibility tree.

Attribution (MIT License): Pointer-free AT-SPI element addressing (#N) and
direct Action/Component/EditableText invocation are clean-room Python
adaptations inspired by walidboulanouar/freefall (MIT License).
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "push-button",
        "toggle-button",
        "text",
        "entry",
        "password-text",
        "menu-item",
        "link",
        "check-box",
        "radio-button",
        "page-tab",
        "combo-box",
    }
)

_ROLE_ALIASES: Dict[str, str] = {
    "button": "push-button",
    "push-button": "push-button",
    "pushbutton": "push-button",
    "toggle-button": "toggle-button",
    "togglebutton": "toggle-button",
    "text": "text",
    "entry": "entry",
    "password-text": "password-text",
    "passwordtext": "password-text",
    "menu-item": "menu-item",
    "menuitem": "menu-item",
    "check-menu-item": "menu-item",
    "radio-menu-item": "menu-item",
    "link": "link",
    "check-box": "check-box",
    "checkbox": "check-box",
    "radio-button": "radio-button",
    "radiobutton": "radio-button",
    "page-tab": "page-tab",
    "pagetab": "page-tab",
    "tab": "page-tab",
    "combo-box": "combo-box",
    "combobox": "combo-box",
}

DEFAULT_TIMEOUT_MS: float = 110.0
MAX_TIMEOUT_MS: float = 120.0
MAX_ELEMENTS: int = 50
_MIN_VALID_COORD: int = -100_000
_MAX_VALID_COORD: int = 100_000
_IGNORED_APP_TOKENS: Tuple[str, ...] = ("awdive", "awdive-overlay")

_ATSPI_LOCK = threading.Lock()
_ATSPI_MOD: Any = None
_ATSPI_TRIED: bool = False
_ATSPI_ROLE_ENUM_MAP: Dict[Any, str] = {}

_CACHE_LOCK = threading.Lock()
_ELEMENT_CACHE: Dict[int, Any] = {}
_ELEMENT_META_CACHE: Dict[int, Dict[str, Any]] = {}
_CACHE_GENERATION: int = 0
_PRESS_ACTION_NAMES: Tuple[str, ...] = ("click", "press", "activate", "toggle", "jump", "open")


def _refresh_element_cache(entries: List[Tuple[Dict[str, Any], Any]]) -> List[Dict[str, Any]]:
    """Atomically assign 1..N IDs and refresh the bounded AT-SPI element cache."""
    global _CACHE_GENERATION
    bounded = entries[:MAX_ELEMENTS]
    new_refs: Dict[int, Any] = {}
    new_meta: Dict[int, Dict[str, Any]] = {}
    out: List[Dict[str, Any]] = []
    for idx, (raw, node) in enumerate(bounded, start=1):
        item: Dict[str, Any] = {
            "id": idx,
            "role": str(raw.get("role") or ""),
            "name": str(raw.get("name") or ""),
            "x": int(raw.get("x", 0)),
            "y": int(raw.get("y", 0)),
            "w": int(raw.get("w", 0)),
            "h": int(raw.get("h", 0)),
        }
        new_refs[idx] = node
        new_meta[idx] = dict(item)
        out.append(item)
    with _CACHE_LOCK:
        _ELEMENT_CACHE.clear()
        _ELEMENT_CACHE.update(new_refs)
        _ELEMENT_META_CACHE.clear()
        _ELEMENT_META_CACHE.update(new_meta)
        _CACHE_GENERATION += 1
    return out


def clear_element_cache() -> None:
    """Clear all cached AT-SPI element references and metadata."""
    with _CACHE_LOCK:
        _ELEMENT_CACHE.clear()
        _ELEMENT_META_CACHE.clear()


def evict_element_ids(el_ids: Iterable[int]) -> None:
    """Remove specific element IDs (e.g., privacy-masked widgets) from the cache."""
    to_drop: List[int] = []
    for raw_id in el_ids:
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
            to_drop.append(raw_id)
    if not to_drop:
        return
    with _CACHE_LOCK:
        for eid in to_drop:
            _ELEMENT_CACHE.pop(eid, None)
            _ELEMENT_META_CACHE.pop(eid, None)


def get_element_by_id(el_id: int) -> Optional[Dict[str, Any]]:
    """Return cached metadata dict for a 1-based AT-SPI element ID, or None if stale/unknown."""
    if isinstance(el_id, bool):
        return None
    try:
        eid = int(el_id)
    except (TypeError, ValueError):
        return None
    if eid <= 0:
        return None
    with _CACHE_LOCK:
        meta = _ELEMENT_META_CACHE.get(eid)
        return dict(meta) if meta is not None else None


def _resolve_iface(
    node: Any,
    iface_getters: Tuple[str, ...],
    direct_methods: Tuple[str, ...],
) -> Any:
    """Resolve an AT-SPI interface via GI get_*_iface() accessor or direct mock method."""
    for getter_name in iface_getters:
        getter = getattr(node, getter_name, None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                return None
    if any(callable(getattr(node, m, None)) for m in direct_methods):
        return node
    return None


def _pick_press_action_index(action_iface: Any) -> Tuple[Optional[int], str, Optional[str]]:
    """Pick the best Action index (matching click/press/activate, or 0 fallback)."""
    get_n = getattr(action_iface, "get_n_actions", None)
    if not callable(get_n):
        return (0, "", None)
    try:
        n_actions = int(get_n())
    except Exception as exc:
        return (None, "", f"get_n_actions failed: {exc}")
    if n_actions <= 0:
        return (None, "", "element exposes no AT-SPI actions")

    names: List[Tuple[int, str]] = []
    get_name = getattr(action_iface, "get_action_name", None)
    if callable(get_name):
        for i in range(min(n_actions, 16)):
            try:
                nm = str(get_name(i) or "").strip().lower()
            except Exception:
                nm = ""
            names.append((i, nm))

    for preferred in _PRESS_ACTION_NAMES:
        for idx, nm in names:
            if nm == preferred:
                return (idx, nm, None)
    for preferred in _PRESS_ACTION_NAMES:
        for idx, nm in names:
            if preferred in nm:
                return (idx, nm, None)
    first_name = names[0][1] if names else ""
    return (0, first_name, None)


def invoke_element(el_id: int, op: str = "press", text: str = "") -> Dict[str, Any]:
    """Invoke an action directly on a cached AT-SPI element without moving pointer/keyboard.

    Supported operations (pointer-free Background Mode):
      - "press": Atspi.Action.do_action(idx) (matching click/press/activate or index 0)
      - "focus": Atspi.Component.grab_focus()
      - "type":  grab_focus() + Atspi.EditableText.insert_text(...) / set_text_contents(...)

    Strictly fail-soft: always returns {"ok": bool, ...} and never raises.
    """
    if isinstance(el_id, bool):
        return {"ok": False, "error": "invalid element id"}
    try:
        eid = int(el_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid element id"}
    if eid <= 0:
        return {"ok": False, "id": eid, "error": "element id must be >= 1"}

    norm_op = str(op or "press").strip().lower()
    if norm_op not in ("press", "focus", "type"):
        return {"ok": False, "id": eid, "op": norm_op, "error": f"unsupported op '{norm_op}'"}

    with _CACHE_LOCK:
        node = _ELEMENT_CACHE.get(eid)
        meta = dict(_ELEMENT_META_CACHE[eid]) if eid in _ELEMENT_META_CACHE else None

    if node is None:
        return {
            "ok": False,
            "id": eid,
            "op": norm_op,
            "error": f"stale or unknown element id #{eid}",
        }

    try:
        if norm_op == "press":
            action = _resolve_iface(node, ("get_action_iface", "get_action"), ("do_action",))
            if action is None or not callable(getattr(action, "do_action", None)):
                return {
                    "ok": False,
                    "id": eid,
                    "op": "press",
                    "error": "element does not support Atspi.Action",
                }
            act_idx, act_name, pick_err = _pick_press_action_index(action)
            if act_idx is None:
                return {
                    "ok": False,
                    "id": eid,
                    "op": "press",
                    "error": pick_err or "no executable AT-SPI action",
                }
            ok = bool(action.do_action(act_idx))
            if not ok:
                return {
                    "ok": False,
                    "id": eid,
                    "op": "press",
                    "action_index": act_idx,
                    "action_name": act_name,
                    "error": "Atspi.Action.do_action returned False",
                }
            return {
                "ok": True,
                "id": eid,
                "op": "press",
                "action_index": act_idx,
                "action_name": act_name,
                "element": meta,
            }

        if norm_op == "focus":
            comp = _resolve_iface(node, ("get_component_iface", "get_component"), ("grab_focus",))
            if comp is None or not callable(getattr(comp, "grab_focus", None)):
                return {
                    "ok": False,
                    "id": eid,
                    "op": "focus",
                    "error": "element does not support Atspi.Component",
                }
            ok = bool(comp.grab_focus())
            if not ok:
                return {
                    "ok": False,
                    "id": eid,
                    "op": "focus",
                    "error": "Atspi.Component.grab_focus returned False",
                }
            return {"ok": True, "id": eid, "op": "focus", "element": meta}

        # norm_op == "type"
        payload = "" if text is None else str(text)
        focused = False
        try:
            comp = _resolve_iface(node, ("get_component_iface", "get_component"), ("grab_focus",))
            if comp is not None and callable(getattr(comp, "grab_focus", None)):
                focused = bool(comp.grab_focus())
        except Exception:
            focused = False

        edit = _resolve_iface(
            node,
            ("get_editable_text_iface", "get_editable_text"),
            ("insert_text", "set_text_contents"),
        )
        if edit is None:
            return {
                "ok": False,
                "id": eid,
                "op": "type",
                "focused": focused,
                "error": "element does not support Atspi.EditableText",
            }

        pos = 0
        try:
            txt_iface = _resolve_iface(
                node,
                ("get_text_iface", "get_text"),
                ("get_caret_offset", "get_character_count"),
            )
            if txt_iface is not None:
                get_caret = getattr(txt_iface, "get_caret_offset", None)
                caret = -1
                if callable(get_caret):
                    caret = int(get_caret())
                if caret >= 0:
                    pos = caret
                else:
                    get_cnt = getattr(txt_iface, "get_character_count", None)
                    if callable(get_cnt):
                        pos = max(0, int(get_cnt()))
        except Exception:
            pos = 0

        last_err = ""
        insert_fn = getattr(edit, "insert_text", None)
        if callable(insert_fn):
            try:
                byte_len = len(payload.encode("utf-8"))
                if bool(insert_fn(pos, payload, byte_len)):
                    return {
                        "ok": True,
                        "id": eid,
                        "op": "type",
                        "method": "insert_text",
                        "position": pos,
                        "chars": len(payload),
                        "focused": focused,
                        "element": meta,
                    }
                last_err = "Atspi.EditableText.insert_text returned False"
            except Exception as exc:
                last_err = f"insert_text failed: {exc}"

        set_fn = getattr(edit, "set_text_contents", None)
        if callable(set_fn):
            try:
                if bool(set_fn(payload)):
                    return {
                        "ok": True,
                        "id": eid,
                        "op": "type",
                        "method": "set_text_contents",
                        "chars": len(payload),
                        "focused": focused,
                        "element": meta,
                    }
                last_err = last_err or "Atspi.EditableText.set_text_contents returned False"
            except Exception as exc:
                last_err = f"set_text_contents failed: {exc}"

        return {
            "ok": False,
            "id": eid,
            "op": "type",
            "focused": focused,
            "error": last_err or "element does not support Atspi.EditableText insertion",
        }
    except Exception as exc:
        return {
            "ok": False,
            "id": eid,
            "op": norm_op,
            "error": f"AT-SPI invocation error: {exc}",
        }


def _load_atspi() -> Any:
    """Lazily import gi.repository.Atspi 2.0 and configure short DBus timeouts."""
    global _ATSPI_MOD, _ATSPI_TRIED, _ATSPI_ROLE_ENUM_MAP
    with _ATSPI_LOCK:
        if _ATSPI_TRIED:
            return _ATSPI_MOD
        _ATSPI_TRIED = True
        try:
            import gi

            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi  # type: ignore

            if hasattr(Atspi, "set_timeout"):
                try:
                    Atspi.set_timeout(75, 110)
                except Exception:
                    pass
            enum_map: Dict[Any, str] = {}
            role_cls = getattr(Atspi, "Role", None)
            if role_cls is not None:
                pairs = (
                    ("PUSH_BUTTON", "push-button"),
                    ("TOGGLE_BUTTON", "toggle-button"),
                    ("TEXT", "text"),
                    ("ENTRY", "entry"),
                    ("PASSWORD_TEXT", "password-text"),
                    ("MENU_ITEM", "menu-item"),
                    ("CHECK_MENU_ITEM", "menu-item"),
                    ("RADIO_MENU_ITEM", "menu-item"),
                    ("LINK", "link"),
                    ("CHECK_BOX", "check-box"),
                    ("RADIO_BUTTON", "radio-button"),
                    ("PAGE_TAB", "page-tab"),
                    ("COMBO_BOX", "combo-box"),
                )
                for attr, canonical in pairs:
                    val = getattr(role_cls, attr, None)
                    if val is not None:
                        enum_map[val] = canonical
            _ATSPI_ROLE_ENUM_MAP = enum_map
            _ATSPI_MOD = Atspi
        except Exception:
            _ATSPI_MOD = None
        return _ATSPI_MOD


def canonicalize_role(role_name: Optional[str], role_enum: Any = None) -> Optional[str]:
    """Map an AT-SPI role enum or role name string to one of INTERACTIVE_ROLES."""
    if role_enum is not None and role_enum in _ATSPI_ROLE_ENUM_MAP:
        return _ATSPI_ROLE_ENUM_MAP[role_enum]
    if not role_name:
        return None
    norm = str(role_name).strip().lower().replace("_", "-").replace(" ", "-")
    mapped = _ROLE_ALIASES.get(norm, norm)
    return mapped if mapped in INTERACTIVE_ROLES else None


def normalize_bbox(
    x: float,
    y: float,
    w: float,
    h: float,
    region_x: int,
    region_y: int,
    region_w: int,
    region_h: int,
) -> Optional[Tuple[int, int, int, int]]:
    """Clip a logical-pixel bbox to region_bounds and normalize into 0..1000."""
    if region_w <= 0 or region_h <= 0:
        return None
    if w <= 1 or h <= 1:
        return None
    if x < _MIN_VALID_COORD or y < _MIN_VALID_COORD or x > _MAX_VALID_COORD or y > _MAX_VALID_COORD:
        return None

    x1 = max(float(region_x), float(x))
    y1 = max(float(region_y), float(y))
    x2 = min(float(region_x + region_w), float(x + w))
    y2 = min(float(region_y + region_h), float(y + h))
    cw = x2 - x1
    ch = y2 - y1
    if cw <= 1.0 or ch <= 1.0:
        return None

    nx = max(0, min(1000, int(round((x1 - region_x) * 1000.0 / region_w))))
    ny = max(0, min(1000, int(round((y1 - region_y) * 1000.0 / region_h))))
    nw = max(1, min(1000 - nx, int(round(cw * 1000.0 / region_w))))
    nh = max(1, min(1000 - ny, int(round(ch * 1000.0 / region_h))))
    return (nx, ny, nw, nh)


def _node_is_visible(node: Any, atspi_mod: Any) -> bool:
    """Return True if the node reports SHOWING and VISIBLE (or has no state API)."""
    get_state = getattr(node, "get_state_set", None)
    if not callable(get_state):
        return True
    try:
        st = get_state()
    except Exception:
        return False
    if st is None:
        return True
    contains = getattr(st, "contains", None)
    if callable(contains):
        state_type = getattr(atspi_mod, "StateType", None) if atspi_mod is not None else None
        if state_type is not None:
            return bool(contains(state_type.SHOWING) and contains(state_type.VISIBLE))
        return bool(contains("showing") and contains("visible"))
    if isinstance(st, (set, frozenset, list, tuple)):
        low = {str(s).lower() for s in st}
        return "showing" in low and "visible" in low
    return True


def _node_has_active_window(app: Any, atspi_mod: Any) -> bool:
    """Check whether any top-level window child of app has ACTIVE or FOCUSED state."""
    if atspi_mod is None:
        return False
    state_type = getattr(atspi_mod, "StateType", None)
    if state_type is None:
        return False
    try:
        n = min(int(app.get_child_count()), 12)
    except Exception:
        return False
    for i in range(n):
        try:
            win = app.get_child_at_index(i)
            if win is None:
                continue
            st = win.get_state_set()
            if st and (st.contains(state_type.ACTIVE) or st.contains(state_type.FOCUSED)):
                return True
        except Exception:
            continue
    return False


def _infer_wayland_window_offset(app: Any, active_window: Optional[Dict[str, Any]], atspi_mod: Any) -> Tuple[int, int]:
    """Infer (dx, dy) offset when a Wayland toolkit reports window-local extents."""
    if not active_window:
        return (0, 0)
    at = active_window.get("at")
    if not isinstance(at, (list, tuple)) or len(at) < 2:
        return (0, 0)
    wx, wy = int(at[0]), int(at[1])
    if wx == 0 and wy == 0:
        return (0, 0)
    try:
        if app.get_child_count() <= 0:
            return (0, 0)
        win = app.get_child_at_index(0)
        if win is None:
            return (0, 0)
        coord_screen = getattr(getattr(atspi_mod, "CoordType", None), "SCREEN", 0)
        ext = win.get_extents(coord_screen)
        if ext is not None and int(ext.x) == 0 and int(ext.y) == 0 and int(ext.width) > 10:
            return (wx, wy)
    except Exception:
        pass
    return (0, 0)


def _extract_extents(node: Any, atspi_mod: Any) -> Optional[Tuple[float, float, float, float]]:
    get_ext = getattr(node, "get_extents", None)
    if not callable(get_ext):
        return None
    coord_screen = getattr(getattr(atspi_mod, "CoordType", None), "SCREEN", 0)
    try:
        ext = get_ext(coord_screen)
    except Exception:
        return None
    if ext is None:
        return None
    if isinstance(ext, (tuple, list)) and len(ext) >= 4:
        return (float(ext[0]), float(ext[1]), float(ext[2]), float(ext[3]))
    try:
        return (float(ext.x), float(ext.y), float(ext.width), float(ext.height))
    except Exception:
        return None


def collect_from_accessible_root(
    root: Any,
    *,
    region_bounds: Tuple[int, int, int, int],
    max_elements: int = MAX_ELEMENTS,
    deadline: Optional[float] = None,
    offset: Tuple[int, int] = (0, 0),
    max_depth: int = 14,
    max_children_per_node: int = 80,
    atspi_mod: Any = None,
    assign_ids: bool = False,
    update_cache: bool = False,
    node_sink: Optional[List[Tuple[Dict[str, Any], Any]]] = None,
) -> List[Dict[str, Any]]:
    """BFS-traverse an accessible root and return normalized interactive widgets.

    When ``assign_ids`` or ``update_cache`` is True, assigns stable 1-based
    integer ``"id": 1..N`` keys to each widget dict; when ``update_cache`` is
    True, also refreshes the thread-safe ``_ELEMENT_CACHE`` for pointer-free
    Background Mode. Defaults preserve legacy 6-key dict compatibility for
    direct callers.
    """
    cap = max(1, min(MAX_ELEMENTS, int(max_elements)))
    rx, ry, rw, rh = region_bounds
    ox, oy = offset
    out: List[Dict[str, Any]] = []
    local_pairs: List[Tuple[Dict[str, Any], Any]] = []
    seen: Set[Tuple[str, str, int, int, int, int]] = set()
    queue: deque[Tuple[Any, int]] = deque([(root, 0)])
    visited_nodes = 0
    max_nodes = 1200

    while queue and len(out) < cap and visited_nodes < max_nodes:
        if deadline is not None and time.monotonic() >= deadline:
            break
        node, depth = queue.popleft()
        visited_nodes += 1
        if node is None or depth > max_depth:
            continue

        role_enum = None
        role_name = None
        canonical = None
        get_role = getattr(node, "get_role", None)
        if callable(get_role):
            try:
                role_enum = get_role()
            except Exception:
                role_enum = None
        if role_enum is not None:
            canonical = _ATSPI_ROLE_ENUM_MAP.get(role_enum)
        if canonical is None and (atspi_mod is None or role_enum is None):
            get_role_name = getattr(node, "get_role_name", None)
            if callable(get_role_name):
                try:
                    role_name = get_role_name()
                except Exception:
                    role_name = None
            canonical = canonicalize_role(role_name, role_enum)
        if canonical is not None and _node_is_visible(node, atspi_mod):
            ext = _extract_extents(node, atspi_mod)
            if ext is not None:
                norm = normalize_bbox(ext[0] + ox, ext[1] + oy, ext[2], ext[3], rx, ry, rw, rh)
                if norm is not None:
                    name = ""
                    try:
                        raw_name = node.get_name() or ""
                        name = " ".join(str(raw_name).split())[:80]
                    except Exception:
                        name = ""
                    if not name:
                        try:
                            get_desc = getattr(node, "get_description", None)
                            if callable(get_desc):
                                name = " ".join(str(get_desc() or "").split())[:80]
                        except Exception:
                            pass
                    key = (canonical, name, norm[0], norm[1], norm[2], norm[3])
                    if key not in seen:
                        seen.add(key)
                        item: Dict[str, Any] = {
                            "role": canonical,
                            "name": name,
                            "x": norm[0],
                            "y": norm[1],
                            "w": norm[2],
                            "h": norm[3],
                        }
                        if assign_ids and not update_cache:
                            item = {"id": len(out) + 1, **item}
                        out.append(item)
                        if node_sink is not None:
                            node_sink.append((item, node))
                        if update_cache:
                            local_pairs.append((item, node))
                        if len(out) >= cap:
                            break

        if depth >= max_depth:
            continue

        try:
            child_count = int(node.get_child_count())
        except Exception:
            continue
        limit = min(max(0, child_count), max_children_per_node)
        for idx in range(limit):
            if deadline is not None and time.monotonic() >= deadline:
                break
            try:
                child = node.get_child_at_index(idx)
            except Exception:
                continue
            if child is not None:
                queue.append((child, depth + 1))

    if update_cache:
        return _refresh_element_cache(local_pairs)
    return out


def _select_target_apps(
    desktop: Any,
    atspi_mod: Any,
    active_window: Optional[Dict[str, Any]],
    visible_pids: Optional[Iterable[int]],
    include_fallback_apps: bool,
    deadline: float,
) -> List[Tuple[Any, Tuple[int, int]]]:
    """Return ordered list of (app, offset) prioritizing the focused application."""
    try:
        app_count = min(int(desktop.get_child_count()), 64)
    except Exception:
        return []

    active_pid = int((active_window or {}).get("pid") or 0)
    active_cls = str((active_window or {}).get("class") or "").strip().lower()
    active_title = str((active_window or {}).get("title") or "").strip().lower()
    vis_pid_set = {int(p) for p in (visible_pids or []) if p}

    primary: List[Tuple[Any, Tuple[int, int]]] = []
    secondary: List[Tuple[Any, Tuple[int, int]]] = []

    for i in range(app_count):
        if time.monotonic() >= deadline:
            break
        try:
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            if int(app.get_child_count()) <= 0:
                continue
            app_name = str(app.get_name() or "").strip()
            app_name_low = app_name.lower()
            if any(tok in app_name_low for tok in _IGNORED_APP_TOKENS):
                continue
            try:
                pid = int(app.get_process_id())
            except Exception:
                pid = 0
        except Exception:
            continue

        matched_active = False
        if active_pid > 0 and pid == active_pid:
            matched_active = True
        elif active_cls and app_name_low and (active_cls in app_name_low or app_name_low in active_cls):
            matched_active = True
        elif active_title and app_name_low and len(app_name_low) >= 3 and app_name_low in active_title:
            matched_active = True
        elif _node_has_active_window(app, atspi_mod):
            matched_active = True

        if matched_active:
            off = _infer_wayland_window_offset(app, active_window, atspi_mod)
            primary.append((app, off))
        elif include_fallback_apps:
            if not vis_pid_set or pid in vis_pid_set or app_name_low in ("waybar", "swaync", "rofi", "wofi"):
                secondary.append((app, (0, 0)))

    return primary + secondary


def _collect_sync(
    region_bounds: Tuple[int, int, int, int],
    active_window: Optional[Dict[str, Any]],
    visible_pids: Optional[Iterable[int]],
    max_elements: int,
    deadline: float,
    include_fallback_apps: bool,
    out_sink: Optional[List[Dict[str, Any]]] = None,
    pair_sink: Optional[List[Tuple[Dict[str, Any], Any]]] = None,
    refreshed_flag: Optional[List[bool]] = None,
) -> List[Dict[str, Any]]:
    atspi_mod = _load_atspi()
    if atspi_mod is None:
        return []
    try:
        desktop = atspi_mod.get_desktop(0)
        if desktop is None:
            return []
    except Exception:
        return []

    targets = _select_target_apps(desktop, atspi_mod, active_window, visible_pids, include_fallback_apps, deadline)
    if not targets:
        _refresh_element_cache([])
        if refreshed_flag is not None:
            refreshed_flag.append(True)
        return []

    cap = max(1, min(MAX_ELEMENTS, int(max_elements)))
    collected: List[Dict[str, Any]] = out_sink if out_sink is not None else []
    pairs: List[Tuple[Dict[str, Any], Any]] = pair_sink if pair_sink is not None else []
    seen: Set[Tuple[str, str, int, int, int, int]] = set()

    for app, offset in targets:
        if len(collected) >= cap or time.monotonic() >= deadline:
            break
        remaining = cap - len(collected)
        app_pairs: List[Tuple[Dict[str, Any], Any]] = []
        collect_from_accessible_root(
            app,
            region_bounds=region_bounds,
            max_elements=remaining,
            deadline=deadline,
            offset=offset,
            atspi_mod=atspi_mod,
            node_sink=app_pairs,
        )
        for item, node in app_pairs:
            key = (item["role"], item["name"], item["x"], item["y"], item["w"], item["h"])
            if key not in seen:
                seen.add(key)
                el_id = len(collected) + 1
                tagged = {"id": el_id, **item}
                collected.append(tagged)
                pairs.append((tagged, node))
                if len(collected) >= cap:
                    break
        # If the focused app itself returned widgets, do not dilute with other apps.
        if collected and offset != (0, 0):
            break
        if collected and active_window:
            try:
                if int(app.get_process_id()) == int(active_window.get("pid") or 0):
                    break
            except Exception:
                pass

    result = _refresh_element_cache(pairs[:cap])
    if refreshed_flag is not None:
        refreshed_flag.append(True)
    return result


class _NonQueuingBudgetRunner:
    """Single-flight daemon thread runner enforcing a strict wall-clock budget.

    If a previous AT-SPI DBus call is still stuck in C code, new requests fail
    soft immediately ([]) instead of spawning unbounded threads.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy = False

    def run(
        self,
        fn: Any,
        timeout_s: float,
        partial_sink: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            if self._busy:
                return []
            self._busy = True

        done = threading.Event()
        result_box: List[List[Dict[str, Any]]] = []

        def _worker() -> None:
            try:
                res = fn()
                if isinstance(res, list):
                    result_box.append(res)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._busy = False
                done.set()

        t = threading.Thread(target=_worker, name="awdive-atspi", daemon=True)
        t.start()
        if not done.wait(timeout=max(0.005, timeout_s)):
            return list(partial_sink[:MAX_ELEMENTS]) if partial_sink else []
        return result_box[0] if result_box else (list(partial_sink[:MAX_ELEMENTS]) if partial_sink else [])


_RUNNER = _NonQueuingBudgetRunner()


def collect_atspi_elements(
    *,
    region_bounds: Tuple[int, int, int, int] = (0, 0, 1920, 1080),
    active_window: Optional[Dict[str, Any]] = None,
    visible_pids: Optional[Iterable[int]] = None,
    max_elements: int = MAX_ELEMENTS,
    timeout_ms: float = DEFAULT_TIMEOUT_MS,
    include_fallback_apps: bool = True,
) -> List[Dict[str, Any]]:
    """Collect up to 50 normalized 0..1000 interactive AT-SPI elements within <=120ms.

    Each returned element carries a stable 1-based integer ``"id": 1..N`` backed
    by the thread-safe ``_ELEMENT_CACHE`` for pointer-free Background Mode.
    Always fails soft and returns [] on timeout, missing AT-SPI, or DBus errors.
    """
    # Ensure GI/Atspi module is loaded before starting the DBus traversal budget.
    if _load_atspi() is None:
        return []
    budget_ms = max(5.0, min(MAX_TIMEOUT_MS, float(timeout_ms)))
    timeout_s = budget_ms / 1000.0
    walk_deadline = time.monotonic() + max(0.004, timeout_s - 0.012)
    partial: List[Dict[str, Any]] = []
    partial_pairs: List[Tuple[Dict[str, Any], Any]] = []
    refreshed_flag: List[bool] = []
    try:
        res = _RUNNER.run(
            lambda: _collect_sync(
                region_bounds=region_bounds,
                active_window=active_window,
                visible_pids=visible_pids,
                max_elements=max_elements,
                deadline=walk_deadline,
                include_fallback_apps=include_fallback_apps,
                out_sink=partial,
                pair_sink=partial_pairs,
                refreshed_flag=refreshed_flag,
            ),
            timeout_s=timeout_s,
            partial_sink=partial,
        )
        if not refreshed_flag and partial_pairs:
            return _refresh_element_cache(list(partial_pairs))
        return res
    except Exception:
        return []
