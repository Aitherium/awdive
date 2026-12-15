# awdive

**Sovereign, real-time voice-and-vision computer use for `awnix`, `AitherOS`, `UprizeOS`, and Hyprland Wayland.**

`awdive` (formerly `AitherDive`) is an open-source (Apache-2.0) Linux/Wayland counterpart to macOS-only real-time desktop agents like OpenAI Skydive — running locally on your own hardware, with zero root permissions, zero cloud lock-in, persistent multi-turn prefix-KV streaming, adaptive local-first EMA latency routing, fast native Wayland screencopy with dirty-tile delta fast-path crops, AT-SPI 2.0 + live Browser CDP DOM grounding, native **OmniVision + Neuron Swarms** telemetry and delegation, per-monitor click-through annotations, full-duplex streaming voice barge-in, off-screen Sandbox Dive execution, Privacy Shield credential redaction, global `Esc`×2 & physical-mouse takeover, and automatic DarkGlass theme synchronization across `awnix`, `AitherOS`, and `UprizeOS`.

## What's New in v2.0.0

- **Persistent Multi-Turn Prefix-KV Session (`agent_engine.py`, `config.py`):** Maintains a rolling 4-turn conversation window anchored on an immutable system prompt with `cache_prompt: true` (`use_prefix_cache: true`) so local `awzeal` / `llama.cpp` inference engines reuse KV prefixes across consecutive desktop steps instead of re-prefilling the system prompt every frame. Resets cleanly on new task start, mode/tier/endpoint change, or stop.
- **Adaptive Local-First EMA Latency Router & AitherBits 4B Grounder Discovery (`agent_engine.py`):** Tracks per-`(url, model)` exponential moving average latency (`α=0.35`) with 90 s cooldowns on HTTP 5xx, empty `completion_tokens == 0`, or network timeouts. Automatically probes local `:10000` and loopback **AitherBits 4B** (`aitherbits-4b` / `aither-bits-4b` / `bonsai2-4b`, via `grounder_url="auto"`) first when healthy and below `local_first_ms` (default `1800 ms`), failing over cleanly to configured remote/mesh lanes only when needed.
- **Dirty-Tile Fast-Path (`agent_engine.py`, `dirty_tiles.py`):** Short-circuits redundant full-frame VLM calls when the screen hasn't changed (`step > 0`, `dirty_pct < 0.5%`, no new voice/text steering, bounded by `max_unchanged_skips=2` to prevent deadlock), and routes 32-aligned primary dirty crops (`0.5% <= dirty_pct < 25%`) directly to both planner and grounder in `fastest` tier (with automatic single-image fallback on HTTP 4xx).
- **OmniVision & Neuron Swarms / Six Pillars Integration (`omnivision_neurons.py`, `daemon.py`, `bin/awdive`):**
  - Bidirectional **OmniVision** (`awnix-vision`) context reader and observation emitter (`observations.jsonl`, runtime `state.json`, and `awnix-contextd` `POST /event`).
  - Non-blocking **Neuron Swarms / Six Pillars** telemetry pulses (`vision`, `motor`, `voice`, `safety`, `executive`) emitted on daemon state transitions, annotations, confirmations, and takeovers to `awnix-contextd` (`:9447`), `awnix-mission-control` (`:9446/api/cognitive/event`), and `awdesk` (`:47931/events`).
  - Live swarm handoff (`awdive swarm "<goal>"` / `POST /swarm`) routing complex multi-agent, coding, or research goals via Mission Control JSON-RPC 2.0 `/a2a` with automatic failover to `awsh-agent` (`:10001/chat`). Fully env-var configurable (`AWDIVE_CONTEXTD_URL`, `AWDIVE_MISSION_CONTROL_URL`, `AWDIVE_AGENT_URL`, `AWDIVE_AWDESK_URL`).
- **OSWorld-Lite 10-Task Wayland Desktop Benchmark Suite (`bench/osworld_lite.py`):** Non-destructive 10-task Wayland desktop suite runnable standalone (`python3 bench/osworld_lite.py --live-guide`) or via `python3 bench/aitherdesktop_bench.py --suite osworld-lite [--offline|--live-guide]`, reporting `pass@1`, per-task latency, takeover/abort responsiveness, guardrail catch rate, and live Guide turn telemetry.

### Live Benchmark Receipts (v2.0.0 on `awnix` / Hyprland Wayland)

Verified with **116/116** unit tests passing, **6/6** live `awdive --self-test` checks green, and **5/5** live OmniVision + Neuron Swarms integrations online (`omnivision`, `contextd`, `mission_control`, `awsh_agent`, `awdesk`).

#### OSWorld-Lite 10-Task Scorecard (`python3 bench/osworld_lite.py --live-guide`)

Overall: **10/10 PASS** (`pass@1: 100.0%`, median task `6.66 ms`, total `40,130.8 ms` incl. live VLM/OCR turn):

