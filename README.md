# AitherDive

**Sovereign, real-time voice-and-vision computer use for `awnix`, `AitherOS`, `UprizeOS`, and Hyprland Wayland.**

AitherDive is an open-source (Apache-2.0) Linux/Wayland counterpart to macOS-only real-time desktop agents like OpenAI Skydive — running locally on your own hardware, with zero root permissions, zero cloud lock-in, live click-through on-screen annotations, instant physical-mouse takeover, and automatic DarkGlass theme synchronization across `awnix`, `AitherOS`, and `UprizeOS`.

## What It Does

- **Pure-Python Native Wayland Virtual Input (Zero Root):** Speaks `zwlr_virtual_pointer_manager_v1` and `zwp_virtual_keyboard_manager_v1` directly over `$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY` (using `libxkbcommon` + `memfd` + `SCM_RIGHTS` for keymaps). No `uinput`, no `ydotool`, no `wtype`, no root daemon.
- **Continuous Screen Stream + Hybrid Vision Failover:** Captures live Wayland frames (`grim` + `numpy` frame-delta tracking), batches multi-step actions (`Fastest` / `Balanced`), routes to any OpenAI-compatible vision endpoint (`AITHERDIVE_VISION_URL` / local `awzeal` / `aither-vision`), and automatically falls back to dark-mode-inverted OCR + Hyprland window geometry (`tesseract` TSV + fast text model) if a VLM lane is busy or absent.
- **Dual-Layer GTK4 LayerShell Overlays:**
  - `awnix-aitherdive-overlay`: Full-screen, 100% click-through Cairo annotation canvas (empty `cairo.Region()` input region) drawing animated circles, boxes, curved arrows, tutor text cards, click ripples, cursor aura, and active screen-edge glow.
  - `awnix-aitherdive-hud`: Top-center frosted-glass pill with inline command/steering bar, live PipeWire VAD mic meter, Drive/Guide toggle, Fastest/Balanced tier, settings popover, and high-impact confirmation bar.
- **Drive Mode & Guide (Tutor) Mode:** Execute tasks autonomously in **Drive Mode**, or switch to **Guide Mode** (`Ctrl+Shift+Space`) to circle buttons and draw arrows on screen without touching your mouse or keyboard.
- **Human-First Takeover & Safety Guardrails:**
  - Move the physical mouse (`>22 px` divergence) → instant pause + `Resume` button.
  - Double-tap `Escape` or hit `Ctrl+Space` → instant abort.
  - High-impact actions (`delete`, `send`, `pay`, `checkout`, `rm -rf`, `publish`, etc.) → automatic pause requiring explicit `[Allow Now]` / `[Cancel]` approval.
- **Live Multi-OS Theme Sync:** Watches `~/.config/awnix/theme/darkglass-live.json` and `~/.config/awnix/desktop.json` to brand and theme itself automatically for **UprizeOS** (`#10b981` / `#f97316`), **AitherOS** (`#00e5ff`), or **awnix**.

## Controls

| Shortcut | Action |
| --- | --- |
| `Ctrl + Space` | Toggle AitherDive HUD (or immediately stop an active run) |
| `Ctrl + Shift + Space` | Open in **Guide / Tutor Mode** (annotations only, zero input injection) |
| `Ctrl + Alt + Space` | Open HUD and start listening via local Whisper STT |
| Move physical mouse | Instant human takeover (pauses agent; click **Resume** to continue) |
| `Esc` × 2 | Hard abort and clear all on-screen annotations |

## Quick Install (awnix / AitherOS / UprizeOS / Hyprland)

```bash
git clone https://github.com/Aitherium/aitherdive.git
cd aitherdive

mkdir -p ~/.local/lib ~/.local/bin ~/.config/systemd/user ~/.config/hypr/conf.d ~/.local/share/applications
cp -r awnix_aitherdive ~/.local/lib/
install -m 755 bin/awnix-aitherdive ~/.local/bin/awnix-aitherdive
ln -sf awnix-aitherdive ~/.local/bin/aitherdive
ln -sf awnix-aitherdive ~/.local/bin/awdive

cp systemd/awnix-aitherdive.service ~/.config/systemd/user/
cp hyprland/75-awnix-aitherdive.conf ~/.config/hypr/conf.d/
cp desktop/awnix-aitherdive.desktop ~/.local/share/applications/

systemctl --user daemon-reload
systemctl --user enable --now awnix-aitherdive.service
hyprctl reload
```

Point AitherDive at any OpenAI-compatible vision endpoint (local `llama.cpp`, `vLLM`, `awzeal`, or AitherOS MicroScheduler):

```bash
aitherdive settings vision_url=http://127.0.0.1:10000/v1/chat/completions vision_model=aither-vision
```

## CLI & Local API (`:9452`)

```bash
aitherdive toggle                                         # toggle HUD / stop run
aitherdive run "open terminal and check disk usage"       # live autonomous Drive run
aitherdive guide "highlight the active settings icon"     # live visual Guide/Tutor run
aitherdive annotate '[{"kind":"circle","x":500,"y":500,"r":40,"label":"Here"}]'
aitherdive clear                                          # clear overlays
aitherdive settings cursor_speed=smooth overlay_color=auto
aitherdive --self-test                                    # live Wayland, capture & IPC proof
```

HTTP API on `http://127.0.0.1:9452`: `GET /health`, `GET /status`, `GET /settings`, `POST /toggle`, `POST /run`, `POST /guide`, `POST /annotate`, `POST /clear`, `POST /stop`, `POST /settings`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

Apache-2.0 — Copyright 2026 Aitherium.
