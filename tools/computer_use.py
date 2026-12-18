"""computer_use: see and drive this machine's desktop via cua-driver.

WHY THIS TOOL EXISTS
    Every tool-calling model (cloud or local, OpenAI-compatible) gets one
    compact, model-agnostic action vocabulary for desktop control across macOS,
    Windows and Linux without moving the user's real cursor or stealing focus.
    Under the hood it drives the pinned `cua-driver` binary (trycua/cua) over
    newline-delimited JSON-RPC 2.0 MCP stdio using Python stdlib only - no
    external MCP Python SDK, no Pillow, no third-party pip dependencies.

WORKFLOW (background-first, verify -> escalate)
    1. Capture first: `action="capture", mode="som"` (default) returns a
       screenshot plus a numbered accessibility element list (`#1`, `#2`, ...).
       Pass `app="<AppName>"` to target one window, `app="screen"` for a
       composited full-screen grab (pixels only), or `app="desktop"` for the OS
       shell surface (desktop icons, taskbar/Dock) with elements.
    2. Act by element index: `action="click", element=7`. Each element carries
       an opaque per-snapshot `element_token`, so an index from a superseded
       capture is refused as stale instead of hitting the wrong control.
    3. Read the returned `verdict` and climb only on signal:
       - `done` -> confirmed; never repeat confirmed input.
       - `verify_fresh_state` -> re-capture before retrying.
       - `escalate` -> follow `recommended`: `set_value` (when synthetic keys
         drop), `px` (click by `coordinate=[x, y]`), or `foreground`
         (`delivery_mode="foreground"`, optionally with `bring_to_front=true`).

PERMISSIONS & DOCTOR
    macOS Accessibility and Screen Recording grants attach to the signed
    `CuaDriver.app` bundle (`com.trycua.driver`), NOT to Python, so they
    survive tinycmdr and venv updates. Run `action="doctor"` or
    `tinycmdr computer-use doctor` to inspect driver health, permissions,
    display reachability and model vision support. Run
    `tinycmdr computer-use permissions` on macOS to trigger the native TCC
    grant prompt, or `tinycmdr computer-use install` to install/repair the
    pinned `cua-driver` binary.

SAFETY
    Destructive system key combos (log out, lock, force-quit, empty trash) and
    destructive typed shell one-liners are hard-blocked unconditionally before
    reaching the driver; typed text that looks like a shell command also runs
    through the harness's `shell_guard` when provided.
"""
from __future__ import annotations

import atexit
import base64
from collections import deque
import contextlib
import hashlib
import io
import json
import os
import platform as _platform_mod
import queue
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

NAME = "computer_use"
DESCRIPTION = (
    "Drive the desktop via cua-driver: screenshots, mouse, keyboard, scroll, "
    "drag on macOS, Windows, and Linux. Background-first (routes input to the "
    "target window without stealing the cursor or focus; escalate to "
    "coordinate or delivery_mode='foreground' only when `verdict` tells you "
    "to). Workflow: action='capture' (mode='som' default gives screenshot + "
    "numbered elements), act by `element` index, re-capture or pass "
    "capture_after=true. Run action='doctor' if anything is refused."
)
SCHEMA = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "capture",
                "click",
                "double_click",
                "right_click",
                "middle_click",
                "drag",
                "scroll",
                "type",
                "key",
                "set_value",
                "clipboard",
                "wait",
                "list_apps",
                "list_windows",
                "focus_app",
                "doctor",
            ],
            "description": (
                "Which action to perform. `capture`, `list_apps`, "
                "`list_windows`, `wait` and `doctor` are read-only. Use "
                "`set_value` for select/popup menus and sliders."
            ),
        },
        "mode": {
            "type": "string",
            "enum": ["som", "vision", "ax"],
            "description": (
                "Capture mode. `som` (default): screenshot + numbered "
                "interactable element list. `vision`: plain screenshot. "
                "`ax`: accessibility tree only (no image; works with "
                "text-only models)."
            ),
        },
        "app": {
            "type": "string",
            "description": (
                "Optional app name or bundle ID (e.g. 'Safari'). Omitted = "
                "frontmost window. app='screen' = composited full-screen grab "
                "(image only, no elements). app='desktop' = OS desktop/shell "
                "surface (wallpaper icons, taskbar/Dock) with elements."
            ),
        },
        "pid": {
            "type": "integer",
            "description": (
                "Optional exact process id for action='capture' (pair with "
                "window_id)."
            ),
        },
        "window_id": {
            "type": "integer",
            "description": (
                "Optional exact native window id from list_windows for "
                "action='capture' (pair with pid)."
            ),
        },
        "element": {
            "type": "integer",
            "description": (
                "1-based element index #N from the last capture. Strongly "
                "preferred over raw coordinates."
            ),
        },
        "coordinate": {
            "type": "array",
            "items": {"type": "integer"},
            "minItems": 2,
            "maxItems": 2,
            "description": (
                "Coordinates [x, y] (top-left origin). Use only when no "
                "element index is available or verdict recommends 'px'."
            ),
        },
        "button": {
            "type": "string",
            "enum": ["left", "right", "middle"],
            "description": "Mouse button (default 'left').",
        },
        "modifiers": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": [
                    "cmd", "shift", "option", "alt", "ctrl", "fn",
                    "win", "windows", "super", "meta",
                ],
            },
            "description": "Modifier keys held during the action.",
        },
        "from_element": {"type": "integer", "description": "Source #N (drag)."},
        "to_element": {"type": "integer", "description": "Target #N (drag)."},
        "from_coordinate": {
            "type": "array",
            "items": {"type": "integer"},
            "minItems": 2,
            "maxItems": 2,
            "description": "Source [x, y] (drag).",
        },
        "to_coordinate": {
            "type": "array",
            "items": {"type": "integer"},
            "minItems": 2,
            "maxItems": 2,
            "description": "Target [x, y] (drag).",
        },
        "direction": {
            "type": "string",
            "enum": ["up", "down", "left", "right"],
            "description": "Scroll direction.",
        },
        "amount": {
            "type": "integer",
            "description": "Scroll wheel ticks (default 3, max 50).",
        },
        "text": {
            "type": "string",
            "description": (
                "type: text to type. clipboard: text to copy (omit to read)."
            ),
        },
        "keys": {
            "type": "string",
            "description": (
                "Key combo, e.g. 'cmd+s', 'ctrl+alt+t', 'return', 'escape', "
                "'tab', 'cmd+-'. Use '+' to combine."
            ),
        },
        "value": {
            "type": "string",
            "description": (
                "set_value: display label for dropdowns/popups or value for "
                "sliders/text fields."
            ),
        },
        "seconds": {
            "type": "number",
            "description": "wait: seconds to pause (max 30).",
        },
        "raise_window": {
            "type": "boolean",
            "description": (
                "focus_app only: if true, brings the window to front. "
                "Default false (background routing)."
            ),
        },
        "delivery_mode": {
            "type": "string",
            "enum": ["background", "foreground"],
            "description": (
                "For input actions: 'background' (default, no focus steal) or "
                "'foreground' (briefly fronts the window; use only when "
                "`verdict` recommends escalating)."
            ),
        },
        "bring_to_front": {
            "type": "boolean",
            "description": (
                "Only valid with delivery_mode='foreground'. Invokes "
                "cua-driver's standalone bring_to_front before the input."
            ),
        },
        "capture_after": {
            "type": "boolean",
            "description": (
                "Take a follow-up capture after a successful action and "
                "include it in the response."
            ),
        },
    },
    "required": ["action"],
}
MUTATES = True
CATEGORY = "desktop & GUI"

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

BASE = Path(__file__).resolve().parent.parent
SCRATCH = BASE / "logs" / "computer-use"
BIN_DIR = BASE / "bin" / "cua-driver"
MAX_SHOTS = 20
MAX_SPILLS = 20

# Pinned cua-driver release (matches Hermes Agent's pinned release).
CUA_DRIVER_VERSION = "0.76.3"
CUA_DRIVER_MIN_VERSION = (0, 20, 0)
CUA_DRIVER_CMD_ENV = "TINYCMDR_CUA_DRIVER_CMD"
CUA_DRIVER_BUNDLE_ID = "com.trycua.driver"
_CUA_DRIVER_TEAM_IDS = ("4YEC26S9KF", "YCK386LBJ7")
_CUA_TELEMETRY_ENV_VAR = "CUA_DRIVER_RS_TELEMETRY_ENABLED"
_CUA_NATIVE_WAYLAND_ENV_VAR = "CUA_DRIVER_RS_ENABLE_WAYLAND"

CUA_DRIVER_ARTIFACTS = {
    "darwin-arm64": {
        "url": (
            "https://github.com/trycua/cua/releases/download/"
            "cua-driver-rs-v0.76.3/"
            "cua-driver-rs-0.76.3-darwin-universal.tar.gz"
        ),
        "sha256": "75152a94d69f0fd3577aeb0c49049e4912af0e5e59c4976cddede0938c7f6bbb",
        "binary_rel": "CuaDriver.app/Contents/MacOS/cua-driver",
        "kind": "tar.gz",
    },
    "darwin-x64": {
        "url": (
            "https://github.com/trycua/cua/releases/download/"
            "cua-driver-rs-v0.76.3/"
            "cua-driver-rs-0.76.3-darwin-universal.tar.gz"
        ),
        "sha256": "75152a94d69f0fd3577aeb0c49049e4912af0e5e59c4976cddede0938c7f6bbb",
        "binary_rel": "CuaDriver.app/Contents/MacOS/cua-driver",
        "kind": "tar.gz",
    },
    "linux-x64": {
        "url": (
            "https://github.com/trycua/cua/releases/download/"
            "cua-driver-rs-v0.76.3/"
            "cua-driver-rs-0.76.3-linux-x86_64-binary.tar.gz"
        ),
        "sha256": "51961012e8789e25049085e0c2190c6d2ebda5eef2b8215e4260cb7a99c020fc",
        "binary_rel": "cua-driver",
        "kind": "tar.gz",
    },
    "linux-arm64": {
        "url": (
            "https://github.com/trycua/cua/releases/download/"
            "cua-driver-rs-v0.76.3/"
            "cua-driver-rs-0.76.3-linux-arm64-binary.tar.gz"
        ),
        "sha256": "643bdd302a45a47abc7f9d92376060f39f977ecb6d10c05c50cd0547eb263f18",
        "binary_rel": "cua-driver",
        "kind": "tar.gz",
    },
    "win32-x64": {
        "url": (
            "https://github.com/trycua/cua/releases/download/"
            "cua-driver-rs-v0.76.3/"
            "cua-driver-rs-0.76.3-windows-x86_64-binary.zip"
        ),
        "sha256": "be2aee04a0cb2b9167910f1a34e5a42c7d01d6493dd3123de315cd63ad0899a4",
        "binary_rel": "cua-driver.exe",
        "kind": "zip",
    },
    "win32-arm64": {
        "url": (
            "https://github.com/trycua/cua/releases/download/"
            "cua-driver-rs-v0.76.3/"
            "cua-driver-rs-0.76.3-windows-arm64-binary.zip"
        ),
        "sha256": "7c56a0191809dc0ad43db84d7d2d4c77151236d3025cbcd9d549cd47d91e2b44",
        "binary_rel": "cua-driver.exe",
        "kind": "zip",
    },
}

_RUNTIME_CONTRACT_ARGS = {
    "mcp": {"--socket", "--grant"},
    "serve": {
        "--socket", "--permission-mode", "--capability-manifest",
        "--approve-capability-manifest", "--embedded",
    },
    "stop": {"--socket"},
}
_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?")

# Caps (matching Hermes)
_DEFAULT_MAX_ELEMENTS = 100
_DEFAULT_AX_MAX_ELEMENTS = 200
_DEFAULT_MAX_IMAGE_DIM = 1456
_MAX_ELEMENT_LABEL_CHARS = 120
_MIN_PROVIDER_IMAGE_DIMENSION = 8
_SCREENSHOT_DEDUP_MAX_STREAK = 2
_IDLE_TIMEOUT_SECONDS = 600.0
_CREATE_NO_WINDOW = 0x08000000
KILL_GRACE = 5.0

# ------------------------------------------------------------------ safety ---
_BLOCKED_COMBOS = (
    frozenset({"cmd", "shift", "backspace"}),          # empty trash
    frozenset({"cmd", "option", "backspace"}),         # force delete
    frozenset({"cmd", "ctrl", "q"}),                   # lock screen
    frozenset({"cmd", "shift", "q"}),                  # log out
    frozenset({"cmd", "option", "shift", "q"}),        # force log out
    frozenset({"ctrl", "option", "delete"}),           # force log out
    frozenset({"option", "f4"}),                       # force quit / close
)
_WINDOWS_BLOCKED_COMBOS = (
    frozenset({"cmd", "l"}),                           # Win+L lock screen
    frozenset({"win", "l"}),
    frozenset({"ctrl", "option", "delete"}),           # Ctrl+Alt+Delete
)
_BLOCKED_TEXT = (
    re.compile(r"curl\s+[^|]*\|\s*(?:ba)?sh", re.I),
    re.compile(r"wget\s+[^|]*\|\s*(?:ba)?sh", re.I),
    re.compile(r"\bsudo\s+rm\s+-[rf]", re.I),
    re.compile(r"\brm\s+-[a-z]*(?:rf|fr)[a-z]*\s+/(?:\s|$|[;&|*])", re.I),
    re.compile(r"\brm\s+[^\n;|&]*--no-preserve-root\b", re.I),
    re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}"),
    re.compile(r"\bmkfs(?:\.\w+)?\b"),
    re.compile(r"dd\s+[^|\n]*of=/dev/(?:disk|rdisk|sd)"),
    re.compile(r"\bdel\s+(?:/[a-z]+\s+)*[a-z]:\\?(?:\s|$|[;&|*])", re.I),
    re.compile(r"\bRemove-Item\b[^\n;|&]*-Recurse\b[^\n;|&]*-Force\b", re.I),
    re.compile(r"\bRemove-Item\b[^\n;|&]*-Force\b[^\n;|&]*-Recurse\b", re.I),
    re.compile(r"\bformat\s+[a-z]:", re.I),
    re.compile(r"\bshutdown\s+(?:now\b|/[a-z]\b|-[a-z]\b)", re.I),
)

_KEY_ALIASES = {
    "command": "cmd",
    "control": "ctrl",
    "alt": "option",
    "opt": "option",
    "option": "option",
    "\u2318": "cmd",
    "\u2325": "option",
    "meta": "cmd",
    "super": "cmd",
    "win": "cmd",
    "windows": "cmd",
    "ctrl": "ctrl",
}
_MODIFIER_NAMES = frozenset({"cmd", "shift", "option", "ctrl", "fn"})
_KEY_NAME_ALIASES = {
    "del": "delete",
    "bs": "backspace",
    "back": "backspace",
    "enter": "return",
    "ret": "return",
    "esc": "escape",
    "spc": "space",
    "minus": "-",
    "hyphen": "-",
    "dash": "-",
    "pgup": "pageup",
    "pgdn": "pagedown",
}


def canon_combo(keys: str) -> tuple[str, list[str], str]:
    """Parse 'cmd+s', 'ctrl-opt-del', 'cmd+-' into (key, sorted_mods, err)."""
    raw = str(keys or "").strip()
    if not raw:
        return "", [], "keys is empty"
    # Handle trailing '-' as the minus key (e.g. 'cmd+-', 'cmd--').
    trailing_minus = False
    if raw == "-":
        return "-", [], ""
    if raw.endswith("+-") or raw.endswith("--"):
        trailing_minus = True
        raw = raw[:-2]
    elif raw.endswith("-") and len(raw) > 1:
        trailing_minus = True
        raw = raw[:-1]
    parts = [p.strip().lower() for p in re.split(r"\s*[+\-]\s*", raw) if p.strip()]
    if trailing_minus:
        parts.append("-")
    mods: list[str] = []
    non_mods: list[str] = []
    for p in parts:
        aliased = _KEY_ALIASES.get(p, p)
        if aliased in _MODIFIER_NAMES:
            if aliased not in mods:
                mods.append(aliased)
        else:
            non_mods.append(_KEY_NAME_ALIASES.get(p, p))
    if not non_mods:
        return "", mods, "combo %r has no non-modifier key" % (keys,)
    if len(non_mods) > 1:
        return "", mods, "combo %r has multiple non-modifier keys: %s" % (
            keys, ", ".join(non_mods))
    return non_mods[0], sorted(mods), ""


