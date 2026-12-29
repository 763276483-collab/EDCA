# Third-Party Notices & Trimming Manifest

## Upstream Origins
1. **SayHand** (`https://github.com/Lenfaa/SayHand`)
   - Pinned commit: `7e628357a21cf06a6713ba03131ba428dfce9b7b`
   - License: MIT (`Copyright (c) 2026 Lenfaa`)
   - Adapted components: `phrases.rs`, `keys.rs`, `chord.rs`, `displays.rs`, `pointer_lease.rs`, `input.rs`, `input_hook.rs`, `overlay_ui.rs`, and native Win32 IME/focus-restore input box design patterns in `floating_dock.rs` (inspired by `type_box.rs`).
2. **MiniSkydive** (`https://github.com/MiG-NJU/MiniSkydive`)
   - Pinned commit: `6b1879aba6bfd1e5c805eb148313190ae6629417`
   - License: Apache License, Version 2.0 (`http://www.apache.org/licenses/LICENSE-2.0`), Copyright MiG-NJU
   - Design references & UI patterns adapted for EDCA Skydive: bottom-centered dark translucent floating bar ergonomics, live caption pill auto-promotion to expandable reply card, click-through virtual AI cursor & ripple visuals, and `WDA_EXCLUDEFROMCAPTURE` + `WS_EX_NOACTIVATE` isolation. All adapted code in EDCA Desktop has been modified and integrated into EDCA's native Rust/Python stack without importing external MiniSkydive runtime dependencies.

## Retained / Adapted Capabilities (Local Execution & Overlay Only)
- `phrases.rs`: Deterministic Chinese/English stop, confirmation, refusal, completion, and turnaround phrase detectors.
- `keys.rs`, `chord.rs`: Virtual key parsing, push-to-talk key/chord handling, reserved shortcut checks.
- `displays.rs`: Multi-monitor virtual desktop geometry (negative coordinates) and per-monitor DPI scaling.
- `pointer_lease.rs`: Pointer loan tracking and immediate user preemption revocation.
- `input.rs`: Low-level `SendInput` wrapper with self-injection extra-info tag, whitelisted editing shortcuts, UIPI elevation check, verified focus restore, and Drop key release.
- `input_hook.rs`: Low-level keyboard/mouse guard logic (push-to-talk, emergency stop, takeover abort, click-through overlay hit testing, own floating dock exemption).
- `overlay_ui.rs`: Unified topmost Direct2D/DirectWrite click-through layered overlay (collapsible idle orb, live captions pill, stop button, virtual cursor reticle, click-through arrows/boxes/numbers), excluded from captures via `WDA_EXCLUDEFROMCAPTURE`.
- `floating_dock.rs`: Native Win32 dark translucent bottom floating input bar (IME-safe multi-line auto-expanding `EDIT` / `RichEdit`, drag/resize/position memory, target focus restore) and independent scrollable/selectable/formatted reply card (`RICHEDIT50W`), excluded from captures via `WDA_EXCLUDEFROMCAPTURE`.

## Intentionally Removed Upstream Modules (M0 Isolation Verification)
None of the following upstream modules or crates are compiled or linked into `edca-skydive-executor`:
- Networking / cloud APIs: `chatgpt.rs`, `vision.rs`, `live_rtc.rs`, `transcriber.rs`, `proxy.rs`, `reqwest`, `tokio-tungstenite`, `webrtc`, `openh264`, `opus`
- Account / credentials: `accounts.rs`, `auth.rs`, `wincrypt.rs`
- Independent audio/mic loop: `audio.rs`, `voice.rs`, `open_mic.rs`, `push_to_talk.rs`, `cpal` (EDCA reuses `core/voice/engine.py`)
- Independent tray / settings / autostart / memory: `tray.rs`, `settings_window.rs`, `start_menu.rs`, `memory.rs`, `webview2-com`, `chrono`

## Rust Crate Dependencies & Licenses
- `anyhow`: MIT OR Apache-2.0
- `base64`: MIT OR Apache-2.0
- `serde`, `serde_json`: MIT OR Apache-2.0
- `windows`, `windows-numerics`: MIT OR Apache-2.0
