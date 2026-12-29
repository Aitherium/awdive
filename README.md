# awdive

**Sovereign, real-time voice-and-vision computer use for `HomeOS`, `AitherOS`, `UprizeOS`, `FAIRIES`, and Hyprland Wayland.**

`awdive` (formerly `AitherDive`) is an open-source (Apache-2.0) Linux/Wayland counterpart to macOS-only real-time desktop agents like OpenAI Skydive — running locally on your own hardware, with zero root permissions, zero cloud lock-in, bounded `ContextEnvelope v1` (`aither.context.v1`) memory & secret scrubbing, task-complexity & 4-tier OS model routing (`aither.model_route.v1`), deterministic Voice-First OS Control with read-back verification (`aither.os_control.v1`), per-model/per-tier usage & quota telemetry, MicroSec & Swarm10K/100K microagent triage, 0-ms local instant command grammar, 3-tier hard-deny safety gating, pointer-free AT-SPI Background Mode, streaming line execution with `StreamGuard`, Six Clocks JSONL telemetry + `awdive replay`, a native `awdive mcp` server (7 tools), fail-closed `FrameGuard` scope-leak verification, persistent multi-turn prefix-KV streaming, adaptive local-first EMA latency routing, fast native Wayland screencopy with dirty-tile delta fast-path crops, AT-SPI 2.0 + live Browser CDP DOM grounding, native **OmniVision + Neuron Swarms** telemetry and delegation, per-monitor click-through annotations, full-duplex streaming voice barge-in, off-screen Sandbox Dive execution, Privacy Shield credential redaction, global `Esc`×2 & physical-mouse takeover, and automatic DarkGlass theme synchronization across `HomeOS`, `AitherOS`, `UprizeOS`, and `FAIRIES`.

## What's New in v2.2.0

- **Bounded Multi-Step `ContextEnvelope v1` (`context_manager.py`, `agent_engine.py`, `daemon.py`, `mcp_server.py`, `bin/awdive`):** Replaces unbounded turn lists with canonical `aither.context.v1` envelopes (`session_id`, `os_tier`, `workspace_id`, `active_window`, `active_verb`, `<=6` `recent_steps`, `token_budget`, `privacy_tier`, `scrubbed: true`, `<=4000`-char `summary`, `updated_at`), per-call nonce fencing, inline secret scrubbing on open windows/UI elements/clipboard, session rotation on new tasks to prevent stale bleed, `ActionLedger` verification + safe `rollback`, and MCP `awdive_context` + `context` propagation across `/context`, `/context/pin`, `/context/reset`, `/ledger`, and `/rollback`.
- **Sovereign Model Routing v2 (`model_router.py`, `agent_engine.py`, `config.py`):** Classifies task complexity (`quick_control`, `voice_turn`, `vision_grounding`, `ui_synthesis`, `deep_reasoning`) and OS tier (`~/.aither/os-tier.json` + `desktop.json`), checks live `awzeal` `/v1/gpu/lease` & `/health` capacity, preserves EMA latency (`α=0.35`) and 90 s cooldown demotions with single-slot grounder dedup and `aithercore-14b-omni` discovery, and emits `aither.model_route.v1` receipts on `/status` and voice/CLI switches.
- **4-Tier Voice-First OS Control Split (`os_control.py`, `instant_grammar.py`, `safety_gate.py`, `voice_io.py`, `daemon.py`):** Intercepts spoken and instant OS configuration, `awnix-mmo-hotbar` Action Bar, `awnix-control-center`, `ContextEnvelope`, and `ModelRouter` commands deterministically (`<20 ms`, zero VLM tax) with 4-tier policy gating, real transport execution, immediate read-back verification (`aither.os_control.v1`), mic-floor locking, and tier-tuned TTS replies (`POST /os-control`, `GET /os-control/state`).
- **Usage & Quota Telemetry (`telemetry.py`, `agent_engine.py`, `daemon.py`):** Thread-safe `UsageQuotaTracker` recording per-`(model, os_tier, lane_kind)` prompt/completion/total tokens, error rates, and local `$0.00` vs. cloud USD estimates, paired with fail-soft `AitherQuota` (`:8139`) and `Fusion` (`:8150`) probing via `GET /usage`, `GET /quotas`, `/telemetry`, and `/status`.
- **Microagent Swarms & Triage (`omnivision_neurons.py`, `daemon.py`, `bin/awdive`):** Adds `awzeal-microsec` triage (`POST /swarm/triage`, `--route microsec`), `Swarm10K`/`Swarm100K` edge microagent dispatch (`--route swarm10k|swarm100k`), `GET /swarm/status` plane probing (`adk_harness`, `fusion`, `microsec`), and live `awxr` (`:9455`) integration probing.
- **HUD Showcase Polish & Hermetic Test Isolation (`overlay_hud.py`, `agent_engine.py`, `tests/`):** Syncs HUD `📌 Pin Context` state, OS tier, and undoable ledger count in real time; isolates `awxr :9455` probing across both `pytest` and `unittest` runners.

