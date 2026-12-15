# awdive

**Sovereign, real-time voice-and-vision computer use for `awnix`, `AitherOS`, `UprizeOS`, and Hyprland Wayland.**

`awdive` (formerly `AitherDive`) is an open-source (Apache-2.0) Linux/Wayland counterpart to macOS-only real-time desktop agents like OpenAI Skydive — running locally on your own hardware, with zero root permissions, zero cloud lock-in, fast native Wayland screencopy, AT-SPI 2.0 accessibility grounding, full-duplex voice barge-in, click-through on-screen annotations, Privacy Shield credential redaction, global `Esc`×2 & physical-mouse takeover, and automatic DarkGlass theme synchronization across `awnix`, `AitherOS`, and `UprizeOS`.

## What's New in v1.1.0

- **Renamed to `awdive`** across Python package (`awdive`), CLI (`awdive`, with `aitherdive` backwards-compat symlink), systemd unit (`awdive.service`), Hyprland config (`75-awdive.conf`), desktop entry (`awdive.desktop`), and local config (`~/.config/awnix/awdive.json`).
- **Native Wayland Screencopy (`zwlr_screencopy_manager_v1`):** Pure-Python shared-memory (`memfd` / `wl_shm`) fast frame capture (~15 ms backend capture) with automatic failover to `grim -t jpeg`.
- **AT-SPI 2.0 Accessibility Tree Grounding (`atspi_tree.py`):** Budgeted (`<=120 ms`) interactive widget collector fused with visual/OCR context for exact normalized `0..1000` UI element bounding boxes.
- **Full-Duplex Streaming Voice & Instant Barge-In (`voice_io.py`):** Incremental sliding-window partial Whisper STT during active speech (mid-sentence steering + speculative capture) and instant RMS voice-energy TTS interruption.
- **Global Hyprland `awdive_active` Takeover Submap:** Non-consuming double-tap `Esc` within 550 ms aborts from any focused window (`Ctrl+Space` instant stop), with guaranteed `submap reset` lifecycle safety.
- **Privacy Shield & Window-Scoped Capture:** Automatic redaction of password managers / secret vaults / `.env` / private banking windows *before* JPEG encoding, plus per-window scoped capture (`awdive scope active`) and live HUD toggles.
- **32-Aligned VL Dimensions & Failover:** Automatic 32-px vision-language alignment (`960×608` / `1280×800`), shorthand action normalization, and seamless VLM → dark-mode OCR + AT-SPI failover.

## What It Does

- **Pure-Python Native Wayland Virtual Input (Zero Root):** Speaks `zwlr_virtual_pointer_manager_v1` and `zwp_virtual_keyboard_manager_v1` directly over `$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY` (using `libxkbcommon` + `memfd` + `SCM_RIGHTS` for keymaps). No `uinput`, no `ydotool`, no `wtype`, no root daemon.
- **Fast Screen Stream + AT-SPI + Hybrid Vision Failover:** Captures live Wayland frames (`zwlr_screencopy_manager_v1` / `grim` + `numpy` frame-delta tracking), collects AT-SPI 2.0 interactive widgets, applies Privacy Shield redaction & optional window scoping before JPEG encoding, batches multi-step actions (`Fastest` / `Balanced`), routes to any OpenAI-compatible vision endpoint (`AWDIVE_VISION_URL` / local `awzeal` / `aither-vision`), and automatically falls back to dark-mode-inverted OCR + AT-SPI + Hyprland geometry if a VLM lane is busy or absent.
- **Dual-Layer GTK4 LayerShell Overlays:**
  - `awdive-overlay`: Full-screen, 100% click-through Cairo annotation canvas (empty `cairo.Region()` input region) drawing animated circles, boxes, curved arrows, tutor text cards, click ripples, cursor aura, and active screen-edge glow.
  - `awdive-hud`: Top-center frosted-glass pill with inline command/steering bar, live PipeWire VAD mic meter, Drive/Guide toggle, Fastest/Balanced tier, settings popover (including Privacy Shield & Window Scope), and high-impact confirmation bar.
- **Drive Mode & Guide (Tutor) Mode:** Execute tasks autonomously in **Drive Mode**, or switch to **Guide Mode** (`Ctrl+Shift+Space`) to circle buttons and draw arrows on screen without touching your mouse or keyboard.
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
| `Ctrl + Alt + Space` | Open HUD and start full-duplex streaming voice via local Whisper STT |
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

Point `awdive` at any OpenAI-compatible vision endpoint (local `llama.cpp`, `vLLM`, `awzeal`, or AitherOS MicroScheduler):

```bash
awdive settings vision_url=http://127.0.0.1:10000/v1/chat/completions vision_model=aither-vision
```

## CLI & Local API (`:9452`)

```bash
awdive toggle                                         # toggle HUD / stop run
awdive run "open terminal and check disk usage"       # live autonomous Drive run
awdive guide "highlight the active settings icon"     # live visual Guide/Tutor run
awdive voice                                          # open HUD + streaming voice
awdive privacy on|off|toggle                          # Privacy Shield masking
awdive scope active|clear|<window-class>              # window-scoped capture
awdive annotate '[{"kind":"circle","x":500,"y":500,"r":40,"label":"Here"}]'
awdive clear                                          # clear overlays
awdive settings cursor_speed=smooth overlay_color=auto
awdive --self-test                                    # live Wayland, capture & IPC proof
```

HTTP API on `http://127.0.0.1:9452`: `GET /health`, `GET /status`, `GET /settings`, `GET/POST /privacy`, `GET/POST /scope`, `POST /toggle`, `POST /run`, `POST /guide`, `POST /annotate`, `POST /clear`, `POST /stop`, `POST /esc-tap`, `POST /settings`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

Apache-2.0 — Copyright 2026 Aitherium.
