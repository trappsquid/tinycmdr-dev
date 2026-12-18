# computer_use: cua-driver, permissions, workflow and vision checks

`tools/computer_use.py` sees and drives the local desktop on macOS, Windows, and
Linux through the pinned **`cua-driver`** Rust binary (`trycua/cua`, v0.76.3)
over newline-delimited JSON-RPC 2.0 MCP stdio using Python stdlib only (no
external MCP Python SDK or extra pip dependencies). It pairs with the shipped
starter skill at `skills/computer-use/SKILL.md`.

All three OS installers install the pinned `cua-driver` binary into
`<install_dir>/bin/cua-driver/` by default (pass `--skip-computer-use` on
macOS/Linux or `-SkipComputerUse` on Windows to opt out). Day-two management
lives under one verb:

```bash
tinycmdr computer-use install       # download, SHA-256 verify, and register cua-driver
tinycmdr computer-use doctor        # driver health, permissions, display, and model vision check
tinycmdr computer-use permissions   # macOS: trigger native Accessibility + Screen Recording prompt
tinycmdr computer-use status        # quick driver + vision summary
```

## Workflow: background-first, verify -> escalate

`cua-driver` routes clicks, typing, scrolling, and dragging to the target window
in the **background** by default — it does not move your cursor, steal focus, or
switch virtual desktops.

1. **Capture first**: `capture(mode="som", app="<AppName>")` (default mode is
   `som`) returns a screenshot plus a numbered accessibility element list (`#1`,
   `#2`, ...) with opaque per-snapshot `element_token` handles. Use
   `app="screen"` for a composited full-screen grab (pixels only) or
   `app="desktop"` for the OS shell surface (icons, taskbar/Dock) with elements.
2. **Act by element index**: `click(element=7)` is far more reliable than raw
   coordinates across models, and stale indices from an earlier capture are
   refused explicitly instead of clicking the wrong control.
3. **Follow the returned `verdict`**:
   - `done` (`effect="confirmed"`): landed and verified; do not repeat.
   - `verify_fresh_state` (`effect="unverifiable"`): re-capture before retrying.
   - `escalate`: follow `recommended` — `set_value` (when a field drops
     synthetic keystrokes), `px` (click by `coordinate=[x, y]`), or `foreground`
     (`delivery_mode="foreground"`, optionally with `bring_to_front=true`).

## Permission modes and safety

- **`computer_use.permission_mode`** defaults to `"auto"`: when
  `agent.approval_mode` is `"auto"` or `"unrestricted"`, `tools/computer_use.py`
  launches an isolated private embedded `cua-driver` daemon in `unrestricted`
  mode so clicking and typing work out of the box without desktop popups. If you
  set a stricter `agent.approval_mode` or `computer_use.permission_mode:
  "standard"`, it uses `cua-driver`'s standard mode.
- **Hard blocks**: destructive system shortcuts (log out, lock screen,
  force-quit, empty trash, `Ctrl+Alt+Del`, `Win+L`) and destructive typed shell
  one-liners are always refused before reaching `cua-driver`; typed text also
  runs through `shell_guard`.
- **Telemetry & secrets**: `CUA_DRIVER_RS_TELEMETRY_ENABLED=0` is forced unless
  `computer_use.cua_telemetry` is `true`, and all `.env` / provider secrets are
  stripped from `cua-driver`'s environment.

## Platform notes

### macOS (`CuaDriver.app`)

| grant | what needs it | where |
| :--- | :--- | :--- |
| Accessibility | element tree, element clicks, typing, `set_value` | System Settings > Privacy & Security > Accessibility |
| Screen Recording | screenshots (`mode=som`, `mode=vision`) | System Settings > Privacy & Security > Screen & System Audio Recording |

Grants attach to the signed **`CuaDriver.app`** bundle (`com.trycua.driver`),
not to Python, so they survive `tinycmdr` and venv updates. The macOS installer
verifies `codesign`, registers `CuaDriver.app` with LaunchServices, and offers
to run `tinycmdr computer-use permissions` immediately during install.

If System Settings already shows `CuaDriver` enabled after a driver update yet
`tinycmdr computer-use doctor` reports a missing grant, the stored TCC row is
stale for the older signature — reset and re-grant:

```bash
tccutil reset Accessibility com.trycua.driver
tccutil reset ScreenCapture com.trycua.driver
tinycmdr computer-use permissions
```

### Windows

- Runs `bin\cua-driver\cua-driver.exe` with native UIA / Win32 background
  delivery. Windows / SmartScreen may prompt once for `cua-driver-uia.exe` on
  first run.
- Under `-AsService` (Session 0 / headless scheduled task), there is no
  interactive desktop unless a user is logged on; run
  `cua-driver autostart enable` from an elevated shell (or configure Windows
  auto-logon via `netplwiz`).

### Linux

- Runs `bin/cua-driver/cua-driver` directly with AT-SPI accessibility tree
  support and X11 / Wayland handling — no manual `xdotool` installation is
  required. Set `computer_use.native_wayland: true` to opt into the driver's
  native Wayland bridge when running under a pure Wayland session.
- Run `tinycmdr computer-use doctor` to verify display reachability (`DISPLAY` /
  `WAYLAND_DISPLAY`) and AT-SPI availability.

## Model vision requirement and warning

Screenshots travel to the active conversation model through `tinycmdr`'s
`agent.vision` switch (`"auto"` by default):
- Local endpoints probe `/props`, `/health`, and `/v1/models`.
- Off-LAN cloud endpoints optimistically attach images unless `/v1/models`
  declares text-only, and fall back cleanly if the endpoint rejects `image_url`.

If the configured model **does not support vision** (or `agent.vision` is
`false`), `tinycmdr doctor`, `tinycmdr computer-use doctor`, and every visual
`computer_use` capture emit a clear **vision warning** stating that screenshot-
based clicking will not work with the current model — switch to a vision-capable
model, or use `mode="ax"` for text-only accessibility-tree driving.