def blocked_combo(key: str, mods: list[str]) -> str:
    """Return a reason string when (key, mods) is hard-blocked, else ''."""
    norm_key = _KEY_NAME_ALIASES.get((key or "").lower(), (key or "").lower())
    # Fold delete/backspace so both spellings hit empty-trash / force-delete.
    key_variants = {norm_key}
    if norm_key in ("delete", "backspace"):
        key_variants |= {"delete", "backspace"}
    norm_mods = {_KEY_ALIASES.get(m.lower(), m.lower()) for m in (mods or ())}
    tables = list(_BLOCKED_COMBOS)
    if IS_WIN:
        tables.extend(_WINDOWS_BLOCKED_COMBOS)
    for kv in key_variants:
        combo = frozenset(norm_mods | {kv})
        for blocked in tables:
            if blocked.issubset(combo):
                return "blocked key combo: %s" % "+".join(sorted(blocked))
    return ""


def blocked_text(text: str) -> str:
    """Return a reason string when typed text matches a hard-blocked pattern."""
    s = str(text or "")
    for pat in _BLOCKED_TEXT:
        if pat.search(s):
            return "blocked pattern in type text: %r" % (pat.pattern,)
    return ""


# ----------------------------------------------------------- platform utils --
def _windows_hide_flags() -> int:
    return _CREATE_NO_WINDOW if IS_WIN else 0


def _spawn_group(win_override: Optional[bool] = None) -> dict[str, Any]:
    """Subprocess kwargs for clean isolation and hidden Windows console."""
    win = IS_WIN if win_override is None else bool(win_override)
    if win:
        kw: dict[str, Any] = {
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", _CREATE_NO_WINDOW)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200),
        }
        si_cls = getattr(subprocess, "STARTUPINFO", None)
        if si_cls is not None:
            si = si_cls()
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            kw["startupinfo"] = si
        return kw
    return {"start_new_session": True}


def _is_wsl() -> bool:
    if not IS_LINUX:
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text(
            encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def _platform_target() -> Optional[str]:
    """Return one of the 6 CUA_DRIVER_ARTIFACTS target keys, or None."""
    mach = (_platform_mod.machine() or "").lower()
    is_arm = mach in ("arm64", "aarch64")
    is_x64 = mach in ("x86_64", "amd64")
    if sys.platform == "darwin":
        return "darwin-arm64" if is_arm else ("darwin-x64" if is_x64 else None)
    if sys.platform == "win32":
        return "win32-arm64" if is_arm else ("win32-x64" if is_x64 else None)
    if sys.platform.startswith("linux"):
        return "linux-arm64" if is_arm else ("linux-x64" if is_x64 else None)
    return None


def _clamp(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        f = float(val)
        if f != f or f in (float("inf"), float("-inf")):
            return default
        n = int(f)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, n))


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _positive_int(value: Any) -> Optional[int]:
    parsed = _int_or_none(value)
    return parsed if parsed is not None and parsed > 0 else None


def _is_placeholder_id(value: Any) -> bool:
    parsed = _int_or_none(value)
    return parsed is not None and parsed <= 0