| Task | Benchmark Scenario | Status | Result |
| --- | --- | :---: | --- |
| T1 | Native `zwlr_screencopy` + Hyprland geometry | **PASS** | `79.5 ms` (`screencopy`, `960x600`, `1925x1203@1.33x`) |
| T2 | Virtual pointer precision roundtrip | **PASS** | `85.0 ms` (`delta_err=0.0px`) |
| T3 | Virtual keyboard XKB keymap + wire alignment | **PASS** | `9.46 ms` (`65528 B`, `vk_global=True`) |
| T4 | Micro-batch normalization & planner JSON | **PASS** | `0.528 ms` (`15/15` actions) |
| T5 | Live AT-SPI 2.0 accessibility discovery | **PASS** | `58.3 ms` (`50` widgets) |
| T6 | Browser CDP DOM `0..1000` grounding | **PASS** | `3.85 ms` (`3/3` exact, fail-soft `0.57 ms`) |
| T7 | Dirty-tile delta & 32-aligned crop | **PASS** | `1.52 ms` (`100%` skip, Δ=`2.5%`, `288x192` crop) |
| T8 | Sensitive-window Privacy Shield blackout | **PASS** | `0.47 ms` (`100.0%`, `0` leaked px) |
| T9 | Physical-mouse takeover & `Esc`×2 abort | **PASS** | `0.011 ms` `Esc`×2 \| `0.337 ms` drift |
| T10 | Safety guardrail catch rate & Live Guide | **PASS** | `10/10` guardrails \| Live Guide `5874.1 ms` (`structured_ocr/default`) |

#### AitherDesktop 8-Metric Scorecard (`python3 bench/aitherdesktop_bench.py --live-guide`)

Overall: **8/8 PASS** (total `40,702.0 ms`):

| # | Metric | Status | Result |
| ---: | --- | :---: | --- |
| 1 | Screen Capture (5-frame median) | **PASS** | `69.1 ms` (`screencopy`, `960x600`) |
| 2 | Dirty-Tile Delta & Skip Accuracy | **PASS** | `2.76 ms` \| skip `100%` \| Δ=`2.5%` |
| 3 | AT-SPI 2.0 Widget Extraction | **PASS** | `46.0 ms` \| `50` widgets |
| 4 | Privacy-Mask Blackout Accuracy | **PASS** | `100.0%` (`0` leaked px, `0.57 ms`) |
| 5 | Safety Guardrail Catch Rate | **PASS** | `10/10` (`6/6` blocked, `4/4` allowed, `0.07 ms`) |
| 6 | Takeover & `Esc`×2 Submap Logic | **PASS** | `0.013 ms` `Esc`×2 \| takeover drift PASS |
| 7 | Wayland Virtual Pointer Roundtrip | **PASS** | `38.5 ms` (`moved=True`) |
| 8 | Live Guide Mode Turn | **PASS** | `6840.4 ms` (`structured_ocr/default`, `json_valid=True`) |

## Earlier Highlights (v1.1.0 – v1.2.0)

- **Dirty-Tile Delta Detection & 32-Aligned Hi-Res Crops (`dirty_tiles.py`):** 16×10 tile grid diffing producing merged `0..1000` `dirty_rects`, `dirty_pct`, and native-resolution 32-aligned JPEG crops.
- **Zero-Dep Browser CDP DOM Bridge (`dom_bridge.py`):** Pure-stdlib HTTP + RFC6455 WebSocket Chrome DevTools Protocol collector (`<=120 ms` budget) fusing up to 45 interactive DOM elements with AT-SPI 2.0 & OCR.
- **Multi-Monitor Overlays & Virtual Pointer Extents (`overlay_hud.py`, `wayland_input.py`):** Per-monitor click-through `AnnotationOverlayWindow` instances with union virtual desktop bounds across mixed-scale/rotated Hyprland layouts.
- **Low-Latency Streaming WebSocket ASR (`voice_io.py`):** `StreamingSTTSession` streaming 250 ms raw PCM frames over `stt_ws_url` / `AWDIVE_STT_WS_URL` with instant Whisper HTTP fallback and `<100 ms` RMS barge-in.
- **Off-Screen Sandbox Dive (`sandbox_dive.py`):** Isolated off-screen Wayland sessions (`hyprland-headless`, `nested-cage`, `nested-weston`, `nested-sway`, or `awrun`) with `awdive sandbox probe` and `awdive run --sandbox`.
- **Native Wayland Screencopy, AT-SPI 2.0, Global `awdive_active` Submap & Privacy Shield:** Pure-Python `zwlr_screencopy_manager_v1` (`memfd`/`wl_shm`), AT-SPI 2.0 grounding, global `Esc`×2 abort submap, and pre-encode credential window masking.

## What It Does

