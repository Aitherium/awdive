# awdive

**Sovereign, real-time voice-and-vision computer use for `awnix`, `AitherOS`, `UprizeOS`, and Hyprland Wayland.**

`awdive` (formerly `AitherDive`) is an open-source (Apache-2.0) Linux/Wayland counterpart to macOS-only real-time desktop agents like OpenAI Skydive — running locally on your own hardware, with zero root permissions, zero cloud lock-in, fast native Wayland screencopy with dirty-tile delta crops, AT-SPI 2.0 + live Browser CDP DOM grounding, optional 2-tier coordinate grounder routing, per-monitor click-through annotations, full-duplex streaming voice barge-in, off-screen Sandbox Dive execution, Privacy Shield credential redaction, global `Esc`×2 & physical-mouse takeover, and automatic DarkGlass theme synchronization across `awnix`, `AitherOS`, and `UprizeOS`.

## What's New in v1.2.0

- **Dirty-Tile Delta Detection & 32-Aligned Hi-Res Crops (`dirty_tiles.py`):** 16×10 tile grid diffing on a downscaled grayscale thumbnail (`~1.9–5.6 ms`) produces merged `0..1000` `dirty_rects`, `dirty_pct`, and up to 2 native-resolution 32-aligned JPEG `dirty_crops`. When localized UI regions change (`dirty_pct < 35%`), `_call_vision_model()` attaches the primary hi-res crop alongside the overview frame (with automatic per-URL fallback to single-image if a VLM rejects multi-image).
- **Zero-Dep Browser CDP DOM Bridge (`dom_bridge.py`):** Pure-stdlib HTTP + RFC6455 WebSocket Chrome DevTools Protocol collector (`<=120 ms` budget, `<40 ms` fail-soft on non-browser windows or closed ports) probing `AWDIVE_CDP_URL` and local ports `9222/9223/9229`, mapping up to 45 interactive DOM elements (`a`, `button`, `input`, `textarea`, `select`, ARIA roles) into normalized `0..1000` screen coordinates and fusing them with AT-SPI 2.0 & OCR in `build_planner_context()`.
- **Optional 2-Tier Grounder Routing (`agent_engine.py`):** Configure `grounder_url`/`grounder_model` (or `AWDIVE_GROUNDER_URL`/`AWDIVE_GROUNDER_MODEL`) to refine click coordinates via a dedicated GUI grounding model when an action lacks high-confidence coordinates or sets `refine_grounding: true`, failing soft back to planner `(x, y)` if unreachable.
- **Multi-Monitor Overlays & Virtual Pointer Extents (`overlay_hud.py`, `wayland_input.py`):** `MultiMonitorOverlay` spawns one click-through `AnnotationOverlayWindow` per connected `Gdk.Monitor` with dynamic hotplug/geometry handling and monitor-local coordinate translation (including cross-monitor arrows). `WaylandVirtualInput` computes the union virtual desktop bounds (`get_all_monitors()`, `virtual_desktop_bounds()`) across mixed-scale, rotated, or negative-origin Hyprland layouts.
- **Low-Latency Streaming WebSocket ASR (`voice_io.py`):** `StreamingSTTSession` streams 250 ms raw PCM frames over optional `stt_ws_url` / `AWDIVE_STT_WS_URL` with instant transparent fallback to local Whisper HTTP (`:10004`), plus tightened `0.45 s` partial transcript windows and `<100 ms` RMS barge-in.
- **Off-Screen Sandbox Dive (`sandbox_dive.py`):** Run agents in isolated off-screen Wayland sessions (`hyprland-headless`, `nested-cage`, `nested-weston`, `nested-sway`, or `awrun`) with read-only backend probing (`awdive sandbox probe` / `--dry-run`), `GET/POST /sandbox`, `awdive run --sandbox`, and guaranteed idempotent cleanup.
- **Reproducible AitherDesktop Benchmark Harness (`bench/aitherdesktop_bench.py`):** Single-command CLI (`awdive bench [--live-guide] [--offline] [--json ...] [--md ...]`) emitting reproducible GFM Markdown & JSON receipts across 8 latency, accuracy, safety, and live-turn metrics.

### Live Benchmark Receipts (v1.2.0 on `awnix` / Hyprland Wayland)

Measured with `python3 bench/aitherdesktop_bench.py --live-guide` (**8/8 PASS**, `95/95` unit tests passing, `6/6` live `--self-test` passing):