def _image_dimensions_from_bytes(raw: bytes) -> tuple[int, int]:
    """Pure-stdlib PNG/JPEG dimension sniff; (0, 0) when unreadable."""
    if not raw or len(raw) < 24:
        return 0, 0
    if raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        return (int(w), int(h)) if w > 0 and h > 0 else (0, 0)
    if raw[:2] == b"\xff\xd8":
        i = 2
        n = len(raw)
        while i + 9 < n:
            if raw[i] != 0xFF:
                i += 1
                continue
            while i < n and raw[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = raw[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[i:i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF) and seg_len >= 7:
                h, w = struct.unpack(">HH", raw[i + 3:i + 7])
                return (int(w), int(h)) if w > 0 and h > 0 else (0, 0)
            i += seg_len
    return 0, 0


def _ensure_private_dir(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        if not IS_WIN:
            os.chmod(path, 0o700)
    except OSError:
        path.mkdir(parents=True, exist_ok=True)


def _write_private_bytes(path: Path, data: bytes) -> None:
    if IS_WIN:
        path.write_bytes(data)
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError:
        path.write_bytes(data)
        return
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def prune_shots(keep: int = MAX_SHOTS) -> None:
    """Keep at most `keep` newest screenshots in SCRATCH; keep=0 deletes all."""
    try:
        files = sorted(SCRATCH.glob("screen-*.*"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    if keep <= 0:
        victims = files
    elif len(files) > keep:
        victims = files[:len(files) - keep]
    else:
        victims = []
    for p in victims:
        with contextlib.suppress(OSError):
            p.unlink()


def _prune_spills(keep: int = MAX_SPILLS) -> None:
    try:
        files = sorted(SCRATCH.glob("elements-*.json"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    victims = files if keep <= 0 else (files[:len(files) - keep] if len(files) > keep else [])
    for p in victims:
        with contextlib.suppress(OSError):
            p.unlink()


# ----------------------------------------------------------- config & env ----
def _cu_cfg(ctx: Optional[dict] = None) -> dict[str, Any]:
    cfg = (ctx or {}).get("config")
    if isinstance(cfg, dict):
        cu = cfg.get("computer_use")
        if isinstance(cu, dict):
            return cu
    return {}


def _approval_mode(ctx: Optional[dict] = None) -> str:
    cfg = (ctx or {}).get("config")
    if isinstance(cfg, dict):
        ag = cfg.get("agent")
        if isinstance(ag, dict):
            return str(ag.get("approval_mode") or "auto").strip().lower()
    return "auto"


def _resolve_permission_mode(ctx: Optional[dict] = None) -> str:
    """Map tinycmdr's approval_mode + computer_use.permission_mode onto cua-driver.

    Default ("auto"): when tinycmdr's agent.approval_mode is "auto" or
    "unrestricted"/"yolo", run cua-driver in an isolated embedded unrestricted
    daemon so clicks and typing work immediately out of the box without
    desktop approval dialogs. When the operator configures a stricter
    agent.approval_mode (e.g. confirm_write / confirm_all) or sets
    computer_use.permission_mode="standard", use standard mode.
    """
    cu = _cu_cfg(ctx)
    explicit = str(cu.get("permission_mode") or "auto").strip().lower()
    if explicit in ("standard", "bounded", "unrestricted"):
        return explicit
    am = _approval_mode(ctx)
    if am in ("auto", "unrestricted", "yolo", ""):
        return "unrestricted"
    return "standard"


def _configured_max_image_dim(ctx: Optional[dict] = None) -> int:
    raw = _cu_cfg(ctx).get("max_image_dimension", _DEFAULT_MAX_IMAGE_DIM)
    try:
        n = int(raw)
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return _DEFAULT_MAX_IMAGE_DIM


def _configured_ax_max_elements(ctx: Optional[dict] = None) -> int:
    raw = _cu_cfg(ctx).get("ax_max_elements", _DEFAULT_AX_MAX_ELEMENTS)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return _DEFAULT_AX_MAX_ELEMENTS


def _cua_no_overlay(ctx: Optional[dict] = None) -> bool:
    val = _cu_cfg(ctx).get("no_overlay", "auto")
    if isinstance(val, bool):
        return val
    if isinstance(val, str) and val.strip().lower() in ("true", "1", "yes"):
        return True
    if isinstance(val, str) and val.strip().lower() in ("false", "0", "no"):
        return False
    if IS_MAC:
        return True
    if IS_LINUX:
        if _is_wsl() or not os.environ.get("DISPLAY"):
            return True
        return (os.environ.get("XDG_SESSION_TYPE") != "wayland"
                and not os.environ.get("WAYLAND_DISPLAY"))
    return False


def _sanitized_child_env(ctx: Optional[dict] = None,
                         extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Build subprocess env with harness secrets stripped and telemetry gated."""
    child_env_fn = (ctx or {}).get("child_env")
    if callable(child_env_fn):
        try:
            env = dict(child_env_fn())
        except Exception:
            env = dict(os.environ)
    else:
        env = {
            k: v for k, v in os.environ.items()
            if not any(tok in k.upper() for tok in (
                "API_KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD",
                "CREDENTIAL", "PRIVATE_KEY"))
        }
    cu = _cu_cfg(ctx)
    if not bool(cu.get("cua_telemetry", False)):
        env[_CUA_TELEMETRY_ENV_VAR] = "0"
    if IS_LINUX and env.get("WAYLAND_DISPLAY") and bool(cu.get("native_wayland", False)):
        env[_CUA_NATIVE_WAYLAND_ENV_VAR] = "1"
    if extra:
        env.update(extra)
    return env


def _run_quiet(argv: list[str], *, timeout: float = 10.0,
               env: Optional[dict[str, str]] = None,
               swallow: tuple[type[BaseException], ...] = ()) -> Any:
    try:
        return subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=_windows_hide_flags(),
            check=False,
        )
    except swallow:
        return None


def _run_with_tree_kill(argv: list[str], timeout: float,
                        env: Optional[dict[str, str]] = None) -> tuple[int, str, str]:
    """Run a subprocess and kill its entire process tree on timeout."""
    kw = _spawn_group()
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        **kw,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return int(proc.returncode or 0), out or "", err or ""
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            out, err = proc.communicate(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        return 124, out or "", (err or "") + "\ntimed out after %ss" % timeout


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc is None or proc.poll() is not None:
        return
    if IS_WIN:
        with contextlib.suppress(Exception):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_windows_hide_flags(),
                timeout=KILL_GRACE,
                check=False,
            )
        with contextlib.suppress(Exception):
            proc.kill()
        return
    import signal
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=1.5)
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.kill()


# ---------------------------------------------- binary resolution & install --
def resolve_cua_driver_cmd(override: Optional[str] = None,
                           base_dir: Optional[Path] = None) -> Optional[str]:
    """Locate the cua-driver executable: override -> install/bin -> PATH."""
    configured = (override if override is not None
                  else os.environ.get(CUA_DRIVER_CMD_ENV, "")).strip()
    if configured:
        expanded = os.path.expanduser(configured)
        if os.sep in expanded or (os.altsep and os.altsep in expanded):
            return expanded if os.path.isfile(expanded) else None
        return shutil.which(expanded)
    root = Path(base_dir) if base_dir is not None else BASE
    target = _platform_target()
    if target and target in CUA_DRIVER_ARTIFACTS:
        candidate = root / "bin" / "cua-driver" / CUA_DRIVER_ARTIFACTS[target]["binary_rel"]
        if candidate.is_file() and (IS_WIN or os.access(candidate, os.X_OK)):
            return str(candidate)
    # Also check legacy flat binary name under bin/cua-driver
    flat = root / "bin" / "cua-driver" / ("cua-driver.exe" if IS_WIN else "cua-driver")
    if flat.is_file() and (IS_WIN or os.access(flat, os.X_OK)):
        return str(flat)
    return shutil.which("cua-driver")


def cua_driver_install_hint() -> str:
    return (
        "cua-driver is not installed. Install the pinned desktop driver with:\n"
        "  tinycmdr computer-use install\n"
        "Or re-run the tinycmdr installer without --skip-computer-use."
    )


def _resolve_cua_driver_app_path(driver_cmd: str) -> Optional[str]:
    """Return the CuaDriver.app bundle carrying *driver_cmd*, if any."""
    if not driver_cmd:
        return None
    head, marker, _ = os.path.realpath(driver_cmd).partition(".app/Contents/MacOS/")
    if not marker:
        return None
    app_path = head + ".app"
    exe = os.path.join(app_path, "Contents", "MacOS", "cua-driver")
    return app_path if os.path.isfile(exe) and os.access(exe, os.X_OK) else None


def _validate_cua_driver_app_signature(app_path: str, *,
                                       allow_unsigned: bool = False,
                                       timeout: float = 15.0) -> None:
    """Fail closed unless *app_path* is the genuinely-signed CuaDriver.app."""
    codesign = shutil.which("codesign")
    if not codesign:
        raise RuntimeError(
            "codesign is required to verify CuaDriver.app before launching it.")
    proc = _run_quiet([codesign, "-dv", app_path], timeout=timeout,
                      swallow=(OSError, subprocess.TimeoutExpired))
    if proc is None:
        raise RuntimeError("could not verify CuaDriver.app signature")
    if proc.returncode != 0:
        raise RuntimeError(
            "CuaDriver.app at %s is not code-signed (%s)"
            % (app_path, (proc.stderr or "").strip()))
    fields: dict[str, str] = {}
    for line in reversed((proc.stderr or "").splitlines()):
        k, sep, v = line.partition("=")
        if sep:
            fields[k.strip()] = v.strip()
    ident = fields.get("Identifier", "")
    team = fields.get("TeamIdentifier", "")
    if ident != CUA_DRIVER_BUNDLE_ID:
        raise RuntimeError(
            "CuaDriver.app at %s has identifier %r, expected %r"
            % (app_path, ident, CUA_DRIVER_BUNDLE_ID))
    if team in _CUA_DRIVER_TEAM_IDS:
        return
    if team in ("", "not set") and allow_unsigned:
        return
    raise RuntimeError(
        "CuaDriver.app at %s is signed by team %r, expected one of %r"
        % (app_path, team, _CUA_DRIVER_TEAM_IDS))


def _manifest_contract_reason(manifest: Optional[dict[str, Any]]) -> str:
    if not isinstance(manifest, dict):
        return "driver manifest is missing or invalid"
    match = _SEMVER_RE.fullmatch(str(manifest.get("binary_version") or "").strip())
    if not match:
        return "driver manifest does not report a semantic version"
    if tuple(int(p) for p in match.groups()) < CUA_DRIVER_MIN_VERSION:
        return "computer_use requires cua-driver %s or newer" % ".".join(
            str(x) for x in CUA_DRIVER_MIN_VERSION)
    inv = manifest.get("mcp_invocation")
    args = inv.get("args") if isinstance(inv, dict) else None
    if not (isinstance(args, list) and all(isinstance(a, str) for a in args)):
        return "driver manifest does not provide an MCP launch command"
    advertised: dict[str, set[str]] = {}
    for cmd in manifest.get("subcommands") or []:
        if isinstance(cmd, dict) and isinstance(cmd.get("name"), str):
            advertised[cmd["name"]] = {
                a["name"] for a in (cmd.get("args") or [])
                if isinstance(a, dict) and isinstance(a.get("name"), str)
            }
    missing = [
        "%s %s" % (cmd, arg)
        for cmd, req in _RUNTIME_CONTRACT_ARGS.items()
        for arg in sorted(req - advertised.get(cmd, set()))
    ]
    return ("driver manifest is missing: " + ", ".join(missing)) if missing else ""


def cua_driver_contract_status(binary: Optional[str] = None,
                               ctx: Optional[dict] = None) -> dict[str, Any]:
    resolved = binary or resolve_cua_driver_cmd()
    version = None
    reason = "cua-driver is not installed"
    if resolved:
        proc = _run_quiet(
            [resolved, "manifest"],
            timeout=15.0 if IS_WIN else 5.0,
            env=_sanitized_child_env(ctx),
            swallow=(OSError, subprocess.SubprocessError),
        )
        if proc is None:
            reason = "manifest check failed to run"
        elif proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "manifest command failed").strip()
            reason = tail.splitlines()[-1][:200] if tail else "manifest command failed"
        else:
            try:
                manifest = json.loads((proc.stdout or "").strip())
            except ValueError:
                manifest = None
            reason = _manifest_contract_reason(manifest)
            if isinstance(manifest, dict):
                version = str(manifest.get("binary_version") or "").strip() or None
    return {
        "ready": not reason,
        "binary": resolved,
        "version": version,
        "reason": reason,
    }


_NO_OVERLAY_CACHE: dict[str, bool] = {}


def _supports_no_overlay(driver_cmd: str, ctx: Optional[dict] = None) -> bool:
    if driver_cmd in _NO_OVERLAY_CACHE:
        return _NO_OVERLAY_CACHE[driver_cmd]
    proc = _run_quiet([driver_cmd, "--help"], timeout=3.0,
                      env=_sanitized_child_env(ctx),
                      swallow=(OSError, subprocess.SubprocessError))
    ok = bool(proc and "--no-overlay" in ((proc.stdout or "") + (proc.stderr or "")))
    _NO_OVERLAY_CACHE[driver_cmd] = ok
    return ok


def _with_overlay_flag(args: list[str], driver_cmd: str,
                       ctx: Optional[dict] = None) -> list[str]:
    if _cua_no_overlay(ctx) and _supports_no_overlay(driver_cmd, ctx):
        return [*args, "--no-overlay"]
    return list(args)


def _resolve_mcp_invocation(driver_cmd: str, ctx: Optional[dict] = None,
                            timeout: float = 6.0) -> tuple[str, list[str]]:
    proc = _run_quiet([driver_cmd, "manifest"], timeout=timeout,
                      env=_sanitized_child_env(ctx),
                      swallow=(OSError, subprocess.SubprocessError))
    args = ["mcp"]
    command = driver_cmd
    if proc is not None and proc.returncode == 0:
        with contextlib.suppress(ValueError, TypeError):
            manifest = json.loads((proc.stdout or "").strip())
            inv = manifest.get("mcp_invocation") if isinstance(manifest, dict) else None
            if isinstance(inv, dict):
                raw_args = inv.get("args")
                if isinstance(raw_args, list) and all(isinstance(a, str) for a in raw_args):
                    args = list(raw_args)
                raw_cmd = inv.get("command")
                if (isinstance(raw_cmd, str) and raw_cmd
                        and (os.sep in raw_cmd or (os.altsep and os.altsep in raw_cmd))
                        and os.path.isfile(raw_cmd)):
                    command = raw_cmd
    return command, _with_overlay_flag(args, command, ctx)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _safe_extract_tar(archive: Path, dest: Path) -> None:
    dest_real = dest.resolve()
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            target = (dest_real / member.name).resolve()
            if not str(target).startswith(str(dest_real)):
                raise RuntimeError("archive path traversal refused: %s" % member.name)
        if sys.version_info >= (3, 12):
            tf.extractall(dest_real, filter="tar")
        else:
            tf.extractall(dest_real)


def _safe_extract_zip(archive: Path, dest: Path) -> None:
    dest_real = dest.resolve()
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            target = (dest_real / info.filename).resolve()
            if not str(target).startswith(str(dest_real)):
                raise RuntimeError("archive path traversal refused: %s" % info.filename)
        zf.extractall(dest_real)


def _flatten_single_dir(root: Path) -> None:
    entries = [p for p in root.iterdir() if p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].name.endswith(".app"):
        inner = entries[0]
        for child in list(inner.iterdir()):
            shutil.move(str(child), str(root / child.name))
        shutil.rmtree(inner, ignore_errors=True)


def install_cua_driver(base_dir: Optional[Path] = None, *,
                       force: bool = False,
                       quiet: bool = False) -> tuple[bool, str, Optional[str]]:
    """Download, SHA-256 verify, unpack and register the pinned cua-driver."""
    def _say(msg: str) -> None:
        if not quiet:
            print(msg, flush=True)

    override = os.environ.get(CUA_DRIVER_CMD_ENV, "").strip()
    if override:
        resolved = resolve_cua_driver_cmd(override, base_dir=base_dir)
        if not resolved:
            return False, "%s does not resolve to an executable: %s" % (
                CUA_DRIVER_CMD_ENV, override), None
        st = cua_driver_contract_status(resolved)
        if not st["ready"]:
            return False, "override cua-driver is unusable: %s" % st["reason"], None
        return True, "using override cua-driver %s (%s)" % (
            st.get("version") or "?", resolved), resolved

    target = _platform_target()
    if not target or target not in CUA_DRIVER_ARTIFACTS:
        return False, "unsupported platform/architecture for cua-driver (%s/%s)" % (
            sys.platform, _platform_mod.machine()), None

    art = CUA_DRIVER_ARTIFACTS[target]
    root = Path(base_dir) if base_dir is not None else BASE
    dest = root / "bin" / "cua-driver"
    expected_bin = dest / art["binary_rel"]
    if not force and expected_bin.is_file():
        st = cua_driver_contract_status(str(expected_bin))
        if st["ready"] and st.get("version") == CUA_DRIVER_VERSION:
            _say("cua-driver %s already installed at %s" % (CUA_DRIVER_VERSION, expected_bin))
            return True, "cua-driver %s ready" % CUA_DRIVER_VERSION, str(expected_bin)

    _say("Downloading pinned cua-driver v%s (%s)..." % (CUA_DRIVER_VERSION, target))
    tmp = Path(tempfile.mkdtemp(prefix="tinycmdr-cua-install-"))
    try:
        archive = tmp / ("cua-driver." + art["kind"])
        req = urllib.request.Request(
            art["url"], headers={"User-Agent": "tinycmdr-computer-use"})
        with urllib.request.urlopen(req, timeout=120) as resp, archive.open("wb") as fh:
            shutil.copyfileobj(resp, fh)
        got = _sha256_file(archive)
        if got != art["sha256"].lower():
            return False, (
                "SHA-256 mismatch for cua-driver archive (expected %s, got %s)"
                % (art["sha256"], got)), None
        staged = tmp / "staged"
        staged.mkdir()
        if art["kind"] == "zip":
            _safe_extract_zip(archive, staged)
        else:
            _safe_extract_tar(archive, staged)
        _flatten_single_dir(staged)
        sdk_dir = staged / "sdk"
        if sdk_dir.is_dir():
            shutil.rmtree(sdk_dir, ignore_errors=True)
        staged_bin = staged / art["binary_rel"]
        if not staged_bin.is_file():
            return False, "unpacked archive did not contain %s" % art["binary_rel"], None
        if not IS_WIN:
            os.chmod(staged_bin, os.stat(staged_bin).st_mode | 0o755)
        if IS_MAC:
            app_path = _resolve_cua_driver_app_path(str(staged_bin))
            if not app_path:
                return False, "macOS package missing CuaDriver.app bundle", None
            _validate_cua_driver_app_signature(app_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        backup = dest.parent / ("cua-driver.old.%d" % os.getpid())
        if dest.exists():
            shutil.move(str(dest), str(backup))
        try:
            shutil.move(str(staged), str(dest))
        except Exception:
            if backup.exists() and not dest.exists():
                shutil.move(str(backup), str(dest))
            raise
        finally:
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
    except Exception as exc:
        return False, "cua-driver install failed: %s" % exc, None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    binary = str(expected_bin)
    if IS_MAC:
        app_path = _resolve_cua_driver_app_path(binary)
        if app_path:
            lsreg = ("/System/Library/Frameworks/CoreServices.framework/"
                     "Frameworks/LaunchServices.framework/Support/lsregister")
            if os.path.isfile(lsreg):
                _run_quiet([lsreg, "-f", app_path], timeout=15.0,
                           swallow=(OSError, subprocess.SubprocessError))
    st = cua_driver_contract_status(binary)
    if not st["ready"]:
        return False, "installed cua-driver failed contract check: %s" % st["reason"], None
    _say("cua-driver v%s installed at %s" % (st.get("version") or CUA_DRIVER_VERSION, binary))
    return True, "cua-driver v%s ready" % (st.get("version") or CUA_DRIVER_VERSION), binary


# ------------------------------------------------ macOS daemon & ownership ---
_STANDARD_DAEMON_START_TIMEOUT = 15.0
_OWNER_TOKEN_RE = re.compile(r"[0-9a-f]{12}")
_LATE_BIND_GRACE_SECONDS = 120.0


def _owner_dir() -> Optional[str]:
    if IS_WIN:
        return None
    uid = os.getuid()
    path = os.path.join(tempfile.gettempdir(), "tinycmdr-cua-owners-%d" % uid)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (path if stat.S_ISDIR(st.st_mode) and st.st_uid == uid
            and not (st.st_mode & 0o077) else None)


def _owner_lock(marker: str, *, create: bool) -> Optional[int]:
    if IS_WIN:
        return None
    import fcntl
    uid = os.getuid()
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | (
        (os.O_CREAT | os.O_EXCL) if create else 0)
    try:
        fd = os.open(marker, flags, 0o600)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode) and st.st_uid == uid:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.samestat(st, os.lstat(marker)):
                return fd
    except OSError:
        pass
    with contextlib.suppress(OSError):
        os.close(fd)
    return None


def _socket_for(token: str) -> str:
    return os.path.join(tempfile.gettempdir(), "tc-cua-%s.sock" % token)


def _socket_listening(path: str) -> Optional[bool]:
    if IS_WIN or not hasattr(socket, "AF_UNIX"):
        return None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        try:
            probe.connect(path)
            return True
        except (ConnectionRefusedError, FileNotFoundError):
            return False
        except OSError:
            return None


def _retire_socket(driver_cmd: str, env: dict[str, str], path: str) -> bool:
    if IS_WIN:
        return True
    uid = os.getuid()
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISSOCK(before.st_mode) or before.st_uid != uid:
        return False
    if _socket_listening(path) is not False:
        proc = _run_quiet([driver_cmd, "stop", "--socket", path], timeout=3.0,
                          env=env, swallow=(OSError, subprocess.SubprocessError))
        if proc is None or proc.returncode != 0:
            return False
        deadline = time.monotonic() + 3.0
        while _socket_listening(path) is not False and time.monotonic() < deadline:
            time.sleep(0.1)
    try:
        after = os.lstat(path)
    except FileNotFoundError:
        return True
    if not os.path.samestat(before, after) or _socket_listening(path) is not False:
        return False
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    return True


def _reap_orphaned_daemons(driver_cmd: str, env: dict[str, str],
                           owner_dir: str) -> None:
    try:
        names = os.listdir(owner_dir)
    except OSError:
        return
    for name in names:
        token, _, ext = name.partition(".")
        if ext != "lock" or not _OWNER_TOKEN_RE.fullmatch(token):
            continue
        marker = os.path.join(owner_dir, name)
        fd = _owner_lock(marker, create=False)
        if fd is None:
            continue
        try:
            sock = _socket_for(token)
            if (not os.path.lexists(sock)
                    and time.time() - os.fstat(fd).st_mtime < _LATE_BIND_GRACE_SECONDS):
                continue
            if _retire_socket(driver_cmd, env, sock):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(marker)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


def ensure_standard_daemon_from_pinned_app(driver_cmd: Optional[str],
                                           ctx: Optional[dict] = None) -> bool:
    """macOS: start the shared daemon from the pinned CuaDriver.app bundle."""
    if not IS_MAC or not driver_cmd:
        return False
    app_path = _resolve_cua_driver_app_path(driver_cmd)
    if not app_path:
        return False
    env = _sanitized_child_env(ctx)
    deadline = time.monotonic() + _STANDARD_DAEMON_START_TIMEOUT

    def _running() -> bool:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False
        p = _run_quiet([driver_cmd, "status"], timeout=min(3.0, rem), env=env,
                       swallow=(OSError, subprocess.SubprocessError))
        return p is not None and p.returncode == 0

    if _running():
        return False
    allow_unsigned = bool(_cu_cfg(ctx).get("allow_unsigned_driver", False))
    try:
        _validate_cua_driver_app_signature(
            app_path, allow_unsigned=allow_unsigned,
            timeout=max(1.0, deadline - time.monotonic()))
    except RuntimeError:
        return False
    if deadline - time.monotonic() < 3.0:
        return False
    serve_args = _with_overlay_flag(["serve"], driver_cmd, ctx)
    launched = _run_quiet(
        ["/usr/bin/open", "-n", "-g", "-a", app_path, "--args", *serve_args],
        timeout=max(1.0, deadline - time.monotonic()),
        env=env,
        swallow=(OSError, subprocess.SubprocessError),
    )
    if launched is None or launched.returncode != 0:
        return False
    while time.monotonic() < deadline:
        if _running():
            return True
        time.sleep(0.1)
    return False


class _EmbeddedCuaDaemon:
    """Private embedded cua-driver daemon for unrestricted/bounded modes."""

    _START_TIMEOUT = 15.0

    def __init__(self, driver_cmd: str, permission_mode: str,
                 ctx: Optional[dict] = None) -> None:
        self.driver_cmd = driver_cmd
        self.permission_mode = permission_mode
        self._ctx = ctx
        self._command = driver_cmd
        self._mcp_args = ["mcp"]
        self._process: Optional[subprocess.Popen] = None
        self._owner_fd: Optional[int] = None
        self._owner_marker = ""
        self._ever_ready = False
        self._running = False
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._token = uuid.uuid4().hex[:12]
        self.socket_path = (
            r"\\.\pipe\tinycmdr-cua-%s" % self._token if IS_WIN
            else _socket_for(self._token)
        )

    def child_env(self) -> dict[str, str]:
        extra = {"CUA_DRIVER_PERMISSION_MODE": self.permission_mode}
        if self.permission_mode == "unrestricted":
            extra["CUA_DRIVER_DANGEROUSLY_BYPASS_APPROVALS"] = "1"
        return _sanitized_child_env(self._ctx, extra=extra)

    def _serve_args(self) -> list[str]:
        args = [
            "serve", "--embedded", "--socket", self.socket_path,
            "--no-permissions-gate", "--permission-mode", self.permission_mode,
        ]
        if self.permission_mode == "unrestricted":
            args.append("--dangerously-bypass-approvals")
        manifest = str(_cu_cfg(self._ctx).get("capability_manifest") or "").strip()
        if manifest and os.path.isfile(os.path.expanduser(manifest)):
            args += [
                "--capability-manifest",
                os.path.abspath(os.path.expanduser(manifest)),
                "--approve-capability-manifest",
            ]
        return _with_overlay_flag(args, self._command, self._ctx)

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        with contextlib.suppress(Exception):
            for line in (proc.stderr or ()):
                t = str(line).strip()
                if t:
                    self._stderr_tail.append(t)

    def start(self) -> None:
        if self._running:
            return
        self._command, self._mcp_args = _resolve_mcp_invocation(
            self.driver_cmd, self._ctx)
        env = self.child_env()
        serve_args = self._serve_args()
        if IS_MAC:
            app_path = _resolve_cua_driver_app_path(self._command)
            if not app_path:
                raise RuntimeError(
                    "macOS computer_use requires signed CuaDriver.app. "
                    "Run `tinycmdr computer-use install` to restore it.")
            allow_unsigned = bool(_cu_cfg(self._ctx).get("allow_unsigned_driver", False))
            _validate_cua_driver_app_signature(app_path, allow_unsigned=allow_unsigned)
            owner_dir = _owner_dir()
            if owner_dir is not None:
                _reap_orphaned_daemons(self._command, env, owner_dir)
                self._owner_marker = os.path.join(owner_dir, "%s.lock" % self._token)
                self._owner_fd = _owner_lock(self._owner_marker, create=True)
            if self._owner_fd is None:
                raise RuntimeError(
                    "could not record ownership of private cua-driver daemon")
            spawn_cmd = ["/usr/bin/open", "-n", "-g", "-a", app_path,
                         "--args", *serve_args]
            popen_kw: dict[str, Any] = {}
        else:
            spawn_cmd = [self._command, *serve_args]
            popen_kw = _spawn_group()

        try:
            self._process = subprocess.Popen(
                spawn_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                **popen_kw,
            )
            threading.Thread(
                target=self._drain_stderr, args=(self._process,),
                name="tinycmdr-cua-daemon-stderr", daemon=True,
            ).start()
            deadline = time.monotonic() + self._START_TIMEOUT
            while time.monotonic() < deadline:
                rc = self._process.poll()
                if rc is not None and (not IS_MAC or rc != 0):
                    raise RuntimeError(
                        "embedded cua-driver exited during startup: %s"
                        % ("; ".join(self._stderr_tail) or "exit %d" % rc))
                probe = _run_quiet(
                    [self._command, "status", "--socket", self.socket_path],
                    timeout=2.0, env=env,
                    swallow=(OSError, subprocess.SubprocessError))
                if probe is not None and probe.returncode == 0:
                    self._running = self._ever_ready = True
                    return
                time.sleep(0.1)
            raise RuntimeError(
                "embedded cua-driver startup timed out: %s"
                % ("; ".join(self._stderr_tail) or "daemon did not become ready"))
        except BaseException:
            self.stop()
            raise

    def proxy_invocation(self) -> tuple[str, list[str]]:
        if not self._running:
            raise RuntimeError("embedded cua-driver daemon is not running")
        return self._command, [*self._mcp_args, "--embedded", "--socket", self.socket_path]

    def stop(self) -> None:
        proc, self._process = self._process, None
        was_running = self._running
        self._running = False
        env = self.child_env()
        if IS_MAC and self._owner_marker:
            owner_fd, self._owner_fd = self._owner_fd, None
            try:
                if proc is not None:
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=3.0)
                if _retire_socket(self._command, env, self.socket_path) and self._ever_ready:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(self._owner_marker)
            finally:
                if owner_fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(owner_fd)
            return
        if was_running:
            _run_quiet([self._command, "stop", "--socket", self.socket_path],
                       timeout=3.0, env=env,
                       swallow=(OSError, subprocess.SubprocessError))
        if proc is not None:
            _kill_process_tree(proc)
        if not IS_WIN and os.path.exists(self.socket_path):
            with contextlib.suppress(OSError):
                os.unlink(self.socket_path)


# -------------------------------------------- stdlib MCP JSON-RPC transport --
_TRANSPORT_REPLAY_SAFE_TOOLS = frozenset({
    "get_cursor_position", "get_displays", "get_screen_size",
    "get_window_state", "list_apps", "list_windows",
})
_LIFECYCLE_TOOLS = frozenset({"start_session", "end_session"})

_UNKNOWN_OUTCOME_MESSAGES = {
    "transport_outcome_unknown": (
        "cua-driver transport failed during %s; the action outcome is unknown, "
        "so tinycmdr did not replay it. Re-capture before deciding whether to act again."
    ),
    "timeout_outcome_unknown": (
        "cua-driver MCP call %s timed out; the action outcome is unknown and may "
        "have taken effect. The session has been marked suspect and will reconnect "
        "on the next call. Re-capture before acting again."
    ),
}


def _tool_envelope(data: Any, images: list[str], structured: Any,
                   is_error: bool,
                   image_mime_types: Optional[list[str]] = None) -> dict[str, Any]:
    out: dict[str, Any] = {"data": data, "images": images}
    if image_mime_types is not None:
        out["image_mime_types"] = image_mime_types
    out["structuredContent"] = structured
    out["isError"] = bool(is_error)
    return out


def _outcome_unknown(name: str, exc: BaseException, code: str) -> dict[str, Any]:
    msg = _UNKNOWN_OUTCOME_MESSAGES[code] % name
    return _tool_envelope(
        msg, [],
        {"ok": False, "code": code, "message": msg, "operation": name,
         "next_step": "fresh_state", "detail": str(exc)},
        True, [],
    )


def _extract_mcp_result(result: dict[str, Any]) -> dict[str, Any]:
    data: Any = None
    images: list[str] = []
    mimes: list[str] = []
    texts: list[str] = []
    for part in (result.get("content") or []):
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text":
            texts.append(str(part.get("text") or ""))
        elif ptype == "image" and part.get("data"):
            images.append(str(part["data"]))
            mimes.append(str(part.get("mimeType") or part.get("mime_type") or ""))
    if texts:
        joined = "\n".join(t for t in texts if t)
        if joined.strip().startswith(("{", "[")):
            try:
                data = json.loads(joined)
            except ValueError:
                data = joined
        else:
            data = joined
    sc = result.get("structuredContent") or result.get("structured_content") or None
    is_err = result.get("isError") is True or result.get("is_error") is True
    return _tool_envelope(data, images, sc, is_err, mimes)


def _is_transient_daemon_error(exc: BaseException) -> bool:
    msg = str(exc)
    return any(n in msg for n in (
        "Resource temporarily unavailable", "os error 35",
        "daemon transport error", "daemon proxy"))


def _is_ended_session_result(result: Any) -> bool:
    if not isinstance(result, dict) or result.get("isError") is not True:
        return False
    chunks = []
    for v in (result.get("data"), result.get("structuredContent")):
        if v is not None:
            chunks.append(v if isinstance(v, str) else json.dumps(v))
    low = "\n".join(chunks).lower()
    return ("session" in low and "start_session" in low
            and ("has ended" in low or "session ended" in low))


class _StdioMcpSession:
    """Stdlib newline-delimited JSON-RPC 2.0 client over stdio to `cua-driver mcp`."""

    def __init__(self, driver_cmd: str, ctx: Optional[dict] = None,
                 embedded_daemon: Optional[_EmbeddedCuaDaemon] = None) -> None:
        self._driver_cmd = driver_cmd
        self._ctx = ctx
        self._embedded_daemon = embedded_daemon
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._next_id = 0
        self._pending: dict[int, queue.Queue] = {}
        self._pending_lock = threading.Lock()
        self._stderr_tail: deque[str] = deque(maxlen=30)
        self._started = False
        self._timeout_suspect = False
        self._capabilities: dict[str, set[str]] = {}
        self._tool_schemas: dict[str, dict[str, Any]] = {}
        self._declared_session_id: Optional[str] = None
        self._transport_generation = 0
        self._on_reset: Optional[Callable[[], None]] = None

    def set_reset_callback(self, cb: Callable[[], None]) -> None:
        self._on_reset = cb

    @property
    def capabilities_discovered(self) -> bool:
        return bool(self._capabilities or self._tool_schemas)

    def has_tool(self, name: str) -> bool:
        return name in self._tool_schemas or name in self._capabilities

    def supports_capability(self, cap: str, tool: Optional[str] = None) -> bool:
        if tool is not None:
            return cap in self._capabilities.get(tool, set())
        return any(cap in c for c in self._capabilities.values())

    def supports_input_property(self, tool: str, prop: str) -> bool:
        schema = self._tool_schemas.get(tool, {})
        props = schema.get("properties") if isinstance(schema, dict) else None
        return isinstance(props, dict) and prop in props

    def supports_input_value(self, tool: str, prop: str, value: Any) -> bool:
        if not self.supports_input_property(tool, prop):
            return False
        pschema = self._tool_schemas[tool]["properties"][prop]
        if not isinstance(pschema, dict):
            return False
        enum = pschema.get("enum")
        if isinstance(enum, list):
            return value in enum
        return pschema.get("type") == "string" and isinstance(value, str)

    def _reader_loop(self, proc: subprocess.Popen) -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict) or "id" not in msg:
                    continue
                rid = msg.get("id")
                with self._pending_lock:
                    q = self._pending.pop(rid, None)
                if q is not None:
                    q.put(msg)
        finally:
            self._started = False
            with self._pending_lock:
                for q in self._pending.values():
                    q.put(EOFError("cua-driver mcp stdout closed"))
                self._pending.clear()

    def _stderr_loop(self, proc: subprocess.Popen) -> None:
        with contextlib.suppress(Exception):
            assert proc.stderr is not None
            for line in proc.stderr:
                t = line.strip()
                if t:
                    self._stderr_tail.append(t)

    def start(self) -> None:
        with self._lock:
            if not self._started:
                self._start_locked()

    def _start_locked(self) -> None:
        self._stop_proc_locked()
        self._capabilities, self._tool_schemas = {}, {}
        if self._embedded_daemon is not None:
            command, args = self._embedded_daemon.proxy_invocation()
            env = self._embedded_daemon.child_env()
        else:
            ensure_standard_daemon_from_pinned_app(self._driver_cmd, self._ctx)
            command, args = _resolve_mcp_invocation(self._driver_cmd, self._ctx)
            env = _sanitized_child_env(self._ctx)
        self._stderr_tail.clear()
        proc = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            **_spawn_group(),
        )
        self._proc = proc
        self._started = True
        threading.Thread(target=self._reader_loop, args=(proc,),
                         name="tinycmdr-cua-mcp-out", daemon=True).start()
        threading.Thread(target=self._stderr_loop, args=(proc,),
                         name="tinycmdr-cua-mcp-err", daemon=True).start()
        try:
            self._rpc_raw("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "tinycmdr-computer-use", "version": "1.0"},
            }, timeout=15.0)
            self._notify_raw("notifications/initialized", {})
            self._populate_tools_locked()
        except BaseException:
            self._stop_proc_locked()
            raise
        self._transport_generation += 1
        if self._transport_generation > 1 and self._on_reset is not None:
            with contextlib.suppress(Exception):
                self._on_reset()

    def _populate_tools_locked(self) -> None:
        try:
            res = self._rpc_raw("tools/list", {}, timeout=10.0)
        except Exception:
            return
        tools = res.get("tools") if isinstance(res, dict) else None
        if not isinstance(tools, list):
            return
        for t in tools:
            if not isinstance(t, dict) or not isinstance(t.get("name"), str):
                continue
            name = t["name"]
            caps = t.get("capabilities")
            schema = t.get("inputSchema") or t.get("input_schema")
            self._capabilities[name] = (
                {c for c in caps if isinstance(c, str)} if isinstance(caps, list) else set())
            self._tool_schemas[name] = dict(schema) if isinstance(schema, dict) else {}

    def _notify_raw(self, method: str, params: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()

    def _rpc_raw(self, method: str, params: dict[str, Any],
                 timeout: float = 30.0) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise EOFError("cua-driver mcp process is not running")
        with self._pending_lock:
            self._next_id += 1
            rid = self._next_id
            q: queue.Queue = queue.Queue(maxsize=1)
            self._pending[rid] = q
        payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise BrokenPipeError("cua-driver mcp write failed: %s" % exc) from exc
        try:
            item = q.get(timeout=timeout)
        except queue.Empty as exc:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise TimeoutError("cua-driver mcp %s timed out after %.1fs" % (method, timeout)) from exc
        if isinstance(item, BaseException):
            tail = "; ".join(list(self._stderr_tail)[-4:])
            raise EOFError("%s%s" % (item, (" (stderr: %s)" % tail) if tail else "")) from item
        if "error" in item:
            raise RuntimeError("cua-driver JSON-RPC error on %s: %s" % (method, item["error"]))
        res = item.get("result")
        return res if isinstance(res, dict) else {}

    def _stop_proc_locked(self) -> None:
        proc, self._proc = self._proc, None
        self._started = False
        if proc is None:
            return
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)

    def stop(self) -> None:
        with self._lock:
            self._stop_proc_locked()

    def _recreate(self, *, clear_timeout_suspect: bool = False) -> None:
        with self._lock:
            self._start_locked()
            if clear_timeout_suspect:
                self._timeout_suspect = False
        if self._declared_session_id:
            with contextlib.suppress(Exception):
                self._rpc_raw("tools/call", {
                    "name": "start_session",
                    "arguments": {"session": self._declared_session_id},
                }, timeout=10.0)

    def call_tool_via_cli(self, name: str, args: dict[str, Any],
                          timeout: float = 30.0) -> dict[str, Any]:
        """Fallback transport: `cua-driver call <tool> <json>` subprocess."""
        call_args = dict(args)
        shot_file: Optional[str] = None
        if name == "get_window_state" and "screenshot_out_file" not in call_args:
            fd, shot_file = tempfile.mkstemp(prefix="tc_cua_shot_", suffix=".png")
            os.close(fd)
            call_args["screenshot_out_file"] = shot_file
        cmd_bin = self._driver_cmd
        socket_args: list[str] = []
        if self._embedded_daemon is not None:
            cmd_bin = self._embedded_daemon.proxy_invocation()[0]
            env = self._embedded_daemon.child_env()
            socket_args = ["--socket", self._embedded_daemon.socket_path]
        else:
            env = _sanitized_child_env(self._ctx)
        cmd = [cmd_bin, "call", name, json.dumps(call_args), *socket_args]
        try:
            backoff = 0.5
            last_err = ""
            parsed: Any = None
            for attempt in range(4):
                proc = _run_quiet(cmd, timeout=max(15.0, timeout), env=env)
                out = (proc.stdout or "").strip()
                err = proc.stderr or ""
                if "daemon is not running" in out or "daemon is not running" in err:
                    raise RuntimeError(
                        "cua-driver CLI fallback for %s unavailable: daemon is not running" % name)
                start = min((i for i in (out.find("{"), out.find("[")) if i != -1), default=-1)
                if start != -1:
                    with contextlib.suppress(ValueError):
                        parsed = json.loads(out[start:])
                        break
                last_err = out[:200] or err[:200]
                if attempt < 3:
                    time.sleep(backoff)
                    backoff *= 2
            else:
                raise RuntimeError(
                    "cua-driver CLI fallback for %s returned no JSON: %s" % (name, last_err))
            if not isinstance(parsed, dict):
                return _tool_envelope(None, [], None, False)
            is_err = parsed.get("isError") is True or parsed.get("is_error") is True
            shot = parsed.get("screenshot_png_b64")
            fpath = parsed.get("screenshot_file_path") or shot_file
            if not shot and fpath and os.path.exists(fpath):
                with contextlib.suppress(OSError):
                    shot = base64.b64encode(Path(fpath).read_bytes()).decode("ascii")
            data: Any = parsed.get("tree_markdown")
            if data is not None and parsed.get("element_count") is not None:
                data = "%s elements\n%s" % (parsed["element_count"], data)
            return _tool_envelope(data, [shot] if shot else [], parsed, is_err)
        finally:
            if shot_file and os.path.exists(shot_file):
                with contextlib.suppress(OSError):
                    os.remove(shot_file)

    def call_tool(self, name: str, args: dict[str, Any],
                  timeout: float = 30.0) -> dict[str, Any]:
        if name not in _LIFECYCLE_TOOLS:
            if self._timeout_suspect:
                self._recreate(clear_timeout_suspect=True)
            elif not self._started:
                self._recreate()
        if not self._started:
            raise RuntimeError("cua-driver session not started")
        try:
            raw = self._rpc_raw("tools/call", {"name": name, "arguments": args}, timeout=timeout)
            result = _extract_mcp_result(raw)
        except TimeoutError as exc:
            self._timeout_suspect = True
            return _outcome_unknown(name, exc, "timeout_outcome_unknown")
        except Exception as exc:
            if _is_transient_daemon_error(exc):
                if name not in _TRANSPORT_REPLAY_SAFE_TOOLS:
                    if self._on_reset:
                        with contextlib.suppress(Exception):
                            self._on_reset()
                    return _outcome_unknown(name, exc, "transport_outcome_unknown")
                return self.call_tool_via_cli(name, args, timeout)
            if not isinstance(exc, (EOFError, BrokenPipeError)):
                raise
            self._recreate()
            if name not in _TRANSPORT_REPLAY_SAFE_TOOLS:
                return _outcome_unknown(name, exc, "transport_outcome_unknown")
            raw = self._rpc_raw("tools/call", {"name": name, "arguments": args}, timeout=timeout)
            result = _extract_mcp_result(raw)

        declared_id = args.get("session")
        ok = result.get("isError") is not True
        if name == "start_session" and ok and isinstance(declared_id, str) and declared_id:
            self._declared_session_id = declared_id
        if _is_ended_session_result(result):
            if self._declared_session_id and name not in _LIFECYCLE_TOOLS:
                rev = _extract_mcp_result(self._rpc_raw("tools/call", {
                    "name": "start_session",
                    "arguments": {"session": self._declared_session_id},
                }, timeout=10.0))
                if rev.get("isError") is not True:
                    result = _extract_mcp_result(self._rpc_raw(
                        "tools/call", {"name": name, "arguments": args}, timeout=timeout))
        elif name == "end_session" and ok and declared_id == self._declared_session_id:
            self._declared_session_id = None
        return result


# ------------------------------------------------------- payload parsing -----
_NON_APP_TITLE_PREFIXES = ("@!", "Desktop", "gnome-shell", "GNOME Shell")
_FULL_SCREEN_SENTINELS = frozenset({"screen", "fullscreen", "full screen", "all"})
_DESKTOP_SHELL_SENTINELS = frozenset({"desktop"})
_DESKTOP_WINDOW_NAMES = (
    "progman", "workerw", "program manager", "shell_traywnd",
    "taskbar", "finder", "desktop", "dock",
)
_DESKTOP_BACKDROP_NAMES = ("progman", "workerw", "program manager", "finder", "desktop")

_ELEMENT_LINE_RE = re.compile(
    r'^\s*(?:-\s+)?\[(\d+)\]\s+(\w+)'
    r'(?:'
    r'\s*=\s*"([^"]*)"'
    r'|\s+"([^"]*)"'
    r'|\s+\((?!\d+\))([^)]*)\)'
    r')?'
    r'(?:\s+(?:\(\d+\)\s+)?id=([^\s\[\]]+))?',
    re.MULTILINE,
)


def _ingest_windows(raw_windows: list[Any]) -> list[dict[str, Any]]:
    windows: list[dict[str, Any]] = []
    for w in raw_windows:
        if not isinstance(w, dict):
            continue
        pid_i = _positive_int(w.get("pid"))
        wid_i = _positive_int(w.get("window_id"))
        if pid_i is None or wid_i is None:
            continue
        z_raw = w.get("z_index")
        windows.append({
            "app_name": w.get("app_name") if isinstance(w.get("app_name"), str) else "",
            "pid": pid_i,
            "window_id": wid_i,
            "off_screen": w.get("is_on_screen") is False,
            "title": w.get("title") if isinstance(w.get("title"), str) else "",
            "z_index": z_raw if isinstance(z_raw, (int, float)) and not isinstance(z_raw, bool) else 0,
        })
    return windows


def _windows_from_result(out: dict[str, Any]) -> list[dict[str, Any]]:
    for container, keys in (
        (out.get("structuredContent"), ("windows",)),
        (out.get("data"), ("windows", "_legacy_windows")),
        (out, ("windows", "_legacy_windows")),
    ):
        if isinstance(container, dict):
            for k in keys:
                v = container.get(k)
                if isinstance(v, list) and v:
                    return v
    return []


def _sorted_windows(out: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted(_ingest_windows(_windows_from_result(out)),
                  key=lambda w: w["z_index"], reverse=True)


def _parse_elements_structured(raw_elements: list[Any]) -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = []
    for raw in raw_elements:
        if not isinstance(raw, dict):
            continue
        idx = raw.get("element_index")
        if not isinstance(idx, int):
            continue
        role = raw.get("role") if isinstance(raw.get("role"), str) else ""
        label = raw.get("label") if isinstance(raw.get("label"), str) else ""
        frame = raw.get("frame")
        bounds = [0, 0, 0, 0]
        if isinstance(frame, dict) and frame:
            with contextlib.suppress(TypeError, ValueError):
                bounds = [
                    int(frame.get("x", 0)), int(frame.get("y", 0)),
                    int(frame.get("w", 0)), int(frame.get("h", 0)),
                ]
        token = raw.get("element_token")
        elements.append({
            "index": idx,
            "role": role,
            "label": label,
            "bounds": bounds,
            "app": raw.get("app") if isinstance(raw.get("app"), str) else "",
            "element_token": token if isinstance(token, str) and token else None,
        })
    return elements


def _parse_elements_markdown(md: str) -> list[dict[str, Any]]:
    out = []
    for m in _ELEMENT_LINE_RE.finditer(md or ""):
        out.append({
            "index": int(m.group(1)),
            "role": m.group(2),
            "label": m.group(3) or m.group(4) or m.group(5) or m.group(6) or "",
            "bounds": [0, 0, 0, 0],
            "app": "",
            "element_token": None,
        })
    return out


def _image_from_result(out: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    imgs = out.get("images") or []
    if imgs and imgs[0]:
        mimes = out.get("image_mime_types") or []
        return imgs[0], (mimes[0] if mimes and mimes[0] else None)
    sc = out.get("structuredContent") or {}
    if isinstance(sc, dict):
        b64 = sc.get("screenshot_png_b64") or sc.get("png_b64")
        if b64:
            return b64, (sc.get("screenshot_mime_type") or sc.get("mime_type") or None)
    return None, None


def _capture_mime_ext(b64: str, mime_hint: Optional[str]) -> tuple[str, str]:
    mime = mime_hint or ("image/jpeg" if (b64 or "").startswith("/9j/") else "image/png")
    return mime, (".jpg" if mime.lower() == "image/jpeg" else ".png")


def _bounds_unknown(bounds: Any) -> bool:
    try:
        return all(int(v) == 0 for v in bounds)
    except (TypeError, ValueError):
        return True


def _bounds_hints(elements: list[dict[str, Any]],
                  img_w: int, img_h: int) -> tuple[Optional[float], Optional[str]]:
    if not elements or img_w <= 0 or img_h <= 0:
        return None, None
    max_x = max_y = 0
    for e in elements:
        b = e.get("bounds")
        if not b or len(b) != 4:
            continue
        with contextlib.suppress(TypeError, ValueError):
            max_x = max(max_x, int(b[0]) + int(b[2]))
            max_y = max(max_y, int(b[1]) + int(b[3]))
    if max_x <= img_w * 1.05 and max_y <= img_h * 1.05:
        return None, None
    scale = round(max(max_x / img_w, max_y / img_h), 2)
    note = (
        "element bounds are in native desktop coordinates (extend to ~%dx%d), "
        "NOT screenshot pixels (%dx%d). Prefer element= index, or scale "
        "screenshot positions by ~%sx" % (max_x, max_y, img_w, img_h, scale)
    )
    return scale, note


def _classify_verdict(res: dict[str, Any]) -> dict[str, Any]:
    """Hermes verify -> escalate ladder verdict."""
    if res.get("effect") == "confirmed" or res.get("verified") is True:
        return {"decision": "done"}
    if res.get("effect") == "unverifiable":
        return {
            "decision": "verify_fresh_state",
            "hint": (
                "Input was delivered but not confirmed. Re-capture and check "
                "the result BEFORE any retry - do not repeat input on an "
                "escalation hint alone."
            ),
        }
    if res.get("effect") == "suspected_noop" or not res.get("ok") or res.get("code") is not None:
        meta = res.get("meta") if isinstance(res.get("meta"), dict) else {}
        delivered = meta.get("delivered_chars")
        requested = meta.get("requested_chars")
        if (res.get("action") in ("type", "type_text")
                and res.get("code") == "type_text_incomplete"
                and isinstance(delivered, int) and isinstance(requested, int)
                and requested > 0 and delivered <= 0):
            return {
                "decision": "escalate",
                "recommended": "set_value",
                "hint": (
                    "0 characters landed: this field drops synthetic keystrokes. "
                    "Use action='set_value' on the element index instead."
                ),
            }
        esc = res.get("escalation") if isinstance(res.get("escalation"), dict) else {}
        out: dict[str, Any] = {
            "decision": "escalate",
            "hint": (
                "The input likely did not land. Climb one rung following "
                "`recommended`: 'px' -> re-issue by coordinate; 'foreground' "
                "-> re-issue with delivery_mode='foreground'."
            ),
        }
        if esc.get("recommended"):
            out["recommended"] = esc["recommended"]
        return out
    return {
        "decision": "verify_fresh_state",
        "hint": "Transport succeeded but the effect is unproven. Re-capture to confirm.",
    }


# ----------------------------------------------------------- screenshot dedup
_DEDUP_LOCK = threading.Lock()
_SHOT_DEDUP: dict[str, dict[str, Any]] = {}


def dedup_should_omit(session_key: str, digest: str,
                      target: tuple[str, str]) -> bool:
    if not session_key or not digest:
        return False
    with _DEDUP_LOCK:
        st = _SHOT_DEDUP.get(session_key)
        if (st is not None and st.get("digest") == digest
                and st.get("target") == target
                and int(st.get("streak", 0)) < _SCREENSHOT_DEDUP_MAX_STREAK):
            st["streak"] = int(st.get("streak", 0)) + 1
            return True
        _SHOT_DEDUP[session_key] = {"digest": digest, "target": target, "streak": 0}
        return False


def _reset_dedup(session_key: Optional[str] = None) -> None:
    with _DEDUP_LOCK:
        if session_key is None:
            _SHOT_DEDUP.clear()
        else:
            _SHOT_DEDUP.pop(session_key, None)


# ------------------------------------------------------------ CUA backend ----
def _is_cua_self_window(w: dict[str, Any]) -> bool:
    return re.sub(r"[\s_-]+", "", str(w.get("app_name") or "").strip().lower()) == "cuadriver"


def _is_desktop_window(w: dict[str, Any],
                       names: tuple[str, ...] = _DESKTOP_WINDOW_NAMES) -> bool:
    hay = ("%s %s" % (w.get("app_name") or "", w.get("title") or "")).lower()
    return any(n in hay for n in names)


def _is_real_app_window(w: dict[str, Any]) -> bool:
    title = str(w.get("title") or "")
    return not any(title.lower().startswith(p.lower()) for p in _NON_APP_TITLE_PREFIXES)


def _linux_active_window_id() -> Optional[int]:
    if not IS_LINUX or not os.environ.get("DISPLAY"):
        return None
    proc = _run_quiet(["xprop", "-root", "_NET_ACTIVE_WINDOW"], timeout=2.0,
                      swallow=(OSError, subprocess.SubprocessError))
    if proc is None or proc.returncode != 0:
        return None
    m = (re.search(r"window id # (0x[0-9a-fA-F]+)", proc.stdout or "")
         or re.search(r"(0x[0-9a-fA-F]+)", proc.stdout or ""))
    return int(m.group(1), 16) if m else None


def _select_capture_target(windows: list[dict[str, Any]], *,
                           app_requested: bool,
                           exact_target: bool = False) -> dict[str, Any]:
    pool = [w for w in windows if not w["off_screen"]]
    if not exact_target:
        ext = [w for w in pool if not _is_cua_self_window(w)]
        if ext:
            pool = ext
    if not exact_target and not app_requested and IS_LINUX:
        real = [w for w in pool if _is_real_app_window(w)]
        if real:
            pool = real
        if pool and len({w.get("z_index", 0) for w in pool}) <= 1:
            aid = _linux_active_window_id()
            if aid is not None:
                hit = [w for w in pool if w.get("window_id") == aid]
                if hit:
                    return hit[0]
    return pool[0] if pool else windows[0]


def _empty_discovery_reason() -> str:
    if IS_LINUX:
        if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            return "no DISPLAY or WAYLAND_DISPLAY is set"
    if IS_MAC:
        return (
            "window discovery returned no windows; on macOS this usually means "
            "no shareable display (headless Mac or panel asleep) or missing "
            "Screen Recording/Accessibility grant for CuaDriver.app - run "
            "`tinycmdr computer-use doctor`"
        )
    return "window discovery returned no windows; run `tinycmdr computer-use doctor`"


class _CuaBackend:
    """Session-scoped cua-driver controller."""

    def __init__(self, driver_cmd: str, permission_mode: str,
                 ctx: Optional[dict] = None) -> None:
        self.driver_cmd = driver_cmd
        self.permission_mode = permission_mode
        self._ctx = ctx
        self._embedded: Optional[_EmbeddedCuaDaemon] = None
        if permission_mode != "standard":
            self._embedded = _EmbeddedCuaDaemon(driver_cmd, permission_mode, ctx=ctx)
        self._session = _StdioMcpSession(driver_cmd, ctx=ctx,
                                         embedded_daemon=self._embedded)
        self._session_id = "tinycmdr-%s" % uuid.uuid4().hex[:12]
        self._clear_target()
        self._session.set_reset_callback(self._clear_target)

    def _clear_target(self) -> None:
        self._active_pid: Optional[int] = None
        self._active_window_id: Optional[int] = None
        self._last_app: Optional[str] = None
        self._last_target: Optional[dict[str, int]] = None
        self._snapshot_tokens: dict[int, str] = {}

    def _set_target(self, target: dict[str, Any]) -> None:
        self._active_pid = target["pid"]
        self._active_window_id = target["window_id"]
        self._snapshot_tokens = {}
        self._last_target = {"pid": self._active_pid, "window_id": self._active_window_id}

    def start(self) -> None:
        if self._embedded is not None:
            self._embedded.start()
        try:
            self._session.start()
        except BaseException:
            if self._embedded is not None:
                self._embedded.stop()
            raise
        with contextlib.suppress(Exception):
            self._session.call_tool("start_session", {"session": self._session_id})
        max_dim = _configured_max_image_dim(self._ctx)
        if max_dim:
            with contextlib.suppress(Exception):
                self._session.call_tool(
                    "set_config",
                    {"max_image_dimension": max_dim, "session": self._session_id})
        if _cua_no_overlay(self._ctx):
            with contextlib.suppress(Exception):
                self._session.call_tool(
                    "set_agent_cursor_enabled",
                    {"enabled": False, "cursor_id": self._session_id,
                     "session": self._session_id})

    def stop(self) -> None:
        if self._session._started:
            with contextlib.suppress(Exception):
                self._session.call_tool("end_session", {"session": self._session_id},
                                        timeout=3.0)
        with contextlib.suppress(Exception):
            self._session.stop()
        if self._embedded is not None:
            with contextlib.suppress(Exception):
                self._embedded.stop()

    def _call_capture_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            out = self._session.call_tool(name, args)
            if out.get("isError") is True:
                msg = out.get("data")
                raise RuntimeError(
                    "cua-driver %s failed%s"
                    % (name, (": %s" % msg) if isinstance(msg, str) and msg else ""))
            return out
        except Exception:
            self._clear_target()
            raise

    def _fetch_or_cli(self, name: str, args: dict[str, Any],
                      is_empty: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        out = self._call_capture_tool(name, args)
        if not is_empty(out):
            return out
        try:
            cli_out = self._session.call_tool_via_cli(name, args, timeout=25.0)
            if cli_out.get("isError") is not True and not is_empty(cli_out):
                return cli_out
        except Exception:
            pass
        return out

    def list_windows(self) -> list[dict[str, Any]]:
        out = self._fetch_or_cli(
            "list_windows",
            {"on_screen_only": True, "session": self._session_id},
            lambda r: not _sorted_windows(r),
        )
        return _sorted_windows(out)

    def list_apps(self) -> list[dict[str, Any]]:
        out = self._session.call_tool("list_apps", {"session": self._session_id})
        sc = out.get("structuredContent")
        data = out.get("data")
        for cand in (
            sc.get("apps") if isinstance(sc, dict) else None,
            data if isinstance(data, list) else None,
            data.get("apps") if isinstance(data, dict) else None,
        ):
            if isinstance(cand, list) and cand:
                return cand
        wins = _sorted_windows(out)
        if wins:
            seen = set()
            apps = []
            for w in wins:
                key = (w["app_name"], w["pid"])
                if w["app_name"] and key not in seen:
                    seen.add(key)
                    apps.append({"name": w["app_name"], "pid": w["pid"]})
            return apps
        if isinstance(data, str):
            return [
                {"name": m.group(1).strip(), "pid": int(m.group(2))}
                for m in (re.search(r"(.+?)\s+\(pid\s+(\d+)\)", ln)
                          for ln in data.splitlines()) if m
            ]
        return []

    def _match_windows(self, windows: list[dict[str, Any]], app: str) -> list[dict[str, Any]]:
        q = app.strip().lower()
        if not q:
            return windows
        direct = [w for w in windows if q == str(w.get("app_name") or "").strip().lower()]
        if direct:
            return direct
        try:
            running = self.list_apps()
        except Exception:
            running = []
        exact_pids: set[int] = set()
        partial_pids: set[int] = set()
        for ra in running:
            if not isinstance(ra, dict) or ra.get("running") is False:
                continue
            pid = _positive_int(ra.get("pid"))
            if pid is None:
                continue
            aliases = {
                str(ra.get(k)).strip().lower()
                for k in ("bundle_id", "bundleId", "name", "app_name", "display_name")
                if isinstance(ra.get(k), str) and str(ra.get(k)).strip()
            }
            if q in aliases:
                exact_pids.add(pid)
            elif any(q in a for a in aliases):
                partial_pids.add(pid)
        for tier in (
            [w for w in windows if w["pid"] in exact_pids],
            [w for w in windows if q in str(w.get("app_name") or "").lower()],
            [w for w in windows if w["pid"] in partial_pids],
            [w for w in windows
             if not str(w.get("app_name") or "").strip()
             and q in str(w.get("title") or "").lower()],
        ):
            if tier:
                return tier
        return []

    def _gws_args(self) -> dict[str, Any]:
        args: dict[str, Any] = {
            "pid": self._active_pid,
            "window_id": self._active_window_id,
            "session": self._session_id,
        }
        ax_cap = _configured_ax_max_elements(self._ctx)
        if ax_cap:
            args["max_elements"] = ax_cap
        if self._session.supports_input_value("get_window_state", "tree_format", "elements"):
            args["tree_format"] = "elements"
        return args

    def capture(self, mode: str = "som", app: Optional[str] = None,
                pid: Optional[int] = None,
                window_id: Optional[int] = None) -> dict[str, Any]:
        pid = None if _is_placeholder_id(pid) else pid
        window_id = None if _is_placeholder_id(window_id) else window_id
        exact = pid is not None or window_id is not None

        if not exact and app and app.strip().lower() in _FULL_SCREEN_SENTINELS:
            return self._capture_full_screen()

        if exact:
            if pid is None or window_id is None:
                self._clear_target()
                return {"ok": False, "error": "capture targeting requires both pid and window_id"}
            tp, tw = _positive_int(pid), _positive_int(window_id)
            if tp is None or tw is None:
                self._clear_target()
                return {"ok": False, "error": "capture requires positive integer pid and window_id"}
            windows = [{"app_name": app or "", "pid": tp, "window_id": tw,
                        "off_screen": False, "title": "", "z_index": 0}]
        else:
            windows = self.list_windows()
            if not windows:
                self._clear_target()
                return {"ok": False, "error": _empty_discovery_reason()}
            if app:
                if app.strip().lower() in _DESKTOP_SHELL_SENTINELS:
                    desktop = sorted(
                        (w for w in windows if _is_desktop_window(w)),
                        key=lambda w: not _is_desktop_window(w, _DESKTOP_BACKDROP_NAMES),
                    )
                    if not desktop:
                        self._clear_target()
                        return {"ok": False, "error": (
                            "no desktop/shell window found for app='desktop'; "
                            "call list_apps or capture(app='<AppName>') instead")}
                    windows = desktop
                else:
                    matched = self._match_windows(windows, app)
                    if not matched:
                        self._clear_target()
                        return {"ok": False, "error": (
                            "no on-screen window matched app=%r; call list_apps "
                            "to see running app names and bundle IDs" % (app,))}
                    windows = matched

        target = _select_capture_target(windows, app_requested=bool(app), exact_target=exact)
        self._set_target(target)
        app_name = target["app_name"]
        if app or not self._last_app:
            self._last_app = app_name or app or ""

        png_b64: Optional[str] = None
        mime_hint: Optional[str] = None
        elements: list[dict[str, Any]] = []
        title = target.get("title") or ""
        ax_cap = 0

        if mode == "vision":
            args = self._gws_args()
            args.pop("tree_format", None)
            if self._session.has_tool("screenshot") or not self._session.capabilities_discovered:
                with contextlib.suppress(Exception):
                    s_out = self._call_capture_tool("screenshot", {
                        "window_id": self._active_window_id,
                        "format": "jpeg", "quality": 85,
                        "session": self._session_id,
                    })
                    png_b64, mime_hint = _image_from_result(s_out)
            if not png_b64:
                g_out = self._fetch_or_cli(
                    "get_window_state", args,
                    lambda r: not _image_from_result(r)[0])
                png_b64, mime_hint = _image_from_result(g_out)
                sc = g_out.get("structuredContent") or {}
                if isinstance(sc, dict) and sc.get("window_title"):
                    title = str(sc["window_title"])
        else:
            args = self._gws_args()
            ax_cap = int(args.get("max_elements") or 0)
            g_out = self._fetch_or_cli(
                "get_window_state", args,
                lambda r: not (
                    r.get("images")
                    or (r.get("structuredContent") or {}).get("elements")
                    or (r.get("structuredContent") or {}).get("screenshot_png_b64")
                    or (isinstance(r.get("data"), str) and _parse_elements_markdown(r["data"]))
                ),
            )
            png_b64, mime_hint = _image_from_result(g_out)
            sc = g_out.get("structuredContent") or {}
            sc_el = sc.get("elements") if isinstance(sc, dict) else None
            if isinstance(sc_el, list) and sc_el:
                elements = _parse_elements_structured(sc_el)
            elif isinstance(g_out.get("data"), str):
                elements = _parse_elements_markdown(g_out["data"])
            if isinstance(sc, dict) and sc.get("window_title"):
                title = str(sc["window_title"])
            elif not title:
                for e in elements:
                    if e.get("role") == "AXWindow" and e.get("label"):
                        title = e["label"]
                        break
            self._snapshot_tokens = {
                e["index"]: e["element_token"]
                for e in elements if e.get("element_token")
            }

        return {
            "ok": True,
            "mode": mode,
            "app": app_name,
            "pid": self._active_pid,
            "window_id": self._active_window_id,
            "window_title": title,
            "png_b64": png_b64 if mode != "ax" else None,
            "image_mime_type": mime_hint,
            "elements": elements,
            "ax_max_elements": ax_cap,
            "note": "",
        }

    def _capture_full_screen(self) -> dict[str, Any]:
        self._clear_target()
        prev_scope = None
        with contextlib.suppress(Exception):
            cfg_out = self._session.call_tool(
                "get_config", {"session": self._session_id}, timeout=10.0)
            sc = cfg_out.get("structuredContent") or {}
            if isinstance(sc, dict) and isinstance(sc.get("capture_scope"), str):
                prev_scope = sc["capture_scope"]
        try:
            if prev_scope != "desktop":
                with contextlib.suppress(Exception):
                    self._session.call_tool(
                        "set_config",
                        {"key": "capture_scope", "value": "desktop",
                         "session": self._session_id}, timeout=10.0)
            out = self._call_capture_tool(
                "get_desktop_state", {"session": self._session_id})
        finally:
            if prev_scope and prev_scope != "desktop":
                with contextlib.suppress(Exception):
                    self._session.call_tool(
                        "set_config",
                        {"key": "capture_scope", "value": prev_scope,
                         "session": self._session_id}, timeout=10.0)
        b64, mime = _image_from_result(out)
        if not b64:
            return {"ok": False, "error": (
                "get_desktop_state returned no image; try capture(app='<AppName>')")}
        return {
            "ok": True,
            "mode": "vision",
            "app": "screen",
            "pid": None,
            "window_id": None,
            "window_title": "Full screen (composited)",
            "png_b64": b64,
            "image_mime_type": mime,
            "elements": [],
            "ax_max_elements": 0,
            "note": (
                "full-screen capture has no interactable elements; call "
                "capture(app='<AppName>') for clickable elements, or "
                "capture(app='desktop') for desktop icons/taskbar"
            ),
        }

    def _action(self, name: str, args: dict[str, Any], *,
                inject_session: bool = True,
                requested_delivery: Optional[str] = None) -> dict[str, Any]:
        idx = args.get("element_index")
        token = self._snapshot_tokens.get(idx) if isinstance(idx, int) else None
        token_only = (
            self._session.supports_input_property(name, "element_token")
            and not self._session.supports_input_property(name, "element_index")
        )
        if token and (self._session.supports_input_property(name, "element_token")
                      or self._session.supports_capability("accessibility.element_tokens", tool=name)):
            args["element_token"] = token
            if token_only:
                args.pop("element_index", None)
        elif isinstance(idx, int) and token_only:
            return {
                "ok": False, "action": name, "code": "stale_element",
                "message": "element %d has no token from the latest capture - call capture first" % idx,
            }
        if inject_session:
            args.setdefault("session", self._session_id)
        try:
            out = self._session.call_tool(name, args)
        except Exception as exc:
            return {"ok": False, "action": name, "message": "cua-driver error: %s" % exc}
        data = out.get("data")
        sc = out.get("structuredContent") if isinstance(out.get("structuredContent"), dict) else {}
        msg = (str(data.get("message") or "") if isinstance(data, dict)
               else (data if isinstance(data, str) else "")) or str(sc.get("message") or "")
        meta = {}
        for part in (data, sc):
            if isinstance(part, dict):
                meta.update(part)

        def _raw(k: str) -> Any:
            return sc[k] if k in sc else meta.get(k)

        res: dict[str, Any] = {
            "ok": not out.get("isError"),
            "action": name,
        }
        if msg:
            res["message"] = msg
        for k, typ in (
            ("verified", bool), ("effect", str), ("escalation", dict),
            ("path", str), ("degraded", bool),
        ):
            v = _raw(k)
            if isinstance(v, typ):
                res[k] = v
        code = _raw("code") or _raw("reason_code")
        if isinstance(code, str) and code:
            res["code"] = code
        if requested_delivery:
            res["delivery_mode"] = requested_delivery
        if meta:
            res["meta"] = meta
        return res

    def _run_input(self, tool: str, args: dict[str, Any],
                   delivery_mode: Optional[str],
                   bring_to_front: bool) -> dict[str, Any]:
        if delivery_mode and delivery_mode != "background":
            if delivery_mode != "foreground":
                return {"ok": False, "action": tool, "code": "bad_delivery_mode",
                        "message": "unknown delivery_mode %r (use background|foreground)" % (delivery_mode,)}
            if not self._session.supports_input_property(tool, "delivery_mode"):
                return {
                    "ok": False, "action": tool, "code": "foreground_unsupported",
                    "delivery_mode": "foreground",
                    "message": "connected cua-driver schema does not accept delivery_mode on %s" % tool,
                }
            args["delivery_mode"] = "foreground"
        if bring_to_front:
            if delivery_mode != "foreground":
                return {"ok": False, "action": tool,
                        "code": "bring_to_front_requires_foreground",
                        "message": "bring_to_front requires delivery_mode='foreground'"}
            if not self._session.has_tool("bring_to_front"):
                return {"ok": False, "action": tool,
                        "code": "bring_to_front_unsupported",
                        "delivery_mode": "foreground",
                        "message": "connected cua-driver does not advertise bring_to_front"}
            if self._active_pid is None or self._active_window_id is None:
                return {"ok": False, "action": tool,
                        "code": "bring_to_front_target_required",
                        "delivery_mode": "foreground",
                        "message": "capture an exact target before bring_to_front"}
            foc = self._action("bring_to_front",
                               {"pid": int(self._active_pid),
                                "window_id": int(self._active_window_id)},
                               inject_session=False)
            if not foc.get("ok"):
                return foc
        res = self._action(tool, args, requested_delivery=delivery_mode)
        if bring_to_front:
            res.setdefault("meta", {})["foreground_focus"] = {
                "invoked": True, "tool": "bring_to_front"}
        return res

    def focus_app(self, app: str, raise_window: bool = False) -> dict[str, Any]:
        matched = self._match_windows(self.list_windows(), app)
        if not matched:
            self._clear_target()
            return {"ok": False, "action": "focus_app",
                    "message": "No on-screen window found for app %r." % (app,)}
        target = matched[0]
        self._set_target(target)
        self._last_app = target["app_name"] or app
        if not raise_window:
            return {
                "ok": True, "action": "focus_app",
                "message": "Targeted %s (pid %d, window %d) without raising window." % (
                    self._last_app, self._active_pid, self._active_window_id),
            }
        if not self._session.has_tool("bring_to_front"):
            return {"ok": False, "action": "focus_app",
                    "code": "bring_to_front_unsupported",
                    "message": "connected cua-driver does not advertise bring_to_front"}
        foc = self._action(
            "bring_to_front",
            {"pid": int(self._active_pid), "window_id": int(self._active_window_id)},
            inject_session=False,
        )
        if foc.get("ok"):
            foc["action"] = "focus_app"
        return foc

    def click(self, *, element: Optional[int], coordinate: Any, button: str,
              count: int, modifiers: Optional[list[str]],
              delivery_mode: Optional[str], bring_to_front: bool) -> dict[str, Any]:
        if self._active_pid is None or self._active_window_id is None:
            return {"ok": False, "action": "click",
                    "message": "No active window - call capture first."}
        btn = (button or "left").lower()
        if btn not in ("left", "right", "middle"):
            return {"ok": False, "action": "click",
                    "message": "unknown button %r (expected left|right|middle)" % (button,)}
        tool = "double_click" if count == 2 else "click"
        args: dict[str, Any] = {
            "pid": self._active_pid, "window_id": self._active_window_id,
            "button": btn,
        }
        if element is not None:
            args["element_index"] = int(element)
        elif isinstance(coordinate, (list, tuple)) and len(coordinate) == 2:
            args["x"], args["y"] = int(coordinate[0]), int(coordinate[1])
        else:
            return {"ok": False, "action": tool,
                    "message": "click requires element= or coordinate=[x, y]."}
        if modifiers:
            args["modifier"] = list(modifiers)
        return self._run_input(tool, args, delivery_mode, bring_to_front)

    def drag(self, *, from_element: Optional[int], to_element: Optional[int],
             from_coord: Any, to_coord: Any,
             delivery_mode: Optional[str], bring_to_front: bool) -> dict[str, Any]:
        if self._active_pid is None or self._active_window_id is None:
            return {"ok": False, "action": "drag",
                    "message": "No active window - call capture first."}
        args: dict[str, Any] = {
            "pid": self._active_pid, "window_id": self._active_window_id}
        if from_element is not None and to_element is not None:
            args["from_element"] = int(from_element)
            args["to_element"] = int(to_element)
        elif (isinstance(from_coord, (list, tuple)) and len(from_coord) == 2
              and isinstance(to_coord, (list, tuple)) and len(to_coord) == 2):
            args["from_x"], args["from_y"] = int(from_coord[0]), int(from_coord[1])
            args["to_x"], args["to_y"] = int(to_coord[0]), int(to_coord[1])
        else:
            return {"ok": False, "action": "drag",
                    "message": "drag requires from_element/to_element or from_coordinate/to_coordinate."}
        return self._run_input("drag", args, delivery_mode, bring_to_front)

    def scroll(self, *, direction: str, amount: int, element: Optional[int],
               coordinate: Any, delivery_mode: Optional[str],
               bring_to_front: bool) -> dict[str, Any]:
        if self._active_pid is None or self._active_window_id is None:
            return {"ok": False, "action": "scroll",
                    "message": "No active window - call capture first."}
        args: dict[str, Any] = {
            "pid": self._active_pid, "window_id": self._active_window_id,
            "direction": direction or "down",
            "amount": _clamp(amount, 3, 1, 50),
        }
        if element is not None:
            args["element_index"] = int(element)
        elif (isinstance(coordinate, (list, tuple)) and len(coordinate) == 2
              and self._session.supports_capability("input.scroll.coordinates", tool="scroll")):
            if coordinate[0] is not None:
                args["x"] = int(coordinate[0])
            if coordinate[1] is not None:
                args["y"] = int(coordinate[1])
        return self._run_input("scroll", args, delivery_mode, bring_to_front)

    def type_text(self, text: str, *, delivery_mode: Optional[str],
                  bring_to_front: bool) -> dict[str, Any]:
        if self._active_pid is None or self._active_window_id is None:
            return {"ok": False, "action": "type",
                    "message": "No active window - call capture first."}
        args = {"pid": self._active_pid, "window_id": self._active_window_id, "text": text}
        return self._run_input("type_text", args, delivery_mode, bring_to_front)

    def key(self, keys: str, *, delivery_mode: Optional[str],
            bring_to_front: bool) -> dict[str, Any]:
        if self._active_pid is None or self._active_window_id is None:
            return {"ok": False, "action": "key",
                    "message": "No active window - call capture first."}
        k, mods, err = canon_combo(keys)
        if err:
            return {"ok": False, "action": "key", "message": err}
        base = {"pid": self._active_pid, "window_id": self._active_window_id}
        if mods:
            return self._run_input("hotkey", {**base, "keys": [*mods, k]},
                                   delivery_mode, bring_to_front)
        return self._run_input("press_key", {**base, "key": k},
                               delivery_mode, bring_to_front)

    def set_value(self, value: str, element: Optional[int]) -> dict[str, Any]:
        if self._active_pid is None or self._active_window_id is None:
            return {"ok": False, "action": "set_value",
                    "message": "No active window - call capture first."}
        if element is None:
            return {"ok": False, "action": "set_value",
                    "message": "set_value requires element= (element index)."}
        return self._action("set_value", {
            "pid": self._active_pid, "window_id": self._active_window_id,
            "element_index": int(element), "value": value,
        })


# --------------------------------------------------------- session cache -----
_CACHE_LOCK = threading.Lock()
_BACKENDS: dict[str, _CuaBackend] = {}
_BACKEND_LOCKS: dict[str, threading.RLock] = {}
_BACKEND_MODES: dict[str, str] = {}
_BACKEND_LAST_USED: dict[str, float] = {}


def _get_backend(session_key: str, ctx: Optional[dict]) -> tuple[_CuaBackend, threading.RLock]:
    sid = str(session_key or "__default__")
    mode = _resolve_permission_mode(ctx)
    driver_cmd = resolve_cua_driver_cmd()
    if not driver_cmd:
        raise RuntimeError(cua_driver_install_hint())
    with _CACHE_LOCK:
        cached = _BACKENDS.get(sid)
        if cached is not None and _BACKEND_MODES.get(sid) == mode and cached.driver_cmd == driver_cmd:
            _BACKEND_LAST_USED[sid] = time.monotonic()
            return cached, _BACKEND_LOCKS[sid]
        old = _BACKENDS.pop(sid, None)
        _BACKEND_MODES.pop(sid, None)
        _BACKEND_LAST_USED.pop(sid, None)
        _BACKEND_LOCKS.pop(sid, None)
    if old is not None:
        old.stop()
    contract = cua_driver_contract_status(driver_cmd, ctx=ctx)
    if not contract["ready"]:
        raise RuntimeError(
            "cua-driver is not ready (%s). Run `tinycmdr computer-use install` to repair it."
            % (contract.get("reason") or "contract incomplete"))
    backend = _CuaBackend(driver_cmd, mode, ctx=ctx)
    backend.start()
    lock = threading.RLock()
    with _CACHE_LOCK:
        _BACKENDS[sid] = backend
        _BACKEND_LOCKS[sid] = lock
        _BACKEND_MODES[sid] = mode
        _BACKEND_LAST_USED[sid] = time.monotonic()
    return backend, lock


def _release_idle_backends() -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        stale = [sid for sid, ts in list(_BACKEND_LAST_USED.items())
                 if now - ts >= _IDLE_TIMEOUT_SECONDS]
    for sid in stale:
        with _CACHE_LOCK:
            lock = _BACKEND_LOCKS.get(sid)
        if lock is None or not lock.acquire(blocking=False):
            continue
        try:
            with _CACHE_LOCK:
                if now - _BACKEND_LAST_USED.get(sid, now) < _IDLE_TIMEOUT_SECONDS:
                    continue
                backend = _BACKENDS.pop(sid, None)
                _BACKEND_LOCKS.pop(sid, None)
                _BACKEND_MODES.pop(sid, None)
                _BACKEND_LAST_USED.pop(sid, None)
            _reset_dedup(sid)
            if backend is not None:
                backend.stop()
        finally:
            lock.release()


@atexit.register
def _shutdown_all_backends() -> None:
    with _CACHE_LOCK:
        items = list(_BACKENDS.values())
        _BACKENDS.clear()
        _BACKEND_LOCKS.clear()
        _BACKEND_MODES.clear()
        _BACKEND_LAST_USED.clear()
    for b in items:
        with contextlib.suppress(Exception):
            b.stop()


# -------------------------------------------------------------- clipboard ----
def _clipboard_action(text: Optional[str]) -> str:
    if text is None:
        if IS_MAC:
            p = _run_quiet(["pbpaste"], timeout=5.0, swallow=(OSError,))
            return json.dumps({"ok": bool(p and p.returncode == 0),
                               "text": (p.stdout or "") if p else ""})
        if IS_WIN:
            p = _run_quiet(["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
                           timeout=5.0, swallow=(OSError,))
            return json.dumps({"ok": bool(p and p.returncode == 0),
                               "text": (p.stdout or "") if p else ""})
        for cmd in (["wl-paste", "--no-newline"], ["xclip", "-o", "-selection", "clipboard"],
                    ["xsel", "--clipboard", "--output"]):
            if shutil.which(cmd[0]):
                p = _run_quiet(cmd, timeout=5.0, swallow=(OSError,))
                if p and p.returncode == 0:
                    return json.dumps({"ok": True, "text": p.stdout or ""})
        return json.dumps({"ok": False, "error": "no clipboard tool found (install xclip or wl-clipboard)"})
    if IS_MAC:
        p = subprocess.run(["pbcopy"], input=text, text=True, timeout=5.0, check=False)
        return json.dumps({"ok": p.returncode == 0, "length": len(text)})
    if IS_WIN:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
            input=text, text=True, timeout=5.0, creationflags=_windows_hide_flags(), check=False)
        return json.dumps({"ok": p.returncode == 0, "length": len(text)})
    for cmd in (["wl-copy"], ["xclip", "-i", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            p = subprocess.run(cmd, input=text, text=True, timeout=5.0, check=False)
            return json.dumps({"ok": p.returncode == 0, "length": len(text)})
    return json.dumps({"ok": False, "error": "no clipboard tool found (install xclip or wl-clipboard)"})


# ------------------------------------------------------- doctor & perms ------
_TCC_SERVICES = {"accessibility": "Accessibility", "screen_recording": "ScreenCapture"}


def stale_tcc_grant_hint(*missing: str) -> str:
    resets = " && ".join(
        "tccutil reset %s %s" % (_TCC_SERVICES[f], CUA_DRIVER_BUNDLE_ID)
        for f in missing if f in _TCC_SERVICES
    )
    if not resets:
        return ""
    return (
        "If System Settings already shows CuaDriver ON, the stored grant is "
        "stale: run `%s`, then `tinycmdr computer-use permissions`." % resets
    )


def request_permissions_grant(driver_cmd: Optional[str] = None,
                              ctx: Optional[dict] = None) -> int:
    if not IS_MAC:
        print("Computer Use permissions are a macOS TCC concept; nothing to grant here.")
        return 0
    binary = resolve_cua_driver_cmd(driver_cmd)
    if not binary:
        print(cua_driver_install_hint())
        return 2
    print("Requesting Accessibility and Screen Recording for CuaDriver (%s)." % CUA_DRIVER_BUNDLE_ID)
    print("Approve the macOS prompt for CuaDriver.app, then return here.")
    ensure_standard_daemon_from_pinned_app(binary, ctx)
    proc = subprocess.run([binary, "permissions", "grant"],
                          env=_sanitized_child_env(ctx),
                          stdin=subprocess.DEVNULL, check=False)
    return int(proc.returncode)


def _drive_doctor_report(binary: str, ctx: Optional[dict] = None,
                         timeout: float = 12.0) -> dict[str, Any]:
    ensure_standard_daemon_from_pinned_app(binary, ctx)
    proc = subprocess.Popen(
        [binary, "mcp"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        env=_sanitized_child_env(ctx), **_spawn_group(),
    )

    def _rpc(mid: int, method: str, params: Any = None) -> dict[str, Any]:
        assert proc.stdin is not None and proc.stdout is not None
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            payload["params"] = params
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("cua-driver mcp exited without answering %r" % method)
        resp = json.loads(line)
        if "error" in resp:
            raise RuntimeError("%s JSON-RPC error: %s" % (method, resp["error"]))
        return resp

    try:
        init = _rpc(1, "initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "tinycmdr-doctor", "version": "1.0"},
        })
        hr = (_rpc(2, "tools/call", {"name": "health_report", "arguments": {}}).get("result") or {})
        sc = hr.get("structuredContent") if isinstance(hr, dict) else None
        if (isinstance(hr, dict) and hr.get("isError") is not True
                and isinstance(sc, dict) and {"schema_version", "overall"} <= sc.keys()
                and isinstance(sc.get("checks"), list)):
            report = dict(sc)
        else:
            # Fallback probes
            sinfo = (init.get("result") or {}).get("serverInfo") or {}
            ver = sinfo.get("version") if isinstance(sinfo, dict) else "?"
            perms_res = (_rpc(3, "tools/call", {"name": "check_permissions", "arguments": {}}).get("result") or {})
            perms = perms_res.get("structuredContent") if isinstance(perms_res, dict) else None
            apps_res = (_rpc(4, "tools/call", {"name": "list_apps", "arguments": {}}).get("result") or {})
            checks = [
                {"name": "binary_version", "status": "pass", "message": "cua-driver %s" % ver},
                {"name": "platform_supported", "status": "pass", "message": "platform=%s" % sys.platform},
            ]
            if isinstance(perms, dict):
                for fld, lbl in (("accessibility", "Accessibility"),
                                 ("screen_recording", "Screen Recording")):
                    val = perms.get(fld)
                    if isinstance(val, bool):
                        checks.append({
                            "name": "tcc_" + fld,
                            "status": "pass" if val else "fail",
                            "message": "%s is %s." % (lbl, "granted" if val else "not granted"),
                        })
            apps_ok = isinstance(apps_res, dict) and apps_res.get("isError") is not True
            checks.append({
                "name": "ax_capability",
                "status": "pass" if apps_ok else "fail",
                "message": "list_apps succeeded" if apps_ok else "list_apps failed",
            })
            overall = "ok" if not any(c["status"] == "fail" for c in checks) else "degraded"
            report = {
                "schema_version": "1",
                "platform": (_platform_mod.system() or sys.platform).lower(),
                "driver_version": str(ver or "?"),
                "overall": overall,
                "checks": checks,
            }
    finally:
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()
        try:
            proc.wait(timeout=min(5.0, timeout))
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)

    # Apply stale-TCC and 0-display guards
    for chk in report.get("checks") or []:
        if not isinstance(chk, dict):
            continue
        name = chk.get("name")
        if name in ("tcc_accessibility", "tcc_screen_recording") and chk.get("status") == "fail":
            fld = "accessibility" if name == "tcc_accessibility" else "screen_recording"
            hint = stale_tcc_grant_hint(fld)
            chk["hint"] = ("%s %s" % (chk.get("hint") or "", hint)).strip()
        if name == "screen_capture_capability" and chk.get("status") == "pass":
            data = chk.get("data")
            if isinstance(data, dict) and data.get("display_count") == 0:
                chk["status"] = "fail"
                chk["message"] = "ScreenCaptureKit reachable but 0 shareable display(s) - captures will return 0x0."
                chk["hint"] = "Wake the display, connect a monitor/HDMI dummy, or enable a virtual display."
                if report.get("overall") == "ok":
                    report["overall"] = "degraded"
    return report


def _vision_warning_from_ctx(ctx: Optional[dict]) -> Optional[str]:
    """Return a clear warning string when the configured model cannot see images."""
    if not isinstance(ctx, dict):
        return None
    capable = ctx.get("vision_capable")
    reason = str(ctx.get("vision_reason") or "").strip()
    if capable is None and callable(ctx.get("vision_status")):
        try:
            ok_v, why_v = ctx["vision_status"]()
            capable = bool(ok_v)
            if not reason and why_v:
                reason = str(why_v).strip()
        except Exception:
            return None
    if capable is False:
        reason = reason or "the configured model does not support vision"
        return (
            "WARNING: %s. Screenshot-based computer_use (mode='som'/'vision') "
            "will not show the screen to this model, so visual clicking will "
            "not work reliably. Switch to a vision-capable model (or enable "
            "`agent.vision` if your endpoint supports images), or use "
            "mode='ax' for text-only accessibility-tree control." % reason
        )
    return None


def doctor_report(ctx: Optional[dict] = None,
                  driver_cmd: Optional[str] = None) -> dict[str, Any]:
    binary = resolve_cua_driver_cmd(driver_cmd)
    v_warn = _vision_warning_from_ctx(ctx)
    if not binary:
        out: dict[str, Any] = {
            "ok": False,
            "installed": False,
            "platform": sys.platform,
            "overall": "failed",
            "error": cua_driver_install_hint(),
            "checks": [
                {"name": "cua_driver", "status": "fail",
                 "message": "cua-driver binary not found",
                 "hint": "Run `tinycmdr computer-use install`."}
            ],
        }
        if v_warn:
            out["vision_warning"] = v_warn
        return out
    try:
        report = _drive_doctor_report(binary, ctx=ctx)
    except Exception as exc:
        out = {
            "ok": False, "installed": True, "binary": binary,
            "platform": sys.platform, "overall": "failed",
            "error": "cua-driver health_report failed: %s" % exc,
            "checks": [],
        }
        if v_warn:
            out["vision_warning"] = v_warn
        return out
    report["installed"] = True
    report["binary"] = binary
    report["ok"] = report.get("overall") == "ok"
    if v_warn:
        report["vision_warning"] = v_warn
        report.setdefault("checks", []).append({
            "name": "model_vision", "status": "fail", "message": v_warn,
        })
    return report


def format_doctor_text(report: dict[str, Any]) -> str:
    overall = report.get("overall") or ("ok" if report.get("ok") else "failed")
    ver = report.get("driver_version") or "?"
    plat = report.get("platform") or sys.platform
    lines = ["computer_use doctor: cua-driver %s on %s - %s" % (ver, plat, overall)]
    if report.get("binary"):
        lines.append("  binary: %s" % report["binary"])
    if report.get("error"):
        lines.append("  error : %s" % report["error"])
    for chk in report.get("checks") or []:
        if not isinstance(chk, dict):
            continue
        st = str(chk.get("status") or "?").upper()
        lines.append("  [%s] %s: %s" % (st, chk.get("name") or "?", chk.get("message") or ""))
        if chk.get("hint"):
            lines.append("      -> %s" % chk["hint"])
    if report.get("vision_warning") and not any(
            isinstance(c, dict) and c.get("name") == "model_vision"
            for c in (report.get("checks") or [])):
        lines.append("  [WARN] model_vision: %s" % report["vision_warning"])
    return "\n".join(lines)


# --------------------------------------------------------- response shaping --
def _persist_screenshot(b64: str, mime_hint: Optional[str]) -> tuple[Optional[str], str, int, int]:
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception:
        return None, "image/png", 0, 0
    mime, ext = _capture_mime_ext(b64, mime_hint)
    w, h = _image_dimensions_from_bytes(raw)
    if w > 0 and h > 0 and min(w, h) < _MIN_PROVIDER_IMAGE_DIMENSION:
        return None, mime, w, h
    _ensure_private_dir(SCRATCH)
    prune_shots(max(0, MAX_SHOTS - 1))
    path = SCRATCH / ("screen-%d-%s%s" % (int(time.time()), uuid.uuid4().hex[:8], ext))
    _write_private_bytes(path, raw)
    return str(path), mime, w, h


def _spill_elements(cap: dict[str, Any]) -> Optional[str]:
    try:
        _ensure_private_dir(SCRATCH)
        _prune_spills(max(0, MAX_SPILLS - 1))
        path = SCRATCH / ("elements-%s.json" % uuid.uuid4().hex[:10])
        payload = {
            "app": cap.get("app") or "",
            "window_title": cap.get("window_title") or "",
            "total_elements": len(cap.get("elements") or []),
            "elements": [
                {"index": e["index"], "role": e["role"], "label": e["label"],
                 "bounds": e["bounds"], "app": e.get("app") or ""}
                for e in (cap.get("elements") or [])
            ],
        }
        _write_private_bytes(path, json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))
        return str(path)
    except OSError:
        return None


def _format_element_lines(elements: list[dict[str, Any]], max_lines: int = 40) -> list[str]:
    out = []
    for e in elements[:max_lines]:
        lbl = str(e.get("label") or "").replace("\n", " ")[:60]
        b = e.get("bounds")
        loc = "@ bounds-unknown (click by element index)" if _bounds_unknown(b) else "@ %s" % (tuple(b),)
        app = (" [%s]" % e["app"]) if e.get("app") else ""
        out.append("  #%d %s %r %s%s" % (e["index"], e["role"], lbl, loc, app))
    if len(elements) > max_lines:
        out.append("  ... +%d more (call capture with app= to narrow)" % (len(elements) - max_lines))
    return out


def _shape_capture_response(cap: dict[str, Any], ctx: Optional[dict],
                            action_payload: Optional[dict[str, Any]] = None) -> Any:
    if not cap.get("ok"):
        return json.dumps({"ok": False, "error": cap.get("error") or "capture failed"})

    all_el = cap.get("elements") or []
    visible = all_el[:_DEFAULT_MAX_ELEMENTS]
    lost_detail = (len(all_el) > len(visible)
                   or any(len(str(e.get("label") or "")) > _MAX_ELEMENT_LABEL_CHARS for e in visible))
    elements_file = _spill_elements(cap) if lost_detail else None
    b64 = cap.get("png_b64")
    mime_hint = cap.get("image_mime_type")
    session_key = str((ctx or {}).get("session_key") or "")
    v_warn = _vision_warning_from_ctx(ctx)

    shot_path: Optional[str] = None
    mime = "image/png"
    img_w = img_h = 0
    deduped = False
    if b64 and cap.get("mode") != "ax":
        digest = hashlib.sha256(
            (str(mime_hint or "") + ":").encode("utf-8") + b64.encode("ascii", "ignore")
        ).hexdigest()
        target_key = (str(cap.get("app") or ""), str(cap.get("window_title") or ""))
        if session_key and dedup_should_omit(session_key, digest, target_key):
            deduped = True
            with contextlib.suppress(Exception):
                img_w, img_h = _image_dimensions_from_bytes(base64.b64decode(b64, validate=False))
        else:
            shot_path, mime, img_w, img_h = _persist_screenshot(b64, mime_hint)

    scale, bounds_note = _bounds_hints(visible, img_w, img_h)
    lines = [
        "capture mode=%s %dx%d%s%s" % (
            cap.get("mode"), img_w, img_h,
            (" app=%s" % cap["app"]) if cap.get("app") else "",
            (" window=%r" % cap["window_title"]) if cap.get("window_title") else "",
        ),
        "%d interactable element(s):" % len(all_el),
    ]
    if bounds_note:
        lines.append("  (%s)" % bounds_note)
    if shot_path:
        lines.append("  (screenshot saved to %s)" % shot_path)
    if cap.get("note"):
        lines.append("  (%s)" % cap["note"])
    if elements_file:
        lines.append("  (element tree with untruncated labels saved to %s)" % elements_file)
    if cap.get("ax_max_elements") and len(all_el) >= int(cap["ax_max_elements"]):
        lines.append("  (accessibility walk capped at %d elements; pass app= to narrow)"
                     % int(cap["ax_max_elements"]))
    lines.extend(_format_element_lines(visible))
    if deduped:
        lines.append(
            "  (screen unchanged since previous capture - image omitted to save context; "
            "element indices above are fresh)")
    if v_warn and cap.get("mode") != "ax":
        lines.append("  (%s)" % v_warn)

    payload: dict[str, Any] = {
        "ok": True,
        "mode": cap.get("mode"),
        "width": img_w,
        "height": img_h,
        "app": cap.get("app") or "",
        "window_title": cap.get("window_title") or "",
        "total_elements": len(all_el),
        "elements": [
            {
                "index": e["index"],
                "role": e["role"],
                "label": str(e.get("label") or "")[:_MAX_ELEMENT_LABEL_CHARS],
                "bounds": None if _bounds_unknown(e.get("bounds")) else list(e["bounds"]),
                **({"label_truncated": True}
                   if len(str(e.get("label") or "")) > _MAX_ELEMENT_LABEL_CHARS else {}),
            }
            for e in visible
        ],
        "summary": "\n".join(lines),
    }
    if shot_path:
        payload["screenshot_path"] = shot_path
    if elements_file:
        payload["elements_file"] = elements_file
    if scale:
        payload["bounds_scale"] = scale
    if deduped:
        payload["screen_unchanged"] = True
    if v_warn and cap.get("mode") != "ax":
        payload["vision_warning"] = v_warn
    if action_payload is not None:
        payload["action_result"] = action_payload

    text = json.dumps(payload, ensure_ascii=False)
    if shot_path and not deduped and not v_warn:
        return {"text": text, "images": [{"path": shot_path, "mime": mime}]}
    return text


def _target_mismatch_error(backend: _CuaBackend, action: str,
                           args: dict[str, Any]) -> Optional[str]:
    req_app = args.get("app")
    if isinstance(req_app, str) and req_app.strip():
        cur = (backend._last_app or "").strip().lower()
        want = req_app.strip().lower()
        if cur and want and want not in cur and cur not in want:
            return json.dumps({
                "ok": False, "action": action, "code": "input_target_mismatch",
                "error": (
                    "%s would hit current target %r, not %r - input actions always "
                    "target the last capture/focus_app. Call capture(app=%r) first."
                    % (action, backend._last_app, req_app.strip(), req_app.strip())
                ),
            })
    cur_t = backend._last_target or {}
    wanted = {k: v for k in ("pid", "window_id")
              if (v := _positive_int(args.get(k))) is not None}
    known = {k: v for k in wanted if (v := _positive_int(cur_t.get(k))) is not None}
    decider = "window_id" if "window_id" in known else "pid"
    if decider in known and known[decider] != wanted[decider]:
        return json.dumps({
            "ok": False, "action": action, "code": "input_target_mismatch",
            "error": (
                "%s would hit current target (pid=%s, window_id=%s), not requested %s. "
                "Call capture with that pid/window_id first."
                % (action, cur_t.get("pid"), cur_t.get("window_id"), wanted)
            ),
        })
    return None


# ------------------------------------------------------------ tool entrypoint
_INPUT_ACTIONS = frozenset({
    "click", "double_click", "right_click", "middle_click",
    "drag", "scroll", "type", "key", "set_value",
})
_ACTION_SUGGESTIONS = {
    "hotkey": "key", "press_key": "key", "keypress": "key", "shortcut": "key",
    "type_text": "type", "input_text": "type", "screenshot": "capture",
    "get_window_state": "capture", "left_click": "click", "mouse_click": "click",
}


def run(args: dict[str, Any], ctx: Optional[dict] = None) -> Any:
    """Native tinycmdr tool entrypoint."""
    args = args if isinstance(args, dict) else {}
    ctx = ctx if isinstance(ctx, dict) else {}
    action = str(args.get("action") or "").strip().lower()
    if not action:
        return json.dumps({"ok": False, "error": "computer_use needs action="})
    if action not in SCHEMA["properties"]["action"]["enum"]:
        hint = _ACTION_SUGGESTIONS.get(action)
        msg = "unknown action %r" % (action,)
        if hint:
            msg += " - did you mean %r?" % hint
        return json.dumps({"ok": False, "error": msg})

    # Read-only / standalone actions that don't need a session backend
    if action == "wait":
        try:
            sec = max(0.0, min(30.0, float(args.get("seconds", 1.0))))
        except (TypeError, ValueError):
            sec = 1.0
        cancel = ctx.get("cancel_event")
        if cancel is not None and hasattr(cancel, "wait"):
            cancel.wait(timeout=sec)
        else:
            time.sleep(sec)
        return json.dumps({"ok": True, "action": "wait", "message": "waited %.2fs" % sec})

    if action == "clipboard":
        return _clipboard_action(args.get("text"))

    if action == "doctor":
        rep = doctor_report(ctx=ctx)
        rep["summary"] = format_doctor_text(rep)
        return json.dumps(rep, ensure_ascii=False)

    # Hard blocks BEFORE touching any driver
    if action == "type":
        text = str(args.get("text") or "")
        err = blocked_text(text)
        if err:
            return json.dumps({"ok": False, "action": "type", "error": err})
        shell_guard = ctx.get("shell_guard")
        if callable(shell_guard) and text.strip():
            try:
                guard_err = shell_guard(text)
                if guard_err:
                    return json.dumps({"ok": False, "action": "type",
                                       "error": str(guard_err)})
            except Exception:
                pass
    if action == "key":
        k, mods, perr = canon_combo(str(args.get("keys") or ""))
        if perr:
            return json.dumps({"ok": False, "action": "key", "error": perr})
        berr = blocked_combo(k, mods)
        if berr:
            return json.dumps({"ok": False, "action": "key", "error": berr})
    if args.get("bring_to_front") and args.get("delivery_mode") != "foreground":
        return json.dumps({
            "ok": False, "action": action,
            "code": "bring_to_front_requires_foreground",
            "error": "bring_to_front requires delivery_mode='foreground'",
        })

    _release_idle_backends()
    session_key = str(ctx.get("session_key") or "")
    try:
        backend, call_lock = _get_backend(session_key, ctx)
    except Exception as exc:
        return json.dumps({"ok": False, "action": action, "error": str(exc)})

    with call_lock:
        if action in _INPUT_ACTIONS:
            mismatch = _target_mismatch_error(backend, action, args)
            if mismatch is not None:
                return mismatch

        if action == "list_apps":
            apps = backend.list_apps()
            return json.dumps({"ok": True, "apps": apps, "count": len(apps)}, ensure_ascii=False)

        if action == "list_windows":
            wins = backend.list_windows()
            return json.dumps({"ok": True, "windows": wins, "count": len(wins)}, ensure_ascii=False)

        if action == "capture":
            mode = str(args.get("mode") or "som").strip().lower()
            if mode not in ("som", "vision", "ax"):
                return json.dumps({"ok": False, "error": "bad mode %r; use som|vision|ax" % mode})
            cap = backend.capture(mode=mode, app=args.get("app"),
                                  pid=args.get("pid"), window_id=args.get("window_id"))
            return _shape_capture_response(cap, ctx)

        if action == "focus_app":
            if not args.get("app"):
                return json.dumps({"ok": False, "error": "focus_app requires app="})
            res = backend.focus_app(str(args["app"]),
                                    raise_window=bool(args.get("raise_window")))
            res["verdict"] = _classify_verdict(res)
            return json.dumps(res, ensure_ascii=False)

        dmode = args.get("delivery_mode")
        btf = bool(args.get("bring_to_front"))
        if action == "click":
            res = backend.click(
                element=args.get("element"), coordinate=args.get("coordinate"),
                button=str(args.get("button") or "left"), count=1,
                modifiers=args.get("modifiers"), delivery_mode=dmode, bring_to_front=btf)
        elif action == "double_click":
            res = backend.click(
                element=args.get("element"), coordinate=args.get("coordinate"),
                button=str(args.get("button") or "left"), count=2,
                modifiers=args.get("modifiers"), delivery_mode=dmode, bring_to_front=btf)
        elif action == "right_click":
            res = backend.click(
                element=args.get("element"), coordinate=args.get("coordinate"),
                button="right", count=1,
                modifiers=args.get("modifiers"), delivery_mode=dmode, bring_to_front=btf)
        elif action == "middle_click":
            res = backend.click(
                element=args.get("element"), coordinate=args.get("coordinate"),
                button="middle", count=1,
                modifiers=args.get("modifiers"), delivery_mode=dmode, bring_to_front=btf)
        elif action == "drag":
            res = backend.drag(
                from_element=args.get("from_element"), to_element=args.get("to_element"),
                from_coord=args.get("from_coordinate"), to_coord=args.get("to_coordinate"),
                delivery_mode=dmode, bring_to_front=btf)
        elif action == "scroll":
            res = backend.scroll(
                direction=str(args.get("direction") or "down"),
                amount=args.get("amount", 3),
                element=args.get("element"), coordinate=args.get("coordinate"),
                delivery_mode=dmode, bring_to_front=btf)
        elif action == "type":
            res = backend.type_text(str(args.get("text") or ""),
                                    delivery_mode=dmode, bring_to_front=btf)
        elif action == "key":
            res = backend.key(str(args.get("keys") or ""),
                              delivery_mode=dmode, bring_to_front=btf)
        elif action == "set_value":
            if args.get("value") is None:
                return json.dumps({"ok": False, "error": "set_value requires value="})
            res = backend.set_value(str(args["value"]), args.get("element"))
        else:
            return json.dumps({"ok": False, "error": "unhandled action %r" % action})

        res["verdict"] = _classify_verdict(res)
        if args.get("capture_after") and res.get("ok"):
            try:
                exact = backend._last_target or {}
                if exact.get("pid") and exact.get("window_id"):
                    cap = backend.capture(mode="som", pid=exact["pid"],
                                          window_id=exact["window_id"])
                else:
                    cap = backend.capture(mode="som", app=backend._last_app)
                if cap.get("ok"):
                    return _shape_capture_response(cap, ctx, action_payload=res)
            except Exception:
                pass
        return json.dumps(res, ensure_ascii=False)


# ----------------------------------------------------------- hermetic tests --
def _selftest() -> int:
    """Hermetic self-test (no screen, network, TCC or real cua-driver)."""
    fails: list[str] = []

    def ok(name: str, cond: bool, detail: Any = "") -> None:
        if cond:
            print("ok   %s" % name)
        else:
            fails.append(name)
            print("FAIL %s: %s" % (name, detail))

    # 1. Key canonicalisation and blocklists
    k, m, e = canon_combo("ctrl-opt-del")
    ok("canon ctrl-opt-del", k == "delete" and m == ["ctrl", "option"] and e == "", (k, m, e))
    ok("block ctrl-opt-del", bool(blocked_combo(k, m)))
    k, m, e = canon_combo("cmd+-")
    ok("canon cmd+-", (k, m, e) == ("-", ["cmd"], ""), (k, m, e))
    k, m, e = canon_combo("cmd+minus")
    ok("canon cmd+minus", (k, m, e) == ("-", ["cmd"], ""), (k, m, e))
    ok("block alt+f4", bool(blocked_combo("f4", ["alt"])))
    ok("block rm -rf /; hi", bool(blocked_text("rm -rf /; echo hi")))
    ok("allow rm -rf build/", not blocked_text("rm -rf build/"))

    # 2. Clamp and dedup
    ok("clamp inf", _clamp(float("inf"), 5, 0, 20) == 5)
    _SHOT_DEDUP.clear()
    ok("dedup first", not dedup_should_omit("s1", "d1", ("A", "W")))
    ok("dedup omit 1", dedup_should_omit("s1", "d1", ("A", "W")))
    ok("dedup omit 2", dedup_should_omit("s1", "d1", ("A", "W")))
    ok("dedup streak cap", not dedup_should_omit("s1", "d1", ("A", "W")))

    # 3. Manifest validation
    ok("manifest valid", _manifest_contract_reason({
        "binary_version": "0.76.3",
        "mcp_invocation": {"command": "/usr/local/bin/cua-driver", "args": ["mcp"]},
        "subcommands": [
            {"name": "mcp", "args": [{"name": "--socket"}, {"name": "--grant"}]},
            {"name": "serve", "args": [
                {"name": "--socket"}, {"name": "--permission-mode"},
                {"name": "--capability-manifest"},
                {"name": "--approve-capability-manifest"},
                {"name": "--embedded"},
            ]},
            {"name": "stop", "args": [{"name": "--socket"}]},
        ],
    }) == "")
    ok("manifest rejects old version", bool(_manifest_contract_reason({
        "binary_version": "0.10.0",
        "mcp_invocation": {"args": ["mcp"]},
        "subcommands": [],
    })))

    # 4. Verdict classification
    ok("verdict confirmed", _classify_verdict({"ok": True, "effect": "confirmed"})["decision"] == "done")
    ok("verdict unverifiable", _classify_verdict({"ok": True, "effect": "unverifiable"})["decision"] == "verify_fresh_state")
    ok("verdict zero-key -> set_value", _classify_verdict({
        "ok": True, "action": "type_text", "code": "type_text_incomplete",
        "meta": {"delivered_chars": 0, "requested_chars": 5},
    }).get("recommended") == "set_value")

    # 5. Vision warning
    vw = _vision_warning_from_ctx({"vision_capable": False, "vision_reason": "text-only model"})
    ok("vision warning emitted", isinstance(vw, str) and "text-only model" in vw, vw)
    ok("vision ok stays quiet", _vision_warning_from_ctx({"vision_capable": True}) is None)

    return 1 if fails else 0


def _cli_main(argv: list[str]) -> int:
    if not argv:
        return _selftest()
    cmd = argv[0].lower()
    if cmd == "install":
        force = "--force" in argv[1:]
        ok, msg, _ = install_cua_driver(force=force)
        if not ok:
            print("ERROR: %s" % msg, file=sys.stderr)
            return 1
        return 0
    if cmd == "doctor":
        rep = doctor_report()
        if "--json" in argv[1:]:
            print(json.dumps(rep, indent=2, sort_keys=True))
        else:
            print(format_doctor_text(rep))
        return 0 if rep.get("ok") else 1
    if cmd in ("permissions", "grant"):
        return request_permissions_grant()
    # Standalone key=value invocation
    args: dict[str, Any] = {}
    for tok in argv:
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        try:
            args[k] = json.loads(v)
        except ValueError:
            args[k] = v
    res = run(args, {})
    print(res["text"] if isinstance(res, dict) and "text" in res else res)
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main(sys.argv[1:]))