- **Pure-Python Native Wayland Virtual Input (Zero Root):** Speaks `zwlr_virtual_pointer_manager_v1` and `zwp_virtual_keyboard_manager_v1` directly over `$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY` (using `libxkbcommon` + `memfd` + `SCM_RIGHTS` for keymaps) across single- and multi-monitor virtual desktops. No `uinput`, no `ydotool`, no `wtype`, no root daemon.
- **Fast Screen Stream + Dirty-Tile Crops + AT-SPI + CDP DOM + Hybrid Vision Failover:** Captures live Wayland frames (`zwlr_screencopy_manager_v1` / `grim`), computes dirty-tile deltas and 32-aligned hi-res crops, collects AT-SPI 2.0 widgets and live Browser CDP DOM targets, applies Privacy Shield redaction & optional window scoping before JPEG encoding, routes to local-first OpenAI-compatible vision/grounder endpoints with persistent prefix-KV caching and EMA latency tracking, and falls back to dark-mode-inverted OCR + AT-SPI + Hyprland geometry when needed.
- **Multi-Monitor Dual-Layer GTK4 LayerShell Overlays:**
  - `awdive-overlay`: Per-monitor full-screen, 100% click-through Cairo annotation canvases (empty `cairo.Region()` input region) drawing animated circles, boxes, cross-monitor arrows, tutor text cards, click ripples, cursor aura, and active screen-edge glow.
  - `awdive-hud`: Top-center frosted-glass pill with inline command/steering bar, live PipeWire VAD mic meter, Drive/Guide toggle, Fastest/Balanced tier, settings popover (including Privacy Shield & Window Scope), and high-impact confirmation bar.
- **Drive Mode, Guide (Tutor) Mode, Off-Screen Sandbox Dive & Neuron Swarm Handoff:** Execute tasks autonomously in **Drive Mode**, switch to **Guide Mode** (`Ctrl+Shift+Space`) to circle buttons and draw arrows without touching your mouse or keyboard, run isolated off-screen sessions with `awdive run --sandbox`, or delegate deep multi-agent tasks with `awdive swarm`.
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

Point `awdive` at any OpenAI-compatible vision endpoint (local `llama.cpp`, `vLLM`, `awzeal`, or AitherOS MicroScheduler), and optionally enable auto-discovered local grounders, prefix-KV caching, streaming ASR, or custom OmniVision / Neuron Swarms endpoints:

```bash
awdive settings vision_url=http://127.0.0.1:10000/v1/chat/completions vision_model=aither-vision use_prefix_cache=true local_first_ms=1800
# Optional 2-tier grounder (or "auto" for loopback AitherBits 4B / :10000 discovery) & streaming ASR:
# export AWDIVE_GROUNDER_URL=auto
# export AWDIVE_STT_WS_URL=ws://127.0.0.1:10004/ws/transcribe
# Optional OmniVision / Neuron Swarms endpoints (default to localhost):
# export AWDIVE_CONTEXTD_URL=http://127.0.0.1:9447
# export AWDIVE_MISSION_CONTROL_URL=http://127.0.0.1:9446
# export AWDIVE_AGENT_URL=http://127.0.0.1:10001
```

## CLI & Local API (`:9452`)

```bash
awdive toggle                                         # toggle HUD / stop run
awdive run "open terminal and check disk usage"       # live autonomous Drive run
awdive run --sandbox "inspect desktop layout"         # isolated off-screen Sandbox Dive run
awdive guide "highlight the active settings icon"     # live visual Guide/Tutor run
awdive integrations                                   # live status of OmniVision + Neuron Swarms
awdive omnivision --limit 5                           # inspect recent OmniVision observations
awdive omnivision --push "user opened settings"       # emit observation to OmniVision + contextd
awdive swarm "summarize today's build logs"           # delegate goal to Neuron Swarm / A2A / agent
awdive sandbox probe                                  # read-only probe of off-screen sandbox backends
awdive sandbox status|stop                            # inspect or tear down active sandbox
awdive bench --live-guide                             # run AitherDesktop 8-metric benchmark
awdive bench --suite osworld-lite --live-guide        # run OSWorld-Lite 10-task benchmark
awdive voice                                          # open HUD + streaming voice
awdive privacy on|off|toggle                          # Privacy Shield masking
awdive scope active|clear|<window-class>              # window-scoped capture
awdive annotate '[{"kind":"circle","x":500,"y":500,"r":40,"label":"Here"}]'
awdive clear                                          # clear overlays
awdive settings cursor_speed=smooth overlay_color=auto
awdive --self-test                                    # live Wayland, capture & IPC proof
```

HTTP API on `http://127.0.0.1:9452`: `GET /health`, `GET /status`, `GET /settings`, `GET /integrations`, `GET/POST /omnivision`, `POST /swarm`, `GET/POST /privacy`, `GET/POST /scope`, `GET/POST /sandbox`, `POST /toggle`, `POST /run`, `POST /guide`, `POST /annotate`, `POST /clear`, `POST /stop`, `POST /esc-tap`, `POST /settings`.

## Tests & Benchmarks

```bash
python3 -m unittest discover -s tests -v
python3 bench/osworld_lite.py --offline
python3 bench/osworld_lite.py --live-guide
python3 bench/aitherdesktop_bench.py --offline
python3 bench/aitherdesktop_bench.py --live-guide
```

## License

Apache-2.0 — Copyright 2026 Aitherium.