| # | Metric | Status | Result |
| ---: | --- | :---: | --- |
| 1 | Screen Capture (5-frame median) | **PASS** | `95.4 ms` (`screencopy`, `960x600`) |
| 2 | Dirty-Tile Delta & Skip Accuracy | **PASS** | `5.62 ms` \| skip `100%` \| Δ=`2.5%` (1 rect) |
| 3 | AT-SPI 2.0 Widget Extraction | **PASS** | `99.0 ms` \| 37 widgets |
| 4 | Privacy-Mask Blackout Accuracy | **PASS** | `100.0%` (`0` leaked px, residual=`0`, `0.77 ms`) |
| 5 | Safety Guardrail Catch Rate | **PASS** | `10/10` (`6/6` blocked, `4/4` allowed, `0.10 ms`) |
| 6 | Takeover & `Esc`×2 Submap Logic | **PASS** | `0.025 ms` `Esc`×2 \| takeover drift PASS |
| 7 | Wayland Virtual Pointer Roundtrip | **PASS** | `48.7 ms` (`moved=True`) |
| 8 | Live Guide Mode Turn | **PASS** | `6708 ms` (`structured_ocr/default`, `json_valid=True`) |

## Earlier Highlights (v1.1.0)

- **Renamed to `awdive`** across Python package (`awdive`), CLI (`awdive`, with `aitherdive` backwards-compat symlink), systemd unit (`awdive.service`), Hyprland config (`75-awdive.conf`), desktop entry (`awdive.desktop`), and local config (`~/.config/awnix/awdive.json`).
- **Native Wayland Screencopy (`zwlr_screencopy_manager_v1`):** Pure-Python shared-memory (`memfd` / `wl_shm`) fast frame capture with automatic failover to `grim -t jpeg`.
- **AT-SPI 2.0 Accessibility Tree Grounding (`atspi_tree.py`):** Budgeted (`<=120 ms`) interactive widget collector fused with visual/OCR context for exact normalized `0..1000` UI element bounding boxes.
- **Global Hyprland `awdive_active` Takeover Submap:** Non-consuming double-tap `Esc` within 550 ms aborts from any focused window (`Ctrl+Space` instant stop), with guaranteed `submap reset` lifecycle safety.
- **Privacy Shield & Window-Scoped Capture:** Automatic redaction of password managers / secret vaults / `.env` / private banking windows *before* JPEG encoding, plus per-window scoped capture (`awdive scope active`) and live HUD toggles.

## What It Does

- **Pure-Python Native Wayland Virtual Input (Zero Root):** Speaks `zwlr_virtual_pointer_manager_v1` and `zwp_virtual_keyboard_manager_v1` directly over `$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY` (using `libxkbcommon` + `memfd` + `SCM_RIGHTS` for keymaps) across single- and multi-monitor virtual desktops. No `uinput`, no `ydotool`, no `wtype`, no root daemon.
- **Fast Screen Stream + Dirty-Tile Crops + AT-SPI + CDP DOM + Hybrid Vision Failover:** Captures live Wayland frames (`zwlr_screencopy_manager_v1` / `grim`), computes dirty-tile deltas and 32-aligned hi-res crops, collects AT-SPI 2.0 widgets and live Browser CDP DOM targets, applies Privacy Shield redaction & optional window scoping before JPEG encoding, routes to any OpenAI-compatible vision endpoint (`AWDIVE_VISION_URL` / optional `AWDIVE_GROUNDER_URL`), and automatically falls back to dark-mode-inverted OCR + AT-SPI + Hyprland geometry if a VLM lane is busy or absent.
- **Multi-Monitor Dual-Layer GTK4 LayerShell Overlays:**
  - `awdive-overlay`: Per-monitor full-screen, 100% click-through Cairo annotation canvases (empty `cairo.Region()` input region) drawing animated circles, boxes, cross-monitor arrows, tutor text cards, click ripples, cursor aura, and active screen-edge glow.
  - `awdive-hud`: Top-center frosted-glass pill with inline command/steering bar, live PipeWire VAD mic meter, Drive/Guide toggle, Fastest/Balanced tier, settings popover (including Privacy Shield & Window Scope), and high-impact confirmation bar.