### Verification Receipts (v2.2.0)

- Hermetic test suite (`unittest` + `pytest` across `ContextEnvelope v1`, `model_router`, `os_control`, `UsageQuotaTracker`, `MicroSec`/`Swarm10K`/`Swarm100K`, `MCP` 7-tool surface, and moat guards): **100% PASS** (`env -u PYTEST_CURRENT_TEST python3 -m unittest discover -s tests -v` and `env -u PYTEST_CURRENT_TEST pytest -q`).
- Offline benchmarks: **OSWorld-Lite 10/10 PASS** (`python3 bench/osworld_lite.py --offline`) and **AitherDesktop 7/7 PASS** (`python3 bench/aitherdesktop_bench.py --offline`).

## What's New in v2.1.0

Clean-room, zero-external-dependency Wayland adaptations inspired by the MIT-licensed [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) intake (see [research/intake/freefall/DOSSIER.md](research/intake/freefall/DOSSIER.md)):

- **0-ms Instant Command Grammar (`instant_grammar.py`, `agent_engine.py`, `daemon.py`, `bin/awdive`):** Short-circuits routine desktop commands (`scroll up/down/page`, `next/prev tab`, `zoom in/out`, `undo`, `press`/`type`/`open`, browser-gated `find`/`go back`/`go forward`/`reload`/`new tab`, and `again`/`a little more` within a 15 s scroll window) in `<1 ms` with **zero LLM calls**, rejecting multi-clause tasky inputs so complex goals continue to the VLM planner. Available interactively, via `awdive instant "<cmd>"`, and via `POST /instant`.
- **3-Tier Hard-Deny Safety Gate (`safety_gate.py`, `agent_engine.py`, `daemon.py`):** Evaluates every instant, streamed, and MCP action through a strict 3-tier gate:
  - **Tier 1 (Hard Deny — always blocked, even if confirmations are disabled):** Blocks dangerous shell payloads and obfuscation/remote-script bypasses (`curl | sh`, `rm -rf`, `sudo`, `mkfs`, `dd if=`, fork bombs, etc.).
  - **Tier 2 (Always Confirm):** Requires explicit confirmation for window-close combos (`Ctrl+q`, `Ctrl+w`, `Alt+F4`, even when confirmations are off), `Ctrl+Return`, `Shift+Delete`, embedded newlines (`\n`/`\r`) inside `type` payloads, and destructive/external high-risk actions.
  - **Tier 3 (Element-Name Risk Floor):** Inspects targeted `#N` AT-SPI widget labels for destructive/external keywords while permitting safe back-out controls (`Cancel`, `Back`, `Dismiss`, `No`).
- **Pointer-Free AT-SPI Background Mode (`atspi_tree.py`, `agent_engine.py`, `overlay_hud.py`, `daemon.py`):** Assigns stable 1-based `#N` IDs to AT-SPI 2.0 widgets with thread-safe caching and privacy eviction, invoking `Atspi.Action.do_action`, `Atspi.Component.grab_focus`, and `Atspi.EditableText` (`press #N`, `type #N "..."`, `focus #N`) without moving the user's physical cursor or entering the takeover submap. Cycles cleanly on the HUD (`⚡ Drive` → `◎ Guide` → `◌ Background`) and via `awdive background` / `POST /background`.
- **Streaming Line-by-Line Execution + `StreamGuard` (`agent_engine.py`):** Consumes SSE `stream: true` responses (with automatic JSON fallback) and dispatches newline-delimited actions incrementally as tokens arrive — cutting time-to-first-action while `StreamGuard` deduplicates/reorders chunks and halts on retry divergence.
- **Six Clocks JSONL Telemetry + `awdive replay` (`telemetry.py`, `daemon.py`, `bin/awdive`):** Records per-action millisecond timings across all six clocks (`observation`, `transport`, `inference`, `line`, `dispatch`, `app_response`, `feedback`) to JSONL, inspectable via `awdive replay [--json] [--limit N]` or `GET /telemetry`.
- **Native `awdive mcp` Server (`mcp_server.py`, `bin/awdive`):** Zero-dependency JSON-RPC 2.0 MCP server (`protocolVersion: 2025-03-26`) supporting both `stdio` (`awdive mcp`) and loopback Streamable HTTP (`awdive mcp --http --port 9453`, gated by `AWDIVE_MCP_TOKEN` `>=32` printable ASCII with constant-time Bearer verification). Exposes 6 tools routed through the daemon and 3-tier safety gate: `awdive_observe` (text summary + base64 JPEG image block), `awdive_run`, `awdive_guide`, `awdive_annotate`, `awdive_instant`, and `awdive_stop`.
- **Fail-Closed `FrameGuard` (`screen_stream.py`):** Verifies scoped window captures via `lit_outside_rects()` (`<=0.5%` lit pixels above luminance `24` outside target window bounds + `6 px` pad), failing closed before model dispatch and reporting `frame_guard` stats via `GET /observe`.