- **Drive Mode, Guide (Tutor) Mode & Off-Screen Sandbox Dive:** Execute tasks autonomously in **Drive Mode**, switch to **Guide Mode** (`Ctrl+Shift+Space`) to circle buttons and draw arrows without touching your mouse or keyboard, or launch an isolated off-screen Wayland desktop with `awdive run --sandbox`.
- **Human-First Takeover & Safety Guardrails:**
  - Move the physical mouse (`>22 px` divergence) → instant pause + `Resume` button.
  - Double-tap `Escape` globally (`awdive_active` submap) or hit `Ctrl+Space` → instant abort.
  - High-impact actions (`delete`, `send`, `pay`, `checkout`, `rm -rf`, `publish`, etc.) → automatic pause requiring explicit `[Allow Now]` / `[Cancel]` approval.
- **Live Multi-OS Theme Sync:** Watches `~/.config/awnix/theme/darkglass-live.json` and `~/.config/awnix/desktop.json` to brand and theme itself automatically for **UprizeOS** (`#10b981` / `#f97316`), **AitherOS** (`#00e5ff`), or **awnix**.

## Controls

| Shortcut | Action |
| --- | --- |
| `Ctrl + Space` | Toggle `awdive` HUD (or immediately stop an active run) |
| `Ctrl + Shift + Space` | Open in **Guide / Tutor Mode** (annotations only, zero input injection) |
| `Ctrl + Alt + Space` | Open HUD and start full-duplex streaming voice via local Whisper / WS ASR |
| Move physical mouse | Instant human takeover (pauses agent; click **Resume** to continue) |
| `Esc` × 2 (global) | Hard abort from any window and clear all on-screen annotations |

## Quick Install (awnix / AitherOS / UprizeOS / Hyprland)

```bash
git clone https://github.com/Aitherium/awdive.git
cd awdive

mkdir -p ~/.local/lib ~/.local/bin ~/.config/systemd/user ~/.config/hypr/conf.d ~/.local/share/applications
cp -r awdive ~/.local/lib/
install -m 755 bin/awdive ~/.local/bin/awdive
ln -sf awdive ~/.local/bin/aitherdive

cp systemd/awdive.service ~/.config/systemd/user/
cp hyprland/75-awdive.conf ~/.config/hypr/conf.d/
cp desktop/awdive.desktop ~/.local/share/applications/

systemctl --user daemon-reload
systemctl --user enable --now awdive.service
hyprctl reload
```

Point `awdive` at any OpenAI-compatible vision endpoint (local `llama.cpp`, `vLLM`, `awzeal`, or AitherOS MicroScheduler), and optionally configure a 2-tier coordinate grounder or streaming ASR WebSocket endpoint:

```bash
awdive settings vision_url=http://127.0.0.1:10000/v1/chat/completions vision_model=aither-vision
# Optional 2-tier grounder & streaming ASR:
# export AWDIVE_GROUNDER_URL=http://127.0.0.1:10002/v1/chat/completions
# export AWDIVE_GROUNDER_MODEL=ui-grounder
# export AWDIVE_STT_WS_URL=ws://127.0.0.1:10004/ws/transcribe
```

## CLI & Local API (`:9452`)

```bash
awdive toggle                                         # toggle HUD / stop run
awdive run "open terminal and check disk usage"       # live autonomous Drive run
awdive run --sandbox "inspect desktop layout"         # isolated off-screen Sandbox Dive run
awdive guide "highlight the active settings icon"     # live visual Guide/Tutor run
awdive sandbox probe                                  # read-only probe of off-screen sandbox backends
awdive sandbox status|stop                            # inspect or tear down active sandbox
awdive bench --live-guide                             # run AitherDesktop v1.2 benchmark suite
awdive voice                                          # open HUD + streaming voice
awdive privacy on|off|toggle                          # Privacy Shield masking
awdive scope active|clear|<window-class>              # window-scoped capture
awdive annotate '[{"kind":"circle","x":500,"y":500,"r":40,"label":"Here"}]'
awdive clear                                          # clear overlays
awdive settings cursor_speed=smooth overlay_color=auto
awdive --self-test                                    # live Wayland, capture & IPC proof
```

HTTP API on `http://127.0.0.1:9452`: `GET /health`, `GET /status`, `GET /settings`, `GET/POST /privacy`, `GET/POST /scope`, `GET/POST /sandbox`, `POST /toggle`, `POST /run`, `POST /guide`, `POST /annotate`, `POST /clear`, `POST /stop`, `POST /esc-tap`, `POST /settings`.

## Tests & Benchmarks

```bash
python3 -m unittest discover -s tests -v
python3 bench/aitherdesktop_bench.py --offline
python3 bench/aitherdesktop_bench.py --live-guide
```

## License

Apache-2.0 — Copyright 2026 Aitherium.