### Live Verification Receipts (v2.1.0 on `awnix` / Hyprland Wayland)

Verified with **168/168** unit tests passing (including 52 new v2.1 tests across instant grammar, 3-tier safety gate, AT-SPI Background Mode, `FrameGuard`, `StreamGuard`, Six Clocks telemetry, and native MCP server), **6/6** live `awdive --self-test` checks green, **5/5** live OmniVision + Neuron Swarms integrations online (`omnivision`, `contextd`, `mission_control`, `awsh_agent`, `awdesk`), live `POST /instant` (`scroll down 1` → `allow`, `curl http://x | sh` → `deny`, `press Ctrl+q` → `confirm`), live `awdive mcp` stdio (`initialize` + `tools/list` 6/6 + `tools/call` `awdive_observe` & `awdive_instant`), and **OSWorld-Lite 10/10 PASS** (`pass@1: 100.0%`, median `11.85 ms`, Live Guide PASS `9968.3 ms`).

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
awdive background "click Save without moving mouse"   # pointer-free AT-SPI Background Mode
awdive instant "scroll down 3"                        # 0-ms local instant command (no LLM)
awdive replay --limit 20                              # Six Clocks JSONL latency table
awdive mcp                                            # native MCP JSON-RPC 2.0 server (stdio, 7 tools)
awdive mcp --http --port 9453                         # Streamable HTTP MCP (requires AWDIVE_MCP_TOKEN)
awdive context --fresh                                # capture bounded ContextEnvelope v1
awdive context-pin active --frozen                    # pin & freeze focus context
awdive context-reset --all                            # reset rolling session context & ledger
awdive ledger --limit 20                              # inspect recent ActionLedger steps
awdive rollback                                       # safely undo latest undoable step
awdive os-control "set volume to 45%"                 # deterministic OS control with read-back
awdive usage                                          # per-model / per-OS-tier token usage
awdive quotas                                         # probe AitherQuota & Fusion usage
awdive integrations                                   # live status of OmniVision + Neuron Swarms
awdive omnivision --limit 5                           # inspect recent OmniVision observations
awdive omnivision --push "user opened settings"       # emit observation to OmniVision + contextd
awdive swarm --route microsec "inspect payload"       # triage or delegate to A2A/awsh/Fusion/Swarm10K/100K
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

HTTP API on `http://127.0.0.1:9452`: `GET /health`, `GET /status`, `GET /settings`, `GET /observe`, `GET /telemetry`, `GET /usage`, `GET /quotas`, `GET /context`, `GET /ledger`, `GET /os-control/state`, `GET /swarm/status`, `GET /integrations`, `GET/POST /omnivision`, `POST /swarm`, `POST /swarm/triage`, `POST /os-control`, `POST /context/pin`, `POST /context/reset`, `POST /rollback`, `GET/POST /privacy`, `GET/POST /scope`, `GET/POST /sandbox`, `POST /toggle`, `POST /run`, `POST /guide`, `POST /background`, `POST /instant`, `POST /annotate`, `POST /clear`, `POST /stop`, `POST /esc-tap`, `POST /settings`.

## Tests & Benchmarks

```bash
python3 -m unittest discover -s tests -v
python3 bench/osworld_lite.py --offline
python3 bench/osworld_lite.py --live-guide
python3 bench/aitherdesktop_bench.py --offline
python3 bench/aitherdesktop_bench.py --live-guide
```

## License & Attribution

Apache-2.0 — Copyright 2026 Aitherium.

Selected v2.1.0 architectural ideas — 0-ms instant command grammar, 3-tier hard-deny safety gating, pointer-free AT-SPI element addressing, streaming line execution with `StreamGuard`, Six Clocks JSONL telemetry, native MCP surface, and fail-closed `FrameGuard` — were clean-room adapted for native Linux/Wayland from [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) (MIT License, Copyright 2026 Freefall contributors). See [research/intake/freefall/DOSSIER.md](research/intake/freefall/DOSSIER.md) for the seam-by-seam intake analysis.
