#!/usr/bin/env python3
"""
Audiobus Remote — agent (the computer being shared), GUI edition.

Run this on the computer you want to let someone control. It:
  1. asks the Audiobus server for a fresh 10-character session code,
  2. shows the code in a window for you to share,
  3. when a viewer connects, asks you to Approve or Deny,
  4. once approved, streams the screen and applies the viewer's mouse/keyboard.

Transport: the screen is sent as a WebRTC video stream (VP8, one track per
monitor) directly to the viewer's browser. A WebSocket relayed through the
Cloudflare Worker carries everything else — consent, the monitor list, the
viewer's monitor selection ("want"), the agent-window "blockrects", the viewer's
mouse/keyboard input, and the WebRTC offer/answer/ICE signaling. STUN plus
(when configured) Cloudflare TURN handle NAT traversal.

Consent by design: your screen is not shared until you Approve, a banner is shown
the whole time someone is connected, and closing this window ends the session.
"""

import argparse
import asyncio
import base64
import ctypes
from ctypes import wintypes
import fractions
import io
import json
import os
import queue
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import types
import urllib.request

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

try:
    import websockets
    try:
        from mss import MSS as ScreenGrabber  # mss >= 10
    except ImportError:
        from mss import mss as ScreenGrabber  # mss < 10
    from PIL import Image, ImageGrab
    from pynput.mouse import Button, Controller as MouseController
    from pynput.keyboard import Controller as KeyboardController, Key, KeyCode
    import numpy as np
    import av
    from aiortc import (
        RTCConfiguration,
        RTCIceServer,
        RTCPeerConnection,
        RTCRtpSender,
        RTCSessionDescription,
        MediaStreamTrack,
    )
    from aiortc.mediastreams import MediaStreamError
    from aiortc.sdp import candidate_from_sdp
    from aiortc.codecs.vpx import Vp8Encoder
    from aiortc.codecs.h264 import H264Encoder
except ImportError as exc:  # pragma: no cover - dependency guard
    # The secure-desktop helper/service and the cap-worker use ONLY ctypes + GDI, never the video
    # stack. In a service-spawned child (session 1, SYSTEM) the bundled PyAV DLLs can fail to load
    # (Defender strips the av pyds from the SYSTEM temp); since these modes never touch av/aiortc, let
    # the module finish loading with stubs for whatever didn't bind — the class bodies below subclass
    # MediaStreamTrack / Vp8Encoder / H264Encoder at import time, so those must stay classes.
    if any(a in ("--secure-helper", "--secure-service", "--cap-worker") for a in sys.argv[1:]):
        class _MissingDep:
            def __getattr__(self, _n):
                return None

        class _StubEncoder:
            # The forwarding encoder classes decorate with @Vp8Encoder.target_bitrate.setter at
            # class-definition time, so the stub base must expose target_bitrate as a property.
            def __init__(self, *a, **k):
                pass

            @property
            def target_bitrate(self):
                return None

            @target_bitrate.setter
            def target_bitrate(self, _v):
                pass

        _g = globals()
        _g.setdefault("av", None)
        _g.setdefault("MediaStreamTrack", object)   # ScreenTrack/PreEncTrack only subclass it
        _g.setdefault("Vp8Encoder", _StubEncoder)
        _g.setdefault("H264Encoder", _StubEncoder)
        for _n in ("websockets", "ScreenGrabber", "Image", "ImageGrab", "Button",
                   "MouseController", "KeyboardController", "Key", "KeyCode", "np",
                   "RTCConfiguration", "RTCIceServer", "RTCPeerConnection", "RTCRtpSender",
                   "RTCSessionDescription", "MediaStreamError", "candidate_from_sdp"):
            _g.setdefault(_n, _MissingDep())
    else:
        try:
            messagebox.showerror(
                "Audiobus Remote",
                f"Missing dependency: {exc.name}\n\n"
                "Install requirements first:\n"
                "    python -m pip install -r requirements.txt",
            )
        except Exception:
            sys.stderr.write(f"Missing dependency: {exc.name}\n")
        sys.exit(1)

# Set to the deployed Worker URL. Override with --server or $AUDIOBUS_SERVER.
DEFAULT_SERVER = "https://audiobus-remote.soft-daf.workers.dev"

# Shown in place of the real session code while the agent has no link to the server
# (e.g. internet lost) and no active session: it makes clear the code is not usable
# right now. The real code is restored once the link comes back. Uses the same dotted
# placeholder the panel starts with before a code is assigned (never a valid code).
CODE_PLACEHOLDER = "·" * 10

# A plain product User-Agent. The default "Python-urllib/..." UA is blocked by
# Cloudflare's bot filtering, so we must send our own on every request.
USER_AGENT = "AudiobusRemoteAgent/0.1"

# Connection heartbeat / reconnection tuning.
HB_PING_SECS = 1.0          # send an app-level "ping" this often
HB_WOBBLE_SECS = 1.5        # no "pong" for this long -> flag the link as interrupted
#                            IMMEDIATELY (status goes yellow) from the first missed check,
#                            before the full-drop handling; reverts if the pong resumes
HB_INTERRUPT_SECS = 3.0     # no "pong" for this long -> the server link is interrupted
#                            (close + reconnect, and schedule the Wait/Cut dialog)
HB_RECONNECT_SECS = 1.0     # wait between reconnect attempts (after the first, immediate one)
#                            -> the agent reconnects fast once the internet comes back
HB_CONNECT_TIMEOUT_SECS = 4.0  # cap each (re)connect handshake so a half-open/unreachable
#                                server fails fast instead of hanging ~10s per attempt
HB_WARN_SECS = 2.0          # reconnect starts at once; show the Wait/Cut dialog this long
#                            after the drop is detected -> ~5s total (3s detect + 2s)
HB_MAX_RECONNECT_SECS = 65.0  # > the DO's 60s grace: give up reconnecting after this
INTERRUPT_REASK_MS = 10000  # re-ask the Wait/Cut dialog this long after "Wait"

# WebRTC media self-heal. When the peer connection fails mid-session but our control
# link (the WebSocket) is still healthy, the media path died on its own — e.g. a TURN
# allocation expiring, or an ICE path dropping — which used to END the session (the long
# stable sessions dropped "after 15 minutes or so"). Instead we REBUILD the media with
# fresh ICE/TURN credentials and a new offer, so the session self-heals. Bounded so a
# permanently-broken path eventually falls back to ending cleanly rather than looping.
MEDIA_REOFFER_MAX = 6        # consecutive rebuilds without the media reaching "connected"

# Mouse-wheel sensitivity. Browsers fire many small wheel deltas per gesture (smooth
# scroll / trackpad); the viewer normalizes each to a pixel-ish unit and the agent sums
# them, emitting one scroll "click" per this many normalized pixels. Chrome sends ~100
# px per physical notch, so 100 keeps one notch ~= one click (responsive) while the many
# fractional smooth-scroll/trackpad events COLLAPSE into that one click instead of each
# flooring to a full click — which is what made scrolling hypersensitive. Larger = less.
WHEEL_PX_PER_STEP = 100.0

# Clipboard sync + file transfer tuning.
CLIP_POLL_MS = 500             # how often the GUI thread polls the OS clipboard for changes
CLIP_MAX_BYTES = 256 * 1024    # cap on synced clipboard text (UTF-8); larger is skipped
CLIP_IMG_MAX_BYTES = 16 * 1024 * 1024  # cap on a synced clipboard image (PNG); larger skipped
FILE_CHUNK_BYTES = 128 * 1024  # raw bytes per file-chunk (base64 inflates ~33% on the wire)
FILE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # hard cap per received/sent file (2 GiB)
FILE_WINDOW = 8                # unacked file-chunks allowed in flight (sender flow control)
CLIP_FILES_MAX = 50            # most files advertised/transferred from one clipboard file-copy

# Auto-accept PIN. When the owner turns on auto-accept, a short numeric PIN is generated
# and shown in the agent; a fresh viewer must present it to be admitted silently. This
# keeps a *leaked session code alone* from granting silent access — the code-holder also
# needs the out-of-band PIN. Brute force is bounded: PIN_LOCKOUT cumulative wrong answers
# refuse all challenges for a cooldown that DOUBLES on every repeat lockout (up to
# PIN_COOLDOWN_MAX_S), so a reconnecting code-holder can't grind the space at a fixed rate
# (and still needs the code). The owner is alerted on each lockout. 6 digits (10^6) with
# escalating backoff makes a realistic brute-force attempt take months.
PIN_LEN = 6                    # digits in the generated PIN (short, shared out-of-band)
PIN_LOCKOUT = 10               # cumulative wrong PINs before challenges are refused...
PIN_COOLDOWN_S = 60            # ...for this base cooldown, doubling on each repeat lockout...
PIN_COOLDOWN_MAX_S = 3600      # ...up to this cap (1 hour)
PIN_TIMEOUT_S = 90             # whole-challenge deadline: a viewer must finish within this


def _new_pin():
    """A fresh, cryptographically-random numeric PIN of PIN_LEN digits (zero-padded)."""
    return f"{secrets.randbelow(10 ** PIN_LEN):0{PIN_LEN}d}"

# --------------------------------------------------------------------------- #
# Localization: show the UI in the user's OS language, falling back to English.
# --------------------------------------------------------------------------- #

try:
    from translations import TRANSLATIONS
except Exception:
    TRANSLATIONS = {"en": {}}

try:
    from logo import LOGO_HEADER_B64, LOGO_ICONS_B64
except Exception:
    LOGO_HEADER_B64 = None
    LOGO_ICONS_B64 = []

# System-tray icon (optional): if pystray can't be imported/initialised the agent still
# runs, and the window's X button quits as before instead of hiding to the tray.
try:
    import pystray
except Exception:
    pystray = None


def _resource_path(name):
    """Path to a bundled data file, in source runs and in the frozen exe."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def _detect_os_lang():
    """Best-effort OS UI language as a lowercase BCP-47-ish tag (e.g. 'es', 'pt-br')."""
    if sys.platform == "win32":
        try:
            import ctypes
            import locale as _loc

            lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            name = _loc.windows_locale.get(lcid)  # e.g. "es_ES"
            if name:
                return name.replace("_", "-").lower()
        except Exception:
            pass
    try:
        import locale as _loc

        name = _loc.getdefaultlocale()[0]
        if name:
            return name.replace("_", "-").lower()
    except Exception:
        pass
    for var in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        v = os.environ.get(var)
        if v:
            return v.split(".")[0].split(":")[0].replace("_", "-").lower()
    return "en"


def _pick_lang(detected):
    if detected in TRANSLATIONS:
        return detected
    base = detected.split("-")[0]
    if base in TRANSLATIONS:
        return base
    return "en"


_LANG = _pick_lang(_detect_os_lang())
_DICT = TRANSLATIONS.get(_LANG, TRANSLATIONS.get("en", {}))
_EN = TRANSLATIONS.get("en", {})


def tr(key):
    """Translate a UI string key to the detected language (English fallback)."""
    v = _DICT.get(key)
    if v is None:
        v = _EN.get(key, key)
    return v

# --------------------------------------------------------------------------- #
# Theme: follow the OS light/dark setting (detected once at startup).
# --------------------------------------------------------------------------- #

THEMES = {
    "dark": {
        "BG": "#0b0e14", "CARD": "#131824", "CODEBG": "#05070b", "BORDER": "#263041",
        "TEXT": "#e6ebf2", "MUTED": "#8a97a8", "BRAND": "#5b8cff",
        "GOOD": "#3ecf8e", "BAD": "#ff6b6b", "WARN": "#ffcf5c",
        "APPROVE_FG": "#06231a", "DENY_FG": "#2a0d0d",
        "STOP_BG": "#3a1f26", "STOP_FG": "#ff8585",
        "BANNER_BG": "#1e4636", "BANNER_FG": "#3ecf8e",
        "URL_FG": "#c9d3e0", "COPY_FG": "#ffffff",
        # Orange auto-accept checkbox box (bold, clearly set apart).
        "CHECK_BG": "#9a5214", "CHECK_BORDER": "#f59e0b",
        "CHECK_FG": "#ffffff", "CHECK_SEL": "#4a2a0a",
        # Neutral (secondary / Cancel) button, clearly raised above the card.
        "NEUTRAL_BG": "#39445a", "NEUTRAL_FG": "#e6ebf2",
    },
    "light": {
        "BG": "#eef1f7", "CARD": "#ffffff", "CODEBG": "#eef1f7", "BORDER": "#d2d9e6",
        "TEXT": "#141a24", "MUTED": "#566072", "BRAND": "#234f9e",
        "GOOD": "#157a4f", "BAD": "#c23b3b", "WARN": "#8a6d00",
        "APPROVE_FG": "#ffffff", "DENY_FG": "#ffffff",
        "STOP_BG": "#f3d9dd", "STOP_FG": "#b0323c",
        "BANNER_BG": "#d6f0e2", "BANNER_FG": "#1a7a50",
        "URL_FG": "#3a4556", "COPY_FG": "#ffffff",
        "CHECK_BG": "#fb923c", "CHECK_BORDER": "#c2410c",
        "CHECK_FG": "#3a1703", "CHECK_SEL": "#ffffff",
        "NEUTRAL_BG": "#c9d1e0", "NEUTRAL_FG": "#141a24",
    },
}


def _detect_os_theme():
    """'light' or 'dark' from the Windows personalization setting (default dark)."""
    if sys.platform == "win32":
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            )
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            winreg.CloseKey(key)
            return "light" if val == 1 else "dark"
        except Exception:
            pass
    return "dark"


# Theme choice persisted across runs: "auto" (follow the OS), "light", or "dark".

def _config_path():
    # LOCALAPPDATA (not roaming APPDATA): the file now holds the stable-code secret and
    # PIN, so keep it OFF domain roaming profiles and roaming-profile backups. Falls back
    # to APPDATA then ~ on the rare box without LOCALAPPDATA.
    base = (os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
            or os.path.expanduser("~"))
    return os.path.join(base, "AudiobusRemote", "config.json")


def _other_agent_pids():
    """PIDs of OTHER running agent processes, matched by image-name PREFIX so a copy
    re-downloaded under a different filename (the browser saves an update as
    'audiobus-agent (1).exe') is still found. Excludes this process and its launcher so a
    replace never kills our own tree. We resolve exact PIDs ourselves because taskkill
    /IM does NOT honor a partial wildcard ('audiobus-agent*.exe' matches nothing), which
    is why the earlier name-based replace silently missed a renamed copy."""
    import csv
    mine = {os.getpid()}
    try:
        mine.add(os.getppid())  # the onefile launcher shares our image name
    except Exception:
        pass
    pids = []
    try:
        out = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            creationflags=0x08000000, timeout=10, capture_output=True, text=True).stdout
        for row in csv.reader(io.StringIO(out)):
            if len(row) < 2:
                continue
            name = row[0].strip().strip('"').lower()
            try:
                pid = int(row[1].strip().strip('"'))
            except ValueError:
                continue
            if pid not in mine and name.startswith("audiobus-agent"):
                pids.append(pid)
    except Exception:
        pass
    return pids


# The config file is written from BOTH the Tk GUI thread (theme, auto-accept toggle) and
# the asyncio net thread (stable-identity saves in _acquire_code / _bind_stable). Serialize
# the read-modify-write under one lock and write atomically (temp + os.replace) so the two
# threads can never interleave a truncating write with the other's read and drop keys.
_CONFIG_LOCK = threading.Lock()


def _read_config():
    """The whole persisted config as a dict ({} if missing/unreadable). Several
    independent settings share this one file (theme, the auto-accept preference, and
    the stable-code identity), so every writer MERGES rather than overwrites."""
    try:
        with open(_config_path(), encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_config(updates):
    """Merge `updates` into the config file (read-modify-write) so one setting's save
    never clobbers another's. Locked + atomic so concurrent GUI/net writes can't lose
    keys or expose a truncated file. Best-effort: a read-only disk just means it isn't kept."""
    try:
        p = _config_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _CONFIG_LOCK:
            d = _read_config()
            d.update(updates)
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)   # atomic swap: a reader sees the whole old or new file
    except Exception:
        pass


def _load_theme_choice():
    v = _read_config().get("theme", "auto")
    return v if v in ("auto", "light", "dark") else "auto"


def _save_theme_choice(choice):
    _write_config({"theme": choice})


# ---- Stable code + auto-accept preference ---------------------------------- #
# With auto-accept ON, the agent keeps the SAME session code (and the SAME PIN)
# across restarts, so an approved browser's remembered PIN keeps auto-connecting.
# The code is held server-side against a high-entropy secret we store here; see
# claim_session and SessionDO.claim. With auto-accept OFF, each run gets a fresh
# throwaway code (today's behaviour) and no identity is kept.


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]


def _dpapi(func_name, data):
    """Run CryptProtectData / CryptUnprotectData (current-user scope) over `data` bytes.
    Returns the result bytes, or None if DPAPI is unavailable/failed. Used to encrypt the
    stable-code secret + PIN at rest so a copied/backed-up config.json is useless on
    another account or machine."""
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        blob_in = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.c_void_p))
        blob_out = _DATA_BLOB()
        fn = getattr(crypt32, func_name)
        # (pDataIn, szDataDescr, pOptionalEntropy, pvReserved, pPromptStruct, dwFlags, pDataOut)
        ok = fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
        if not ok:
            return None
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
    except Exception:
        return None


def _new_code_secret():
    """A high-entropy token that proves ownership of the stable code to the server."""
    return secrets.token_urlsafe(32)


def _load_auto_pref():
    """Whether auto-accept was left ON last run (so it persists across launches)."""
    return bool(_read_config().get("auto_accept", False))


def _save_auto_pref(on):
    _write_config({"auto_accept": bool(on)})


def _load_stable():
    """The saved stable identity {code, secret, pin}, or None if not established. The
    sensitive fields are DPAPI-encrypted at rest (an {"enc": ...} blob); a cleartext
    shape is still read as a fallback (DPAPI-unavailable saves)."""
    s = _read_config().get("stable")
    if not isinstance(s, dict):
        return None
    if isinstance(s.get("enc"), str):
        try:
            raw = _dpapi("CryptUnprotectData", base64.b64decode(s["enc"]))
            d = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            d = None
        if (isinstance(d, dict) and isinstance(d.get("code"), str)
                and isinstance(d.get("secret"), str)):
            return d
        return None
    if isinstance(s.get("code"), str) and isinstance(s.get("secret"), str):
        return s
    return None


def _save_stable(code, secret, pin):
    """Persist the stable identity, DPAPI-encrypting the secret + PIN so a leaked/copied
    config.json can't be used on another account. Falls back to cleartext only if DPAPI
    is somehow unavailable (never expected on Windows) so the feature still works."""
    payload = json.dumps({"code": code, "secret": secret, "pin": pin}).encode("utf-8")
    enc = _dpapi("CryptProtectData", payload)
    if enc is not None:
        _write_config({"stable": {"enc": base64.b64encode(enc).decode("ascii")}})
    else:
        _write_config({"stable": {"code": code, "secret": secret, "pin": pin}})


def _clear_stable():
    _write_config({"stable": None})


def _resolve_theme(choice):
    """Map a choice ('auto'/'light'/'dark') to a concrete 'light'/'dark'."""
    return choice if choice in ("light", "dark") else _detect_os_theme()


# Theme color globals, (re)assigned by _apply_theme(). Widgets read these at
# construction, so switching theme = _apply_theme(new) then rebuild the UI.
BG = CARD = CODEBG = BORDER = TEXT = MUTED = BRAND = GOOD = BAD = WARN = ""
APPROVE_FG = DENY_FG = STOP_BG = STOP_FG = BANNER_BG = BANNER_FG = URL_FG = ""
COPY_FG = CHECK_BG = CHECK_BORDER = CHECK_FG = CHECK_SEL = NEUTRAL_BG = NEUTRAL_FG = ""
_THEME = THEMES["dark"]


def _apply_theme(name):
    """Point all theme color globals at THEMES[name] ('light' or 'dark')."""
    global _THEME, BG, CARD, CODEBG, BORDER, TEXT, MUTED, BRAND, GOOD, BAD, WARN
    global APPROVE_FG, DENY_FG, STOP_BG, STOP_FG, BANNER_BG, BANNER_FG, URL_FG, COPY_FG
    global CHECK_BG, CHECK_BORDER, CHECK_FG, CHECK_SEL, NEUTRAL_BG, NEUTRAL_FG
    t = THEMES[name]
    _THEME = t
    BG, CARD, CODEBG, BORDER = t["BG"], t["CARD"], t["CODEBG"], t["BORDER"]
    TEXT, MUTED, BRAND = t["TEXT"], t["MUTED"], t["BRAND"]
    GOOD, BAD, WARN = t["GOOD"], t["BAD"], t["WARN"]
    APPROVE_FG, DENY_FG = t["APPROVE_FG"], t["DENY_FG"]
    STOP_BG, STOP_FG = t["STOP_BG"], t["STOP_FG"]
    BANNER_BG, BANNER_FG = t["BANNER_BG"], t["BANNER_FG"]
    URL_FG, COPY_FG = t["URL_FG"], t["COPY_FG"]
    CHECK_BG, CHECK_BORDER = t["CHECK_BG"], t["CHECK_BORDER"]
    CHECK_FG, CHECK_SEL = t["CHECK_FG"], t["CHECK_SEL"]
    NEUTRAL_BG, NEUTRAL_FG = t["NEUTRAL_BG"], t["NEUTRAL_FG"]


_THEME_CHOICE = _load_theme_choice()
_apply_theme(_resolve_theme(_THEME_CHOICE))


# --------------------------------------------------------------------------- #
# Small drawing/animation helpers. Tk has no per-widget alpha, so "fade" effects
# interpolate colors toward the window background instead.
# --------------------------------------------------------------------------- #

def _hex_to_rgb(c):
    c = c.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _lerp_hex(c0, c1, t):
    """Blend from color c0 to c1 (t in 0..1), returning '#rrggbb'."""
    t = 0.0 if t < 0 else 1.0 if t > 1 else t
    (r0, g0, b0), (r1, g1, b1) = _hex_to_rgb(c0), _hex_to_rgb(c1)
    return "#%02x%02x%02x" % (
        round(r0 + (r1 - r0) * t),
        round(g0 + (g1 - g0) * t),
        round(b0 + (b1 - b0) * t),
    )


def _round_rect_points(x1, y1, x2, y2, r):
    """Point list for a smooth-polygon rounded rectangle."""
    return [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]


# --------------------------------------------------------------------------- #
# TLS: verify against the OS trust store (matches the browser / curl), so a
# stale bundled CA list in the frozen .exe does not cause "certificate expired".
# --------------------------------------------------------------------------- #

def build_ssl_context():
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        try:
            return ssl.create_default_context()
        except Exception:
            return None


# --------------------------------------------------------------------------- #
# Input handling
# --------------------------------------------------------------------------- #

mouse = MouseController()
keyboard = KeyboardController()

BUTTONS = {0: Button.left, 1: Button.middle, 2: Button.right}

SPECIAL_KEYS = {
    "Enter": Key.enter, "Backspace": Key.backspace, "Tab": Key.tab,
    "Escape": Key.esc, "ArrowUp": Key.up, "ArrowDown": Key.down,
    "ArrowLeft": Key.left, "ArrowRight": Key.right, "Shift": Key.shift,
    "Control": Key.ctrl, "Alt": Key.alt, "Meta": Key.cmd, "OS": Key.cmd,
    "CapsLock": Key.caps_lock, "Delete": Key.delete, "Home": Key.home,
    "End": Key.end, "PageUp": Key.page_up, "PageDown": Key.page_down,
    "Insert": Key.insert, " ": Key.space, "PrintScreen": Key.print_screen,
    "F1": Key.f1, "F2": Key.f2, "F3": Key.f3, "F4": Key.f4,
    "F5": Key.f5, "F6": Key.f6, "F7": Key.f7, "F8": Key.f8,
    "F9": Key.f9, "F10": Key.f10, "F11": Key.f11, "F12": Key.f12,
}

CODE_CHARS = {
    **{f"Key{c}": c.lower() for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
    **{f"Digit{d}": d for d in "0123456789"},
    "Minus": "-", "Equal": "=", "BracketLeft": "[", "BracketRight": "]",
    "Backslash": "\\", "Semicolon": ";", "Quote": "'", "Backquote": "`",
    "Comma": ",", "Period": ".", "Slash": "/", "Space": " ",
    **{f"Numpad{d}": d for d in "0123456789"},
    "NumpadAdd": "+", "NumpadSubtract": "-", "NumpadMultiply": "*",
    "NumpadDivide": "/", "NumpadDecimal": ".",
}


def resolve_key(ev):
    key = ev.get("key")
    code = ev.get("code")
    if key in SPECIAL_KEYS:
        return SPECIAL_KEYS[key]
    # Prefer the CLIENT's already-resolved character (`key`, produced by THEIR keyboard
    # layout) over the PHYSICAL `code`. CODE_CHARS maps codes to US-layout positions, so
    # using it first forced every session to US — an ES client's "ñ"/"@" came out as
    # ";"/"2". Letters are lowercased so the separately-held Shift decides case (the proven
    # path); any other single char (symbols, accented, AltGr) injects verbatim. `code` is
    # only the fallback when `key` isn't one usable character (dead keys, IME, unlabeled).
    if key and len(key) == 1:
        return KeyCode.from_char(key.lower() if key.isalpha() else key)
    if code in CODE_CHARS:
        return KeyCode.from_char(CODE_CHARS[code])
    return None


# Ctrl/Alt modifiers that, if actually held, would corrupt an AltGr glyph. AltGr (right-Alt) is
# Ctrl+Alt at the OS level, and a browser also emits a PHANTOM Left-Control keydown with it; pynput
# Unicode-injects any char that needs a modifier on this layout, but a held Ctrl turns that
# injection into Ctrl+<glyph> (swallowed). We lift ONLY the ones genuinely held (the phantom
# Left-Control = Key.ctrl), not the whole family: a keyup for a modifier that is already up is a
# wasted SendInput per glyph that pokes the focused window's menu/focus state, which made AltGr
# typing crawl. For AltGr the held set is just Key.ctrl.
_ALTGR_MODS = (Key.ctrl, Key.ctrl_l, Key.ctrl_r, Key.alt, Key.alt_l, Key.alt_r, Key.alt_gr)


def _is_altgr_char(ev):
    """True when this event is an AltGr-produced printable glyph (@ EUR ~ \\ | { } accented...).
    The viewer sets ev['altgr'] from getModifierState('AltGraph'); we still require a single-char
    `key` that is not a named special key so only real glyphs take the clean-inject path."""
    key = ev.get("key")
    return bool(ev.get("altgr")) and bool(key) and len(key) == 1 and key not in SPECIAL_KEYS


def _type_altgr_char(ev, keys=None):
    """Inject one AltGr glyph as a clean tap. Lift only the Ctrl/Alt modifiers ACTUALLY held
    (`keys`, the viewer-injected held set) so pynput's Unicode injection lands the glyph itself
    instead of a Ctrl/Alt chord, then press+release the char verbatim (case preserved; pynput
    Unicode-injects it whatever the agent's own layout is). Lifting only held modifiers avoids a
    spurious keyup per glyph for every up modifier, which was the source of the AltGr slowness.
    Shift is left alone: it does not alter a Unicode codepoint but may be legitimately held for the
    uppercase form. The glyph is a tap, so nothing is left held and the key-set is untouched."""
    char = ev.get("key")
    held = keys if keys is not None else ()
    for mk in _ALTGR_MODS:
        if mk in held:
            try:
                keyboard.release(mk)
            except Exception:
                pass
    try:
        k = KeyCode.from_char(char)
        keyboard.press(k)
        keyboard.release(k)
    except Exception:
        pass


def _accumulate_wheel(dx, dy, accum):
    """Convert normalized wheel pixel deltas into integer scroll steps, carrying the
    fractional remainder in `accum` (a mutable {"x","y"} dict kept per session) so many
    small events — smooth scrolling, a trackpad — SUM into whole steps instead of each
    flooring to a full click. Flooring every event made scrolling hypersensitive; this
    keeps one physical notch to roughly one step while staying smooth for fine scrolls."""
    if accum is None:
        accum = {"x": 0.0, "y": 0.0}
    accum["x"] += (dx or 0) / WHEEL_PX_PER_STEP
    accum["y"] += (dy or 0) / WHEEL_PX_PER_STEP
    sx = int(accum["x"])  # truncates toward zero, so the remainder carries its sign
    sy = int(accum["y"])
    accum["x"] -= sx
    accum["y"] -= sy
    return sx, sy


def _in_rects(x, y, rects):
    """True if (x, y) is inside ANY of the rects (each left, top, right, bottom)."""
    if not rects:
        return False
    for left, top, right, bottom in rects:
        if left <= x <= right and top <= y <= bottom:
            return True
    return False


def _subtract_rect(rects, c):
    """Subtract rect c (l,t,r,b) from each rect in `rects`, returning the remaining pieces
    (up to four per input rect). Pure geometry; used to carve covering windows out of the
    agent's frame so only its visible parts remain."""
    cl, ct, cr, cb = c
    out = []
    for (l, t, r, b) in rects:
        xl, yt, xr, yb = max(l, cl), max(t, ct), min(r, cr), min(b, cb)
        if xr <= xl or yb <= yt:
            out.append((l, t, r, b))      # no real overlap -> keep whole
            continue
        if yt > t:
            out.append((l, t, r, yt))     # strip above the cover
        if yb < b:
            out.append((l, yb, r, b))     # strip below the cover
        if xl > l:
            out.append((l, yt, xl, yb))   # strip left of the cover
        if xr < r:
            out.append((xr, yt, r, yb))   # strip right of the cover
    return out


def _visible_subrects(full_rect, higher_rects):
    """The parts of full_rect not covered by any of higher_rects (windows above it)."""
    vis = [full_rect]
    for c in higher_rects:
        vis = _subtract_rect(vis, c)
        if not vis:
            break
    return vis


def _window_title(hwnd):
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(160)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, 160)
        return buf.value
    except Exception:
        return ""


# Opt-in click-filter diagnostics: set AUDIOBUS_DEBUG_CLICKS=1 to append each click's
# decision to ~/audiobus-click.log. Off (and zero-cost) by default.
_CLICK_DEBUG = bool(os.environ.get("AUDIOBUS_DEBUG_CLICKS"))
_NET_DPI_LOGGED = False   # one-time net-thread DPI-awareness diagnostic
_GUI_DPI_LOGGED = False   # one-time GUI-thread DPI-awareness + raw-rect diagnostic
_SHOT_SAVED = False       # one-time: save an mss screenshot on the first blocked click


_AGENT_BUILD = "2026-12-01-audio4"  # audio4: MIC MULTI-CHANNEL FIX. Windows input meter moves for 'Varios micrófonos (Realtek(R) Audio)' but our capture read peak=0 at channels=1 -> the Realtek aggregate carries the real mic on a NON-zero channel. Now _capture_loop opens the mic at its NATIVE channel count (dev.channels) and SUMS all channels to mono before stereo-upmix, so signal on any channel survives. Diag logs native_ch + post-sum peak. Prior: audio3 (mic diag). # audio3: MIC DIAGNOSTICS. System audio works but mic is silent with NO capture error, so the mic recorder opens + records but yields ~zeros. Added _capture_loop logging: the chosen mic device name + all mics (`[diag audio mic dev=.. mics=..]`) and the per-block peak level for the first ~3s (`[diag audio mic block=N shape=.. peak=..]`). Likely Windows mic-privacy blocking desktop apps (loopback is unaffected -> system audio works) or no/muted default mic. Prior: audio2 (remote audio + agent mic indicator). # NEW: remote audio + agent mic/audio indicator (audio2: the controlling banner gains a visible "🎤 MIC SHARED" / "🔊 AUDIO SHARED" suffix via _set_banner/_audio_suffix, and a mic turning on flashes a WARN status, so the person at the remote always sees it; _set_audio posts on_audio_state to the GUI). Two WebRTC audio tracks (AudioCaptureTrack) added to the pc: 'system' = WASAPI loopback (remote's output), 'mic' = microphone, via the `soundcard` lib, Opus-encoded by aiortc. Both OFF by default (yield silence) and opened only when the viewer toggles via {type:"audio",source,on} -> _set_audio -> track.enable; mic never records unasked. audioMids map (mid->system/mic) rides the offer like the video mids. Closed on _stop_stream. Carries sas3 + altgr2 + deskswitch1 + elevreason1 + elevdiag1 + stuckkey2 + elevwait1 + kbdfix1. Prior: sas3 AltGr glyphs type on the remote (altgr1) + fast (altgr2). Ctrl+Alt+Del: sas1/sas2 failed because SendSAS ONLY fires from a real session-0 SERVICE process, never from the SYSTEM cap-worker in the user session (log proved it: tcb=True, SendSAS called, no Winlogon switch). sas3: the secure-service now stays RESIDENT for the elevated session (keyed to the cap-worker's process handle) and calls SendSAS itself; the worker SETs a global event (_sas_event_name, by capport) that the service WAITs on. _trigger_sas signals it (direct SendSAS fallback non-elevated). Removed on de-elevate (worker exits) or SCM stop. Carries deskswitch1 + elevreason1 + elevdiag1 + stuckkey2 + elevwait1 + kbdfix1


def _save_debug_shot(x, y):
    """One-time: save an mss screenshot (exactly what the stream shows) plus the agent's
    window rect, so a blocked click the viewer disputes can be checked visually — where the
    agent actually appears in the capture vs the rect the hit-test uses. Writes
    ~/audiobus-shot.png."""
    global _SHOT_SAVED
    if _SHOT_SAVED:
        return
    _SHOT_SAVED = True
    try:
        import mss.tools
        with ScreenGrabber() as sct:
            img = sct.grab(sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0])
        path = os.path.join(os.path.expanduser("~"), "audiobus-shot.png")
        mss.tools.to_png(img.rgb, img.size, output=path)
        _click_log(f"[diag saved screenshot {path} size={img.size} for blocked click ({x},{y})]")
    except Exception as e:
        _click_log(f"[diag screenshot failed: {e!r}]")


def _click_log(msg):
    try:
        with open(os.path.join(os.path.expanduser("~"), "audiobus-click.log"),
                  "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def _dpi_awareness_name():
    """The CURRENT thread's DPI awareness, for diagnostics (Win10 1607+)."""
    try:
        u = ctypes.windll.user32
        u.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        u.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        u.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        ctx = u.GetThreadDpiAwarenessContext()
        val = u.GetAwarenessFromDpiAwarenessContext(ctx)
        return {0: "UNAWARE", 1: "SYSTEM", 2: "PER_MONITOR",
                3: "PER_MONITOR_V2", 4: "UNAWARE_GDISCALED"}.get(val, f"val={val}")
    except Exception as e:
        return f"?({e!r})"


def _screen_pixel(x, y):
    """(r,g,b) of the COMPOSITED desktop at physical (x,y) — i.e. what is VISIBLY on screen
    (and in the capture/stream) there. Lets a blocked-click log say whether the agent window
    is actually visible at that point, or the app behind it shows through (which would mean
    the window is in the hit-test but not the capture)."""
    try:
        u = ctypes.windll.user32
        g = ctypes.windll.gdi32
        g.GetPixel.restype = ctypes.c_uint32
        g.GetPixel.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        hdc = u.GetDC(0)
        c = g.GetPixel(ctypes.c_void_p(hdc), int(x), int(y))
        u.ReleaseDC(0, hdc)
        if c == 0xFFFFFFFF:  # CLR_INVALID
            return None
        return (c & 0xFF, (c >> 8) & 0xFF, (c >> 16) & 0xFF)
    except Exception:
        return None


def _win_diag(hwnd):
    """root hwnd / title / rect of hwnd, for diagnosing what WindowFromPoint returned."""
    try:
        u = ctypes.windll.user32
        u.GetAncestor.restype = ctypes.c_void_p
        u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        root = u.GetAncestor(hwnd, 2)  # GA_ROOT
        r = wintypes.RECT()
        u.GetWindowRect(wintypes.HWND(root), ctypes.byref(r))
        return f"root={root} title={_window_title(root)!r} rect=({r.left},{r.top},{r.right},{r.bottom})"
    except Exception as e:
        return f"?({e!r})"


def _window_owner_pid(hwnd):
    """Process id that owns hwnd, or 0."""
    import ctypes
    from ctypes import wintypes
    pid = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _click_on_agent(x, y, rects):
    """True if an injected click at absolute (x, y) should be blocked because it lands on
    one of the agent's OWN windows AND that window is really the top-most one there.

    Fast reject: outside every agent rect -> not on the agent. Inside a rect, another
    window may now be covering the agent at that point, so ask the OS which window is
    actually at that point (Z-order aware, via WindowFromPoint) and block only when that
    window belongs to THIS process. Identifying our window by owning process id (rather
    than a cached handle) is robust to Tk's wrapper-window structure on Windows, where the
    decorated OS window's handle differs from GetAncestor(winfo_id, GA_ROOT) — a mismatch
    that made the handle-set check never match. If the check can't run, fall back to
    blocking so protection is never silently weakened. Safe to call off the Tk thread (the
    Win32 hit-test is a read-only query)."""
    if not _in_rects(x, y, rects):
        if _CLICK_DEBUG:
            _click_log(f"({x},{y}) outside agent rects {list(rects or ())} -> allow")
        return False
    try:
        import ctypes
        from ctypes import wintypes

        u = ctypes.windll.user32
        u.WindowFromPoint.argtypes = [wintypes.POINT]  # POINT is passed BY VALUE
        u.WindowFromPoint.restype = ctypes.c_void_p    # HWND is 64-bit; don't truncate it
        global _NET_DPI_LOGGED
        if _CLICK_DEBUG and not _NET_DPI_LOGGED:
            _NET_DPI_LOGGED = True
            _click_log(f"[diag net-thread DPI={_dpi_awareness_name()}]")
        hwnd = u.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        if not hwnd:
            if _CLICK_DEBUG:
                _click_log(f"({x},{y}) in rect; no window at point -> allow")
            return False  # nothing is there to protect
        pid = _window_owner_pid(hwnd)
        on_agent = (pid == os.getpid())
        if _CLICK_DEBUG:
            _click_log(f"({x},{y}) in rect; WindowFromPoint hwnd={hwnd} pid={pid} "
                       f"title={_window_title(hwnd)!r} our_pid={os.getpid()} "
                       f"screen_px={_screen_pixel(x, y)} [{_win_diag(hwnd)}] -> "
                       f"{'BLOCK' if on_agent else 'allow'}")
            if on_agent:
                _save_debug_shot(x, y)  # one-time: capture what the stream shows here
        return on_agent
    except Exception as e:
        if _CLICK_DEBUG:
            _click_log(f"({x},{y}) check failed ({e!r}) -> BLOCK (fail-closed)")
        return True  # fail closed: keep the original protective behaviour


def _send_sas():
    """Trigger the Secure Attention Sequence (Ctrl+Alt+Del) on the remote. SendInput cannot inject
    it; sas.dll's SendSAS does. SendSAS(FALSE) is the LocalSystem/service path and requires
    SeTcbPrivilege ENABLED — the SYSTEM cap-worker's token HAS it but disabled by default, which is
    why Ctrl+Alt+Del did nothing even elevated — so enable it first. Also ensure the
    SoftwareSASGeneration policy (works here because we run as SYSTEM; covers the AsUser=TRUE path).
    SendSAS returns VOID (no success signal), so log that we reached it; the menu opening is the only
    proof. Only useful while elevated: Ctrl+Alt+Del opens the ISOLATED secure desktop, which only the
    SYSTEM session can capture (a non-elevated agent freezes on its last frame while it is up)."""
    _enable_software_sas()
    tcb = False
    try:
        tcb = _enable_privilege("SeTcbPrivilege")
    except Exception as e:
        _worker_log("[diag sas SeTcbPrivilege enable raised %r]" % (e,))
    try:
        sas = ctypes.windll.sas
    except Exception as e:
        _worker_log("[diag sas load sas.dll FAILED %r]" % (e,))
        return
    try:
        sas.SendSAS(ctypes.c_int(0))   # AsUser=FALSE: the privileged LocalSystem path
        _worker_log("[diag sas SendSAS(AsUser=0) called tcb=%s]" % tcb)
    except Exception as e:
        _worker_log("[diag sas SendSAS raised %r tcb=%s]" % (e, tcb))


def _enable_software_sas():
    """Let software generate the Secure Attention Sequence so the viewer's Ctrl+Alt+Del works.
    HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Policies\\System\\SoftwareSASGeneration
    defaults to 0, which makes SendSAS silently no-op; 3 = Services and Ease of Access apps, which
    covers the SYSTEM cap-worker that calls SendSAS while elevated. Needs admin (HKLM), so it runs
    only from the elevated install-capsvc helper. It PERSISTS (not reverted on exit) so Ctrl+Alt+Del
    keeps working across sessions. This only permits SIMULATING the SAS; it cannot fake the trusted
    hardware Ctrl+Alt+Del / login path."""
    try:
        import winreg
        key = winreg.CreateKeyEx(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System",
            0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY)
        try:
            winreg.SetValueEx(key, "SoftwareSASGeneration", 0, winreg.REG_DWORD, 3)
            _secure_log("[diag SoftwareSASGeneration=3 set]")
        finally:
            winreg.CloseKey(key)
    except Exception as e:
        _secure_log("[diag SoftwareSASGeneration set FAILED %r]" % (e,))


def _sas_event_name():
    """Global auto-reset event the session-1 SYSTEM cap-worker SETs and the session-0 secure-service
    WAITs on to fire SendSAS. Named by the capport, which both share, so it is unique per elevated
    session and never crosses sessions."""
    return "Global\\AudiobusRemoteSAS_%d" % (_CAPWORKER_PORT or 0)


def _trigger_sas():
    """Fire Ctrl+Alt+Del. SendSAS only works from a real session-0 SERVICE process, never from the
    SYSTEM cap-worker that lives in the user session (proven: the worker called SendSAS, logged
    success, and nothing happened). So when elevated the worker SIGNALS the resident secure-service via
    a global event and the service calls SendSAS. If no service is listening (non-elevated, or the
    event is absent), fall back to a direct call — best-effort; a non-elevated agent can't reach the
    secure desktop anyway."""
    try:
        k = ctypes.windll.kernel32
        k.OpenEventW.restype = wintypes.HANDLE
        h = k.OpenEventW(0x0002, False, _sas_event_name())   # EVENT_MODIFY_STATE
        if h:
            k.SetEvent(ctypes.c_void_p(h))
            k.CloseHandle(ctypes.c_void_p(h))
            _worker_log("[diag sas signalled service evt=%s]" % _sas_event_name())
            return
        _worker_log("[diag sas no service evt=%s; direct fallback]" % _sas_event_name())
    except Exception as e:
        _worker_log("[diag sas signal raised %r]" % (e,))
    _send_sas()


def apply_event(ev, monitors=None, window_rects=None, blocked=None,
                pressed=None, agent_foreground=False, wheel_accum=None, sink=None,
                keys=None):
    """Apply one remote input event, while protecting the agent's OWN windows so a
    remote user can't close it or drive its controls:

    When `sink` is given (topology b), the agent-window FILTER still runs here, but an
    ALLOWED event is handed to sink(ev) instead of being injected locally — the cap-worker
    then re-runs apply_event(sink=None) to SendInput it on the current input desktop (so
    injection reaches the secure desktop and isn't blocked by UIPI). In sink mode `pressed`
    and `wheel_accum` are the worker's job, so the forward happens before those are touched.

    - Mouse CLICKS/SCROLL that land on an agent window AND where that window is actually
      the top-most one (checked Z-order aware via the owning process, so a click over
      another window that now covers the agent is NOT blocked) are ignored. Cursor
      MOVEMENT may still pass over them.
    - Injected KEYBOARD is dropped while an agent window is foreground
      (agent_foreground), so injected Alt+F4 / Tab-to-a-button can't close or press
      the agent.
    The LOCAL user's real input is never affected (only injected input is filtered).

    `blocked` tracks buttons whose press was suppressed (so the matching release is
    suppressed too — no stuck button). `pressed` tracks buttons we actually injected
    a press for, so the caller can release them if the session ends mid-drag.
    """
    t = ev.get("t")
    # Mouse coords arrive in the TARGET monitor's pixel space (field "m"); add
    # that monitor's virtual-desktop origin to get absolute coords. Keyboard
    # events carry no "m" and are applied globally.
    off_x = off_y = 0
    if monitors:
        m = ev.get("m", 0)
        try:
            m = int(m)
        except (TypeError, ValueError):
            m = 0
        mon = monitors[m] if 0 <= m < len(monitors) else monitors[0]
        off_x = mon["left"]
        off_y = mon["top"]
    try:
        if t == "mm":
            ax, ay = off_x + ev["x"], off_y + ev["y"]
            # Don't glide the real cursor ONTO an agent window: it would hover/highlight our
            # own title-bar buttons (minimize/maximize/close) — a "phantom click" the viewer
            # sees even though the actual click is refused. The viewer already draws a blocked
            # cursor over us, so freezing the OS cursor at our edge keeps the two consistent.
            if not _click_on_agent(ax, ay, window_rects):
                if sink is not None:
                    sink(ev)
                else:
                    mouse.position = (ax, ay)
        elif t == "md":
            ax, ay = off_x + ev["x"], off_y + ev["y"]
            b = ev.get("b", 0)
            if _click_on_agent(ax, ay, window_rects):
                if blocked is not None:
                    blocked.add(b)  # suppress this press (and its matching release)
                return
            if blocked is not None:
                blocked.discard(b)
            if sink is not None:
                sink(ev)
                return
            mouse.position = (ax, ay)
            mouse.press(BUTTONS.get(b, Button.left))
            if pressed is not None:
                pressed.add(b)
        elif t == "mu":
            b = ev.get("b", 0)
            if blocked is not None and b in blocked:
                blocked.discard(b)
                return  # its press was suppressed; don't inject a lone release
            if sink is not None:
                sink(ev)
                return
            mouse.position = (off_x + ev["x"], off_y + ev["y"])
            mouse.release(BUTTONS.get(b, Button.left))
            if pressed is not None:
                pressed.discard(b)
        elif t == "scroll":
            ax, ay = off_x + ev["x"], off_y + ev["y"]
            if _click_on_agent(ax, ay, window_rects):
                return  # don't scroll an agent window that is actually on top here
            if sink is not None:
                sink(ev)     # the worker accumulates the wheel on its own side
                return
            mouse.position = (ax, ay)
            sx, sy = _accumulate_wheel(ev.get("dx", 0), ev.get("dy", 0), wheel_accum)
            if sx or sy:
                mouse.scroll(sx, -sy)
        elif t == "kd":
            if agent_foreground:
                return  # don't let injected keys drive the agent's own window
            if sink is not None:
                sink(ev)
                return
            if _is_altgr_char(ev):
                _type_altgr_char(ev, keys)   # lift only held Ctrl/Alt, Unicode-tap the glyph clean
                return
            k = resolve_key(ev)
            if k is not None:
                keyboard.press(k)
                if keys is not None:
                    keys.add(k)   # track held keys so a dropped link can release them
        elif t == "ku":
            if agent_foreground:
                return
            if sink is not None:
                sink(ev)
                return
            if _is_altgr_char(ev):
                return   # the kd already tapped the glyph; no separate key is held
            k = resolve_key(ev)
            if k is not None:
                keyboard.release(k)
                if keys is not None:
                    keys.discard(k)
        elif t == "sas":
            if sink is not None:
                sink(ev)      # forward to the SYSTEM worker; it signals the session-0 service to SendSAS
                return
            _trigger_sas()   # Ctrl+Alt+Del: signal the resident secure-service (only it can SendSAS)
        elif t == "minimize-fg":
            # De-elevate helper: minimize the elevated FOREGROUND window. Forwarded to the SYSTEM worker
            # (sink) so it runs ELEVATED and on the input-desktop-attached input thread — the reliable
            # path where GetForegroundWindow sees the user's foreground (the capport ctl path did not
            # deliver). On the non-elevated main (sink=None here) it would be a UIPI no-op.
            if sink is not None:
                sink(ev)
                return
            try:
                u = ctypes.windll.user32
                u.GetForegroundWindow.restype = ctypes.c_void_p
                hwnd = u.GetForegroundWindow()
                if hwnd:
                    u.ShowWindow(ctypes.c_void_p(hwnd), 11)   # SW_FORCEMINIMIZE
                _worker_log("[diag input-path minimize-fg hwnd=%s]" % hwnd)
            except Exception:
                pass
    except Exception:
        pass  # never let a bad event kill the stream


# --------------------------------------------------------------------------- #
# Screen capture
# --------------------------------------------------------------------------- #

def _even(n):
    """Round down to an even number >= 2 (VP8 wants even frame dimensions)."""
    n = int(n) & ~1
    return n if n >= 2 else 2


class CaptureManager:
    """One background thread that owns a single ScreenGrabber and keeps the latest
    RGB frame for each monitor in a slot. mss is not safe to share across threads,
    so all grabbing happens here; ScreenTrack.recv() just reads the latest slot.

    Monitors the viewer currently wants are grabbed at the full frame rate; the
    rest are grabbed slowly (~2 fps) so their tracks stay alive without forcing an
    SDP renegotiation when the viewer switches monitors."""

    IDLE_INTERVAL = 0.5  # unwanted monitors: ~2 fps
    STALE_SECS = 5.0     # no successful grab for this long -> capture is dead

    def __init__(self, client):
        self.client = client
        self.monitors = client.monitors
        self.fps = max(1, int(client.args.fps))
        self._frames = {}            # monitor index -> latest RGB ndarray (h, w, 3)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._last_ok = None         # monotonic time of the last successful grab
        self._stall_signaled = False

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def latest(self, i):
        with self._lock:
            return self._frames.get(i)

    def _run(self):
        full_interval = 1.0 / self.fps
        last = {m["i"]: 0.0 for m in self.monitors}
        # Start the stall clock now: if capture never works, STALE_SECS later we
        # signal rather than sit on a black/frozen screen forever.
        self._last_ok = time.monotonic()
        with ScreenGrabber() as sct:
            while not self._stop.is_set():
                now = time.time()
                wanted = set(self.client.wanted or [m["i"] for m in self.monitors])
                next_due = now + full_interval
                for m in self.monitors:
                    i = m["i"]
                    interval = full_interval if i in wanted else self.IDLE_INTERVAL
                    if now - last[i] < interval:
                        next_due = min(next_due, last[i] + interval)
                        continue
                    last[i] = now
                    arr = self._grab(sct, m)
                    if arr is not None:
                        self._last_ok = time.monotonic()
                        with self._lock:
                            self._frames[i] = arr
                # Capture has stopped producing frames (e.g. secure desktop / lock
                # screen / display change): end the session so the viewer isn't left
                # on a frozen image while input still reaches the machine.
                if (not self._stall_signaled and
                        time.monotonic() - self._last_ok > self.STALE_SECS):
                    self._stall_signaled = True
                    self._signal_stall()
                sleep = max(0.005, min(full_interval, next_due - time.time()))
                self._stop.wait(sleep)

    def _signal_stall(self):
        loop = self.client.loop
        if loop and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(
                    lambda: asyncio.ensure_future(self.client._on_capture_stalled())
                )
            except Exception:
                pass

    def _grab(self, sct, m):
        try:
            shot = sct.grab({"left": m["left"], "top": m["top"],
                             "width": m["width"], "height": m["height"]})
            scale = self.client.scale_for(m["width"])
            ow, oh = _even(shot.width * scale), _even(shot.height * scale)
            if (ow, oh) != (shot.width, shot.height):
                img = Image.frombytes("RGB", (shot.width, shot.height), shot.rgb)
                arr = np.asarray(img.resize((ow, oh)), dtype=np.uint8)
            else:
                arr = np.frombuffer(shot.rgb, dtype=np.uint8).reshape(
                    (shot.height, shot.width, 3))
            return np.ascontiguousarray(arr)
        except Exception:
            return None


class ScreenTrack(MediaStreamTrack):
    """A WebRTC video track feeding one monitor's frames (from CaptureManager) to
    the encoder. Paced at the configured --fps; carries its monitor index (`mi`)
    so the offer can tell the viewer which track is which monitor."""

    kind = "video"
    _CLOCK = 90000

    def __init__(self, client, i):
        super().__init__()
        self.client = client
        self.mi = i
        self._interval = 1.0 / max(1, int(client.args.fps))
        self._start = None
        self._next = None

    async def recv(self):
        if self.readyState != "live":
            raise MediaStreamError
        now = time.monotonic()
        if self._next is None:
            self._next = now
        delay = self._next - now
        if delay > 0:
            await asyncio.sleep(delay)
        # Pace the next frame; if we fell behind (slow encode / network) resync to NOW
        # rather than bursting a backlog of stale frames to "catch up".
        self._next = max(self._next + self._interval, time.monotonic())
        arr = await self._current()
        frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
        # Timestamp each frame by REAL elapsed time, not a fixed per-frame increment.
        # When software VP8 can't sustain --fps on a large/heavy screen, aiortc calls
        # recv() slower than fps; a fixed-increment clock then advances slower than real
        # time, so the viewer's playout drifts ever further behind (video lags while
        # input stays instant). An elapsed-time PTS makes each frame carry its true
        # capture offset, so the viewer plays it as it arrives and the delay never
        # accumulates. Use time.monotonic() (NOT time.time()): a wall-clock step from an
        # NTP/w32time correction, sleep/resume or VM clock sync would otherwise push the
        # RTP timestamp backward and freeze the browser's video until the clock caught
        # up. monotonic() advances at the same real rate but can never run backward.
        tnow = time.monotonic()
        if self._start is None:
            self._start = tnow
        frame.pts = int((tnow - self._start) * self._CLOCK)
        frame.time_base = fractions.Fraction(1, self._CLOCK)
        return frame

    async def _current(self):
        cap = self.client.capture
        arr = cap.latest(self.mi) if cap else None
        if arr is None:
            for _ in range(200):  # wait up to ~2s for the first grab
                await asyncio.sleep(0.01)
                cap = self.client.capture
                arr = cap.latest(self.mi) if cap else None
                if arr is not None:
                    break
        if arr is None:
            arr = np.zeros((2, 2, 3), dtype=np.uint8)  # keep the track alive
        return arr


# 48 kHz stereo s16, 20 ms frames — matches Opus (aiortc's AUDIO_PTIME) so no resampling.
_AUDIO_RATE = 48000
_AUDIO_CH = 2
_AUDIO_SAMPLES = 960                       # 20 ms @ 48 kHz
_AUDIO_SILENCE = b"\x00" * (_AUDIO_SAMPLES * _AUDIO_CH * 2)   # samples * channels * 2 bytes (s16)


class AudioCaptureTrack(MediaStreamTrack):
    """A WebRTC audio track that streams the remote's system output ('system', WASAPI loopback)
    or microphone ('mic') to the viewer, Opus-encoded by aiortc. The track is always present in the
    offer but yields SILENCE until the viewer toggles it on (enable(True)) — so the mic is never
    opened, and nothing is captured, without an explicit request. `audio_kind` tags the track so the
    offer can tell the viewer which is which (mirrors ScreenTrack.mi)."""

    kind = "audio"

    def __init__(self, source):
        super().__init__()
        self.audio_kind = source           # "system" | "mic"
        self._q = queue.Queue(maxsize=6)   # ~120 ms backlog cap -> bounded latency
        self._enabled = False
        self._stop = threading.Event()
        self._thread = None
        self._timestamp = 0
        self._start = None

    def enable(self, on):
        on = bool(on)
        if on and not self._enabled:
            self._enabled = True
            self._stop.clear()
            self._thread = threading.Thread(target=self._capture_loop, daemon=True,
                                            name="audio-%s" % self.audio_kind)
            self._thread.start()
            _click_log("[diag audio %s ON]" % self.audio_kind)
        elif not on and self._enabled:
            self._enabled = False
            self._stop.set()              # the recorder loop exits and closes the device
            _drain_queue(self._q)
            _click_log("[diag audio %s OFF]" % self.audio_kind)

    def _capture_loop(self):
        try:
            import soundcard as sc
        except Exception as e:
            _click_log("[diag audio %s soundcard import failed %r]" % (self.audio_kind, e))
            return
        try:
            if self.audio_kind == "system":
                spk = sc.default_speaker()
                dev = sc.get_microphone(id=str(spk.name), include_loopback=True)  # loopback = system out
                in_ch = _AUDIO_CH
            else:
                dev = sc.default_microphone()
                # Capture ALL the device's native channels, not just channel 0. The Realtek "Various
                # microphones" aggregate carries the real mic on a NON-zero channel, so channels=1 read
                # a silent channel (Windows' own meter moved, but our capture was 0). We sum the
                # channels below so the signal on any one of them survives.
                in_ch = max(1, int(getattr(dev, "channels", 1) or 1))
                try:
                    _click_log("[diag audio mic dev=%r native_ch=%s mics=%r]"
                               % (getattr(dev, "name", "?"), getattr(dev, "channels", "?"),
                                  [getattr(m, "name", "?") for m in sc.all_microphones()]))
                except Exception:
                    pass
            _blk = 0
            with dev.recorder(samplerate=_AUDIO_RATE, channels=in_ch,
                              blocksize=_AUDIO_SAMPLES) as rec:
                while not self._stop.is_set():
                    data = rec.record(numframes=_AUDIO_SAMPLES)   # (samples, in_ch) float32 [-1, 1]
                    if getattr(data, "ndim", 2) == 1:
                        data = data.reshape(-1, 1)
                    if self.audio_kind == "mic" and data.shape[1] > 1:
                        data = data.sum(axis=1, keepdims=True)    # mix every mic channel -> mono
                    if data.shape[1] == 1:
                        data = np.repeat(data, 2, axis=1)         # mono -> stereo
                    if _blk < 150 and _blk % 25 == 0:   # first ~3 s, every ~0.5 s: is there signal?
                        try:
                            _pk = float(np.max(np.abs(data))) if getattr(data, "size", 0) else 0.0
                            _click_log("[diag audio %s block=%d peak=%.4f]"
                                       % (self.audio_kind, _blk, _pk))
                        except Exception:
                            pass
                    _blk += 1
                    i16 = (np.clip(data, -1.0, 1.0) * 32767.0).astype("<i2")
                    buf = i16.tobytes()
                    try:
                        self._q.put_nowait(buf)
                    except queue.Full:                            # viewer behind: drop the oldest
                        _drain_one(self._q)
                        try:
                            self._q.put_nowait(buf)
                        except queue.Full:
                            pass
        except Exception as e:
            _click_log("[diag audio %s capture err %r]" % (self.audio_kind, e))

    async def recv(self):
        if self.readyState != "live":
            self._stop.set()
            raise MediaStreamError
        # Canonical aiortc audio pacing: one 20 ms frame per call, PTS advancing by the sample count,
        # slept to real time so the stream stays continuous whether or not capture is feeding it.
        if self._start is None:
            self._start = time.time()
            self._timestamp = 0
        else:
            self._timestamp += _AUDIO_SAMPLES
            wait = self._start + self._timestamp / _AUDIO_RATE - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
        buf = None
        if self._enabled:
            try:
                buf = self._q.get_nowait()
            except queue.Empty:
                buf = None
        frame = av.AudioFrame(format="s16", layout="stereo", samples=_AUDIO_SAMPLES)
        frame.planes[0].update(buf if (buf is not None and len(buf) == len(_AUDIO_SILENCE))
                               else _AUDIO_SILENCE)
        frame.sample_rate = _AUDIO_RATE
        frame.pts = self._timestamp
        frame.time_base = fractions.Fraction(1, _AUDIO_RATE)
        return frame


def _drain_one(q):
    try:
        q.get_nowait()
    except queue.Empty:
        pass


def _drain_queue(q):
    while True:
        try:
            q.get_nowait()
        except queue.Empty:
            return


# ---------------------------------------------------------------------------
# Video capture + VP8 encode in a SEPARATE PROCESS.
#
# Everything heavy (screen grab, the ~6 MB RGB frame copy, the rgb->yuv convert,
# and the VP8 encode) runs in a child process with its OWN GIL, and streams
# PRE-ENCODED VP8 packets back over a localhost socket. The main process keeps the
# one WebRTC PeerConnection and just hands each packet to aiortc to packetize and
# send (the "pack" path: when a track's recv() returns a non-Frame, aiortc packs it
# without re-encoding). Input, signaling, clipboard and file transfer stay in the
# main process on a now near-idle loop, so input RTT no longer spikes while the
# encoder is busy. The viewer and the Worker are unchanged. If the child can't start
# (e.g. blocked by AV), the caller falls back to the in-process CaptureManager path.
#
# Keyframes: the pack path never re-encodes, so a viewer that joins or loses packets
# recovers only if WE tell the child to emit a keyframe. The main wraps each video
# sender's _send_keyframe (fired by the viewer's PLI/FIR) to forward the request.
# ---------------------------------------------------------------------------
_VC_CLOCK = 90000
_VC_PKT, _VC_CTL, _VC_STALL = 1, 2, 3           # frame type bytes
_VC_DEFAULT_BITRATE = 1_500_000                  # bps when --bitrate is unset (= aiortc max)
_VC_MIN_BITRATE = 250_000                        # floor REMB can adapt down to (= aiortc min)
_VC_CREATE_NO_WINDOW = 0x08000000
# cap-worker <-> encode-child transport (topology b). Same framing as _vc_send_frame.
# _CAP_CTL: JSON (encode child -> worker: start/monitors/fps/wanted/stop).
# _CAP_FRAME: struct.pack(">BII", mi, w, h) + raw BGRX (top-down), worker -> encode child.
# _CAP_INPUT (T2): remote input events, main -> worker -> SendInput.
_CAP_CTL, _CAP_FRAME, _CAP_INPUT = 1, 2, 3


def _child_env():
    """Environment for a spawned COPY of this frozen onefile exe (encode child, cap-worker, service).
    Without this, the child inherits `_PYI_APPLICATION_HOME_DIR` and REUSES our extracted onefile temp
    dir — holding files in it open, so when WE exit first our bootloader can't delete it and pops the
    'Failed to remove temporary directory' dialog. PYINSTALLER_RESET_ENVIRONMENT=1 makes the child
    extract + own + clean its OWN dir instead; dropping the _PYI_* vars is belt-and-suspenders."""
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    for _k in ("_PYI_APPLICATION_HOME_DIR", "_PYI_ARCHIVE_FILE", "_PYI_PARENT_PROCESS_LEVEL",
               "_MEIPASS2"):
        env.pop(_k, None)
    return env


def _vc_send_frame(sock, t, body):
    """Length-prefixed message: 4-byte big-endian length, 1 type byte, then body."""
    sock.sendall(struct.pack(">I", 1 + len(body)) + bytes([t]) + body)


def _vc_recv_exactly(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def _vc_recv_frame(sock):
    hdr = _vc_recv_exactly(sock, 4)
    if hdr is None:
        return None, None
    (ln,) = struct.unpack(">I", hdr)
    body = _vc_recv_exactly(sock, ln)
    if body is None:
        return None, None
    return body[0], body[1:]


class _PreEncoded:
    """What the main's track hands aiortc: looks like a Packet to vpx.pack (bytes() +
    pts + time_base) but is NOT an av.Frame, so aiortc packs it instead of encoding."""
    __slots__ = ("_d", "pts", "time_base")

    def __init__(self, data, pts):
        self._d = data
        self.pts = pts
        self.time_base = fractions.Fraction(1, _VC_CLOCK)

    def __bytes__(self):
        return self._d


class _ForwardingVp8Encoder(Vp8Encoder):
    """Pre-installed on a video sender so aiortc PACKS our child's pre-encoded VP8 (the
    inherited pack()), while the viewer's REMB bandwidth estimate — which aiortc delivers
    by setting target_bitrate — is forwarded to the child so it can actually adapt its
    encode bitrate. aiortc clamps the value to [250k, 1.5M] in the base setter before we
    forward it. Only used when --bitrate is unset (otherwise the child stays fixed)."""

    def __init__(self, on_bitrate):
        super().__init__()
        self._on_bitrate = on_bitrate

    @Vp8Encoder.target_bitrate.setter
    def target_bitrate(self, bitrate):
        Vp8Encoder.target_bitrate.fset(self, bitrate)   # clamp [MIN, MAX] + store
        try:
            self._on_bitrate(self.target_bitrate)        # forward the clamped value
        except Exception:
            pass


class _ForwardingH264Encoder(H264Encoder):
    """H264 counterpart of _ForwardingVp8Encoder: aiortc PACKS our child's pre-encoded
    H264 (inherited pack()) and forwards the viewer's REMB estimate to the child."""

    def __init__(self, on_bitrate):
        super().__init__()
        self._on_bitrate = on_bitrate

    @H264Encoder.target_bitrate.setter
    def target_bitrate(self, bitrate):
        H264Encoder.target_bitrate.fset(self, bitrate)   # aiortc's own bookkeeping (clamps >=500k)
        try:
            # Forward the RAW estimate, not aiortc's 500k-floored value: the child floors at
            # _VC_MIN_BITRATE (250k), so this lets H264 back off as far as VP8 on weak links.
            self._on_bitrate(int(bitrate))
        except Exception:
            pass


class PreEncTrack(MediaStreamTrack):
    """One per monitor; recv() yields pre-encoded VP8 packets from the child process."""
    kind = "video"

    def __init__(self, client, mi):
        super().__init__()
        self.client = client
        self.mi = mi

    async def recv(self):
        if self.readyState != "live":
            raise MediaStreamError
        vc = self.client.vchild
        if vc is None:
            await asyncio.sleep(3600)
            raise MediaStreamError
        return await vc.recv(self.mi)


class VideoChild:
    """Main-process handle to the capture/encode child: spawns it, carries config and
    keyframe/wanted requests to it, and feeds the pre-encoded packets it returns into a
    per-monitor asyncio queue that PreEncTrack.recv() drains."""

    def __init__(self, client):
        self.client = client
        self.loop = client.loop
        self.sock = None
        self.proc = None
        self._lsock = None
        self._queues = {}            # mi -> asyncio.Queue of (pts, encoded-bytes)
        self._alive = False          # child spawned + socket up + reader running
        self._capturing = False      # a viewer session is live (vs idle/pre-spawned)
        self.encoder_name = "libvpx"  # chosen encoder (set once after spawn/probe)
        self.codec_family = "vp8"     # "vp8" or "h264" (how recv wraps + how we negotiate)
        self._send_lock = threading.Lock()
        self._diag_logged = False     # log the first delivered packet's codec structure once

    def spawn(self):
        """Launch the child and connect; it then IDLES until begin(). BLOCKS (run in an
        executor). Pre-spawned at agent startup so a viewer session starts instantly.
        Returns True on success; re-callable to respawn a child that died while idle."""
        if self.alive():
            return True
        try:
            ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            ls.bind(("127.0.0.1", 0))
            ls.listen(1)
            self._lsock = ls
            port = ls.getsockname()[1]
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--video-child", "--vport", str(port)]
            else:
                cmd = [sys.executable, os.path.abspath(__file__),
                       "--video-child", "--vport", str(port)]
            # Topology (b): tell the encode child to grab RAW frames from a cap-worker (so capture
            # can later run as SYSTEM on the secure desktop). Opt-in via the agent's --raw-capture;
            # --raw-system additionally spawns that worker as SYSTEM (reaches the secure desktop).
            if getattr(self.client.args, "raw_capture", False):
                cmd.append("--raw-capture")
            if getattr(self.client.args, "raw_system", False):
                cmd.append("--raw-system")
            self.proc = subprocess.Popen(cmd, creationflags=_VC_CREATE_NO_WINDOW,
                                         env=_child_env())
            ls.settimeout(12)
            conn, _ = ls.accept()                 # waits for the child to connect
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock = conn
            try:
                ls.close()
            except Exception:
                pass
            self._lsock = None
            # Codec handshake: the CHILD probes the encoder (so a GPU-driver crash on the
            # probe kills only the child) and reports it back; we learn the codec here,
            # BEFORE any session negotiates, so the negotiated SDP and the child's actual
            # output can never diverge. A dead/silent child here -> fall back to in-process.
            prefer = getattr(self.client.args, "video_codec", "auto") or "auto"
            pw = int(getattr(self.client.args, "max_width", 1920) or 1920)
            ph = max(2, (pw * 9 // 16) & ~1)      # even 16:9 height for the probe
            _vc_send_frame(conn, _VC_CTL, json.dumps(
                {"type": "hello", "prefer": prefer, "probe_w": pw, "probe_h": ph}).encode())
            conn.settimeout(25)                   # allow a slow hardware probe
            t, body = _vc_recv_frame(conn)
            conn.settimeout(None)
            msg = json.loads(body) if t == _VC_CTL else {}
            if msg.get("type") != "codec":
                raise RuntimeError("video child handshake failed")
            self.encoder_name = msg.get("encoder") or "libvpx"
            self.codec_family = _vc_family(self.encoder_name)
            self._alive = True
            threading.Thread(target=self._read_loop, args=(conn,), daemon=True).start()
            return True
        except Exception:
            self.shutdown()
            return False

    def alive(self):
        return (self.sock is not None and self._alive
                and self.proc is not None and self.proc.poll() is None)

    def begin(self):
        """Arm a capture session (viewer approved). Fast — the child is already spawned.
        Runs on the loop thread (creates the per-monitor queues). Returns True if armed."""
        if not self.alive():
            return False
        self._queues = {m["i"]: asyncio.Queue(maxsize=90)
                        for m in self.client.monitors}
        self._capturing = True
        self._diag_logged = False
        try:
            _click_log("[diag video begin encoder=%s family=%s build=%s]"
                       % (self.encoder_name, self.codec_family, _AGENT_BUILD))
        except Exception:
            pass
        bitrate = (int(self.client.args.bitrate) * 1000
                   if self.client.args.bitrate else _VC_DEFAULT_BITRATE)
        self._send_ctl({
            "type": "start",
            "monitors": self.client.monitors,
            "fps": int(self.client.args.fps),
            "scale": self.client.args.scale,
            "max_width": int(self.client.args.max_width),
            "bitrate": bitrate,
            "wanted": list(self.client.wanted or []),
            "encoder": self.encoder_name,
            # Topology (b): the loopback port the cap-worker connects to for input injection.
            "input_port": int(getattr(self.client, "_input_port", 0) or 0),
        })
        return True

    def end_capture(self):
        """End the viewer session but KEEP the child spawned and idle for the next one."""
        self._capturing = False
        self._send_ctl({"type": "stop-capture"})
        for q in self._queues.values():
            try:
                while True:
                    q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._queues = {}

    def _read_loop(self, sock):
        """Reader THREAD: shuttle already-encoded packets from the child to the loop.
        Light work only (no capture/encode), so it barely touches the main GIL."""
        while self._alive:
            try:
                t, body = _vc_recv_frame(sock)
            except Exception:
                t = None
            if t is None:
                self._fail()
                break
            if t == _VC_PKT:
                mi, _kf, pts = struct.unpack(">BBq", body[:10])
                data = body[10:]
                try:
                    self.loop.call_soon_threadsafe(self._deliver, mi, pts, data)
                except Exception:
                    break
            elif t == _VC_STALL:
                try:
                    self.loop.call_soon_threadsafe(self._on_stall)
                except Exception:
                    pass
            elif t == _VC_CTL:
                # The child reports a live capture-mode change (USER<->SYSTEM elevation toggle).
                try:
                    cmsg = json.loads(body)
                except Exception:
                    cmsg = None
                if cmsg and cmsg.get("type") == "capture-mode":
                    sysmode = bool(cmsg.get("system"))
                    err = cmsg.get("elev_error")
                    try:
                        self.loop.call_soon_threadsafe(self._on_capture_mode, sysmode, err)
                    except Exception:
                        pass

    def _on_capture_mode(self, system, elev_error=None):
        """Loop thread: the encode child reported its live capture mode (SYSTEM = elevated / secure
        desktop). Relay it to the viewer so its Elevate control shows the real state and toggles, and
        notify the LOCAL agent UI so the remote user sees the privilege change (esp. when it DROPS)."""
        # When elevated (SYSTEM worker) input reaches elevated windows, so don't flag input as blocked.
        self.client._capture_elevated = bool(system)
        # T3: remember which client owns this elevation (its stable vtok + socket vid) so a DIFFERENT
        # client admitted later does not inherit it, while the owner's own churn (stall/reconnect) keeps
        # it. Cleared when capture de-elevates.
        if system:
            self.client._elev_owner_vtok = getattr(self.client, "_approved_vtok", None)
            self.client._elev_owner_vid = getattr(self.client, "_approved_vid", None)
        else:
            self.client._elev_owner_vtok = None
            self.client._elev_owner_vid = None
        try:
            m = {"type": "capture-mode", "elevated": bool(system)}
            if elev_error:
                # The child couldn't elevate (e.g. no raw cap-worker). Surface the reason to the
                # VIEWER, because on some machines the agent's log file never lands these diagnostics.
                m["elev_error"] = str(elev_error)
            asyncio.ensure_future(self.client._send_json(m))
        except Exception:
            pass
        try:
            self.client.app.post(lambda s=bool(system): self.client.app.on_capture_mode(s))
        except Exception:
            pass

    def _deliver(self, mi, pts, data):
        """Loop thread: enqueue a (pts, bytes) packet. A full queue means we fell behind
        the child; dropping individual inter-frames would corrupt decode, so flush and
        resync with a keyframe instead."""
        if not self._capturing:
            return                      # stray packet after a session ended; ignore
        if not self._diag_logged:       # log the first delivered packet's codec structure
            self._diag_logged = True
            try:
                if self.codec_family == "h264":
                    types, sps = _h264_nal_scan(data)
                    s = ("profile=%d constraint=0x%02x level=%d" % sps) if sps else "NO-SPS"
                    _click_log("[diag h264 first-pkt encoder=%s bytes=%d nals=%s %s]"
                               % (self.encoder_name, len(data), types[:16], s))
                else:
                    _click_log("[diag %s first-pkt encoder=%s bytes=%d]"
                               % (self.codec_family, self.encoder_name, len(data)))
            except Exception as e:
                _click_log("[diag first-pkt scan failed %r]" % (e,))
        q = self._queues.get(mi)
        if q is None:
            return
        if q.full():
            try:
                while True:
                    q.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self.request_keyframe(mi)
        try:
            q.put_nowait((pts, data))
        except Exception:
            pass

    def _on_stall(self):
        if self.client.streaming:
            asyncio.ensure_future(self.client._on_capture_stalled())

    def _fail(self):
        """The child died or the socket dropped. Mark it dead (begin() will respawn next
        session). If it died DURING a live session, end that session like a capture stall
        rather than freezing on a still."""
        was_capturing = self._capturing
        self._alive = False
        if self.client.streaming and was_capturing:
            try:
                self.loop.call_soon_threadsafe(self._on_stall)
            except Exception:
                pass

    async def recv(self, mi):
        q = self._queues.get(mi)
        if q is None:
            await asyncio.sleep(3600)
            raise MediaStreamError
        pts, data = await q.get()
        return self._mk_packet(pts, data)

    def _mk_packet(self, pts, data):
        """Wrap the child's pre-encoded bytes in what aiortc's pack() for this codec wants:
        a real av.Packet for H264 (its pack asserts the type), or the lightweight
        _PreEncoded shim for VP8 (its pack only needs bytes()/pts/time_base)."""
        if self.codec_family == "h264":
            p = av.Packet(data)
            p.pts = pts
            p.time_base = fractions.Fraction(1, _VC_CLOCK)
            return p
        return _PreEncoded(data, pts)

    def flush_and_keyframe(self):
        """New peer connection (initial offer or a media rebuild): drop any queued
        packets a previous viewer/pc was consuming and ask the child for a fresh
        keyframe so the new viewer starts from a decodable frame."""
        for mi, q in self._queues.items():
            try:
                while True:
                    q.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self.request_keyframe(mi)

    def _send_ctl(self, msg):
        s = self.sock
        if not s:
            return
        try:
            with self._send_lock:
                _vc_send_frame(s, _VC_CTL, json.dumps(msg).encode())
        except Exception:
            pass

    def request_keyframe(self, mi):
        self._send_ctl({"type": "keyframe", "mi": int(mi)})

    def set_wanted(self, wanted):
        self._send_ctl({"type": "wanted", "set": list(wanted or [])})

    def set_bitrate(self, mi, bps):
        """Forward the viewer's REMB bandwidth estimate for one monitor to the child,
        which re-tunes that monitor's encoder (only when --bitrate is unset)."""
        self._send_ctl({"type": "bitrate", "mi": int(mi), "bps": int(bps)})

    def elevate_capture(self, silent=False):
        """On-demand elevation: ask the LIVE encode child to swap its USER cap-worker for a SYSTEM
        one (secure desktop + elevated input) WITHOUT restarting the agent. Normally the child raises
        ONE UAC (its short-lived service installer); with silent=True (an unattended PIN session whose
        persistent cap service is armed) it elevates via that service with NO UAC and NO dialog. This
        process, the relay session and consent all stay up. Idempotent once already on the SYSTEM worker."""
        self._send_ctl({"type": "elevate-capture", "silent": bool(silent)})

    def deelevate_capture(self, minimize_fg=False):
        """Drop on-demand elevation: ask the LIVE encode child to swap its SYSTEM cap-worker back to a
        USER one (normal desktop, no secure desktop). Dropping privilege is safe, so this needs NO local
        dialog and NO UAC. With minimize_fg (an elevated window is in the foreground), the SYSTEM worker
        minimizes it FIRST so the incoming non-elevated worker is not UIPI-trapped. Idempotent."""
        self._send_ctl({"type": "deelevate-capture", "minimize_fg": bool(minimize_fg)})

    def shutdown(self):
        """Terminate the child for good (agent exit). BLOCKS briefly (run in an executor).
        The child also self-exits when our socket closes, so this is belt-and-suspenders."""
        self._alive = False
        self._capturing = False
        self._queues = {}
        if self.sock:
            self._send_ctl({"type": "stop"})
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        self.sock = None
        try:
            if self._lsock:
                self._lsock.close()
        except Exception:
            pass
        self._lsock = None
        p = self.proc
        self.proc = None
        if p:
            try:
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass


def _vc_make_vp8(w, h, bitrate):
    """A libvpx VP8 encoder context mirroring aiortc's Vp8Encoder settings, so the
    bytes we produce behave exactly like aiortc's own on the wire / at the viewer."""
    try:
        import multiprocessing
        from aiortc.codecs.vpx import number_of_threads
        nt = number_of_threads(w * h, multiprocessing.cpu_count())
    except Exception:
        nt = 1
    cc = av.CodecContext.create("libvpx", "w")
    cc.width, cc.height = w, h
    cc.pix_fmt = "yuv420p"
    cc.bit_rate = bitrate
    cc.gop_size = 3000
    cc.qmin, cc.qmax = 2, 56
    cc.options = {
        "bufsize": str(bitrate), "cpu-used": "-6", "deadline": "realtime",
        "lag-in-frames": "0", "minrate": str(bitrate), "maxrate": str(bitrate),
        "noise-sensitivity": "4", "overshoot-pct": "15", "partitions": "0",
        "static-thresh": "1", "undershoot-pct": "100",
    }
    cc.thread_count = nt
    cc.time_base = fractions.Fraction(1, _VC_CLOCK)
    return cc


# Hardware H264 (Intel QSV / NVIDIA NVENC / AMD AMF) offloads the encode off the CPU. We
# emit Constrained-Baseline (profile 0x42 + constraint 0xe0) to match aiortc's offered
# profile. The LEVEL aiortc offers (3.1, max ~1280x720) is too low for our 1080p+ capture,
# so _start_webrtc bumps the offered level to 5.1 before sending the SDP (see
# _bump_h264_level) — otherwise a strict browser decoder rejects the oversized stream and
# shows black. h264_qsv only accepts nv12 input; the others take yuv420p. If no hardware
# encoder actually opens+encodes here (listed != usable), the software H264 encoder is
# OpenH264 (bundled openh264.dll) — NOT libx264: libx264's bitstream decodes as uniform gray
# in browsers (a libx264 vs browser-WebRTC-decoder incompatibility; OpenH264, the encoder
# browsers themselves use, renders fine). VP8 is used only if the OpenH264 DLL won't load.
_VC_H264_HW = ("h264_qsv", "h264_nvenc", "h264_amf")   # hardware, preference order
_VC_PIXFMT = {"h264_qsv": "nv12", "h264_amf": "nv12"}  # others default to yuv420p
_VC_PICKED = {}                                        # prefer -> encoder name (cached)


def _bump_h264_level(sdp):
    """Raise the H264 level in an offer SDP from aiortc's fixed 3.1 to 5.1. aiortc only
    offers profile-level-id 42001f / 42e01f (both level 3.1 = max ~1280x720); we stream up
    to 1920 wide (1080p+), which exceeds level 3.1, so a strict browser decoder rejects the
    whole stream. Bumping the last byte 1f->33 (level 5.1) makes the browser negotiate a
    level that permits our resolution. aiortc packetizes H264 identically regardless of the
    fmtp level, and each encoder declares its own resolution-correct level in-band."""
    return (sdp.replace("profile-level-id=42e01f", "profile-level-id=42e033")
               .replace("profile-level-id=42001f", "profile-level-id=420033"))


def _h264_nal_scan(data):
    """Diagnostic: return (list of NAL-unit type ints in Annex-B `data`, sps) where sps is
    (profile_idc, constraint_flags, level_idc) from the first SPS NAL, or None. Used to log
    what a hardware H264 encoder actually emits (profile/level, inline SPS/PPS, Annex-B)."""
    types = []
    sps = None
    i, n = 0, len(data)
    while i < n - 4:
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            h = i + 3
        elif data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 0 and data[i + 3] == 1:
            h = i + 4
        else:
            i += 1
            continue
        t = data[h] & 0x1f
        types.append(t)
        if t == 7 and sps is None and h + 3 < n:
            sps = (data[h + 1], data[h + 2], data[h + 3])
        i = h + 1
    return types, sps


# --- Cisco OpenH264 software encoder (ctypes) -------------------------------------------
# libx264's H264 bitstream decodes as uniform GRAY in browsers (a libx264 vs browser
# WebRTC-decoder incompatibility: the browser reports full decode success but renders a
# blank frame; verified against a pure in-browser H264 loopback, which renders fine).
# OpenH264 — the same encoder browsers use for WebRTC H264 — emits a clean Constrained
# Baseline stream ([SPS,PPS,IDR], single slice, no bulky SEI) that DOES render (verified in
# a real browser at 720p and 1080p). It is bundled as openh264.dll and driven here via its
# ISVCEncoder C++ vtable. Windows x64: ctypes.CFUNCTYPE is the single x64 convention.
_OH_VIDEO_I420 = 23
_OH_SCREEN_REAL_TIME = 1          # EUsageType.SCREEN_CONTENT_REAL_TIME
_OH_RC_BITRATE = 1               # RC_MODES.RC_BITRATE_MODE
_OH_FT_SKIP, _OH_FT_INVALID = 0, -1


class _SEncParamBase(ctypes.Structure):
    _fields_ = [("iUsageType", ctypes.c_int), ("iPicWidth", ctypes.c_int),
                ("iPicHeight", ctypes.c_int), ("iTargetBitrate", ctypes.c_int),
                ("iRCMode", ctypes.c_int), ("fMaxFrameRate", ctypes.c_float)]


class _SSourcePicture(ctypes.Structure):
    _fields_ = [("iColorFormat", ctypes.c_int), ("iStride", ctypes.c_int * 4),
                ("pData", ctypes.POINTER(ctypes.c_ubyte) * 4), ("iPicWidth", ctypes.c_int),
                ("iPicHeight", ctypes.c_int), ("uiTimeStamp", ctypes.c_longlong)]


class _SLayerBSInfo(ctypes.Structure):
    _fields_ = [("uiTemporalId", ctypes.c_ubyte), ("uiSpatialId", ctypes.c_ubyte),
                ("uiQualityId", ctypes.c_ubyte), ("eFrameType", ctypes.c_int),
                ("uiLayerType", ctypes.c_ubyte), ("iSubSeqId", ctypes.c_int),
                ("iNalCount", ctypes.c_int), ("pNalLengthInByte", ctypes.POINTER(ctypes.c_int)),
                ("pBsBuf", ctypes.POINTER(ctypes.c_ubyte))]


class _SFrameBSInfo(ctypes.Structure):
    _fields_ = [("iLayerNum", ctypes.c_int), ("sLayerInfo", _SLayerBSInfo * 128),
                ("eFrameType", ctypes.c_int), ("iFrameSizeInBytes", ctypes.c_int),
                ("uiTimeStamp", ctypes.c_longlong)]


_OH_INIT, _OH_ENCODE, _OH_FORCEIDR, _OH_UNINIT, _OH_SETOPT = 0, 4, 6, 3, 7  # ISVCEncoderVtbl
_OH_OPT_RC_FRAME_SKIP, _OH_OPT_NUMBER_REF = 9, 13   # ENCODER_OPTION indices
_OH_PROTO_SETOPT = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
_OH_PROTO_INIT = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(_SEncParamBase))
_OH_PROTO_ENCODE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                                    ctypes.POINTER(_SSourcePicture), ctypes.POINTER(_SFrameBSInfo))
_OH_PROTO_FORCEIDR = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_bool)
_OH_PROTO_UNINIT = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)
_OH_DLL = None                    # loaded once per process (the child), lazily


def _openh264_dll_path():
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "openh264.dll")


class _OpenH264Encoder:
    """Encode av.VideoFrame (yuv420p) -> Annex-B H264 via the bundled Cisco OpenH264 DLL."""

    def __init__(self, w, h, bitrate, fps):
        global _OH_DLL
        if _OH_DLL is None:
            _OH_DLL = ctypes.CDLL(_openh264_dll_path())
            _OH_DLL.WelsCreateSVCEncoder.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
            _OH_DLL.WelsCreateSVCEncoder.restype = ctypes.c_int
            _OH_DLL.WelsDestroySVCEncoder.argtypes = [ctypes.c_void_p]
        self.enc = ctypes.c_void_p()
        if _OH_DLL.WelsCreateSVCEncoder(ctypes.byref(self.enc)) != 0 or not self.enc:
            raise RuntimeError("WelsCreateSVCEncoder failed")
        vt = ctypes.cast(self.enc, ctypes.POINTER(ctypes.c_void_p))[0]
        self.vt = ctypes.cast(vt, ctypes.POINTER(ctypes.c_void_p))
        p = _SEncParamBase(_OH_SCREEN_REAL_TIME, w, h, int(bitrate), _OH_RC_BITRATE, float(fps))
        if _OH_PROTO_INIT(self.vt[_OH_INIT])(self.enc, ctypes.byref(p)) != 0:
            raise RuntimeError("OpenH264 Initialize failed")
        # Low-latency tuning (post-init SetOption): DISABLE frame skip — the default skips
        # frames to hold the target bitrate, which is choppy/laggy on a fast link (VP8 never
        # skips); and use a SINGLE reference frame to minimize the decoder's buffering. On a
        # weak link REMB lowers the target, so the encoder raises QP (blurrier) instead of
        # dropping frames — smoother for remote control.
        try:
            setopt = _OH_PROTO_SETOPT(self.vt[_OH_SETOPT])
            noskip = ctypes.c_int(0)
            setopt(self.enc, _OH_OPT_RC_FRAME_SKIP, ctypes.byref(noskip))
            oneref = ctypes.c_int(1)
            setopt(self.enc, _OH_OPT_NUMBER_REF, ctypes.byref(oneref))
        except Exception:
            pass
        self.w, self.h = w, h
        self._encode = _OH_PROTO_ENCODE(self.vt[_OH_ENCODE])
        self._forceidr = _OH_PROTO_FORCEIDR(self.vt[_OH_FORCEIDR])
        self._bs = _SFrameBSInfo()

    def force_idr(self):
        self._forceidr(self.enc, True)

    def encode(self, yuv_frame):
        """Returns (annex_b_bytes, is_keyframe); (b'', False) on a skipped/failed frame."""
        src = _SSourcePicture()
        src.iColorFormat = _OH_VIDEO_I420
        src.iPicWidth, src.iPicHeight = self.w, self.h
        src.uiTimeStamp = int(getattr(yuv_frame, "pts", 0) or 0)
        for i in range(3):
            pl = yuv_frame.planes[i]
            src.pData[i] = ctypes.cast(pl.buffer_ptr, ctypes.POINTER(ctypes.c_ubyte))
            src.iStride[i] = pl.line_size
        ctypes.memset(ctypes.byref(self._bs), 0, ctypes.sizeof(self._bs))
        rc = self._encode(self.enc, ctypes.byref(src), ctypes.byref(self._bs))
        if rc != 0 or self._bs.eFrameType in (_OH_FT_SKIP, _OH_FT_INVALID):
            return b"", False
        out = bytearray()
        for li in range(self._bs.iLayerNum):
            lyr = self._bs.sLayerInfo[li]
            out += ctypes.string_at(lyr.pBsBuf, sum(lyr.pNalLengthInByte[n]
                                                    for n in range(lyr.iNalCount)))
        data = bytes(out)
        return data, (b"\x00\x00\x00\x01\x67" in data or b"\x00\x00\x01\x67" in data)  # SPS

    def close(self):
        try:
            _OH_PROTO_UNINIT(self.vt[_OH_UNINIT])(self.enc)
            _OH_DLL.WelsDestroySVCEncoder(self.enc)
        except Exception:
            pass


def _vc_encoder_pixfmt(name):
    return _VC_PIXFMT.get(name, "yuv420p")


def _vc_family(name):
    return "vp8" if name == "libvpx" else "h264"


def _vc_make_encoder(w, h, bitrate, name):
    """Build the chosen encoder context, returning (codec_context, input_pix_fmt).
    'openh264' returns an _OpenH264Encoder (ctypes), not an av.CodecContext — the capture
    loop branches on its type."""
    if name == "libvpx":
        return _vc_make_vp8(w, h, bitrate), "yuv420p"
    if name == "openh264":
        return _OpenH264Encoder(w, h, bitrate, 20), "yuv420p"
    pix = _vc_encoder_pixfmt(name)
    cc = av.CodecContext.create(name, "w")
    cc.width, cc.height = w, h
    cc.pix_fmt = pix
    cc.bit_rate = bitrate
    cc.gop_size = 3000          # we force an IDR on demand (viewer PLI), no periodic ones
    cc.max_b_frames = 0         # no B-frames -> lowest latency
    cc.time_base = fractions.Fraction(1, _VC_CLOCK)
    if name == "libx264":
        cc.profile = "Baseline"
        # Level 5.1, NOT 3.1: at 1080p a level:31 SPS is non-conformant (it exceeds L3.1's
        # macroblock limit) and strict browser decoders reject the whole stream -> black.
        # 5.1 is valid up to 4K and matches the level we bump the SDP offer to
        # (_bump_h264_level), so the declared stream level never exceeds the negotiated one.
        # (Dropping the option entirely makes libx264 signal its max, 6.2 > our offer.)
        # libx264 still maps pict_type=I -> IDR.
        cc.options = {"tune": "zerolatency", "level": "5.1"}
    else:                       # hardware encoders: Constrained Baseline, minimal opts
        cc.options = {"profile": "baseline"}
        # pict_type=I alone is only a NON-IDR I-frame on NVENC/AMF (no SPS/PPS), so a viewer
        # PLI never recovers. Force IDR. The ffmpeg option name differs per encoder and is
        # matched by exact strcmp: NVENC uses "forced-idr", AMF/QSV use "forced_idr".
        cc.options["forced-idr" if name == "h264_nvenc" else "forced_idr"] = "1"
    return cc, pix


def _vc_encoder_works(name, w, h):
    """True only if the encoder actually OPENS and encodes a frame AT THE GIVEN SIZE — a
    hardware encoder lists as available even with no GPU, and some open at a tiny size but
    reject the real resolution (alignment/level limits), so we probe at the capped size."""
    if name == "openh264":
        try:
            enc = _OpenH264Encoder(w, h, 1_000_000, 20)
            fr = av.VideoFrame.from_ndarray(
                np.zeros((h, w, 3), dtype=np.uint8), format="rgb24").reformat(format="yuv420p")
            fr.pts = 0
            enc.force_idr()
            data, _ = enc.encode(fr)
            enc.close()
            ok = bool(data)
            _click_log("[diag probe openh264 %dx%d -> %s]" % (w, h, "OK" if ok else "no-output"))
            return ok
        except Exception as e:
            try:
                _click_log("[diag probe openh264 %dx%d FAILED: %r]" % (w, h, e))
            except Exception:
                pass
            return False
    try:
        cc, pix = _vc_make_encoder(w, h, 1_000_000, name)
        fr = av.VideoFrame.from_ndarray(
            np.zeros((h, w, 3), dtype=np.uint8), format="rgb24").reformat(format=pix)
        fr.pts = 0
        fr.time_base = fractions.Fraction(1, _VC_CLOCK)
        ok = bool(list(cc.encode(fr)) + list(cc.encode(None)))
        try:
            _click_log("[diag probe %s %dx%d -> %s]" % (name, w, h, "OK" if ok else "no-output"))
        except Exception:
            pass
        return ok
    except Exception as e:
        try:
            _click_log("[diag probe %s %dx%d FAILED: %r]" % (name, w, h, e))
        except Exception:
            pass
        return False


def _vc_pick_encoder(prefer, w=1920, h=1080):
    """Resolve the encoder name for a --video-codec preference, probing at (w,h):
    'vp8' -> libvpx; 'auto' and 'h264' -> a usable HARDWARE H264 encoder (QSV/NVENC/AMF) else
    OpenH264 (software H264 that browsers actually decode), else libvpx (VP8) only if the
    OpenH264 DLL fails to load. libx264 is NEVER selected here — its bitstream decodes as
    uniform gray in browsers (a libx264 vs browser-WebRTC-decoder incompatibility). MUST be
    run inside the CHILD process so a native GPU-driver crash on the probe kills only the
    child, not the whole agent."""
    if prefer == "vp8":
        return "libvpx"
    key = (prefer, _even(w), _even(h))
    if key in _VC_PICKED:
        return _VC_PICKED[key]
    order = list(_VC_H264_HW)
    order.append("openh264")           # software H264 the browser can decode (NOT libx264)
    picked = "libvpx"                  # ultimate fallback only if the OpenH264 DLL won't load
    for name in order:
        if _vc_encoder_works(name, _even(w), _even(h)):
            picked = name
            break
    _VC_PICKED[key] = picked
    return picked


def _vc_convert(shot, scale_fixed, max_width):
    """An mss ScreenShot -> optionally-downscaled contiguous RGB array (the per-frame
    copy path). Split from the grab so the caller can skip it for an unchanged frame.
    GIL-held, but it runs in the CHILD process."""
    try:
        if scale_fixed:
            scale = scale_fixed
        elif shot.width > 0:
            scale = min(1.0, max_width / shot.width)
        else:
            scale = 1.0
        ow, oh = _even(shot.width * scale), _even(shot.height * scale)
        if (ow, oh) != (shot.width, shot.height):
            img = Image.frombytes("RGB", (shot.width, shot.height), shot.rgb)
            arr = np.asarray(img.resize((ow, oh)), dtype=np.uint8)
        else:
            arr = np.frombuffer(shot.rgb, dtype=np.uint8).reshape(
                (shot.height, shot.width, 3))
        return np.ascontiguousarray(arr)
    except Exception:
        return None


def _vc_convert_raw(buf, w, h, scale_fixed, max_width):
    """Encode-side counterpart of _vc_convert for the cap-worker transport: raw top-down BGRX
    bytes (w*h*4) -> contiguous RGB uint8 array, optionally downscaled. Runs in the encode
    child (has numpy/PIL); the worker ships only raw bytes."""
    try:
        arr = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4))[:, :, 2::-1]  # BGRX -> RGB
        if scale_fixed:
            scale = scale_fixed
        elif w > 0:
            scale = min(1.0, max_width / w)
        else:
            scale = 1.0
        ow, oh = _even(w * scale), _even(h * scale)
        if (ow, oh) != (w, h):
            img = Image.fromarray(np.ascontiguousarray(arr))
            arr = np.asarray(img.resize((ow, oh)), dtype=np.uint8)
        return np.ascontiguousarray(arr)
    except Exception:
        return None


class _RawShot:
    """Minimal ScreenShot stand-in carrying the cap-worker's raw BGRX frame. `.raw` feeds the
    session's static-skip (bytes compare); `.width/.height` size the _vc_convert_raw decode; `.kf`
    (set by the worker right after a desktop switch) asks the encoder for a keyframe so the new
    desktop (e.g. a UAC prompt) decodes crisply instead of as a big residual P-frame."""
    __slots__ = ("raw", "width", "height", "kf")

    def __init__(self, raw, w, h, kf=0):
        self.raw = raw
        self.width = w
        self.height = h
        self.kf = kf


class RawCaptureClient:
    """Encode-child side of the cap-worker transport (topology b). Spawns the cap-worker, accepts
    its loopback connection, and keeps the LATEST raw frame per monitor (filled by a reader
    thread). Drop-in for ScreenGrabber in _vc_capture_session: `.grab(m)` -> _RawShot or None.
    The worker is kept across viewer sessions (like the pre-spawned encode child), so __exit__
    is a no-op; shutdown() ends it for good."""

    def __init__(self, system=False, silent=False):
        self.sock = None
        self.proc = None             # the worker process (normal mode); None when SYSTEM-spawned
        self.system = system         # T3: spawn the worker as SYSTEM via the service (secure desktop)
        self.silent = silent         # unattended PIN session: elevate via the persistent svc (no UAC)
        self._svc = None             # the one-shot service name used to spawn a SYSTEM worker
        self._lsock = None
        self._latest = {}            # mi -> _RawShot (most recent grab the worker shipped)
        self._alive = False
        self._send_lock = threading.Lock()

    def spawn(self):
        """Launch + connect the worker. BLOCKS on accept. Returns True on success. In SYSTEM mode
        the worker is spawned by a LocalSystem service (CreateProcessAsUser into the console
        session) so it can reach the secure desktop; otherwise it's a plain user subprocess."""
        try:
            ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            ls.bind(("127.0.0.1", 0))
            ls.listen(1)
            self._lsock = ls
            port = ls.getsockname()[1]
            if self.system:
                self._svc = _spawn_cap_worker_as_system(port, self.silent)
                if not self._svc:
                    self.shutdown()
                    return False
                ls.settimeout(60)    # SYSTEM spawn via the SCM + CreateProcessAsUser is slower, and on
                #                      the on-demand path a human must approve the UAC prompt in between
            else:
                if getattr(sys, "frozen", False):
                    cmd = [sys.executable, "--cap-worker", "--capport", str(port)]
                else:
                    cmd = [sys.executable, os.path.abspath(__file__),
                           "--cap-worker", "--capport", str(port)]
                self.proc = subprocess.Popen(cmd, creationflags=_VC_CREATE_NO_WINDOW,
                                             env=_child_env())
                ls.settimeout(15)
            conn, _ = ls.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock = conn
            try:
                ls.close()
            except Exception:
                pass
            self._lsock = None
            self._alive = True
            if self.system and self._svc:
                # The worker is independent and now connected; retire the one-shot service — unless an
                # elevated helper installed it (ELEV: token): it owns stop/delete, and we're non-admin.
                if not str(self._svc).startswith("ELEV:"):
                    try:
                        _sc("stop", self._svc)
                        _sc("delete", self._svc)
                    except Exception:
                        pass
                self._svc = None
            threading.Thread(target=self._read_loop, args=(conn,), daemon=True).start()
            return True
        except Exception:
            self.shutdown()
            return False

    def alive(self):
        if self.sock is None or not self._alive:
            return False
        if self.system:
            return True              # no local proc handle; liveness tracked via the socket
        return self.proc is not None and self.proc.poll() is None

    def _read_loop(self, sock):
        while self._alive:
            try:
                t, body = _vc_recv_frame(sock)
            except Exception:
                t = None
            if t is None:
                self._alive = False
                break
            if t == _CAP_FRAME and len(body) >= 10:
                mi, w, h, kf = struct.unpack(">BIIB", body[:10])
                self._latest[mi] = _RawShot(body[10:], w, h, kf)

    def start(self, monitors, fps, wanted, input_port=0):
        self._send({"type": "start", "monitors": monitors, "fps": int(fps),
                    "wanted": list(wanted or []), "input_port": int(input_port or 0)})

    def set_wanted(self, wanted):
        self._send({"type": "wanted", "set": list(wanted or [])})

    def stop_capture(self):
        self._send({"type": "stop-capture"})

    def minimize_foreground(self):
        """Ask the worker (SYSTEM) to minimize the elevated foreground window — used right before a
        de-elevate so the incoming non-elevated worker isn't UIPI-trapped."""
        self._send({"type": "minimize-fg"})

    def _send(self, msg):
        s = self.sock
        if not s:
            return
        try:
            with self._send_lock:
                _vc_send_frame(s, _CAP_CTL, json.dumps(msg).encode())
        except Exception:
            pass

    def grab(self, m):
        return self._latest.get(m["i"])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False            # keep the worker alive for the next session

    def shutdown(self):
        self._alive = False
        try:
            self._send({"type": "stop"})
        except Exception:
            pass
        for x in (self.sock, self._lsock):
            try:
                if x:
                    x.close()
            except Exception:
                pass
        self.sock = None
        self._lsock = None
        if self._svc and not str(self._svc).startswith("ELEV:"):   # a SYSTEM-spawn service we must retire
            try:                       # (an ELEV: token was installed+deleted by the elevated helper)
                _sc("stop", self._svc)
                _sc("delete", self._svc)
            except Exception:
                pass
        self._svc = None
        p = self.proc
        self.proc = None
        if p:
            try:
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass


def _vc_capture_session(sock, state):
    """Grab + VP8-encode every monitor and stream packets, until the parent stops the
    capture (end of a viewer session), bumps the generation (reconfig), or asks us to
    exit. Returns to idle so the SAME pre-spawned child serves the next session instantly."""
    cfg = state["cfg"] or {}
    monitors = cfg.get("monitors") or []
    fps = max(1, int(cfg.get("fps", 20)))
    scale_fixed = cfg.get("scale")
    max_width = int(cfg.get("max_width", 1920))
    bitrate = int(cfg.get("bitrate") or _VC_DEFAULT_BITRATE)
    encoder_name = cfg.get("encoder") or "libvpx"
    my_gen = state["gen"]

    IDLE_INTERVAL = 0.5          # unwanted monitors: ~2 fps (matches CaptureManager)
    STALE_SECS = 8.0
    # Static-screen skip: if a grab is byte-identical to the last one we encoded, don't
    # re-encode/send it (no CPU for the 3 per-frame copies + VP8, no bandwidth). Force one
    # frame through at least this often anyway so the viewer's 3s stall detector
    # (STALE_MS in connect.js) never trips on a motionless screen.
    MAX_SKIP_STATIC = 1.0
    full_interval = 1.0 / fps
    encoders = {}               # mi -> (cc, w, h, bitrate)
    starts = {}                 # mi -> monotonic start (elapsed-time PTS per monitor)
    enc_fail_logged = set()     # monitors whose encoder-create failure was logged (diag)
    first_out_logged = set()    # monitors whose first encoded packet was logged (diag: a
    #                             vertical/portrait monitor that never reaches this is the
    #                             one not rendering — pinpoints encode vs transport/viewer)
    last = {m["i"]: 0.0 for m in monitors}
    last_raw = {}               # mi -> raw bytes of the last ENCODED grab (change detect)
    last_sent = {}              # mi -> monotonic time we last encoded+sent a frame
    # Stall detection keys on successful ENCODE+SEND, not grab: if the chosen (hardware)
    # encoder opens in the probe but fails at the real resolution, grabs still succeed but
    # nothing is sent -> this stays stale -> we signal a stall so the parent ends the
    # session (and resets to VP8 next time) instead of the viewer freezing on black forever.
    # A static screen still encodes the ~1s heartbeat frame, so it never false-trips.
    last_enc_ok = time.monotonic()
    stall_sent = False

    # Capture backend: the proven mss ScreenGrabber, or (topology b) the cap-worker over loopback.
    # In raw mode the worker already grabs + static-skips; the pre-spawned client stays across
    # sessions, so start() (re)arms it with this session's geometry and __exit__ leaves it running.
    raw_mode = bool(state.get("raw") and state.get("capclient"))
    capctx = state["capclient"] if raw_mode else ScreenGrabber()
    if raw_mode:
        state["capclient"].start(monitors, fps, state["wanted"], state.get("input_port", 0))
    with capctx as sct:
        while (state["capturing"] and not state["stop"] and state["gen"] == my_gen):
            if state.pop("report_mode", False):
                # Tell the parent (-> viewer) the live capture mode so the Elevate control reflects it.
                # Carry any elevation error so the viewer can SHOW why elevation didn't happen (the
                # log file is unreliable on some machines).
                try:
                    m = {"type": "capture-mode", "system": bool(state.get("system"))}
                    er = state.pop("elev_error", None)
                    if er:
                        m["elev_error"] = er
                    _vc_send_frame(sock, _VC_CTL, json.dumps(m).encode())
                except Exception:
                    pass
            now = time.time()
            for m in monitors:
                mi = m["i"]
                force_kf = mi in state["kf"]
                interval = full_interval if mi in state["wanted"] else IDLE_INTERVAL
                if not force_kf and (now - last[mi] < interval):
                    continue
                last[mi] = now
                try:
                    if raw_mode:
                        shot = sct.grab(m)       # worker's latest raw frame for this monitor
                    else:
                        shot = sct.grab({"left": m["left"], "top": m["top"],
                                         "width": m["width"], "height": m["height"]})
                except Exception:
                    continue
                if shot is None:                 # worker hasn't shipped this monitor yet
                    continue
                if raw_mode and getattr(shot, "kf", 0):
                    force_kf = True              # worker switched desktop: keyframe the new scene
                # Skip an unchanged screen: compare the raw grab (BGRA, pre-conversion) to
                # the last one we encoded. Never skip a requested keyframe, and force one
                # through every MAX_SKIP_STATIC s so the viewer's stall detector stays happy.
                raw = getattr(shot, "raw", None)
                if (raw is not None and not force_kf and last_raw.get(mi) is not None
                        and raw == last_raw[mi]
                        and (time.monotonic() - last_sent.get(mi, 0.0)) < MAX_SKIP_STATIC):
                    continue
                if raw_mode:
                    arr = _vc_convert_raw(shot.raw, shot.width, shot.height,
                                          scale_fixed, max_width)
                else:
                    arr = _vc_convert(shot, scale_fixed, max_width)
                if arr is None:
                    continue
                if raw is not None:
                    last_raw[mi] = bytes(raw)   # copy: mss may reuse its grab buffer
                last_sent[mi] = time.monotonic()
                h, w = int(arr.shape[0]), int(arr.shape[1])
                # Desired bitrate = the viewer's latest REMB estimate for this monitor,
                # bounded to [MIN, session default]; or the session bitrate as-is when no
                # REMB has arrived (so a pinned --bitrate, including one under the REMB
                # floor, is honored exactly). Recreate the encoder on a dimension or >10%
                # bitrate change (as aiortc's own encoder does).
                remb = state["bitrates"].get(mi)
                desired = (max(_VC_MIN_BITRATE, min(int(remb), bitrate))
                           if remb is not None else bitrate)
                enc = encoders.get(mi)
                dims_changed = enc is None or enc[1] != w or enc[2] != h
                if dims_changed or abs(desired - enc[3]) / enc[3] > 0.1:
                    try:
                        cc, pix = _vc_make_encoder(w, h, desired, encoder_name)
                    except Exception as e:
                        # One monitor's encoder failing (e.g. a resolution a given encoder
                        # rejects) must skip ONLY that monitor, not crash the whole session
                        # and take every other monitor down with it.
                        if mi not in enc_fail_logged:
                            enc_fail_logged.add(mi)
                            try:
                                _click_log("[diag enc create FAILED mi=%d %dx%d name=%s %r]"
                                           % (mi, w, h, encoder_name, e))
                            except Exception:
                                pass
                        continue
                    enc = (cc, w, h, desired, pix)
                    encoders[mi] = enc
                    starts.setdefault(mi, time.monotonic())
                    if dims_changed:
                        try:
                            _click_log("[diag enc create mi=%d %dx%d name=%s]"
                                       % (mi, w, h, encoder_name))
                        except Exception:
                            pass
                cc = enc[0]
                frame = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(
                    format=enc[4])
                frame.pts = int((time.monotonic() - starts[mi]) * _VC_CLOCK)
                frame.time_base = fractions.Fraction(1, _VC_CLOCK)
                try:
                    sent_any = False
                    if isinstance(cc, _OpenH264Encoder):
                        # OpenH264 is driven by force_idr()/encode() -> (bytes, is_keyframe),
                        # not av's pict_type/encode().
                        if force_kf:
                            cc.force_idr()
                            state["kf"].discard(mi)
                        data, is_kf = cc.encode(frame)
                        if data:
                            body = struct.pack(">BBq", mi, 1 if is_kf else 0,
                                               int(frame.pts)) + data
                            _vc_send_frame(sock, _VC_PKT, body)
                            sent_any = True
                    else:
                        if force_kf:
                            frame.pict_type = av.video.frame.PictureType.I
                            state["kf"].discard(mi)
                        for pkt in cc.encode(frame):
                            body = struct.pack(">BBq", mi, 1 if pkt.is_keyframe else 0,
                                               int(pkt.pts)) + bytes(pkt)
                            _vc_send_frame(sock, _VC_PKT, body)
                            sent_any = True
                    if sent_any:
                        last_enc_ok = time.monotonic()
                        if mi not in first_out_logged:
                            first_out_logged.add(mi)
                            try:
                                _click_log("[diag enc first-out mi=%d %dx%d]" % (mi, w, h))
                            except Exception:
                                pass
                except (OSError, ConnectionError, BrokenPipeError):
                    state["stop"] = True
                    break
                except Exception:
                    continue          # encode hiccup / hardware-encoder failure: skip (a
                    #                   persistent failure stops sending -> stall fires below)
            # Capture or encode stopped producing output (lock screen / secure desktop /
            # display change / a hardware encoder that fails at the real resolution): tell
            # the parent so it ends the session instead of freezing on a still/black.
            if not stall_sent and (time.monotonic() - last_enc_ok) > STALE_SECS:
                stall_sent = True
                try:
                    _vc_send_frame(sock, _VC_STALL, b"")
                except Exception:
                    pass
            sleep = max(0.003, full_interval - (time.time() - now))
            time.sleep(sleep)


def _gdi_grab_rect(x, y, w, h):
    """Raw GDI grab of a screen rect -> top-down BGRX bytes (len == w*h*4), or None. Pure ctypes
    (no PIL/numpy), no window created, so it works after SetThreadDesktop (secure desktop). x,y are
    virtual-screen coords (may be negative on a secondary monitor); BitBlt handles that."""
    if w <= 0 or h <= 0:
        return None
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    for lib, fn in ((user32, "GetDC"), (gdi32, "CreateCompatibleDC"),
                    (gdi32, "CreateCompatibleBitmap"), (gdi32, "SelectObject")):
        getattr(lib, fn).restype = ctypes.c_void_p
    hdc = user32.GetDC(0)
    if not hdc:
        return None
    memdc = gdi32.CreateCompatibleDC(ctypes.c_void_p(hdc))
    bmp = gdi32.CreateCompatibleBitmap(ctypes.c_void_p(hdc), w, h)
    old = gdi32.SelectObject(ctypes.c_void_p(memdc), ctypes.c_void_p(bmp))
    try:
        if not gdi32.BitBlt(ctypes.c_void_p(memdc), 0, 0, w, h,
                            ctypes.c_void_p(hdc), x, y, 0x00CC0020):   # SRCCOPY
            return None

        class _BMIH(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("biXPPM", wintypes.LONG),
                        ("biYPPM", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                        ("biClrImportant", wintypes.DWORD)]

        bi = _BMIH()
        bi.biSize = ctypes.sizeof(bi)
        bi.biWidth = w
        bi.biHeight = -h            # top-down
        bi.biPlanes = 1
        bi.biBitCount = 32
        bi.biCompression = 0        # BI_RGB
        buf = (ctypes.c_char * (w * h * 4))()
        got = gdi32.GetDIBits(ctypes.c_void_p(memdc), ctypes.c_void_p(bmp), 0, h, buf,
                              ctypes.byref(bi), 0)   # DIB_RGB_COLORS
        if not got:
            return None
        return bytes(buf)
    finally:
        try:
            gdi32.SelectObject(ctypes.c_void_p(memdc), ctypes.c_void_p(old))
            gdi32.DeleteObject(ctypes.c_void_p(bmp))
            gdi32.DeleteDC(ctypes.c_void_p(memdc))
            user32.ReleaseDC(0, ctypes.c_void_p(hdc))
        except Exception:
            pass


_DESKTOP_READ = 0x0100 | 0x0001          # SWITCHDESKTOP|READOBJECTS: enough for a GDI grab
_DESKTOP_ALL = 0x01FF                     # all desktop rights: SendInput button events need WRITE/
#                                          JOURNALPLAYBACK (cursor MOVE via SetCursorPos needs less,
#                                          which is why a read-only handle let moves through but not clicks)


def _follow_input_desktop(cur, access=_DESKTOP_READ, on_change=None):
    """Re-attach the CALLING thread to the current INPUT desktop — 'Default' normally, 'Winlogon'
    when the secure desktop (UAC / Ctrl-Alt-Del / lock) is up — so a SYSTEM thread's GDI grab and
    SendInput act on whatever the user is actually looking at. This is the AnyDesk/TeamViewer trick.
    `access` is the OpenInputDesktop mask: capture uses READ, the input thread uses ALL so SendInput
    clicks (not just SetCursorPos moves) land. `cur` tracks the last name (logged once on change).
    `on_change(old, new)` (input thread only) runs WHILE STILL ON THE OLD DESKTOP, just before the
    switch, so the caller can release anything held there (a stranded primary button crosses every
    later click; a stranded modifier turns letters into shortcuts). Returns the current desktop name,
    or None. SetThreadDesktop is per-thread, so the capture loop and the input reader each call this
    on their own thread."""
    user32 = ctypes.windll.user32
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    hdesk = user32.OpenInputDesktop(0, False, access)   # follows the current input desktop
    if not hdesk:
        return cur.get("name")
    name = None
    try:
        b = ctypes.create_unicode_buffer(256)
        need = wintypes.DWORD()
        user32.GetUserObjectInformationW(hdesk, 2, b, 512, ctypes.byref(need))   # UOI_NAME
        name = b.value
        # SetThreadDesktop persists until the next call, so only re-attach when the desktop actually
        # changed (the attach survives CloseDesktop of this probe handle). First call: name != None.
        if name != cur.get("name"):
            if on_change is not None:
                try:
                    on_change(cur.get("name"), name)   # still on the OLD desktop: release held here
                except Exception:
                    pass
            ok = bool(user32.SetThreadDesktop(ctypes.c_void_p(hdesk)))
            if ok:
                cur["name"] = name   # commit ONLY on success; a failed attach retries next poll
                cur.pop("fail", None)  # instead of leaving this thread stuck on the wrong desktop.
                _worker_log("[diag %s desktop -> %r SetThreadDesktop=True]"
                            % (cur.get("tag", ""), name))
            elif cur.get("fail") != name:
                cur["fail"] = name   # log each distinct failing target once (we still retry every poll)
                _worker_log("[diag %s desktop -> %r SetThreadDesktop=False (retrying)]"
                            % (cur.get("tag", ""), name))
    finally:
        user32.CloseDesktop(ctypes.c_void_p(hdesk))
    return name


def _boost_background_process():
    """Keep a background (tray, no foreground window) capture/encode process fast: raise to
    ABOVE_NORMAL and opt OUT of Windows 11 power throttling (EcoQoS). A NORMAL-priority background
    process gets parked on efficiency cores at reduced clock -> laggy video (input is unaffected, it
    rides the main's HIGHEST net thread). The elevated SYSTEM cap-worker was exempt via service QoS;
    the non-elevated user cap-worker is not, which is why non-elevated video lagged."""
    if sys.platform != "win32":
        return
    try:
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.GetCurrentProcess.argtypes = []
        k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.SetPriorityClass.restype = wintypes.BOOL
        k.SetPriorityClass(k.GetCurrentProcess(), 0x00008000)  # ABOVE_NORMAL_PRIORITY_CLASS
    except Exception:
        pass
    try:
        class _PPTS(ctypes.Structure):
            _fields_ = [("Version", wintypes.DWORD), ("ControlMask", wintypes.DWORD),
                        ("StateMask", wintypes.DWORD)]
        k = ctypes.windll.kernel32
        k.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                            ctypes.c_void_p, wintypes.DWORD]
        k.SetProcessInformation.restype = wintypes.BOOL
        # Version=1, ControlMask=PROCESS_POWER_THROTTLING_EXECUTION_SPEED (0x1), StateMask=0 -> OFF.
        st = _PPTS(1, 0x1, 0x0)
        k.SetProcessInformation(k.GetCurrentProcess(), 4,   # ProcessPowerThrottling
                                ctypes.byref(st), ctypes.sizeof(st))
    except Exception:
        pass


def run_cap_worker(port):
    """cap-worker entry point (topology b). Connects to the encode child on 127.0.0.1:<port>,
    receives a 'start' ctl (monitors geometry + fps + wanted), then GDI-grabs each monitor rect,
    static-skips byte-identical frames, and ships RAW BGRX over loopback. Pure ctypes/socket/struct
    — NO PIL/numpy/av — so as SYSTEM Defender has no av pyds to strip. Input injection (SendInput)
    runs on a reader thread. As SYSTEM both threads FOLLOW the input desktop (Default<->Winlogon) so
    capture + input reach the secure desktop."""
    # Diag: log that we reached Python (vs a bootloader/launch crash) + our session id. A SYSTEM worker
    # is CreateProcessAsUser'd into the console session; if this never appears the process never ran.
    try:
        _sess = wintypes.DWORD(0)
        ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(_sess))
        _worker_log("[diag cap-worker START port=%s pid=%s session=%s]"
                    % (port, os.getpid(), _sess.value))
    except Exception:
        pass
    try:
        _set_dpi_awareness()      # physical pixels, matching the encode child / parent
    except Exception:
        pass
    try:
        _boost_background_process()   # ABOVE_NORMAL + no EcoQoS throttling, else capture lags in the tray
    except Exception:
        pass
    # Connect to the encode child's loopback listener. Retry (the listener may be a beat late and a
    # SYSTEM worker races the encode child's accept), and LOG a persistent failure instead of returning
    # silently — a swallowed connect error here is what made an elevation hang look like "nothing happened".
    sock = None
    _last_err = None
    for _i in range(40):
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=2)
            sock.settimeout(None)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            break
        except Exception as e:
            _last_err = e
            sock = None
            time.sleep(0.5)
    if sock is None:
        try:
            _worker_log("[diag cap-worker CONNECT FAILED port=%s pid=%s err=%r]"
                        % (port, os.getpid(), _last_err))
        except Exception:
            pass
        return

    state = {"stop": False, "capturing": False, "monitors": [], "fps": 20, "wanted": set(),
             "input_sock": None, "follow": False, "pressed": set(), "releasing": {},
             "keys": set()}
    send_lock = threading.Lock()
    who = "?"
    try:
        try:
            ub = ctypes.create_unicode_buffer(256)
            sz = wintypes.DWORD(256)
            ctypes.windll.advapi32.GetUserNameW(ub, ctypes.byref(sz))
            who = ub.value
        except Exception:
            pass
        # Is pynput real here, or stubbed (av-import failure stubs it only if pynput itself failed
        # — it imports before the heavy modules, so this confirms SendInput is live as SYSTEM).
        py = getattr(type(mouse), "__module__", "?")
        _worker_log("[diag cap-worker up port=%s pid=%s user=%s pynput=%s]"
                    % (port, os.getpid(), who, py))
    except Exception:
        pass
    # SYSTEM worker only: follow the input desktop so capture + input reach the secure desktop.
    # Attach the process to WinSta0 first (Winlogon lives there). A normal-user worker can't and
    # doesn't need to, so it keeps the simple Default-only path (unchanged from T1/T2).
    if who == "SYSTEM":
        state["follow"] = True
        try:
            user32 = ctypes.windll.user32
            user32.OpenWindowStationW.restype = wintypes.HANDLE
            hws = user32.OpenWindowStationW("WinSta0", False, 0x10000000)   # GENERIC_ALL
            if hws:
                user32.SetProcessWindowStation(ctypes.c_void_p(hws))
        except Exception as e:
            _worker_log("[diag cap-worker WinSta0 attach failed %r]" % (e,))

    # (viewer button index, pynput button, GetAsyncKeyState VK) — index matches BUTTONS/the web.
    _UNSTICK_BTNS = ((0, Button.left, 0x01), (2, Button.right, 0x02), (1, Button.middle, 0x04))
    _VK_FOR_BTN = {idx: vk for idx, _b, vk in _UNSTICK_BTNS}    # viewer button index -> GetAsyncKeyState VK
    _BTN_FOR_IDX = {idx: btn for idx, btn, _v in _UNSTICK_BTNS}  # viewer button index -> pynput Button
    RELEASE_RETRY_S = 5.0        # how long to keep retrying a UIPI-blocked release before giving up

    def _btn_down(vk):
        try:
            return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
        except Exception:
            return False

    def _note_blocked_release(b):
        """Call right after we inject a button-up. If the OS STILL reports that button down, our release
        was UIPI-blocked (an elevated window grabbed the foreground) and the button is stuck — mark it so
        the unstick loop retries the release. If the OS reports it up, the release took: mark NOTHING, so
        we never touch a button the local user presses physically afterwards."""
        vk = _VK_FOR_BTN.get(b)
        if vk is not None and _btn_down(vk):
            state["releasing"][b] = time.monotonic() + RELEASE_RETRY_S

    def _release_stuck():
        """Retry ONLY the releases we already tried that stayed stuck DOWN (UIPI-blocked), never a button
        merely reported down by GetAsyncKeyState — that also reflects the LOCAL user's physical press, so
        a blanket release would cut their drag / click-hold. Pop the instant the button reads up, the
        viewer re-presses it, or the retry window lapses, so when nothing is pending this is a no-op and
        the physical mouse is left completely alone."""
        now = time.monotonic()
        rel = state["releasing"]
        for idx in list(rel):
            try:
                if idx in state["pressed"] or now > rel[idx] or not _btn_down(_VK_FOR_BTN[idx]):
                    rel.pop(idx, None)       # re-held / timed out / confirmed up -> stop retrying
                    continue
                mouse.release(_BTN_FOR_IDX[idx])   # still stuck -> retry the release
            except Exception:
                pass

    def _input_reader(isock):
        """Inject viewer input the main agent forwarded (already filtered) on THIS process's
        current input desktop, via the same apply_event path. Own wheel-accum + pressed set so a
        dropped link releases nothing-stuck. Reaches the secure desktop once this runs as SYSTEM."""
        pressed = state["pressed"]       # shared with the unstick loop (frees a UIPI-stuck button)
        keys = state["keys"]             # keyboard keys held down (released if the link drops)
        wheel = {"x": 0.0, "y": 0.0}
        fail_logged = set()           # event types whose inject failure was already logged
        inp_desktop = {"name": None, "tag": "input"}   # this (input) thread's current input desktop

        def _release_before_desktop_switch(old, new):
            """_follow_input_desktop on_change hook: still attached to the OLD input desktop here.
            Release every held button/key so the desktop we leave keeps nothing stranded — a click
            whose down landed here and whose up would land on the NEW desktop (a Default<->Winlogon
            hop between md and mu) otherwise leaves the primary button logically DOWN, so the next
            click reads as right; a held modifier left down turns later letters into shortcuts. The
            presses landed here, so the releases must too. A drag cut by a secure-desktop switch
            can't continue coherently anyway, and a stranded-down button is strictly worse."""
            had = bool(pressed) or bool(keys)
            for b in list(pressed):
                try:
                    mouse.release(BUTTONS.get(b, Button.left))
                    _note_blocked_release(b)   # retry iff this release was UIPI-blocked
                except Exception:
                    pass
            pressed.clear()
            for kk in list(keys):
                try:
                    keyboard.release(kk)
                except Exception:
                    pass
            keys.clear()
            if old is not None and had:   # only when a real switch actually released something held
                _worker_log("[diag input desktop %r->%r: released held before switch]" % (old, new))

        try:
            while not state["stop"]:
                try:
                    t, body = _vc_recv_frame(isock)
                except Exception:
                    break
                if t is None:
                    break
                if t != _CAP_INPUT:
                    continue
                try:
                    ev = json.loads(body)
                except Exception:
                    continue
                if ev.get("t") == "release-all":
                    # The main lost the viewer (or ended the session) with keys/buttons still held
                    # and asked us to clear them. OUR input-link may still be UP (a viewer drop does
                    # not drop the main<->worker link), so the drop-release in `finally` would NOT
                    # fire — release on demand here, or a held modifier makes later letters act as
                    # shortcuts ("letters don't pass, just functions").
                    for b in list(pressed):
                        try:
                            mouse.release(BUTTONS.get(b, Button.left))
                            _note_blocked_release(b)
                        except Exception:
                            pass
                    pressed.clear()
                    for kk in list(keys):
                        try:
                            keyboard.release(kk)
                        except Exception:
                            pass
                    keys.clear()
                    _release_stuck()
                    continue
                # Attach THIS thread to the live input desktop so SendInput reaches the secure
                # desktop (Winlogon) when it is up — with FULL access so button events (not just
                # cursor moves) are injected. The on_change hook releases anything held on the OLD
                # desktop just before the switch so a down/up straddling a Default<->Winlogon hop
                # can't strand its primary button (next click then reads as right) or a modifier.
                if state["follow"]:
                    _follow_input_desktop(inp_desktop, _DESKTOP_ALL, _release_before_desktop_switch)
                try:
                    apply_event(ev, state["monitors"], None, None, pressed, False, wheel,
                                None, keys)
                    if ev.get("t") == "mu":
                        _note_blocked_release(ev.get("b", 0))   # retry only if our release was UIPI-blocked
                except Exception as e:
                    et = ev.get("t")
                    if et not in fail_logged:
                        fail_logged.add(et)
                        _worker_log("[diag cap-worker inject failed t=%s %r]" % (et, e))
        finally:
            for b in list(pressed):
                try:
                    mouse.release(BUTTONS.get(b, Button.left))
                    _note_blocked_release(b)   # link ended mid-press: retry iff that release was blocked
                except Exception:
                    pass
            pressed.clear()
            # Release any keyboard key the viewer was still holding when the link dropped.
            # Without this a modifier (Ctrl/Alt/Shift) held across a swap-cycle abort stays
            # DOWN on this desktop, so every later letter becomes Ctrl/Alt+<letter> — i.e.
            # letters "turn into actions" (save/select-all/...) until the key is cleared.
            for kk in list(keys):
                try:
                    keyboard.release(kk)
                except Exception:
                    pass
            keys.clear()
            _release_stuck()   # the link ended: retry any release that stayed stuck (won't touch the physical mouse)
            try:
                isock.close()
            except Exception:
                pass
            state["input_sock"] = None
            # SELF-HEAL: the input link dropped but this worker is still alive (not being retired) -> the
            # main will have fallen back to LOCAL (non-elevated) injection, which can't drive the secure
            # desktop ("click doesn't work in UAC"). Reconnect so input keeps reaching THIS worker. The
            # 0.5s wait lets a genuine retire (the parent's stop ctl / closed capport) set state["stop"]
            # first, so a worker being swapped OUT never steals the input link back from its replacement.
            if not state["stop"]:
                time.sleep(0.5)
                if not state["stop"] and state["input_sock"] is None:
                    _worker_log("[diag cap-worker input link self-heal reconnect pid=%s]" % os.getpid())
                    _connect_input(state.get("input_port_saved"))

    def _connect_input(ip):
        if state["input_sock"] is not None or state.get("input_connecting"):
            return
        if not ip:
            _worker_log("[diag cap-worker input NO PORT in start ctl pid=%s]" % os.getpid())
            return
        state["input_connecting"] = True
        state["input_port_saved"] = ip     # remembered so _input_reader can self-heal the link on a drop
        def _do():
            # RETRY (threaded, so ctl_reader isn't blocked): the loopback connect to the main's input
            # listener can transiently fail while the main re-arms across an elevation swap. The old
            # one-shot attempt gave up FOREVER on any miss -> a re-elevated worker never got its input
            # link -> the main forwarded to the dead old socket -> fell back to LOCAL (non-elevated)
            # injection -> "elevation input bugged after a couple of elevate/de-elevate cycles".
            last = None
            try:
                for _i in range(20):
                    if state["stop"] or state["input_sock"] is not None:
                        return
                    try:
                        isock = socket.create_connection(("127.0.0.1", int(ip)), timeout=3)
                        isock.settimeout(4.0)    # recv timeout. The main heartbeats this link ~every 1s, so a
                        #                          recv that sees NOTHING for 4s means the link is truly DEAD
                        #                          (half-open / aborted — which a main-side close() can't
                        #                          signal) -> the reader breaks -> self-heal reconnect. The
                        #                          heartbeat is why an idle user does NOT false-trip this.
                        isock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        state["input_sock"] = isock
                        threading.Thread(target=_input_reader, args=(isock,), daemon=True).start()
                        _worker_log("[diag cap-worker input connected port=%s pid=%s]" % (ip, os.getpid()))
                        return
                    except Exception as e:
                        last = e
                        time.sleep(0.5)
                _worker_log("[diag cap-worker input CONNECT FAILED port=%s pid=%s err=%r]"
                            % (ip, os.getpid(), last))
            finally:
                state["input_connecting"] = False
        threading.Thread(target=_do, daemon=True).start()

    def ctl_reader():
        while not state["stop"]:
            try:
                t, body = _vc_recv_frame(sock)
            except Exception:
                t = None
            if t is None:                 # encode child closed / died -> exit
                state["stop"] = True
                break
            if t != _CAP_CTL:
                continue
            try:
                msg = json.loads(body)
            except Exception:
                continue
            typ = msg.get("type")
            if typ == "start":
                mons = msg.get("monitors") or []
                state["monitors"] = mons
                state["fps"] = max(1, int(msg.get("fps", 20)))
                state["wanted"] = set(msg.get("wanted") or [m["i"] for m in mons])
                state["capturing"] = True
                _connect_input(msg.get("input_port"))
            elif typ == "wanted":
                state["wanted"] = set(msg.get("set") or [m["i"] for m in state["monitors"]])
            elif typ == "stop-capture":
                state["capturing"] = False
            elif typ == "minimize-fg":
                # De-elevate is about to drop us to a non-elevated worker: minimize the elevated FOREGROUND
                # window NOW (while we're still SYSTEM and can affect it), so the incoming USER worker is
                # not UIPI-trapped (a higher-integrity foreground window blocks ALL non-elevated input).
                try:
                    u = ctypes.windll.user32
                    u.GetForegroundWindow.restype = ctypes.c_void_p
                    # Attach THIS thread to the live input desktop first — GetForegroundWindow is
                    # desktop-relative, and this ctl thread is NOT on the user's desktop, so without this
                    # it returns NULL and nothing gets minimized.
                    try:
                        _follow_input_desktop({"name": None, "tag": "minimize"}, _DESKTOP_ALL)
                    except Exception:
                        pass
                    hwnd = u.GetForegroundWindow()
                    _worker_log("[diag cap-worker minimize-fg hwnd=%s pid=%s]" % (hwnd, os.getpid()))
                    if hwnd:
                        u.ShowWindow(ctypes.c_void_p(hwnd), 6)   # SW_MINIMIZE
                except Exception as e:
                    _worker_log("[diag cap-worker minimize-fg raised %r]" % (e,))
            elif typ == "stop":
                state["stop"] = True
                break
    threading.Thread(target=ctl_reader, daemon=True).start()

    def _unstick_loop():
        """Periodically free a mouse button left stuck DOWN by UIPI (a press injected just before an
        elevated window grabbed the foreground, whose release was then blocked -> clicks dead / left
        reads as right). `_release_stuck` only acts on a button the OS reports down that the viewer
        isn't holding, so it never injects a spurious up and never cuts a real drag."""
        unstick_desk = {"name": None, "tag": "unstick"}   # persist so SetThreadDesktop runs only on a change
        while not state["stop"]:
            time.sleep(0.5)
            try:
                if state.get("follow"):
                    _follow_input_desktop(unstick_desk, _DESKTOP_ALL)
                _release_stuck()
            except Exception:
                pass
    threading.Thread(target=_unstick_loop, daemon=True).start()

    IDLE_INTERVAL = 0.5          # unwanted monitors: ~2 fps (matches the encode session)
    MAX_SKIP_STATIC = 1.0       # force one frame through at least this often (static screen)
    last = {}                   # mi -> last grab time (fps pacing)
    last_raw = {}               # mi -> last shipped raw bytes (static-skip)
    last_sent = {}              # mi -> monotonic time we last shipped a frame
    kf_pending = set()          # monitors whose next shipped frame must be a keyframe (desktop switch)
    cap_desktop = {"name": None, "tag": "cap"}   # this (capture) thread's current input desktop

    while not state["stop"]:
        if not state["capturing"]:
            time.sleep(0.03)
            continue
        monitors = state["monitors"]
        fps = max(1, int(state["fps"]))
        full_interval = 1.0 / fps
        now = time.time()
        if state["follow"]:
            # Re-attach THIS thread to the live input desktop so the GDI grab captures the secure
            # desktop (Winlogon) when a UAC / Ctrl-Alt-Del / lock screen is up, else Default. When
            # it switches, force every monitor through next (last_raw cleared) so the viewer isn't
            # left on a stale static-skipped frame, and flag a keyframe so the new desktop decodes
            # crisply (a full scene change encoded as a P-frame can look blocky for a moment).
            prev = cap_desktop["name"]
            _follow_input_desktop(cap_desktop)
            if cap_desktop["name"] != prev:
                last_raw.clear()
                kf_pending = {m["i"] for m in monitors}
        for m in monitors:
            mi = m["i"]
            interval = full_interval if mi in state["wanted"] else IDLE_INTERVAL
            if (now - last.get(mi, 0.0)) < interval:
                continue
            last[mi] = now
            try:
                buf = _gdi_grab_rect(int(m["left"]), int(m["top"]),
                                     int(m["width"]), int(m["height"]))
            except Exception:
                buf = None
            if buf is None:
                continue
            if (last_raw.get(mi) == buf
                    and (time.monotonic() - last_sent.get(mi, 0.0)) < MAX_SKIP_STATIC):
                continue
            last_raw[mi] = buf
            last_sent[mi] = time.monotonic()
            kf = 1 if mi in kf_pending else 0
            kf_pending.discard(mi)
            header = struct.pack(">BIIB", mi & 0xFF, int(m["width"]), int(m["height"]), kf)
            try:
                with send_lock:
                    _vc_send_frame(sock, _CAP_FRAME, header + buf)
            except Exception:
                state["stop"] = True
                break
        sleep = max(0.003, (1.0 / max(1, int(state["fps"]))) - (time.time() - now))
        time.sleep(sleep)
    for s in (state.get("input_sock"), sock):
        try:
            if s:
                s.close()
        except Exception:
            pass


def run_video_child(port, raw=False, system=False):
    """Child-process entry point (started via `--video-child --vport N`). Connects back to
    the parent and IDLES until told to capture, so the parent can pre-spawn it at startup
    and a viewer session then begins instantly (no process-launch / import delay). Captures
    + VP8-encodes every monitor in ITS OWN process/GIL between 'start' and 'stop-capture';
    exits on 'stop' or when the parent's socket drops."""
    try:
        _set_dpi_awareness()      # same physical-pixel space as the parent (see its note)
    except Exception:
        pass
    # Keep the video stream smooth when the REMOTE machine is busy. Capture+encode run in
    # THIS process; at normal priority a heavy foreground task on the remote (e.g. a browser
    # spawning tabs, which Windows foreground-boosts) starves the encoder and the stream
    # hitches. Nudge this whole process to ABOVE_NORMAL so the encoder keeps a fair share
    # of CPU under load — enough to not be starved, not so high it makes the remote's own
    # apps sluggish. Input stays ahead regardless (it's on the main process's HIGHEST net
    # thread and needs very little CPU). Explicit signatures: GetCurrentProcess() returns
    # the pseudo-handle (HANDLE)-1, which ctypes would otherwise truncate on 64-bit.
    if sys.platform == "win32":
        try:
            _k = ctypes.windll.kernel32
            _k.GetCurrentProcess.restype = wintypes.HANDLE
            _k.GetCurrentProcess.argtypes = []
            _k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            _k.SetPriorityClass.restype = wintypes.BOOL
            _ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
            _k.SetPriorityClass(_k.GetCurrentProcess(), _ABOVE_NORMAL_PRIORITY_CLASS)
        except Exception:
            pass
    _boost_background_process()   # also opt out of EcoQoS power throttling (non-elevated/tray)
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=15)
        sock.settimeout(None)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        return

    # Handshake: the parent sends "hello" with the --video-codec preference and a probe
    # size; we pick the encoder HERE (in the child), so if a hardware encoder's native
    # driver crashes while opening/encoding the probe, only this child dies — the parent
    # detects that and falls back to in-process VP8, instead of the whole agent crashing.
    try:
        t, body = _vc_recv_frame(sock)
        hello = json.loads(body) if t == _VC_CTL else {}
        prefer = hello.get("prefer") or "auto"
        pw = int(hello.get("probe_w") or 1920)
        ph = int(hello.get("probe_h") or 1080)
        name = _vc_pick_encoder(prefer, pw, ph)
        _vc_send_frame(sock, _VC_CTL, json.dumps({"type": "codec", "encoder": name}).encode())
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        return

    state = {"stop": False, "capturing": False, "cfg": None,
             "wanted": set(), "kf": set(), "gen": 0, "bitrates": {},
             "raw": False, "capclient": None, "input_port": 0, "system": system,
             "elev_inflight": False, "report_mode": False}

    # Topology (b): spawn the cap-worker that GDI-grabs and ships RAW frames. If it fails to come
    # up, fall back to in-process mss capture so a viewer session still works (just not on the
    # secure desktop). The worker is kept across sessions, mirroring this pre-spawned child.
    if raw:
        try:
            cc = RawCaptureClient(system=system)
            if cc.spawn():
                state["raw"] = True
                state["capclient"] = cc
        except Exception:
            state["raw"] = False
        try:
            _click_log("[diag capture raw=%s worker=%s system=%s build=%s]"
                       % (raw, state["raw"], system, _AGENT_BUILD))
        except Exception:
            pass

    def _swap_capture(target_system, silent=False, minimize_fg=False):
        """On-demand elevation TOGGLE (runs off the ctl thread so control stays responsive). Swap the
        live cap-worker to/from SYSTEM: elevate (target_system True) raises ONE UAC via the install
        helper and reaches the secure desktop; de-elevate (False) spawns a plain USER worker (no UAC).
        Spawn the new worker FIRST and only retire the old one if it comes up (a cancelled UAC leaves
        the current worker), then bump the generation so the running session re-enters bound to the new
        client (re-arming input on the SAME port). Reports the resulting mode to the parent either way."""
        if state.get("elev_inflight") or bool(state.get("system")) == bool(target_system) or not state.get("raw"):
            return
        state["elev_inflight"] = True
        try:
            if not target_system:
                _click_log("[diag deelevate minimize_fg=%s system=%s]" % (minimize_fg, state.get("system")))
            if (not target_system) and minimize_fg and state.get("system") and state.get("capclient"):
                # De-elevate with an elevated window in front: minimize it via the CURRENT (still-SYSTEM)
                # worker, then wait a beat, so the incoming USER worker lands with a non-elevated window in
                # front and is not UIPI-trapped (non-elevated input is blocked while a higher-IL window is
                # foreground). Best-effort.
                _click_log("[diag deelevate: minimizing elevated foreground before swap]")
                try:
                    state["capclient"].minimize_foreground()
                    time.sleep(0.4)
                except Exception:
                    pass
            newcc = RawCaptureClient(system=target_system, silent=silent)
            if newcc.spawn():
                old = state.get("capclient")
                state["capclient"] = newcc
                state["system"] = bool(target_system)
                state["kf"] = {m["i"] for m in (state.get("cfg") or {}).get("monitors") or []}
                state["gen"] += 1          # end the current session; it re-enters with the new client
                if old:
                    try:
                        old.shutdown()
                    except Exception:
                        pass
                _click_log("[diag capture swap -> system=%s OK (no restart)]" % bool(target_system))
            else:
                _click_log("[diag capture swap -> system=%s FAILED (UAC cancelled?)]" % bool(target_system))
                if target_system:
                    # Elevation specifically failed (the SYSTEM cap-worker never connected back:
                    # UAC declined, blocked, or the worker couldn't come up). Tell the viewer.
                    state["elev_error"] = "SYSTEM cap-worker failed to start (UAC declined/blocked?)"
        except Exception as e:
            _click_log("[diag capture swap raised %r]" % (e,))
        finally:
            state["elev_inflight"] = False
            state["report_mode"] = True    # tell the viewer the resulting (or unchanged) mode either way

    def ctl_reader():
        while not state["stop"]:
            t, body = _vc_recv_frame(sock)
            if t is None:                 # parent closed / died -> exit
                state["stop"] = True
                break
            try:
                msg = json.loads(body)
            except Exception:
                continue
            typ = msg.get("type")
            if typ == "start":
                mons = msg.get("monitors") or []
                state["cfg"] = msg
                state["wanted"] = set(msg.get("wanted") or [m["i"] for m in mons])
                state["kf"] = {m["i"] for m in mons}   # keyframe every monitor on (re)start
                state["bitrates"] = {}                  # fresh session: back to the default
                state["input_port"] = int(msg.get("input_port") or 0)
                state["gen"] += 1
                state["capturing"] = True
                state["report_mode"] = True   # a (re)connecting viewer learns the current elevation mode
            elif typ == "stop-capture":
                state["capturing"] = False               # back to idle; process stays alive
                if state["capclient"]:
                    state["capclient"].stop_capture()
            elif typ == "keyframe":
                state["kf"].add(msg.get("mi"))
            elif typ == "wanted":
                mons = (state["cfg"] or {}).get("monitors") or []
                state["wanted"] = set(msg.get("set") or [m["i"] for m in mons])
                if state["capclient"]:
                    state["capclient"].set_wanted(state["wanted"])
            elif typ == "bitrate":
                mi, bps = msg.get("mi"), msg.get("bps")
                if mi is not None and bps:
                    state["bitrates"][mi] = int(bps)     # REMB: adapt this monitor's encoder
            elif typ == "elevate-capture":
                # Viewer-requested elevation (authorized locally): swap USER->SYSTEM cap-worker live.
                # `silent` (unattended PIN session) elevates via the persistent service with no UAC.
                if state.get("raw") and state.get("capclient"):
                    sil = bool(msg.get("silent"))
                    threading.Thread(target=lambda s=sil: _swap_capture(True, s), daemon=True).start()
                else:
                    # Elevation needs the raw cap-worker. If it never came up (RawCaptureClient.spawn()
                    # failed -> in-process fallback, raw=False), there is nothing to swap to SYSTEM.
                    # This path used to no-op SILENTLY -> the viewer hung on "Waiting for elevation..."
                    # and the Elevate button disabled. Log WHY, and report the (unchanged) mode so the
                    # viewer clears the pill + re-enables the button instead of hanging.
                    try:
                        _click_log("[diag elevate-capture IGNORED raw=%s capclient=%s system=%s build=%s]"
                                   % (state.get("raw"), state.get("capclient") is not None,
                                      state.get("system"), _AGENT_BUILD))
                    except Exception:
                        pass
                    state["elev_error"] = ("no raw capture (cap-worker didn't start): raw=%s capclient=%s"
                                           % (state.get("raw"), state.get("capclient") is not None))
                    state["report_mode"] = True
            elif typ == "deelevate-capture":
                # Viewer dropped elevation: swap SYSTEM->USER cap-worker live (no UAC). minimize_fg -> the
                # still-SYSTEM worker minimizes the elevated foreground window first (avoid the UIPI trap).
                if state.get("raw") and state.get("capclient"):
                    mf = bool(msg.get("minimize_fg"))
                    threading.Thread(target=lambda m=mf: _swap_capture(False, minimize_fg=m), daemon=True).start()
            elif typ == "stop":
                state["stop"] = True
                break
    threading.Thread(target=ctl_reader, daemon=True).start()

    while not state["stop"]:
        if not state["capturing"]:
            time.sleep(0.03)                 # idle: cheap wait for the next 'start'
            continue
        # T3c respawn-on-death: the cap-worker is spawned once and reused across sessions. If it
        # died (crash / killed / a mid-session stall that ended the session), bring up a fresh one
        # before this session captures. If the respawn fails, fall back to in-process mss so the
        # session still streams (just not the secure desktop) instead of freezing.
        if state["raw"] and state["capclient"] is not None and not state["capclient"].alive():
            try:
                state["capclient"].shutdown()
            except Exception:
                pass
            state["capclient"] = None
            try:
                newcc = RawCaptureClient(system=state.get("system", False))
                if newcc.spawn():
                    state["capclient"] = newcc
                    _click_log("[diag cap-worker respawned system=%s]" % state.get("system", False))
                else:
                    state["raw"] = False
                    _click_log("[diag cap-worker respawn failed -> mss fallback]")
            except Exception:
                state["raw"] = False
        try:
            _vc_capture_session(sock, state)
        except Exception:
            state["capturing"] = False       # never let one session's error kill the child
    if state["capclient"]:
        try:
            state["capclient"].shutdown()
        except Exception:
            pass
    try:
        sock.close()
    except Exception:
        pass


def _compute_window_rects(our_pid):
    """Return (block_rects, agent_foreground) for the agent's own windows, in PHYSICAL
    screen pixels. MUST run on a per-monitor-DPI-aware thread — the NET thread is (mss makes
    the process per-monitor), which is exactly why this lives here and not on the Tk GUI
    thread: toggling the GUI thread's DPI context every tick made the window's caption
    buttons flicker on a scaled display. The net thread doesn't own the window, so its
    GetWindowRect/WindowFromPoint queries never repaint it.

    Finds our visible top-level windows by owning process (robust to Tk's hidden wrapper
    window) and marks the region where one of them is actually the TOP window by sampling
    WindowFromPoint on a grid — the SAME test the click filter uses, so the viewer's
    blocked-cursor region matches exactly where clicks are refused."""
    rects = []
    foreground = False
    try:
        u = ctypes.windll.user32
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.WindowFromPoint.argtypes = [wintypes.POINT]
        u.WindowFromPoint.restype = ctypes.c_void_p

        our_windows = []

        def _enum_cb(h, lp):
            try:
                if not u.IsWindowVisible(h):
                    return True
                pid = wintypes.DWORD()
                u.GetWindowThreadProcessId(h, ctypes.byref(pid))
                if pid.value != our_pid:
                    return True
                r = wintypes.RECT()
                if not u.GetWindowRect(h, ctypes.byref(r)):
                    return True
                if (r.right - r.left) < 8 or (r.bottom - r.top) < 8:
                    return True  # skip tiny/hidden helper windows
                our_windows.append((r.left, r.top, r.right, r.bottom))
            except Exception:
                pass
            return True
        _EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        u.EnumWindows(_EnumProc(_enum_cb), 0)

        def _sampled_visible(full):
            fl, ft, fr, fb = full
            STEP = 16

            def _row_spans(y):
                spans = []
                start = None
                x = fl
                while x < fr:
                    on = False
                    try:
                        h = u.WindowFromPoint(wintypes.POINT(int(x), int(y)))
                        if h:
                            pid = wintypes.DWORD()
                            u.GetWindowThreadProcessId(h, ctypes.byref(pid))
                            on = (pid.value == our_pid)
                    except Exception:
                        on = False
                    if on and start is None:
                        start = x
                    elif not on and start is not None:
                        spans.append((start, x))
                        start = None
                    x += STEP
                if start is not None:
                    spans.append((start, fr))
                return spans

            out = []
            prev = None
            top = ft
            y = ft
            while y < fb:
                s = _row_spans(y)
                if s != prev:
                    if prev:
                        for (x0, x1) in prev:
                            out.append((x0, top, x1, y))
                    prev = s
                    top = y
                y += STEP
            if prev:
                for (x0, x1) in prev:
                    out.append((x0, top, x1, fb))
            return out

        for full in our_windows:
            rects.extend(_sampled_visible(full))

        fg = u.GetForegroundWindow()
        fpid = wintypes.DWORD()
        u.GetWindowThreadProcessId(fg, ctypes.byref(fpid))
        foreground = (fpid.value == our_pid)
    except Exception:
        pass
    return tuple(rects), foreground


def _elevated_foreground_rect():
    """If the FOREGROUND window belongs to a higher-integrity (elevated) process than us — so our
    non-elevated SendInput can't drive it — return its screen rect (left, top, right, bottom in physical
    px) so the viewer can show a forbidden cursor over JUST that window (not the whole screen). Else None.
    Heuristic: OpenProcess(QUERY_INFORMATION|VM_READ) is denied for a higher-integrity process, so a
    failure means elevated. Best-effort; any error or our own/nil window -> None."""
    try:
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        u.GetForegroundWindow.restype = ctypes.c_void_p
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        if not pid.value or pid.value == os.getpid():
            return None
        k.OpenProcess.restype = ctypes.c_void_p
        h = k.OpenProcess(0x0410, False, pid.value)   # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
        if h:
            k.CloseHandle(ctypes.c_void_p(h))
            return None                                # readable -> same/lower integrity -> not blocked
        r = wintypes.RECT()                            # access denied -> elevated foreground window
        if not u.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r)):
            return None
        return (r.left, r.top, r.right, r.bottom)
    except Exception:
        return None


def _compute_blockrects(client):
    """The agent's own windows, each expressed per-monitor in that monitor's local
    pixel space (the same space the viewer's canvas uses), so the viewer can show a
    'blocked' cursor over them. _window_rects are absolute physical screen coords."""
    wins = getattr(client.app, "_window_rects", None) or ()
    out = []
    for mon in client.monitors:
        ml, mt = mon["left"], mon["top"]
        mr, mb = ml + mon["width"], mt + mon["height"]
        for (l, t, r, b) in wins:
            il, it, ir, ib = max(l, ml), max(t, mt), min(r, mr), min(b, mb)
            if ir > il and ib > it:
                out.append({"m": mon["i"], "x": il - ml, "y": it - mt,
                            "w": ir - il, "h": ib - it})
    return out


async def _maybe_send_blockrects(ws, client):
    """Send the agent's window rects to the viewer (forbidden-cursor hint) — and, when NOT elevated and
    an elevated window is in the foreground, that window's rect too, so ONLY it shows the forbidden
    cursor (our non-elevated SendInput can't drive it) while clicks everywhere else stay allowed. Sent
    only when the set changes. (Previously this set a GLOBAL inputBlocked flag, which forbade the WHOLE
    screen whenever any elevated window was foreground -> after de-elevate you couldn't click anything.)"""
    rects = _compute_blockrects(client)
    # While NOT capture-elevated and an elevated (higher-IL) window holds the foreground, Windows UIPI
    # drops ALL our injected input (not just over that window), and a non-elevated agent cannot minimize
    # it. So show a whole-screen forbidden cursor (honest) — the viewer re-elevates to regain control.
    blocked = (not getattr(client, "_capture_elevated", False)) and (_elevated_foreground_rect() is not None)
    key = json.dumps([rects, blocked], sort_keys=True)
    if key != client._last_blockrects:
        client._last_blockrects = key
        await ws.send(json.dumps({"type": "blockrects", "rects": rects, "inputBlocked": blocked}))


async def blockrects_loop(ws, client):
    """On the NET thread, refresh the agent's own-window rects (physical pixels; drives the
    click/key filter AND the viewer's blocked-cursor hint) and push them to the viewer when
    they change, for as long as a session is live. Computing here — not on the Tk GUI thread
    — is deliberate: it keeps the rects in the net thread's per-monitor DPI space (so they
    line up with the capture/stream on a scaled display) and avoids the GUI-thread DPI-context
    toggling that made the window's caption buttons flicker."""
    try:
        # One-time, idempotent: ensure THIS thread is per-monitor DPI-aware (mss already made
        # the process per-monitor; this is a safety net, and never touches the window's thread).
        try:
            ctypes.windll.user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
            ctypes.windll.user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass
        our_pid = os.getpid()
        while client.streaming:
            try:
                rects, fg = _compute_window_rects(our_pid)
                client.app._window_rects = rects
                client.app._agent_foreground = fg
                await _maybe_send_blockrects(ws, client)
            except asyncio.CancelledError:
                break
            except Exception:
                break
            await asyncio.sleep(0.12)
    except asyncio.CancelledError:
        pass


def _force_close_ice_sockets(pc):
    """Close a peer connection's underlying UDP sockets directly, reaching into aiortc's
    internals (best-effort). On a whole-network drop, aiortc's pc.close() can block the
    event loop for a long time waiting on sockets that are open but unreachable; dropping
    the sockets first makes close() return promptly so our net thread keeps detecting the
    drop and reconnecting. Private attribute access is guarded — if aiortc changes, this
    silently does nothing and we fall back to the bounded close()."""
    try:
        ice_transports = getattr(pc, "_RTCPeerConnection__iceTransports", None) or []
        for ice in ice_transports:
            conn = getattr(ice, "_connection", None)
            for proto in list(getattr(conn, "_protocols", []) or []):
                tr = getattr(proto, "transport", None) or getattr(proto, "_transport", None)
                if tr is not None:
                    try:
                        tr.close()
                    except Exception:
                        pass
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Networking helpers
# --------------------------------------------------------------------------- #

def normalize_server(server):
    server = server.strip().rstrip("/")
    if server.startswith("http://"):
        return server, "ws://" + server[len("http://"):]
    if server.startswith("https://"):
        return server, "wss://" + server[len("https://"):]
    return "https://" + server, "wss://" + server


def request_session(http_base, ctx):
    req = urllib.request.Request(
        f"{http_base}/api/new-session",
        data=b"",
        method="POST",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))["code"]


def claim_session(http_base, ctx, code, secret):
    """Reclaim a SPECIFIC stable code (auto-accept) by presenting its secret. Returns
    the code on success, or None if the server refused it (409 — taken by another
    session with a different secret) or was unreachable. On None the caller falls
    back to a fresh random code, so a lost claim degrades to a new code, never a crash."""
    body = json.dumps({"code": code, "secret": secret}).encode("utf-8")
    req = urllib.request.Request(
        f"{http_base}/api/claim-session",
        data=body,
        method="POST",
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            return json.loads(resp.read().decode("utf-8")).get("code")
    except Exception:
        return None


STUN_FALLBACK = [{"urls": ["stun:stun.cloudflare.com:3478"]}]


def request_ice_servers(http_base, ctx, code):
    """Fetch ICE servers (STUN + minted TURN when configured) from the Worker.
    Falls back to STUN-only so a peer connection can still be attempted."""
    try:
        req = urllib.request.Request(
            f"{http_base}/api/ice-servers?code={code}",
            method="GET",
            headers={"User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        servers = data.get("iceServers")
        if isinstance(servers, list) and servers:
            return servers
    except Exception:
        pass
    return STUN_FALLBACK


# --------------------------------------------------------------------------- #
# Network client (runs its own asyncio loop on a background thread)
# --------------------------------------------------------------------------- #

def _clipboard_seq():
    """The Windows clipboard sequence number (bumps on every clipboard change), or None.
    Used to detect changes cheaply and to echo-guard our own writes (text and images)."""
    try:
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())
    except Exception:
        return None


def _encode_png(img):
    """PIL image -> PNG bytes (RGBA/RGB preserved)."""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _set_clipboard_image(img):
    """Put a PIL image on the Windows clipboard as CF_DIB (no pywin32 needed). Handles are
    64-bit, so every alloc/lock call sets restype/argtypes to avoid pointer truncation."""
    bmp = io.BytesIO()
    img.convert("RGB").save(bmp, format="BMP")
    data = bmp.getvalue()[14:]  # DIB = BMP minus the 14-byte BITMAPFILEHEADER
    k = ctypes.windll.kernel32
    u = ctypes.windll.user32
    k.GlobalAlloc.restype = ctypes.c_void_p
    k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalLock.argtypes = [ctypes.c_void_p]
    k.GlobalUnlock.argtypes = [ctypes.c_void_p]
    k.GlobalFree.argtypes = [ctypes.c_void_p]
    u.SetClipboardData.restype = ctypes.c_void_p
    u.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    u.OpenClipboard.argtypes = [ctypes.c_void_p]
    GMEM_MOVEABLE = 0x0002
    CF_DIB = 8
    h = k.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h:
        return False
    p = k.GlobalLock(h)
    if not p:
        k.GlobalFree(h)
        return False
    ctypes.memmove(p, data, len(data))
    k.GlobalUnlock(h)
    if not u.OpenClipboard(None):
        k.GlobalFree(h)
        return False
    try:
        u.EmptyClipboard()
        if not u.SetClipboardData(CF_DIB, h):
            k.GlobalFree(h)  # ownership stays with us on failure
            return False
        return True  # on success the system owns the handle; don't free it
    finally:
        u.CloseClipboard()


def _set_clipboard_files(paths):
    """Put a list of FILE paths on the Windows clipboard as CF_HDROP (so the user can Ctrl+V them into
    Explorer), no pywin32. CF_HDROP = a DROPFILES header + a double-NUL-terminated WIDE path list. Mirrors
    _set_clipboard_image's alloc/SetClipboardData ownership handling."""
    paths = [p for p in (paths or []) if isinstance(p, str) and p]
    if not paths:
        return False
    files_b = ("".join(p + "\0" for p in paths) + "\0").encode("utf-16-le")
    # DROPFILES: pFiles(DWORD)=header size (offset to the list), pt(LONG,LONG)=0,0, fNC(BOOL)=0, fWide=1.
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    blob = header + files_b
    k = ctypes.windll.kernel32
    u = ctypes.windll.user32
    k.GlobalAlloc.restype = ctypes.c_void_p
    k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalLock.argtypes = [ctypes.c_void_p]
    k.GlobalUnlock.argtypes = [ctypes.c_void_p]
    k.GlobalFree.argtypes = [ctypes.c_void_p]
    u.SetClipboardData.restype = ctypes.c_void_p
    u.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    u.OpenClipboard.argtypes = [ctypes.c_void_p]
    GMEM_MOVEABLE = 0x0002
    CF_HDROP = 15
    h = k.GlobalAlloc(GMEM_MOVEABLE, len(blob))
    if not h:
        return False
    p = k.GlobalLock(h)
    if not p:
        k.GlobalFree(h)
        return False
    ctypes.memmove(p, blob, len(blob))
    k.GlobalUnlock(h)
    if not u.OpenClipboard(None):
        k.GlobalFree(h)
        return False
    try:
        u.EmptyClipboard()
        if not u.SetClipboardData(CF_HDROP, h):
            k.GlobalFree(h)  # ownership stays with us on failure
            return False
        return True          # on success the system owns the handle
    finally:
        u.CloseClipboard()


def received_files_dir():
    """Where incoming files land: ~/Downloads/AudiobusRemote (created on demand)."""
    base = os.path.join(os.path.expanduser("~"), "Downloads", "AudiobusRemote")
    os.makedirs(base, exist_ok=True)
    return base


def _desktop_dir():
    """The user's Desktop folder, honoring a redirected (e.g. OneDrive) Desktop via the registry; falls back
    to ~/Desktop. None if neither exists."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders") as k:
            p = winreg.QueryValueEx(k, "Desktop")[0]
        if p and os.path.isdir(p):
            return p
    except Exception:
        pass
    p = os.path.join(os.path.expanduser("~"), "Desktop")
    return p if os.path.isdir(p) else None


def foreground_drop_target():
    """Where a file dropped on the viewer should go on THIS machine, as (kind, path):
       ("desktop", desktop_path)  the desktop is foreground — paste it there so the icon lands at the
                                  last-press point, exactly like Ctrl+V (the caller stages + injects a paste);
       ("folder",  folder_path)   an Explorer folder is foreground — write straight into it;
       (None, None)               otherwise — the caller falls back to the Downloads inbox.
    The desktop is matched by window class first because Shell.Application.Windows() does NOT enumerate it; an
    open folder is then matched via Shell.Application COM through a short PowerShell query (no pywin32/comtypes
    in the build). Paths are validated as real directories. The main agent runs non-elevated, so this sees the
    user's Explorer windows (an elevated process could not)."""
    if sys.platform != "win32":
        return (None, None)
    try:
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        fg = user32.GetForegroundWindow()
        if not fg:
            return (None, None)
        # Desktop focused (icons or empty desktop) -> the Desktop. Progman/WorkerW host the desktop;
        # Shell.Application.Windows() never lists it, so match the class before the folder-window query.
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(ctypes.c_void_p(fg), cls, 256)
        if cls.value in ("Progman", "WorkerW"):
            d = _desktop_dir()
            if d:
                return ("desktop", d)
        ps = (
            "$fg=[int64]%d;"
            "$sh=New-Object -ComObject Shell.Application;"
            "foreach($w in $sh.Windows()){try{"
            "if([int64]$w.HWND -eq $fg){$p=$w.Document.Folder.Self.Path;"
            "if($p){[Console]::Out.Write($p);break}}}catch{}}"
        ) % int(fg)
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Sta", "-Command", ps],
            capture_output=True, text=True, timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
        if out and os.path.isdir(out):
            return ("folder", out)
    except Exception:
        pass
    return (None, None)


def _desktop_listview():
    """HWND of the desktop's icon list (SysListView32), or None. It lives under Progman →
    SHELLDLL_DefView, or under a WorkerW when a wallpaper host is present."""
    u = ctypes.windll.user32
    u.FindWindowW.restype = wintypes.HWND
    u.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    u.FindWindowExW.restype = wintypes.HWND
    u.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    progman = u.FindWindowW("Progman", None)
    defview = u.FindWindowExW(progman, None, "SHELLDLL_DefView", None) if progman else None
    if not defview:
        worker = None
        while True:
            worker = u.FindWindowExW(None, worker, "WorkerW", None)
            if not worker:
                break
            dv = u.FindWindowExW(worker, None, "SHELLDLL_DefView", None)
            if dv:
                defview = dv
                break
    if not defview:
        return None
    return u.FindWindowExW(defview, None, "SysListView32", None) or None


class _LVFINDINFOW(ctypes.Structure):
    _fields_ = [("flags", wintypes.UINT), ("psz", ctypes.c_void_p),
                ("lParam", ctypes.c_void_p), ("pt", wintypes.POINT), ("vkDirection", wintypes.UINT)]


def set_desktop_icon_pos(name, abs_x, abs_y, retries=25, delay=0.08):
    """Move the desktop icon for file `name` to ABSOLUTE screen point (abs_x, abs_y). Finds the item in the
    desktop SysListView32 by name and sends LVM_SETITEMPOSITION. Cross-process: the search string + LVFINDINFOW
    live in explorer's address space (VirtualAllocEx/WriteProcessMemory). Retries because the shell adds the
    icon asynchronously after the file is written. No-op (returns False) if auto-arrange ignores the position
    or anything fails — the file still landed. Pure ctypes (no pywin32)."""
    if sys.platform != "win32":
        return False
    LVM_FIRST = 0x1000
    LVM_SETITEMPOSITION = LVM_FIRST + 15
    LVM_FINDITEMW = LVM_FIRST + 83
    LVFI_STRING = 0x0002
    try:
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        lv = _desktop_listview()
        if not lv:
            return False
        rect = wintypes.RECT()
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowRect(lv, ctypes.byref(rect))
        cx = max(-32768, min(32767, int(abs_x) - rect.left))   # listview CLIENT coords (16-bit packed below)
        cy = max(-32768, min(32767, int(abs_y) - rect.top))
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId(lv, ctypes.byref(pid))
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        h = k.OpenProcess(0x0008 | 0x0010 | 0x0020, False, pid)  # VM_OPERATION|VM_READ|VM_WRITE
        if not h:
            return False
        k.VirtualAllocEx.restype = ctypes.c_void_p
        k.VirtualAllocEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t,
                                     wintypes.DWORD, wintypes.DWORD]
        k.VirtualFreeEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
        k.WriteProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        # SendMessageTimeoutW (not SendMessageW): a plain cross-process SendMessage has NO timeout — if the
        # desktop/explorer is busy it blocks the caller forever. ABORTIFHUNG + an 800ms cap guarantees each
        # call returns, so this can never wedge its (daemon) thread.
        SMTO_ABORTIFHUNG = 0x0002
        u.SendMessageTimeoutW.restype = ctypes.c_ssize_t
        u.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_ssize_t, ctypes.c_ssize_t,
                                          wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]

        def _send(msg, wp, lp):
            res = ctypes.c_size_t(0)
            ok = u.SendMessageTimeoutW(lv, msg, wp, lp, SMTO_ABORTIFHUNG, 800, ctypes.byref(res))
            return ctypes.c_ssize_t(res.value).value if ok else None

        wname = ctypes.create_unicode_buffer(str(name))
        r_str = r_fi = None
        try:
            r_str = k.VirtualAllocEx(h, None, ctypes.sizeof(wname), 0x3000, 0x04)
            if not r_str:
                return False
            k.WriteProcessMemory(h, r_str, ctypes.addressof(wname), ctypes.sizeof(wname), None)
            fi = _LVFINDINFOW()
            fi.flags = LVFI_STRING
            fi.psz = r_str
            r_fi = k.VirtualAllocEx(h, None, ctypes.sizeof(fi), 0x3000, 0x04)
            if not r_fi:
                return False
            k.WriteProcessMemory(h, r_fi, ctypes.addressof(fi), ctypes.sizeof(fi), None)
            idx = -1
            for _ in range(max(1, int(retries))):
                r = _send(LVM_FINDITEMW, -1, r_fi)
                if r is not None and r != -1:
                    idx = r
                    break
                time.sleep(delay)
            if idx == -1:
                return False
            lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
            _send(LVM_SETITEMPOSITION, idx, lparam)
            return True
        finally:
            if r_str:
                k.VirtualFreeEx(h, r_str, 0, 0x8000)
            if r_fi:
                k.VirtualFreeEx(h, r_fi, 0, 0x8000)
            k.CloseHandle(h)
    except Exception:
        return False


def clip_files_dir(gid):
    """Temp dir holding files the viewer pasted (Ctrl+V) to put on OUR clipboard. Lives under %TEMP% so
    it isn't mixed into Downloads; the paths must persist until the local user pastes them into Explorer."""
    import tempfile
    base = os.path.join(tempfile.gettempdir(), "AudiobusRemoteClip", safe_filename(gid) or "clip")
    os.makedirs(base, exist_ok=True)
    return base


def safe_filename(name):
    """Reduce a viewer-supplied name to a bare, safe basename (no path traversal)."""
    name = os.path.basename(str(name or "").replace("\\", "/"))
    name = "".join(c for c in name if c not in '<>:"/\\|?*' and ord(c) >= 32)
    name = name.strip().strip(".")
    return name[:200] or "file"


def dedupe_path(directory, name):
    """A non-colliding full path in directory for name (adds ' (1)', ' (2)', ...)."""
    path = os.path.join(directory, name)
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(name)
    i = 1
    while True:
        cand = os.path.join(directory, f"{stem} ({i}){ext}")
        if not os.path.exists(cand):
            return cand
        i += 1


class NetClient:
    def __init__(self, app, args):
        self.app = app
        self.args = args
        self.ssl_ctx = build_ssl_context()
        self.loop = None
        self.stop_event = None
        self.ws = None
        self.streaming = False
        self.pc = None              # RTCPeerConnection carrying the video tracks
        self.capture = None         # CaptureManager (in-process fallback: grab -> slots)
        self.vchild = None          # VideoChild (preferred: capture+encode in a child proc)
        self._using_vchild = False  # this session streams via the child (else the fallback)
        self._video_child_ok = False  # the child pre-spawned ok (persists across sessions)
        self._prespawn_task = None  # background task that pre-spawns the idle child
        self.blockrects_task = None # keeps the viewer's blocked-cursor regions fresh
        self.monitors = []          # list of {"i","left","top","width","height"}
        self.primary = None         # convenience handle to monitors[0]
        self.wanted = []            # 0-based indices the viewer wants streamed
        self.code = None
        self._http_base = None      # https base, for the ICE-servers request
        self._last_pong = 0.0       # time.time() of the last heartbeat "pong"
        self._viewer_approved = False  # the owner approved the currently-held viewer
        self._approved_vid = None   # the server's id for the viewer socket the owner
        #                             approved; a resumed re-serve is auto-admitted only
        #                             if its vid matches, so a different code-holder who
        #                             took over the slot can't inherit the approval
        self._approved_vtok = None  # the VIEWER's own stable resume token (minted by the
        #                             viewer's browser, carried in every (re)connect). The
        #                             vid identifies a socket and changes when the viewer
        #                             reconnects; the vtok identifies the approved viewer
        #                             ACROSS reconnects, so the same approved browser can
        #                             resume a dropped session WITHOUT re-prompting, while a
        #                             different code-holder (a different, unguessable vtok)
        #                             still earns consent. Kept across a transient peer-left
        #                             (the drop may be recovering); cleared on an explicit
        #                             local end so a later join re-consents.
        self._ended = False         # owner ended the session locally; a held viewer the
        #                             server re-serves on reconnect must be dismissed,
        #                             not resumed (survives a dead-socket send failure)
        self._link_down = False     # our link to the server is currently interrupted,
        #                             so a pending approval is for a connection that's gone
        self._left_reported = False # viewer-gone reported once per session (dedup)
        # Serialize _on_viewer: each viewer-joined spawns a task, and two can arrive
        # close together (a flapping viewer the server replaces twice). The lock (created
        # on the net-thread loop in _run) keeps their teardown + re-serve from
        # interleaving and corrupting pc/capture/streaming; the generation counter lets a
        # newer join supersede an older one still queued.
        self._viewer_lock = None
        self._viewer_gen = 0
        self._blocked_btns = set()  # buttons whose press was suppressed over our window
        self._pressed_btns = set()  # buttons we actually injected a press for (to release)
        self._pressed_keys = set()  # keyboard keys injected-down (local path) to release on end/drop
        self._last_blockrects = None  # last blockrects JSON sent to the viewer (dedup)
        # True between "we ended the session locally" and the resulting peer-left,
        # so the status reads "you closed the connection" rather than blaming the
        # viewer for a disconnect we initiated.
        self.ended_locally = False
        # File transfer. Incoming (viewer->host): id -> {"f","path","name","size","got"}.
        # Outgoing (host->viewer): id -> {"acked": int, "event": asyncio.Event, "cancel": bool}.
        self._recv_files = {}
        self._send_files = {}
        self._clip_img_rx = None  # in-flight incoming clipboard image: {"id","buf"}
        self._clip_img_lock = None  # serializes outgoing clipboard-image sends (net loop)
        self._clip_files = []       # local clipboard's current FILE paths (Explorer Ctrl+C), for clip-files-get
        self._last_clip_files_key = None  # dedup the clip-files manifest we advertise
        self._clip_paste = {}       # gid -> [received temp paths] for a viewer Ctrl+V (clip-paste group)
        self._drop_paste = {}       # gid -> [staged temp paths] for a drag-drop batch (placed on drop-end)
        self._print_watch_started = False  # the redirected-printer spool watcher (remote->local printing)
        self._printer_on = False           # redirected printer currently installed (toggle state)
        # Auto-accept PIN gating (see _challenge_pin). A challenge runs inside _serve_viewer
        # while it holds the viewer lock, so a single queue/event/counter set is enough.
        self._pin_queue = None       # asyncio.Queue of a viewer's PIN answers during a
        #                              challenge; None when no challenge is in progress
        self._pin_cancel = None      # asyncio.Event: abort the active challenge (the viewer
        #                              left, or a newer viewer-joined superseded it)
        self._pin_superseded = False # the last challenge ended by cancel, not a real deny
        #                              (so _serve_viewer skips the spurious 'denied' send)
        self._pin_fails = 0          # cumulative wrong PINs in the current lockout window
        self._pin_backoff = 0        # repeat-lockout count -> exponential cooldown
        self._pin_lock_until = 0.0   # loop.time() until which challenges are refused
        # Mouse-wheel accumulation: sum many small per-event deltas into whole scroll
        # steps (see _accumulate_wheel) instead of flooring each event to a full click.
        self._wheel_accum = {"x": 0.0, "y": 0.0}
        # WebRTC media self-heal (see _renegotiate_media): rebuild a failed peer
        # connection with fresh ICE/TURN credentials rather than ending the session.
        self._media_gen = 0          # bumps per rebuild so a stale pc's handler bails out
        self._reneg_attempts = 0     # consecutive rebuilds without reaching "connected"
        self._input_dc = None        # WebRTC data channel carrying viewer input (low latency)
        # Topology (b) input link: when --raw-capture is on, injection moves to the cap-worker so it
        # reaches the secure desktop (T3). Main LISTENS here and the worker connects back; main keeps
        # the agent-window filter and forwards only ALLOWED events over this socket (direct, NOT via
        # the CPU-busy encode child, to protect input latency).
        self._input_lsock = None     # listener
        self._input_wsock = None     # the worker's accepted input connection (None => inject local)
        self._input_port = 0         # port the worker connects to (passed down via begin/cap-start)
        self._input_lock = threading.Lock()

    def start(self):
        if getattr(self.args, "raw_capture", False):
            self._setup_input_worker_link()
        threading.Thread(target=self._thread_main, daemon=True).start()

    def _setup_input_worker_link(self):
        """Bind a loopback listener for the cap-worker's input connection and accept it in the
        background. Stable for the agent's lifetime; the port is handed to the worker via the
        video 'start' ctl. On failure, _input_port stays 0 and injection stays local."""
        try:
            ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            ls.bind(("127.0.0.1", 0))
            ls.listen(16)   # backlog > 1: rapid elevate/de-elevate cycles can queue worker connects
            self._input_lsock = ls
            self._input_port = ls.getsockname()[1]
            threading.Thread(target=self._input_accept_loop, daemon=True).start()
            threading.Thread(target=self._input_heartbeat_loop, daemon=True).start()
        except Exception:
            self._input_port = 0

    def _input_heartbeat_loop(self):
        """Send a tiny no-op 'ping' over the worker input link ~every 1s. The worker's recv has a 4s
        timeout, so this keeps a LIVE link from false-tripping it on user idle, while a DEAD link
        (half-open / aborted, which a main-side close() can't signal) stops the heartbeat -> the worker
        times out and self-heals. A failed ping also drops+closes the link here (same path as a real
        event). 'ping' is an unknown event type the worker's apply_event ignores (no injection)."""
        while True:
            time.sleep(1.0)
            if self._input_wsock is not None:
                try:
                    self._send_to_input_worker({"t": "ping"})
                except Exception:
                    pass

    def _input_accept_loop(self):
        while True:
            try:
                conn, _ = self._input_lsock.accept()
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                time.sleep(0.5)
                continue
            with self._input_lock:
                old, self._input_wsock = self._input_wsock, conn
                self._fwd_fail_diag = False      # a fresh worker (e.g. after an elevation swap): log its next drop
            _click_log("[diag input worker link accepted (swap re-armed input)]")
            if old:
                try:
                    old.close()
                except Exception:
                    pass

    def _send_to_input_worker(self, ev):
        """apply_event sink: forward one ALREADY-FILTERED event to the cap-worker. On a dead link,
        drop the worker socket so _apply_input falls back to local injection next event."""
        s = self._input_wsock
        if not s:
            return
        try:
            with self._input_lock:
                _vc_send_frame(s, _CAP_INPUT, json.dumps(ev).encode())
        except Exception as e:
            if not getattr(self, "_fwd_fail_diag", False):
                self._fwd_fail_diag = True
                _click_log("[cap-worker input link dropped: %r]" % (e,))
            # Only drop the link if it's STILL the socket we failed on. During an elevation swap the
            # accept loop may have already installed the NEW worker's socket; nulling it here would
            # clobber it -> stuck on local injection -> clicks die on elevate and never recover on
            # de-elevate. Compare-and-clear under the same lock the accept loop uses.
            with self._input_lock:
                if self._input_wsock is s:
                    self._input_wsock = None
            # CLOSE our end so the WORKER's blocked recv unblocks (RST/EOF) and its _input_reader
            # self-heals + reconnects. Without this, a main-side send abort (e.g. 10053) half-drops the
            # link: the main falls back to LOCAL injection but the worker never notices, so input stays
            # DEAD forever (secure desktop uninjectable) instead of recovering on the next reconnect.
            try:
                s.close()
            except Exception:
                pass

    def request_stop(self):
        if self.loop and self.stop_event and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(self.stop_event.set)
            except Exception:
                pass

    def end_session(self):
        """End the current viewer session but keep the agent connected and the
        program running, ready for a new connection."""
        if self.loop and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(self._end_session())
                )
            except Exception:
                pass

    async def _end_session(self):
        # Mark this as a local stop so the peer-left that follows (the viewer
        # closing in response to "session-ended") is reported as us closing the
        # connection, not the viewer leaving.
        self.ended_locally = True
        self._ended = True             # authoritative across a reconnect (see _on_viewer):
        #                                even if the send below fails on a dead socket, a
        #                                held viewer re-served later must NOT be resumed
        self._viewer_approved = False  # session ended by us; a new viewer must consent
        await self._stop_stream()
        if self.ws:
            try:
                # Tell the viewer promptly so it drops out of the session; it then
                # closes, which frees the single-session slot for a new viewer.
                await self.ws.send(json.dumps({"type": "session-ended"}))
            except Exception:
                pass

    def send_clip(self, text):
        """Push the host clipboard to the viewer (called from the GUI thread when the
        local clipboard changes). Hops to the net-thread loop to do the actual send."""
        if self.loop and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(self._send_clip(text))
                )
            except Exception:
                pass

    async def _send_clip(self, text):
        if self.ws and self.streaming:
            try:
                await self.ws.send(json.dumps({"type": "clip", "text": text}))
            except Exception:
                pass

    def send_clip_image(self, png_bytes):
        """Push a host clipboard image to the viewer (called from the GUI thread)."""
        if self.loop and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(self._send_clip_image(png_bytes)))
            except Exception:
                pass

    async def _send_clip_image(self, png_bytes):
        # Chunked so a big image can't monopolise the socket; each await ws.send applies
        # backpressure, so the heartbeat ping still interleaves between chunks. The lock
        # serializes concurrent image sends so their begin/chunk/end frames never interleave
        # on the single socket (the viewer reassembles one image at a time).
        lock = self._clip_img_lock
        if lock is None:
            return
        async with lock:
            if not self.ws or not self.streaming:
                return
            cid = "ci" + os.urandom(6).hex()
            try:
                await self._send_json({"type": "clip-img-begin", "id": cid,
                                       "size": len(png_bytes)})
                for n, off in enumerate(range(0, len(png_bytes), FILE_CHUNK_BYTES)):
                    if not self.streaming:
                        return
                    chunk = png_bytes[off:off + FILE_CHUNK_BYTES]
                    await self._send_json({"type": "clip-img-chunk", "id": cid, "n": n,
                                           "data": base64.b64encode(chunk).decode("ascii")})
                await self._send_json({"type": "clip-img-end", "id": cid})
            except Exception:
                pass

    def set_clip_files(self, paths):
        """GUI thread: the local clipboard now holds these FILE paths (Explorer Ctrl+C), or [] when it
        holds something else. Remember them and advertise a manifest (names+sizes) to the viewer — which
        offers a download and fetches the bytes on demand via clip-files-get. Deduped; nothing pre-existing
        is leaked (the poll baseline doesn't reconcile), only files copied DURING the session."""
        paths = [p for p in (paths or []) if isinstance(p, str) and os.path.isfile(p)][:CLIP_FILES_MAX]
        manifest = []
        for p in paths:
            try:
                manifest.append({"name": os.path.basename(p), "size": os.path.getsize(p)})
            except Exception:
                pass
        key = json.dumps(manifest)
        if key == getattr(self, "_last_clip_files_key", None):
            return
        self._last_clip_files_key = key
        self._clip_files = paths
        try:
            _click_log("[diag clip-files advertise n=%d streaming=%s]" % (len(manifest), self.streaming))
        except Exception:
            pass
        if self.loop and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._send_json(
                    {"type": "clip-files", "files": manifest, "count": len(manifest)})))
            except Exception:
                pass

    # ---- File transfer (both directions ride the JSON relay as base64 chunks) ----

    async def _send_json(self, obj):
        if self.ws:
            try:
                await self.ws.send(json.dumps(obj))
            except Exception:
                pass

    def notify_elevation_settled(self, elevated):
        """GUI thread -> viewer: clear the 'waiting for approval' status when an elevation request
        resolves WITHOUT a capture-mode report (e.g. the local user declined the authorization
        dialog, so no USER<->SYSTEM swap runs). Hops to the net-thread loop to send."""
        if self.loop and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(
                        self._send_json({"type": "capture-mode", "elevated": bool(elevated)}))
                )
            except Exception:
                pass

    async def _finalize_drop(self, paths, pos=None):
        """Place a finished drag-drop batch by MOVING the staged temp files into the destination: the foreground
        Explorer FOLDER if one is open, the DESKTOP if the desktop is foreground, else the AudiobusRemote inbox
        (a drop over a third-party app is findable there, not hidden on the desktop behind that app). A plain
        file move — reliable, no CF_HDROP/inject/focus dependency, so the file always lands. The slow foreground
        query runs in an executor AFTER the transfer (never in _on_file_begin, which _recv_loop awaits). For a
        DESKTOP drop with a drop point, each icon is then nudged to that point in a DEDICATED daemon thread (so
        SendMessageTimeout can never tie up an executor thread that file I/O — and thus _recv_loop — depends on;
        that was dropping the input link)."""
        try:
            kind, dest = await self.loop.run_in_executor(None, foreground_drop_target)
        except Exception:
            kind, dest = (None, None)
        folder = dest or received_files_dir()   # desktop/folder -> dest; anything else -> the inbox
        try:
            _click_log("[diag drop-finalize kind=%s n=%d folder=%r pos=%s]" % (kind, len(paths), folder, pos))
        except Exception:
            pass
        placed = await self.loop.run_in_executor(None, self._move_dropped, paths, folder)
        # Desktop drop with a drop point: nudge each icon to where it was dropped (absolute screen coords), in a
        # daemon thread off the asyncio executor so it can never stall the loop / file I/O / input.
        abs_xy = self._drop_abs_xy(pos) if placed else None
        desk = _desktop_dir()
        if abs_xy and desk and os.path.normcase(folder) == os.path.normcase(desk):
            ax, ay = abs_xy
            names = list(placed)
            threading.Thread(
                target=lambda: [set_desktop_icon_pos(n, ax + i * 8, ay + i * 8)
                                for i, n in enumerate(names)],
                daemon=True).start()

    def _drop_abs_xy(self, pos):
        """Absolute screen coords of a viewer drop point {m, x, y} (monitor pixel space), or None."""
        if not pos:
            return None
        try:
            mons = self.monitors or []
            m = mons[int(pos.get("m", 0))] if mons else None
            if not m:
                return None
            return (int(m["left"]) + int(pos.get("x", 0)), int(m["top"]) + int(pos.get("y", 0)))
        except Exception:
            return None

    def _move_dropped(self, paths, folder):
        """Move each staged temp file into `folder` (deduping the name), notify the UI, and return the list of
        placed basenames (used to position desktop icons)."""
        import shutil
        placed = []
        for p in paths:
            try:
                target = dedupe_path(folder, os.path.basename(p))
                shutil.move(p, target)
                base = os.path.basename(target)
                placed.append(base)
                self.app.post(lambda n=base, t=target: self.app.on_file_done(n, t, False, True))
            except Exception:
                pass
        return placed

    # ---- Printer redirection (remote -> local): watch the redirected printer's spool file ----
    def _start_print_watcher(self):
        """Start the daemon that watches the redirected printer's Local Port file. Idempotent; cheap when no
        printer is installed (the file never appears)."""
        if self._print_watch_started:
            return
        self._print_watch_started = True
        threading.Thread(target=self._print_watch_loop, daemon=True).start()

    def _print_watch_loop(self):
        port = printer_port_path()
        spool = printer_spool_dir()
        while True:
            time.sleep(0.7)
            try:
                if not os.path.exists(port) or os.path.getsize(port) <= 0:
                    continue
                # An atomic rename succeeds ONLY once the spooler has closed the file (job complete); while it
                # is still being written the file is locked and os.replace raises — so this never grabs a
                # half-written PDF.
                uniq = os.path.join(spool, "print-%s.pdf" % os.urandom(4).hex())
                try:
                    os.replace(port, uniq)
                except OSError:
                    continue
                if self.streaming and self.loop and not self.loop.is_closed():
                    try:
                        _click_log("[diag print captured -> viewer %r]" % os.path.basename(uniq))
                    except Exception:
                        pass
                    self.loop.call_soon_threadsafe(
                        lambda p=uniq: asyncio.create_task(self._send_print(p)))
                else:
                    try:
                        os.remove(uniq)   # no viewer connected — discard, don't queue a stale print
                    except Exception:
                        pass
            except Exception:
                pass

    async def _send_print(self, path):
        """Send a captured print PDF to the viewer (it downloads it), then delete the temp copy."""
        try:
            await self._send_file(path, purpose="print")
        except Exception:
            pass
        finally:
            try:
                await self.loop.run_in_executor(None, os.remove, path)
            except Exception:
                pass

    async def _handle_setup_printer(self):
        launched = await self.loop.run_in_executor(None, _spawn_printer_install, False)
        installed = False
        if launched:
            # ShellExecute "runas" returns once the UAC is accepted and the helper is LAUNCHED, not when it
            # finishes Add-Printer — so poll for the printer instead of a fixed wait (a 3s wait reported a
            # false "not installed" before the helper's Add-Printer completed).
            for _ in range(20):   # up to ~20s
                await asyncio.sleep(1.0)
                installed = await self.loop.run_in_executor(None, _printer_installed, PRINTER_NAME)
                if installed:
                    break
            if installed:
                self._printer_on = True
                self._start_print_watcher()
                if not getattr(self, "_printer_atexit", False):
                    self._printer_atexit = True
                    import atexit
                    atexit.register(_remove_printer_now, PRINTER_NAME, printer_port_path())  # best-effort on exit
        try:
            _click_log("[diag setup-printer launched=%s installed=%s]" % (launched, installed))
        except Exception:
            pass
        await self._send_json({"type": "printer-status", "action": "setup", "installed": installed,
                               "launched": launched, "name": PRINTER_NAME})

    async def _handle_remove_printer(self):
        # Removal needs NO admin (verified) -> run it directly, no UAC.
        await self.loop.run_in_executor(None, _remove_printer_now, PRINTER_NAME, printer_port_path())
        self._printer_on = False
        installed = await self.loop.run_in_executor(None, _printer_installed, PRINTER_NAME)
        try:
            _click_log("[diag remove-printer installed=%s]" % installed)
        except Exception:
            pass
        await self._send_json({"type": "printer-status", "action": "remove", "installed": installed,
                               "name": PRINTER_NAME})

    async def _on_file_begin(self, msg):
        """Viewer->host: open a destination file and start accepting chunks. A clip-paste file (the viewer
        pressed Ctrl+V with files) lands in a temp dir and is collected by gid to set OUR clipboard."""
        fid = msg.get("id")
        if not isinstance(fid, str) or fid in self._recv_files:
            return
        name = safe_filename(msg.get("name"))
        try:
            size = int(msg.get("size", 0))
        except (TypeError, ValueError):
            size = -1
        if size < 0 or size > FILE_MAX_BYTES:
            await self._send_json({"type": "file-cancel", "id": fid, "reason": "too-large"})
            return
        clip = bool(msg.get("clip"))
        drop = bool(msg.get("drop"))
        printjob = bool(msg.get("printjob"))
        printer = msg.get("printer") if printjob else None
        gid = msg.get("gid") if (clip or drop) else None
        try:
            # clip-paste AND drag-drop stage into a temp dir FAST (no foreground query here — that is slow and
            # would drop the chunks arriving before the file is open). drop-end resolves + places the batch.
            if clip or drop:
                directory = await self.loop.run_in_executor(None, clip_files_dir, str(gid or ""))
            elif printjob:
                directory = await self.loop.run_in_executor(None, print_in_dir)   # local->remote print job
            else:
                directory = await self.loop.run_in_executor(None, received_files_dir)
            path = await self.loop.run_in_executor(None, dedupe_path, directory, name)
            f = await self.loop.run_in_executor(None, lambda: open(path, "wb"))
        except Exception:
            await self._send_json({"type": "file-cancel", "id": fid, "reason": "open-failed"})
            return
        base = os.path.basename(path)
        # clip-paste and drops are SILENT + collected (placed/pasted at clip-paste-end / drop-end); a plain
        # viewer->host file (Send file) is a normal received file with progress UI.
        silent = clip or drop
        self._recv_files[fid] = {"f": f, "path": path, "name": base, "size": size, "got": 0,
                                 "clip": clip, "drop": drop, "gid": gid,
                                 "printjob": printjob, "printer": printer}
        if not silent:
            self.app.post(lambda: self.app.on_file_progress(base, 0, size, False))

    async def _on_file_chunk(self, msg):
        fid = msg.get("id")
        st = self._recv_files.get(fid)
        if not st:
            return
        data = msg.get("data")
        if not isinstance(data, str):
            return
        try:
            raw = base64.b64decode(data)
        except Exception:
            self._cancel_recv(fid)
            await self._send_json({"type": "file-cancel", "id": fid, "reason": "bad-data"})
            return
        if st["got"] + len(raw) > FILE_MAX_BYTES:
            self._cancel_recv(fid)
            await self._send_json({"type": "file-cancel", "id": fid, "reason": "too-large"})
            return
        try:
            await self.loop.run_in_executor(None, st["f"].write, raw)
        except Exception:
            self._cancel_recv(fid)
            await self._send_json({"type": "file-cancel", "id": fid, "reason": "write-failed"})
            return
        st["got"] += len(raw)
        await self._send_json({"type": "file-ack", "id": fid, "n": msg.get("n")})
        if not (st.get("clip") or st.get("drop")):
            self.app.post(
                lambda s=st: self.app.on_file_progress(s["name"], s["got"], s["size"], False))

    async def _on_file_end(self, msg):
        fid = msg.get("id")
        st = self._recv_files.pop(fid, None)
        if not st:
            return
        try:
            await self.loop.run_in_executor(None, st["f"].close)
        except Exception:
            pass
        if st.get("printjob"):
            # local->remote printing: print the uploaded file to the chosen remote printer, then (after the
            # handler has had time to read it) delete the temp copy. Off the net loop in a daemon thread.
            path = st["path"]
            printer = st.get("printer") or ""
            name = st.get("name")

            def _do(p=path, pr=printer):
                _print_file_to(p, pr)
                time.sleep(60)   # keep the file while the handler spools it
                try:
                    os.remove(p)
                except Exception:
                    pass
            threading.Thread(target=_do, daemon=True).start()
            self.app.post(lambda n=name, pr=printer: self.app.on_file_done("%s → %s" % (n, pr),
                                                                           path, False, True))
            return
        if st.get("drop"):
            # A drag-drop file: collect by group; drop-end resolves the destination (desktop -> paste at the
            # last-press point; folder/inbox -> move there) off the transfer hot path.
            self._drop_paste.setdefault(st.get("gid"), []).append(st["path"])
            return
        if st.get("clip"):
            # Part of a viewer Ctrl+V: collect by group; clip-paste-end sets the clipboard once all arrive.
            self._clip_paste.setdefault(st.get("gid"), []).append(st["path"])
            return
        self.app.post(lambda s=st: self.app.on_file_done(s["name"], s["path"], False, True))

    def _cancel_recv(self, fid, notify=True):
        """Abort an incoming transfer: close + discard the partial file. With notify, also
        tell the UI it failed; a peer-initiated cancel passes notify=False (the viewer
        already knows, and this avoids a duplicate when we triggered the cancel ourselves)."""
        st = self._recv_files.pop(fid, None)
        if not st:
            return
        try:
            st["f"].close()
        except Exception:
            pass
        try:
            os.remove(st["path"])
        except Exception:
            pass
        if notify:
            self.app.post(lambda s=st: self.app.on_file_done(s["name"], s["path"], False, False))

    def send_file(self, path):
        """Host->viewer: start sending a local file (called from the GUI thread)."""
        if self.loop and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(self._send_file(path)))
            except Exception:
                pass

    async def _send_file(self, path, purpose=None):
        """Stream a file host->viewer. purpose="clipget" is a background prefetch of the files the remote
        copied (so the viewer can drag them OUT to the local Explorer/desktop via Chromium's DownloadURL):
        it is tagged in file-begin and kept SILENT on the agent UI (it happens automatically on every remote
        Ctrl+C, so a "sending file" toast each time would be noise)."""
        if not self.ws or not self.streaming:
            return
        silent = (purpose == "clipget")
        name = os.path.basename(path)
        try:
            size = os.path.getsize(path)
        except Exception:
            if not silent:
                self.app.post(lambda: self.app.on_file_done(name, path, True, False))
            return
        if size > FILE_MAX_BYTES:
            if not silent:
                self.app.post(lambda: self.app.on_file_done(name, path, True, False))
            return
        fid = "h" + os.urandom(8).hex()
        st = {"acked": -1, "event": asyncio.Event(), "cancel": False}
        self._send_files[fid] = st
        try:
            mime = "application/pdf" if purpose == "print" else ""   # so the viewer renders a print job as a PDF
            begin = {"type": "file-begin", "id": fid, "name": name, "size": size, "mime": mime}
            if purpose:
                begin["purpose"] = purpose
            await self._send_json(begin)
            f = await self.loop.run_in_executor(None, lambda: open(path, "rb"))
            n = sent = 0
            try:
                while not st["cancel"]:
                    chunk = await self.loop.run_in_executor(None, f.read, FILE_CHUNK_BYTES)
                    if not chunk:
                        break
                    # Flow control: never keep more than FILE_WINDOW chunks unacked, so a
                    # slow viewer can't make us flood the relay (which would starve pings).
                    while not st["cancel"] and n - st["acked"] > FILE_WINDOW:
                        st["event"].clear()
                        if n - st["acked"] <= FILE_WINDOW:
                            break
                        try:
                            await asyncio.wait_for(st["event"].wait(),
                                                   timeout=HB_MAX_RECONNECT_SECS)
                        except asyncio.TimeoutError:
                            st["cancel"] = True
                    if st["cancel"]:
                        break
                    b64 = base64.b64encode(chunk).decode("ascii")
                    await self._send_json({"type": "file-chunk", "id": fid,
                                           "n": n, "data": b64})
                    sent += len(chunk)
                    if not silent:
                        self.app.post(
                            lambda s=sent: self.app.on_file_progress(name, s, size, True))
            finally:
                await self.loop.run_in_executor(None, f.close)
            if st["cancel"]:
                if not silent:
                    self.app.post(lambda: self.app.on_file_done(name, path, True, False))
            else:
                await self._send_json({"type": "file-end", "id": fid})
                if not silent:
                    self.app.post(lambda: self.app.on_file_done(name, path, True, True))
        except Exception:
            if not silent:
                self.app.post(lambda: self.app.on_file_done(name, path, True, False))
        finally:
            self._send_files.pop(fid, None)

    def _reset_transfers(self):
        """Drop all in-flight transfers (session ended / viewer left)."""
        for fid in list(self._recv_files.keys()):
            self._cancel_recv(fid)
        for st in self._send_files.values():
            st["cancel"] = True
            st["event"].set()
        self._clip_img_rx = None  # discard a partial incoming clipboard image

    def _thread_main(self):
        try:
            asyncio.run(self._run())
        except Exception as e:
            self.app.post(lambda: self.app.set_status(f"Error: {e}", BAD))

    async def _acquire_code(self, http_base):
        """Return this run's session code.

        Auto-accept ON  -> a STABLE code: reclaim the saved one (so an approved
          browser's remembered PIN keeps working across restarts), or, the first time
          (or after a lost claim), bind a fresh code to a new secret and remember
          {code, secret, pin}.
        Auto-accept OFF -> a throwaway random code; no identity is kept.

        Being unable to REACH the server propagates (the caller reports it as
        unreachable); a merely REFUSED claim (someone else holds the code) degrades to
        a fresh code instead of failing."""
        ctx = self.ssl_ctx
        want_stable = bool(self.app.auto_accept)
        if want_stable:
            saved = _load_stable()
            if saved:
                code = await self.loop.run_in_executor(
                    None,
                    lambda: claim_session(http_base, ctx, saved["code"], saved["secret"]),
                )
                if code:
                    # Keep the store consistent with the PIN the agent actually enforces
                    # (the App loaded saved['pin'] at startup, re-minting only if absent).
                    _save_stable(code, saved["secret"], self.app.pin)
                    return code
                # Refused/unreachable claim: fall through to establish a fresh identity.
        code = await self.loop.run_in_executor(
            None, lambda: request_session(http_base, ctx)
        )
        # Re-read the preference LIVE (not the entry snapshot): the owner may have enabled
        # auto-accept during the request round-trip (while the window showed 'requesting',
        # self.code still None), in which case _bind_stable no-op'd. Binding the fresh code
        # here makes it this machine's stable code, so the viewer's remembered PIN keys to
        # a code that recurs.
        if self.app.auto_accept:
            # Bind this fresh code to a new secret so future launches reclaim it, and
            # remember it. Best-effort: if the bind can't complete we still use the code
            # this run (it just won't be stable until a later successful bind).
            secret = _new_code_secret()
            bound = await self.loop.run_in_executor(
                None, lambda: claim_session(http_base, ctx, code, secret)
            )
            if bound:
                _save_stable(code, secret, self.app.pin)
        return code

    def request_stable_bind(self, pin):
        """GUI thread -> schedule binding the CURRENT live code into a stable identity on
        the net loop (auto-accept was just turned on at runtime). Best-effort/idempotent:
        the current code becomes this machine's stable code so future launches reclaim it."""
        loop = self.loop
        if loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._bind_stable(pin), loop)
        except Exception:
            pass

    async def _bind_stable(self, pin):
        code = self.code
        http_base = getattr(self, "_http_base", None)
        if not code or not http_base:
            return
        saved = _load_stable()
        secret = ((saved.get("secret") if saved and saved.get("code") == code else None)
                  or _new_code_secret())
        ok = await self.loop.run_in_executor(
            None, lambda: claim_session(http_base, self.ssl_ctx, code, secret)
        )
        if ok:
            _save_stable(code, secret, pin)

    async def _run(self):
        # Keep input instant even when the agent machine is briefly CPU-saturated.
        # This coroutine (and the whole asyncio loop) runs on the net thread, which
        # carries the ENTIRE inbound-input path single-threaded: UDP -> DTLS -> SCTP
        # -> the "input" data-channel callback -> pynput, plus the ?hud=1 ping echo.
        # It is otherwise a plain default-priority daemon. When something heavy runs
        # on the remote machine (e.g. opening a browser tab spawns processes while
        # VP8 encodes a big screen delta on several cores), two things delay input:
        #   (1) SCHEDULING: Windows foreground-boosts the freshly-opened app's threads
        #       to ~prio 10, ABOVE a plain/ABOVE_NORMAL net thread, so our inbound
        #       packet waits in the socket buffer. Measured: ABOVE_NORMAL still spiked
        #       to ~130ms on tab-open. Fix: run this thread at HIGHEST (prio 11) so it
        #       outranks even foreground-boosted threads for its short, bursty work.
        #       Still NOT a process-wide class bump (that would make the agent outrank
        #       the very app the viewer is operating) and NOT TIME_CRITICAL. The loop
        #       does little per-frame CPU (the ~6 MB frame copy is brief and this is a
        #       multi-core host), so it does not meaningfully preempt the off-loop VP8
        #       encoder/capture threads — i.e. no return of the old video-lag revert.
        #   (2) GIL HANDOFF: continuous heavy change (e.g. scrolling) keeps the encode
        #       executor thread holding the GIL in bursts; the net thread, though
        #       scheduled, waits to re-acquire it. A shorter switch interval (default
        #       5ms -> 1ms) hands the GIL back to the waiting loop sooner. Measured
        #       in-process contention tops out ~30ms, matching the scroll-case spike.
        # Both are best-effort; never fatal.
        try:
            sys.setswitchinterval(0.001)
        except Exception:
            pass
        if sys.platform == "win32":
            try:
                _k = ctypes.windll.kernel32
                # Explicit signatures are REQUIRED: GetCurrentThread() returns the
                # pseudo-handle (HANDLE)-2; without restype=HANDLE ctypes truncates it
                # to a 32-bit int on 64-bit Windows and SetThreadPriority silently
                # fails (verified — it returns 0 / the priority never changes).
                _k.GetCurrentThread.restype = wintypes.HANDLE
                _k.GetCurrentThread.argtypes = []
                _k.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
                _k.SetThreadPriority.restype = wintypes.BOOL
                _k.GetThreadPriority.argtypes = [wintypes.HANDLE]
                _k.GetThreadPriority.restype = ctypes.c_int
                _THREAD_PRIORITY_HIGHEST = 2
                _h = _k.GetCurrentThread()
                _ok = _k.SetThreadPriority(_h, _THREAD_PRIORITY_HIGHEST)
                _click_log(f"[diag build={_AGENT_BUILD} net_thread_priority "
                           f"set_ok={bool(_ok)} now={_k.GetThreadPriority(_h)}]")
            except Exception:
                pass
        self.loop = asyncio.get_event_loop()
        self.stop_event = asyncio.Event()
        # Create the viewer-admission lock on THIS (net-thread) loop, like stop_event.
        self._viewer_lock = asyncio.Lock()
        self._clip_img_lock = asyncio.Lock()  # one clipboard-image send in flight at a time

        # NOTE on coordinates: the process is made per-monitor DPI-aware up front, before
        # any window or grabber exists (see _set_dpi_awareness in main). So screen capture,
        # the reported monitor origins, pynput cursor positioning, and Win32 GetWindowRect
        # (used for the window-click filter) are ALL in the same PHYSICAL pixel space, on
        # every thread — which is why the filter's rects line up with the injected click
        # coordinates even on a scaled display. (mss would also flip DPI awareness as a
        # side effect, but only here on the net thread and after the GUI thread's windows
        # already existed, which split the coordinate spaces on scaled displays.)
        with ScreenGrabber() as sct:
            raw_mons = [dict(m) for m in sct.monitors]
        # sct.monitors[0] is the virtual "all monitors" rectangle; the physical
        # monitors are [1:]. Index them 0-based (the index that travels in frames
        # and input). Fall back to the virtual desktop if nothing physical shows.
        phys = raw_mons[1:] if len(raw_mons) > 1 else raw_mons[:1]
        self.monitors = [
            {"i": idx, "left": m["left"], "top": m["top"],
             "width": m["width"], "height": m["height"]}
            for idx, m in enumerate(phys)
        ]
        self.primary = self.monitors[0] if self.monitors else None
        # Default: stream every monitor until the viewer sends a "want" message.
        self.wanted = [m["i"] for m in self.monitors]
        # Pre-spawn the capture/encode child NOW (idle), overlapping the server handshake,
        # so the first frame appears instantly when a viewer is approved instead of waiting
        # for a process launch. Best-effort; falls back to in-process capture if it can't.
        if not getattr(self.args, "no_video_subprocess", False):
            self.vchild = VideoChild(self)
            self._prespawn_task = asyncio.ensure_future(self._prespawn_video_child())
        if _CLICK_DEBUG:
            try:
                aw = ctypes.c_int()
                ctypes.windll.shcore.GetProcessDpiAwareness(0, ctypes.byref(aw))
                pa = aw.value
            except Exception:
                pa = "?"
            _click_log(f"[diag session start: process_awareness={pa}(2=permon) "
                       f"mss_monitors={self.monitors}]")

        http_base, ws_base = normalize_server(self.args.server)
        self._http_base = http_base
        self.app.post(lambda: self.app.set_status(tr("agent.status.requesting"), MUTED))
        try:
            code = await self._acquire_code(http_base)
        except Exception as e:
            # Capture the message NOW: `e` is cleared when this except block exits, so a
            # lambda that referenced it would raise NameError when the GUI thread runs it.
            detail = str(e)
            self.app.post(
                lambda: self.app.on_fatal(tr("agent.error.unreachable") + "\n" + detail)
            )
            return
        self.code = code
        self.app.post(lambda: self.app.on_code(code, http_base))

        ws_url = f"{ws_base}/ws/agent?code={code}"
        # Only use TLS for wss:// (a plaintext ws:// server — e.g. a local dev
        # worker — rejects an ssl context).
        ws_ssl = self.ssl_ctx if ws_url.startswith("wss://") else None

        # Reconnect loop: once the first connection is ESTABLISHED, an unexpected
        # drop no longer kills the agent — we reconnect IMMEDIATELY with the SAME code
        # (the server holds the session briefly) and warn with the Wait/Cut dialog only
        # if we're still down after a grace. If an ACTIVE session can't be restored
        # before the viewer's grace elapses, that viewer is gone, but we KEEP
        # reconnecting (now as idle) so the agent recovers and is ready for a new viewer
        # whenever the link returns — it never gives up while the program is running.
        first = True
        interrupted_since = None  # monotonic time the current interruption began
        notified = False          # on_link_interrupted was posted for this interruption
        session_lost = False      # active-session grace elapsed; dropped to idle, still retrying
        while not self.stop_event.is_set():
            code_expired = False   # this attempt hit a 404 (our reservation is gone)
            try:
                async with websockets.connect(
                    ws_url,
                    ssl=ws_ssl,
                    max_size=None,
                    ping_interval=20,
                    # First connect gets the library default (10s) so a slow-but-valid
                    # initial handshake isn't aborted; reconnect attempts fail fast so a
                    # half-open/unreachable server doesn't hang each retry ~10s.
                    open_timeout=(10.0 if first else HB_CONNECT_TIMEOUT_SECS),
                    # Force a half-open socket closed quickly instead of waiting the ~10s
                    # default for a graceful-close handshake that will never arrive.
                    close_timeout=HB_RECONNECT_SECS,
                    user_agent_header=USER_AGENT,
                ) as ws:
                    self.ws = ws
                    self._last_pong = time.time()
                    self._link_down = False  # (re)connected: our link is live again
                    if first:
                        first = False
                        self.app.post(
                            lambda: self.app.set_status(tr("agent.status.waiting"), WARN)
                        )
                    elif notified:
                        # Reconnected after we'd (scheduled/shown) the warning: dismiss
                        # it and restore. The server replays viewer-joined, so a held
                        # viewer is re-served through _on_viewer (resumed=True).
                        self.app.post(self.app.on_reconnected)
                    interrupted_since = None
                    notified = False
                    session_lost = False
                    recv = asyncio.create_task(self._recv_loop(ws))
                    hb = asyncio.create_task(self._heartbeat(ws))
                    stop = asyncio.create_task(self.stop_event.wait())
                    done, pending = await asyncio.wait(
                        {recv, hb, stop}, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in pending:
                        task.cancel()
                    # Retrieve the result/exception of EVERY task (the one that finished
                    # first and the cancelled ones). On a real half-open drop _recv_loop
                    # raises ConnectionClosedError as the socket breaks; if we never
                    # retrieve it, asyncio logs "Task exception was never retrieved" with a
                    # scary traceback. The drop itself is already handled (the heartbeat
                    # posts on_link_interrupted and the reconnect loop runs), so here we
                    # only drain these tasks to keep teardown clean and quiet.
                    for task in (*done, *pending):
                        try:
                            await task
                        except (asyncio.CancelledError, Exception):
                            pass
                    if self.stop_event.is_set():
                        # Deliberate quit (window close / Cut): tell a connected viewer
                        # so it ends promptly instead of waiting out the server's grace.
                        try:
                            await ws.send(json.dumps({"type": "session-ended"}))
                        except Exception:
                            pass
                    await self._stop_stream()
            except Exception as e:
                # A 404 means the server IS reachable but our reservation is gone (a long
                # worker outage let it expire): note it so we re-reserve a fresh code
                # below. Anything else is a transient drop / unreachable server, handled
                # as an interruption (keep retrying the same code). The status lives at
                # e.response.status_code (websockets >= 14) or e.status_code (older).
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status is None:
                    status = getattr(e, "status_code", None)
                code_expired = status == 404
            if self.stop_event.is_set():
                break
            if first:
                # Never established (the initial connect failed): keep today's
                # behavior — report the server is unreachable and give up.
                self.app.post(lambda: self.app.on_fatal(tr("agent.error.unreachable")))
                return
            if code_expired and not self.app._connected:
                # Idle and our code expired (very long outage): acquire a code and carry
                # on with it, rather than retrying a dead code forever. (A short outage
                # keeps the SAME code — the server holds the reservation.) With auto-accept
                # on, _acquire_code RECLAIMS the same stable code (the server forgot it on
                # teardown, but our secret re-binds it) so a browser's remembered PIN still
                # works; otherwise it's a fresh throwaway code.
                try:
                    new_code = await self._acquire_code(http_base)
                except Exception:
                    new_code = None
                if new_code:
                    self.code = new_code
                    ws_url = f"{ws_base}/ws/agent?code={new_code}"
                    ws_ssl = self.ssl_ctx if ws_url.startswith("wss://") else None
                    interrupted_since = None
                    notified = False
                    self.app.post(lambda c=new_code: self.app.on_code(c, http_base))
                    self.app.post(self.app.on_reconnected)
                    continue
                # Still unreachable: fall through and keep retrying.
            now = time.monotonic()
            if interrupted_since is None:
                # Interruption just began. Surface the warning RIGHT NOW (the Tk side
                # sets the "interrupted" status immediately and schedules the Wait/Cut
                # dialog after HB_WARN_SECS) and reconnect immediately. We must NOT wait
                # for a reconnect attempt to fail first: a real half-open drop (Wi-Fi
                # off, cable pulled, server unreachable) makes the next connect block for
                # its whole handshake timeout, which would otherwise leave the window
                # stale on "connected"/"waiting" with no popup for many seconds. Also
                # mark the link down (so a pending approval that unblocks when we cancel
                # its dialog won't post a stale 'denied') and cancel any pending prompt.
                interrupted_since = now
                self._link_down = True
                notified = True
                self.app.post(self.app._close_approval_dialog)
                self.app.post(self.app.on_link_interrupted)
                continue
            if (not session_lost and self.app._connected
                    and now - interrupted_since > HB_MAX_RECONNECT_SECS):
                # An ACTIVE session couldn't be restored before the viewer's grace
                # elapsed: that viewer is gone (the server has released it). But DON'T
                # give up — drop to idle and keep reconnecting with the SAME code, so a
                # longer internet outage shows the offline placeholder and the agent comes
                # back online (ready for a new viewer, which can resume via its token) as
                # soon as the worker is reachable again, instead of dying on "lost".
                session_lost = True
                self.app.post(self.app.on_session_lost)
            # Already warned on the first drop; just wait a short, stop-interruptible
            # delay before the next reconnect attempt.
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=HB_RECONNECT_SECS)
            except asyncio.TimeoutError:
                pass
        # Loop ended (only a deliberate stop reaches here now): dismiss any dialog.
        self.app.post(self.app.on_link_dismiss)

    async def _heartbeat(self, ws):
        """Ping the server over the WS and watch for the echoed pong. If none comes
        back within HB_INTERRUPT_SECS the link is dead: surface the interruption
        warning RIGHT HERE (at detection) and then close the socket so the reconnect
        loop runs. The warning must be posted BEFORE ws.close(): on a half-open socket
        (Wi-Fi off, cable pulled) close() blocks for close_timeout and the async-with
        teardown that follows is where _run would otherwise post it — so posting only
        from there leaves the window stale on 'connected' for several seconds."""
        self._last_pong = time.time()
        last_tick = time.time()
        wobbling = False  # we've flagged the link as interrupted (yellow) for this gap
        try:
            while True:
                await asyncio.sleep(HB_PING_SECS)
                now = time.time()
                # If far more than the interval elapsed, the process was suspended
                # (machine sleep): the pong is stale only because we weren't running,
                # not because the link failed. Give it a fresh window + re-ping.
                if now - last_tick > HB_INTERRUPT_SECS:
                    self._last_pong = now
                last_tick = now
                # Check the pong gap BEFORE sending. On a real half-open drop (Wi-Fi off,
                # cable pulled; no FIN/RST until the link returns) the ws.send() below can
                # wedge indefinitely on TCP/TLS write backpressure once the write buffer
                # fills, so a gap check placed only AFTER the send would never run and the
                # interruption would surface only when the socket finally broke on
                # recovery (minutes late). Checking first makes detection independent of
                # the send draining.
                gap = time.time() - self._last_pong
                if gap > HB_INTERRUPT_SECS:
                    # Confirmed drop: close + reconnect (and _run schedules the dialog).
                    self._link_down = True
                    self.app.post(self.app.on_link_interrupted)
                    try:
                        await ws.close()
                    except Exception:
                        pass
                    return
                if gap > HB_WOBBLE_SECS:
                    # First missed check(s): surface the interruption IMMEDIATELY (status
                    # goes yellow) so it shows from the first failed check, well before
                    # the Wait/Cut window. If the pong resumes we revert it below.
                    if not wobbling:
                        wobbling = True
                        self.app.post(self.app.on_link_unstable)
                elif wobbling:
                    # The pong came back before a full drop — the link steadied; clear it.
                    wobbling = False
                    self.app.post(self.app.on_link_steady)
                # Send the heartbeat ping, but never block on it forever: on a half-open
                # link the write wedges on backpressure, which is itself a confirmed
                # interruption (and the gap check above has already run for this tick).
                try:
                    await asyncio.wait_for(ws.send("ping"), timeout=HB_INTERRUPT_SECS)
                except asyncio.TimeoutError:
                    self._link_down = True
                    self.app.post(self.app.on_link_interrupted)
                    try:
                        await ws.close()
                    except Exception:
                        pass
                    return
                except Exception:
                    # The send itself failed: the socket is dead. Warn now rather than
                    # leaving the window stale while the teardown runs.
                    self._link_down = True
                    self.app.post(self.app.on_link_interrupted)
                    return
        except asyncio.CancelledError:
            pass

    async def _recv_loop(self, ws):
        async for raw in ws:
            if isinstance(raw, (bytes, bytearray)):
                continue
            if raw == "pong":
                self._last_pong = time.time()  # heartbeat: our link is alive
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            try:
                await self._handle_msg(ws, msg)
            except Exception:
                # Defense-in-depth: a single malformed message or a bug in one handler
                # must never tear down the live session. Drop it and keep receiving.
                continue

    def _apply_input(self, msg):
        """Apply one viewer input event (mouse/keyboard). Shared by the WebSocket path and
        the low-latency WebRTC data channel. Only inject for an APPROVED, streaming session
        (ignore anything before consent / during the prompt / after a deny); apply_event
        also protects the agent's own windows."""
        if not self.streaming:
            return
        # Topology (b): when raw capture is on AND the worker's input link is up, keep the
        # agent-window filter here but forward allowed events to the worker for injection
        # (so they reach the secure desktop). Otherwise inject locally as before.
        sink = (self._send_to_input_worker
                if (getattr(self.args, "raw_capture", False) and self._input_wsock is not None)
                else None)
        apply_event(
            msg, self.monitors,
            getattr(self.app, "_window_rects", None),
            self._blocked_btns, self._pressed_btns,
            getattr(self.app, "_agent_foreground", False),
            self._wheel_accum,
            sink=sink,
            keys=self._pressed_keys,
        )

    def inject_paste_after(self, delay=0.25):
        """After the viewer's Ctrl+V put files on OUR clipboard, inject Ctrl+V on the remote so they paste
        into the focused window — making the viewer's single Ctrl+V complete the paste. Delayed a beat so
        the clipboard is settled. Goes through _apply_input, so it respects the capture mode + window filter."""
        if not self.loop or self.loop.is_closed():
            return
        try:
            self.loop.call_soon_threadsafe(lambda: self.loop.call_later(delay, self._inject_ctrl_v))
        except Exception:
            pass

    def _inject_ctrl_v(self):
        fg = getattr(self.app, "_agent_foreground", None)
        try:
            _click_log("[diag inject-ctrl-v streaming=%s agent_fg=%s wsock=%s raw=%s]"
                       % (self.streaming, fg, self._input_wsock is not None,
                          getattr(self.args, "raw_capture", False)))
        except Exception:
            pass
        for ev in ({"t": "kd", "key": "Control", "code": "ControlLeft"},
                   {"t": "kd", "key": "v", "code": "KeyV"},
                   {"t": "ku", "key": "v", "code": "KeyV"},
                   {"t": "ku", "key": "Control", "code": "ControlLeft"}):
            try:
                self._apply_input(ev)
            except Exception:
                pass

    async def _handle_msg(self, ws, msg):
        """Dispatch one decoded viewer/server message. Called inside _recv_loop's guard."""
        if "t" in msg:
            # Input can also arrive here over the WS (data channel not open, or an old
            # viewer); apply it the same way. The primary path is the data channel.
            self._apply_input(msg)
            return
        mtype = msg.get("type")
        if mtype == "want":
            self._set_wanted(msg.get("monitors"))
        elif mtype == "audio":
            self._set_audio(msg.get("source"), bool(msg.get("on")))
        elif mtype == "webrtc-answer":
            if self.pc:
                try:
                    await self.pc.setRemoteDescription(
                        RTCSessionDescription(sdp=msg.get("sdp", ""), type="answer")
                    )
                except Exception:
                    pass
        elif mtype == "webrtc-ice":
            await self._add_remote_candidate(msg.get("candidate"))
        elif mtype == "viewer-joined":
            asyncio.create_task(
                self._on_viewer(
                    ws, bool(msg.get("resumed")), msg.get("vid"), msg.get("vtok")
                )
            )
        elif mtype == "peer-left" and msg.get("who") == "viewer":
            # If a PIN challenge is in progress for this viewer, abort it so the lock is
            # released at once instead of waiting out the challenge deadline.
            c = self._pin_cancel
            if c is not None:
                c.set()
            await self._stop_stream()
            self._viewer_approved = False  # viewer relationship ended; re-consent next
            local = self.ended_locally
            self.ended_locally = False
            self._report_peer_left(local)
        elif mtype == "viewer-interrupted":
            # The server noticed the viewer's link went quiet — its browser tab may
            # be frozen/backgrounded, or its connection briefly dropped. Advisory
            # only: we keep the session and consent intact (the WebRTC media keeps
            # flowing; a frozen tab catches up on unfreeze) and just warn the owner.
            # A genuine departure still arrives as peer-left (relayed or via the
            # media connectionstatechange); a reconnect as viewer-joined.
            self.app.post(self.app.on_viewer_interrupted)
        elif mtype == "viewer-restored":
            # The viewer's link went quiet but it is pinging again: clear the warning.
            self.app.post(self.app.on_viewer_restored)
        elif mtype == "request-elevation":
            # The viewer asks us to gain elevated privileges (secure desktop / UAC / elevated input).
            # Only for an approved, streaming session and when not already elevated. For a MANUAL
            # session the LOCAL authorization dialog is the gate (the viewer can only ASK). For an
            # unattended PIN session with the persistent cap service armed, elevate SILENTLY — no local
            # dialog, no UAC (the owner already consented once by enabling unattended mode); the viewer
            # still initiated it via its Elevate button.
            if self.streaming and not _is_elevated():
                if getattr(self, "_pin_session", False) and self.vchild and _elevsvc_installed():
                    try:
                        self.vchild.elevate_capture(silent=True)
                    except Exception:
                        await self._send_json({"type": "elevation-waiting"})
                        self.app.post(self.app.on_elevation_requested)
                else:
                    # No PIN / service not armed: a person at the remote must approve the local
                    # authorization dialog (and the UAC prompt, if UAC is enabled). The viewer can
                    # drive neither, so tell it WHY input is paused instead of a silent freeze. The
                    # resolving capture-mode report — or a local decline — clears the waiting status.
                    await self._send_json({"type": "elevation-waiting"})
                    self.app.post(self.app.on_elevation_requested)
        elif mtype == "request-deelevation":
            # The viewer asks us to DROP elevated capture (back to the USER worker). This reduces access,
            # so it needs no local dialog and no UAC — apply it directly. Only for a streaming session.
            if self.streaming and self.vchild:
                try:
                    # If an elevated window is foreground, minimize it FIRST — over the reliable input
                    # link (the SYSTEM worker's input thread is desktop-attached) so the incoming
                    # non-elevated worker isn't UIPI-trapped (can't inject while a higher-IL window is in
                    # front). The capport ctl path did not deliver; the input link does. Then drop.
                    er = _elevated_foreground_rect()
                    _click_log("[diag deelevate-req elevated_fg=%s wsock=%s]"
                               % (er is not None, self._input_wsock is not None))
                    if er is not None:
                        self._send_to_input_worker({"t": "minimize-fg"})
                        await asyncio.sleep(0.6)
                    self.vchild.deelevate_capture()
                except Exception as e:
                    _click_log("[diag deelevate-req raised %r]" % (e,))
        elif mtype == "clip":
            # The viewer's clipboard changed; mirror it onto this machine's clipboard.
            # Only for an approved, streaming session (same gate as injected input).
            if not self.streaming:
                return
            text = msg.get("text")
            if isinstance(text, str) and len(text.encode("utf-8")) <= CLIP_MAX_BYTES:
                # Tk is not thread-safe: set the clipboard on the GUI thread, which also
                # records the new clipboard sequence number so the host watcher doesn't
                # echo it straight back to the viewer.
                self.app.post(lambda t=text: self.app.set_remote_clipboard(t))
        elif mtype == "clip-img-begin":
            if self.streaming:
                self._clip_img_rx = {"id": msg.get("id"), "buf": bytearray()}
        elif mtype == "clip-img-chunk":
            rx = self._clip_img_rx
            if (self.streaming and rx and rx["id"] == msg.get("id")
                    and isinstance(msg.get("data"), str)):
                try:
                    raw = base64.b64decode(msg["data"])
                except Exception:
                    raw = b""
                if len(rx["buf"]) + len(raw) <= CLIP_IMG_MAX_BYTES:
                    rx["buf"].extend(raw)
                else:
                    self._clip_img_rx = None  # oversized; drop the transfer
        elif mtype == "clip-img-end":
            rx = self._clip_img_rx
            if self.streaming and rx and rx["id"] == msg.get("id"):
                self._clip_img_rx = None
                png = bytes(rx["buf"])
                if png:
                    self.app.post(lambda p=png: self.app.set_remote_clipboard_image(p))
        elif mtype == "clip-files-get":
            # The viewer asked to download the files currently on OUR clipboard (remote Ctrl+C).
            try:
                _click_log("[diag clip-files-get streaming=%s n=%d]" % (self.streaming, len(self._clip_files)))
            except Exception:
                pass
            if self.streaming and self._clip_files:
                paths = list(self._clip_files)

                async def _send_all():
                    for p in paths:
                        if not self.streaming:
                            break
                        # Tagged clipget: the viewer keeps the bytes as blobs so it can drag them OUT to the
                        # local Explorer/desktop (DownloadURL), and saves from those blobs when you download.
                        await self._send_file(p, purpose="clipget")
                asyncio.create_task(_send_all())
        elif mtype == "clip-paste-end":
            # The viewer pressed Ctrl+V with files; all of this group's files have arrived — put them on
            # OUR clipboard so the local user can Ctrl+V them into Explorer.
            gid = msg.get("gid")
            paths = self._clip_paste.pop(gid, [])
            try:
                _click_log("[diag clip-paste-end gid=%s n=%d streaming=%s]" % (gid, len(paths), self.streaming))
            except Exception:
                pass
            if self.streaming and paths:
                self.app.post(lambda ps=paths: self.app.set_clipboard_files(ps))
        elif mtype == "drop-end":
            # A drag-drop batch finished (all files staged in temp). Resolve the destination + place them OFF
            # the transfer hot path: desktop -> paste at the last-press point; folder/inbox -> move there.
            gid = msg.get("gid")
            paths = self._drop_paste.pop(gid, [])
            pos = msg.get("pos") if isinstance(msg.get("pos"), dict) else None
            try:
                _click_log("[diag drop-end gid=%s n=%d streaming=%s]" % (gid, len(paths), self.streaming))
            except Exception:
                pass
            if self.streaming and paths:
                asyncio.create_task(self._finalize_drop(paths, pos))
        elif mtype == "setup-printer":
            # Remote->local printing: install the redirected "Microsoft Print to PDF" printer (ONE UAC), then
            # confirm it exists and start the spool watcher. Reply with the result so the viewer can guide the user.
            if self.streaming:
                asyncio.create_task(self._handle_setup_printer())
        elif mtype == "remove-printer":
            if self.streaming:
                asyncio.create_task(self._handle_remove_printer())
        elif mtype == "list-printers":
            # local->remote printing: send the remote's printers so the viewer can pick one.
            if self.streaming:
                async def _send_printers():
                    names = await self.loop.run_in_executor(None, list_printers)
                    await self._send_json({"type": "printers", "printers": names})
                asyncio.create_task(_send_printers())
        elif mtype == "file-begin":
            # Viewer is sending us a file. Same gate as input: approved + streaming.
            if self.streaming:
                await self._on_file_begin(msg)
        elif mtype == "file-chunk":
            if self.streaming:
                await self._on_file_chunk(msg)
        elif mtype == "file-end":
            if self.streaming:
                await self._on_file_end(msg)
        elif mtype == "file-cancel":
            # Either a viewer->host transfer the viewer aborted, or the viewer
            # refusing/aborting a host->viewer transfer we were sending.
            fid = msg.get("id")
            self._cancel_recv(fid, notify=False)
            st = self._send_files.get(fid)
            if st:
                st["cancel"] = True
                st["event"].set()
        elif mtype == "file-ack":
            # Flow control for a host->viewer transfer: the viewer acked chunk n.
            st = self._send_files.get(msg.get("id"))
            if st:
                try:
                    st["acked"] = max(st["acked"], int(msg.get("n", -1)))
                except (TypeError, ValueError):
                    pass
                st["event"].set()
        elif mtype == "pin":
            # A viewer's answer to a PIN challenge (auto-accept gating). Hand it to the
            # waiting _challenge_pin; ignored if no challenge is in progress.
            q = self._pin_queue
            if q is not None:
                q.put_nowait(str(msg.get("pin", "")))

    def _report_peer_left(self, local):
        """Report the viewer gone to the UI exactly once per session. Two paths can
        detect it (the relayed WS peer-left and the WebRTC connectionstatechange),
        and they can race; this dedups so the banner/stop teardown runs once."""
        if self._left_reported:
            return
        self._left_reported = True
        # The connection closed: tear down the redirected printer so it never lingers on the remote (removal
        # needs no admin, so no UAC). A daemon thread keeps the spooler query off this path.
        if getattr(self, "_printer_on", False):
            self._printer_on = False
            threading.Thread(target=lambda: _remove_printer_now(PRINTER_NAME, printer_port_path()),
                             daemon=True).start()
        # NOTE: do NOT de-elevate here. peer-left also fires from _on_capture_stalled during the
        # secure-desktop/UAC transition (capture briefly stalls), and dropping the SYSTEM worker there
        # made the UAC unclickable. Client-scoping de-elevation is handled at admit time (T3), gated on
        # a positively different elevation-owner vtok, so the owner's own churn never drops elevation.
        self.app.post(lambda: self.app.on_peer_left(local))

    async def _prespawn_video_child(self):
        """Launch the idle capture/encode child in the background at startup so a session
        later begins instantly. Best-effort: on failure the next session uses the
        in-process capture path."""
        try:
            ok = await self.loop.run_in_executor(None, self.vchild.spawn)
        except Exception:
            ok = False
        self._video_child_ok = ok
        if not ok:
            self.vchild = None
        # (The encoder/codec was chosen by the child during spawn's handshake — a crash-safe
        # probe inside the child — and is already set on self.vchild.)

    async def _on_capture_stalled(self):
        """Screen capture stopped producing frames (lock screen, UAC/secure desktop,
        a display change, ...). End the session so the viewer drops out instead of
        sitting on a frozen frame while input still reaches this machine."""
        if not self.streaming:
            return
        ws = self.ws
        self._viewer_approved = False  # session ended; a new viewer must consent
        self._approved_vtok = None     # ...including the same browser (terminal end)
        await self._stop_stream()
        if ws:
            try:
                await ws.send(json.dumps({"type": "session-ended"}))
            except Exception:
                pass
        self._report_peer_left(False)

    async def _on_viewer(self, ws, resumed=False, vid=None, vtok=None):
        # Serialize viewer admission. Each viewer-joined spawns its own task; without a
        # lock two could interleave their teardown + re-serve and corrupt pc/capture/
        # streaming (and, with auto-accept, start a stream the other then tears down).
        # The generation guard drops a join that a newer one superseded while it waited,
        # so a flapping viewer collapses to a single (latest) admit instead of a backlog
        # of prompts.
        self._viewer_gen += 1
        gen = self._viewer_gen
        # Abort any in-flight PIN challenge so a newer join doesn't wait out the old
        # challenge's deadline behind the viewer lock (the old one bails as superseded).
        c = self._pin_cancel
        if c is not None:
            c.set()
        async with self._viewer_lock:
            if gen != self._viewer_gen:
                return
            await self._serve_viewer(ws, resumed, vid, vtok)

    async def _serve_viewer(self, ws, resumed=False, vid=None, vtok=None):
        if self.streaming:
            # A viewer-joined arrived while we're still streaming to the previous socket.
            # The server only sends one for a genuine new / replacement / held re-serve
            # (a second LIVE viewer is refused busy), so the current stream is stale:
            # tear it down (streaming=False first, so the pc-close doesn't fire
            # _report_peer_left). Then fall through to normal consent below — `resumed`
            # (our OWN reconnect re-serving a still-held viewer, same socket) re-admits
            # silently; a fresh viewer socket (a reconnect/takeover after the old one
            # dropped) is re-prompted, so a different person who has the code cannot
            # silently inherit the previous viewer's approval.
            await self._stop_stream()
        # Is this the SAME approved viewer coming back? Two independent, consent-safe
        # signals say yes:
        #   - resumed + matching vid: the server re-served a still-LIVE held viewer (same
        #     socket) after OUR OWN reconnect — the vid is the exact socket we approved.
        #   - matching vtok: the viewer's own stable resume token (unguessable, held only
        #     by the approved browser) matches the one we approved — so even a viewer that
        #     reconnected on a brand-new socket (its own link dropped, or a full dual-drop)
        #     is provably the same approved browser. A different code-holder carries a
        #     different vtok and is NOT matched. The vtok survives a reconnect; the vid
        #     does not, which is why vtok is what makes "resume without re-consent" work.
        same_approved_vid = (
            resumed and self._viewer_approved and vid is not None and vid == self._approved_vid
        )
        same_approved_vtok = (
            vtok is not None and self._approved_vtok is not None and vtok == self._approved_vtok
        )
        is_resume = same_approved_vid or same_approved_vtok
        # The owner ended this session locally while we were disconnected. A held/returning
        # viewer we'd otherwise resume must be dismissed (told to close), not re-admitted —
        # otherwise the explicit Stop is silently reversed (and, under auto-accept, screen
        # sharing would resume with no consent). A brand-new viewer (no resume match) falls
        # through to earn consent afresh below.
        if is_resume and self._ended:
            self._ended = False
            self._viewer_approved = False
            self._approved_vtok = None
            try:
                await ws.send(json.dumps({"type": "session-ended"}))
            except Exception:
                pass
            return
        # A brand-new viewer relationship (not a resume of the approved viewer) must earn
        # consent afresh — forget any prior approval and clear a stale local-end.
        if not is_resume:
            self._viewer_approved = False
            self._ended = False
        # A fresh viewer: clear any leftover per-session input state.
        self.ended_locally = False
        self._left_reported = False
        self._blocked_btns.clear()
        self._pressed_btns.clear()
        self._last_blockrects = None  # force a fresh blockrects send to this viewer
        # Decide consent. The same approved viewer resuming (by vid on our own reconnect,
        # or by vtok across the viewer's own reconnect — see above) is re-admitted silently;
        # it already earned trust, so no prompt and no PIN. A fresh viewer under auto-accept
        # must present the PIN (if one is set) before it is admitted; everyone else — a
        # first-time viewer with auto-accept off, or a different code-holder who took over
        # the slot — is prompted for manual approval.
        self._pin_superseded = False
        # Snapshot (auto_accept, pin) with a single read of each, and FAIL SAFE: if
        # auto-accept is on but somehow no PIN is set, fall back to the manual prompt
        # rather than silently admitting (never weaken the gate to "code only").
        auto = self.app.auto_accept
        pin = self.app.pin
        if is_resume:
            allowed = True
        elif auto and pin:
            allowed = await self._challenge_pin(ws, pin)
        else:
            allowed = await self.loop.run_in_executor(None, self._ask_approval)
        if not allowed:
            # Make sure no stream survives a denial (defense in depth: the lock already
            # prevents a concurrent task from starting one under us).
            await self._stop_stream()
            # If our link dropped (or this is no longer the current socket) while the
            # owner was deciding, the approval unblocked because the drop force-closed
            # the dialog — not because the owner denied. Likewise a PIN challenge that was
            # cancelled (viewer left / superseded) must not fire a 'denied' at whoever now
            # holds the slot. In those cases the connection is gone / re-served, so don't
            # send 'denied' or flash a spurious 'Denied' status over the reconnection.
            if ws is self.ws and not self._link_down and not self._pin_superseded:
                try:
                    await ws.send(json.dumps({"type": "denied"}))
                except Exception:
                    pass
                self.app.post(self.app.on_denied)
            return
        self._viewer_approved = True  # admitted: re-serve silently across our reconnect
        if not is_resume:
            # "Automated" detection (S1): a fresh viewer admitted via the PIN challenge is an
            # unattended session -> eligible for SILENT elevation; a manually-approved viewer is not.
            # A resume keeps the original session's flag (the same viewer coming back).
            self._pin_session = bool(auto and pin)
        # T3 (client-scoped elevation, S1): if capture is elevated and THIS viewer is a DIFFERENT browser
        # than the one that elevated (a positively different stable vtok), drop to the USER worker so the
        # elevation is NOT inherited. ONLY a positive different-identity de-elevates: the owner's own
        # reconnect/stall churn (same vtok, or an unknown/None vtok) keeps elevation, so this never
        # breaks a live secure-desktop session (the regression it replaces). De-elevation is silent.
        if (getattr(self, "_capture_elevated", False) and self.vchild
                and vtok is not None and getattr(self, "_elev_owner_vtok", None) is not None
                and vtok != self._elev_owner_vtok):
            try:
                self.vchild.deelevate_capture()
            except Exception:
                pass
        self._approved_vid = vid      # ...this exact viewer socket (our own reconnect), ...
        if vtok is not None:
            self._approved_vtok = vtok  # ...and this viewer's stable token (its reconnect)
        # Tell the viewer the monitor list so it can build its <video> elements.
        try:
            await ws.send(json.dumps({
                "type": "monitors",
                "monitors": [
                    {"i": m["i"], "w": m["width"], "h": m["height"]}
                    for m in self.monitors
                ],
            }))
        except Exception:
            return
        self.streaming = True
        self._reneg_attempts = 0           # fresh session: full media self-heal budget
        self._wheel_accum["x"] = self._wheel_accum["y"] = 0.0  # no carried scroll fraction
        self._start_print_watcher()        # catch redirected-printer jobs (remote->local printing)
        # Advertise optional capabilities so a newer viewer enables its clipboard/file UI
        # only against an agent that supports them (older agents just ignore these types).
        try:
            await ws.send(json.dumps({"type": "caps", "clip": True, "file": True, "printer": True}))
        except Exception:
            pass
        # Start the video SOURCE, then open the WebRTC connection. Preferred: the child
        # process (pre-spawned at startup) that captures + VP8-encodes on its own GIL, so
        # this process's loop stays free for input even while the encoder is busy — begin()
        # just arms it, so the first frame is immediate. If the child isn't available
        # (blocked by AV, or it died while idle and a respawn fails), fall back to the
        # in-process CaptureManager so video still works — exactly the old behaviour.
        self._using_vchild = False
        self.capture = None
        if not getattr(self.args, "no_video_subprocess", False):
            # Wait out the startup pre-spawn if it's still in flight (usually already done,
            # since it overlapped the server handshake).
            if self._prespawn_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(self._prespawn_task), timeout=12)
                except Exception:
                    pass
            vc = self.vchild
            if vc is not None:
                if not vc.alive():          # died while idle: respawn (one-off delay)
                    self._video_child_ok = await self.loop.run_in_executor(None, vc.spawn)
                if vc.alive() and vc.begin():
                    self._using_vchild = True
        if not self._using_vchild:
            self.capture = CaptureManager(self)
            self.capture.start()
        ok = await self._start_webrtc(ws)
        if not ok:
            await self._stop_stream()
            self._report_peer_left(False)
            return
        # Blockrects used to piggyback on the capture loop; now its own task.
        self.blockrects_task = asyncio.create_task(blockrects_loop(ws, self))
        self.app.post(self.app.on_connected)

    async def _start_webrtc(self, ws):
        """Build the peer connection: one send-only video track per monitor, create
        the offer (aiortc gathers ICE non-trickle, so candidates ride in the SDP),
        and send it with a mid->monitor map. Returns False on failure."""
        try:
            ice = await self.loop.run_in_executor(
                None,
                lambda: request_ice_servers(self._http_base, self.ssl_ctx, self.code),
            )
            servers = [
                RTCIceServer(
                    urls=s.get("urls"),
                    username=s.get("username"),
                    credential=s.get("credential"),
                )
                for s in ice
                if s.get("urls")
            ]
            self.pc = RTCPeerConnection(RTCConfiguration(iceServers=servers))

            @self.pc.on("connectionstatechange")
            async def _on_conn_state():
                pc = self.pc
                if not pc or not self.streaming:
                    return
                if pc.connectionState == "connected":
                    # Media is flowing. Refresh the self-heal budget so a LATER failure
                    # (the next credential/allocation expiry) gets a full set of rebuild
                    # attempts of its own rather than inheriting this one's count.
                    self._reneg_attempts = 0
                    return
                if pc.connectionState in ("failed", "closed"):
                    # If OUR link to the server is interrupted (reconnecting), the media
                    # failing is part of that same drop — don't tear the session down as
                    # "viewer left". The reconnect flow re-serves when the link returns;
                    # a genuine viewer departure instead arrives as a relayed peer-left.
                    if self._link_down:
                        return
                    # Media failed but the control link isn't CONFIRMED down yet. On a
                    # whole-network drop (the shared computer loses internet) ICE can reach
                    # "failed" within a second or two — ahead of the heartbeat's ~3s
                    # confirmation. So wait briefly: if the heartbeat flags the control link
                    # down, defer and let the reconnect flow drive the warn + re-serve.
                    for _ in range(int(HB_INTERRUPT_SECS / 0.25) + 2):
                        await asyncio.sleep(0.25)
                        if self._link_down or not self.streaming or self.pc is not pc:
                            return
                    if self._link_down or self.pc is not pc:
                        return
                    # The media path died on its own but our control link is healthy — the
                    # classic "stable session drops after ~15 min" (a TURN allocation
                    # expiring, an ICE path dropping). REBUILD the media with fresh
                    # ICE/TURN credentials and a new offer so the session self-heals; only
                    # if the rebuild gives up do we fall back to ending it as viewer-gone.
                    if await self._renegotiate_media(pc):
                        return
                    await self._stop_stream()
                    self._report_peer_left(False)

            # Low-latency INPUT path: a data channel carries the viewer's mouse/keyboard
            # events peer-to-peer (the same fast path as the video) instead of the
            # Cloudflare-relayed WebSocket, whose data-center detour is the dominant input
            # delay once the video is tight. The agent (offerer) creates it so it rides the
            # existing offer; the viewer sends input on it when open and falls back to the
            # WS otherwise. Input still ALSO works over the WS (see _handle_msg), so an old
            # viewer or a not-yet-open channel degrades gracefully.
            dc = self.pc.createDataChannel("input")
            self._input_dc = dc

            @dc.on("message")
            def _on_input_dc(message):
                # Runs on the net loop. A tiny {"t":"ping","ts":...} is a latency probe:
                # echo it straight back so the viewer can measure the input round-trip.
                # Anything else is a real input event, applied exactly like the WS path.
                try:
                    ev = json.loads(message)
                except Exception:
                    return
                if ev.get("t") == "ping":
                    try:
                        dc.send(message)
                    except Exception:
                        pass
                    return
                self._apply_input(ev)

            for m in self.monitors:
                track = (PreEncTrack(self, m["i"]) if self._using_vchild
                         else ScreenTrack(self, m["i"]))
                self.pc.addTrack(track)

            # Audio: one track for the remote's system output (WASAPI loopback), one for its mic.
            # Always offered, but silent until the viewer toggles each on (see _set_audio) — nothing
            # is captured and the mic never opens without an explicit request.
            self._audio_tracks = {}
            for _src in ("system", "mic"):
                _atr = AudioCaptureTrack(_src)
                self._audio_tracks[_src] = _atr
                self.pc.addTrack(_atr)

            # With the child (pre-encoded) path, aiortc never re-encodes, so a viewer's
            # keyframe request (PLI/FIR -> sender._send_keyframe) must be forwarded to the
            # child or the viewer never gets a decodable frame. Wrap each video sender's
            # _send_keyframe to also ask the child, then flush stale packets and request an
            # initial keyframe so this (possibly rebuilt) connection starts clean.
            if self._using_vchild and self.vchild is not None:
                vc = self.vchild
                h264 = vc.codec_family == "h264"
                fwd_cls = _ForwardingH264Encoder if h264 else _ForwardingVp8Encoder
                # The child encodes H264, not VP8, so the SDP must negotiate H264 (aiortc
                # offers both and the browser would otherwise pick VP8). Restrict each video
                # transceiver to the H264 (constrained-baseline, 42001f) the child produces.
                if h264:
                    try:
                        caps = [c for c in RTCRtpSender.getCapabilities("video").codecs
                                if c.mimeType == "video/H264"]
                        for tcv in self.pc.getTransceivers():
                            tr = tcv.sender.track if tcv.sender else None
                            if getattr(tr, "mi", None) is not None and caps:
                                tcv.setCodecPreferences(caps)
                    except Exception:
                        pass
                for sender in self.pc.getSenders():
                    tr = sender.track
                    mi = getattr(tr, "mi", None)
                    if mi is None:
                        continue
                    orig = sender._send_keyframe
                    def _wrapped(orig=orig, mi=mi):
                        try:
                            orig()
                        except Exception:
                            pass
                        vc.request_keyframe(mi)
                    sender._send_keyframe = _wrapped
                    # Adapt the child's encode bitrate to the viewer's REMB estimate by
                    # pre-installing the matching forwarding encoder (only when the user
                    # hasn't pinned --bitrate). Keeps aiortc's pack() path for pre-encoded data.
                    if self.args.bitrate is None:
                        try:
                            sender._RTCRtpSender__encoder = fwd_cls(
                                lambda bps, mi=mi: vc.set_bitrate(mi, bps))
                        except Exception:
                            pass
                vc.flush_and_keyframe()

            await self.pc.setLocalDescription(await self.pc.createOffer())
            self._apply_bitrate()

            mids = {}
            audio_mids = {}
            for tcv in self.pc.getTransceivers():
                track = tcv.sender.track if tcv.sender else None
                mi = getattr(track, "mi", None)
                ak = getattr(track, "audio_kind", None)
                if mi is not None and tcv.mid is not None:
                    mids[tcv.mid] = mi
                elif ak is not None and tcv.mid is not None:
                    audio_mids[tcv.mid] = ak    # mid -> "system" | "mic" (mirrors the video mids)

            sdp = self.pc.localDescription.sdp
            if (self._using_vchild and self.vchild is not None
                    and self.vchild.codec_family == "h264"):
                sdp = _bump_h264_level(sdp)
            await ws.send(json.dumps({
                "type": "webrtc-offer",
                "sdp": sdp,
                "mids": mids,
                "audioMids": audio_mids,
            }))
            return True
        except Exception:
            return False

    async def _renegotiate_media(self, failed_pc):
        """A mid-session WebRTC media failure with a HEALTHY control link: tear down the
        dead peer connection (keeping the capture and the approved viewer) and build a
        fresh one with new ICE/TURN credentials, sending a new offer the viewer answers.

        Returns True if a rebuild offer was sent — the session continues and the new pc's
        own connectionstatechange drives recovery (or the next attempt) — or False if we
        should give up: the budget (MEDIA_REOFFER_MAX) is spent, the session is ending, or
        the rebuild couldn't start. The bound stops a permanently-broken path from looping."""
        if (not self.streaming or self.ws is None or self.pc is not failed_pc
                or self._link_down or self._ended):
            return False
        if self._reneg_attempts >= MEDIA_REOFFER_MAX:
            return False  # keeps failing; let the caller end the session as viewer-gone
        self._reneg_attempts += 1
        self._media_gen += 1
        gen = self._media_gen
        ws = self.ws
        # Close the dead pc — its UDP sockets first, so close() can't wedge the net loop
        # (see _stop_stream) — but leave self.capture and the blockrects task running.
        old = self.pc
        self.pc = None
        if old is not None:
            _force_close_ice_sockets(old)
            try:
                await asyncio.wait_for(old.close(), timeout=HB_INTERRUPT_SECS)
            except Exception:
                pass
        # A newer rebuild / teardown / reconnect superseded us while we closed the old pc:
        # it now owns the session, so report success without ending anything ourselves.
        if (gen != self._media_gen or not self.streaming or ws is not self.ws
                or self._link_down or self._ended):
            return True
        return await self._start_webrtc(ws)

    def _apply_bitrate(self):
        """Best-effort per-sender max bitrate from --bitrate (kbps). aiortc may not
        honor it on every version; failures are harmless (congestion control still
        adapts)."""
        if not self.args.bitrate or not self.pc:
            return
        for sender in self.pc.getSenders():
            try:
                params = sender.getParameters()
                if params and params.encodings:
                    for enc in params.encodings:
                        enc.maxBitrate = int(self.args.bitrate) * 1000
                    asyncio.ensure_future(sender.setParameters(params))
            except Exception:
                pass

    async def _add_remote_candidate(self, c):
        """Add a trickled ICE candidate from the viewer (the browser trickles its
        own; the agent gathered non-trickle, so this is the only trickle path)."""
        if not self.pc or not c:
            return
        cand = c.get("candidate")
        if not cand:
            return  # end-of-candidates marker
        try:
            sdp = cand.split(":", 1)[1] if cand.startswith("candidate:") else cand
            ice = candidate_from_sdp(sdp)
            ice.sdpMid = c.get("sdpMid")
            ice.sdpMLineIndex = c.get("sdpMLineIndex")
            await self.pc.addIceCandidate(ice)
        except Exception:
            pass

    async def _challenge_pin(self, ws, pin):
        """Auto-accept is on with a PIN set: admit only a viewer that presents it.

        Returns True to admit, False to deny. We send `pin-required`, then read the
        viewer's `pin` answers (delivered via _pin_queue from _handle_msg) and compare in
        constant time. Hardening:
          - brute force is bounded by a CUMULATIVE wrong-answer count that survives
            reconnects; once it reaches PIN_LOCKOUT the agent refuses every challenge for a
            cooldown that DOUBLES on each repeat lockout (up to PIN_COOLDOWN_MAX_S), and the
            owner is alerted — so a code-holder can't grind the PIN at a fixed rate.
          - the WHOLE challenge has one wall-clock deadline (PIN_TIMEOUT_S), so a drip of
            wrong answers can't hold the viewer-admission lock open indefinitely.
          - the wait is cancellable: if the viewer leaves (peer-left) or a newer viewer
            supersedes it, _pin_cancel is set and we bail without a spurious 'denied'.
          - a non-ASCII / malformed answer counts as a wrong attempt (never crashes the
            compare). The PIN itself is never logged or echoed."""
        now = self.loop.time()
        if self._pin_fails >= PIN_LOCKOUT:
            if now < self._pin_lock_until:
                return False          # still cooling down from too many wrong PINs
            self._pin_fails = 0       # cooldown elapsed — allow guesses again (backoff kept)
        self._pin_queue = asyncio.Queue()
        self._pin_cancel = asyncio.Event()
        self._pin_superseded = False
        deadline = self.loop.time() + PIN_TIMEOUT_S
        try:
            try:
                await ws.send(json.dumps({"type": "pin-required", "len": len(pin)}))
            except Exception:
                return False
            while True:
                remaining = deadline - self.loop.time()
                if remaining <= 0:
                    return False      # whole-challenge deadline hit
                getter = asyncio.ensure_future(self._pin_queue.get())
                canceller = asyncio.ensure_future(self._pin_cancel.wait())
                try:
                    done, _ = await asyncio.wait(
                        {getter, canceller}, timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in (getter, canceller):
                        if not task.done():
                            task.cancel()
                if canceller in done:
                    self._pin_superseded = True
                    return False      # viewer left / superseded: bail without 'denied'
                if getter not in done:
                    return False      # timed out waiting for an answer
                sub = getter.result()
                if ws is not self.ws or self._link_down:
                    return False      # our link dropped while we waited
                ok = False
                if isinstance(sub, str) and sub.isascii():
                    try:
                        ok = secrets.compare_digest(sub, str(pin))
                    except Exception:
                        ok = False    # defensive: never let a bad value crash the compare
                if ok:
                    self._pin_fails = 0
                    self._pin_backoff = 0
                    return True
                self._pin_fails += 1
                if self._pin_fails >= PIN_LOCKOUT:
                    cooldown = min(PIN_COOLDOWN_S * (2 ** self._pin_backoff),
                                   PIN_COOLDOWN_MAX_S)
                    self._pin_backoff += 1
                    self._pin_lock_until = self.loop.time() + cooldown
                    self.app.post(self.app.on_pin_blocked)  # alert the owner
                    return False      # too many wrong PINs: lock out and deny
                left = PIN_LOCKOUT - self._pin_fails
                try:
                    await ws.send(json.dumps({"type": "pin-bad", "left": left}))
                except Exception:
                    return False
        finally:
            self._pin_queue = None
            self._pin_cancel = None

    def _ask_approval(self):
        ev = threading.Event()
        box = {"ok": False}
        self.app.post(lambda: self.app.show_approval(ev, box))
        ev.wait()
        return box["ok"]

    def _set_wanted(self, monitors):
        """Set the monitors the agent currently streams. Keep only valid, in-range
        indices; if the result is empty, fall back to streaming all monitors."""
        valid = {m["i"] for m in self.monitors}
        req = []
        for i in (monitors or []):
            try:
                i = int(i)
            except (TypeError, ValueError):
                continue
            if i in valid and i not in req:
                req.append(i)
        self.wanted = req if req else [m["i"] for m in self.monitors]
        # With the child encoder, tell it which monitors to stream at full fps (the
        # in-process CaptureManager reads self.wanted directly, so needs no notify).
        if self.vchild is not None:
            self.vchild.set_wanted(self.wanted)

    def _set_audio(self, source, on):
        """Viewer toggled the remote's system output ('system') or microphone ('mic'). Open or close
        just that capture; both default OFF, so nothing is recorded — and the mic never opens — until
        the viewer explicitly turns it on here."""
        tracks = getattr(self, "_audio_tracks", None)
        if not tracks:
            return
        tr = tracks.get(source)
        if tr is not None:
            try:
                tr.enable(on)
            except Exception:
                pass
            # Show the person at the remote that their audio/mic is being shared (GUI thread).
            try:
                self.app.post(lambda s=source, o=bool(on): self.app.on_audio_state(s, o))
            except Exception:
                pass

    def scale_for(self, width):
        """Per-monitor downscale factor based on --scale / --max-width."""
        if self.args.scale:
            return self.args.scale
        if width > 0:
            return min(1.0, self.args.max_width / width)
        return 1.0

    async def _stop_stream(self):
        self.streaming = False
        self._release_held_buttons()
        for _tr in getattr(self, "_audio_tracks", {}).values():
            try:
                _tr.enable(False)   # stop capture + close the mic / loopback when the session ends
            except Exception:
                pass
        self._audio_tracks = {}
        self._reset_transfers()  # discard any in-flight file transfers for this session
        if self.blockrects_task:
            self.blockrects_task.cancel()
            try:
                await self.blockrects_task
            except (asyncio.CancelledError, Exception):
                # Awaiting a cancelled task re-raises CancelledError, which is a
                # BaseException and would otherwise escape "except Exception",
                # skipping on_peer_left and leaving the UI stuck on "Connected".
                pass
            self.blockrects_task = None
        if self.pc:
            pc = self.pc
            self.pc = None
            # Drop the peer connection's UDP sockets BEFORE closing it. On a whole-network
            # drop (the shared computer loses internet) aiortc's pc.close() blocks for a
            # long time waiting on sockets that are open but unreachable — which freezes
            # this net thread's event loop, so the heartbeat never detects the drop (no
            # warning) and the reconnect never runs. Closing the sockets first makes
            # close() return promptly; wait_for bounds it as a backstop either way.
            _force_close_ice_sockets(pc)
            try:
                await asyncio.wait_for(pc.close(), timeout=HB_INTERRUPT_SECS)
            except Exception:
                pass
        if self.capture:
            cap = self.capture
            self.capture = None
            try:
                await asyncio.wait_for(
                    self.loop.run_in_executor(None, cap.stop), timeout=HB_INTERRUPT_SECS)
            except Exception:
                pass
        if self._using_vchild and self.vchild is not None:
            # End the session but KEEP the child spawned and idle, so the next session
            # starts instantly. end_capture() is quick (a control message + queue drain).
            self._using_vchild = False
            try:
                self.vchild.end_capture()
            except Exception:
                pass

    def _release_held_buttons(self):
        """Release any mouse button the remote pressed but didn't release (e.g. the
        viewer disconnected mid-drag), so it can't stay stuck down on this machine."""
        # When elevated / raw-capturing we FORWARD input to a cap-worker, so the WORKER is the
        # injector and holds the keys — releasing on our own pynput below is a no-op for the stuck
        # key. Tell the worker to release: a viewer drop does NOT drop the main<->worker link, so
        # the worker's own drop-release would not fire. Without this a modifier held when the viewer
        # dropped stays down in the worker and later letters act as shortcuts ("can't type letters").
        if self._input_wsock is not None and getattr(self.args, "raw_capture", False):
            try:
                self._send_to_input_worker({"t": "release-all"})
            except Exception:
                pass
        for b in list(self._pressed_btns):
            try:
                mouse.release(BUTTONS.get(b, Button.left))
            except Exception:
                pass
        self._pressed_btns.clear()
        self._blocked_btns.clear()
        # Same for keyboard keys injected on the LOCAL path (non-elevated, no worker): a
        # modifier left held would make subsequent letters act as shortcuts.
        for k in list(self._pressed_keys):
            try:
                keyboard.release(k)
            except Exception:
                pass
        self._pressed_keys.clear()


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #

class RoundedButton(tk.Canvas):
    """A rounded-corner button drawn on a Canvas that AUTO-SIZES to its own
    label.

    The canvas is sized from live tkinter.font measurements (text pixels) plus
    padding rather than from hardcoded pixels. Canvas item coordinates and
    ``font.measure()`` are both expressed in real pixels, so they track each
    other at any Tk scaling / Windows DPI: the label can never overrun the
    canvas and stays centered. Height is derived from the font metrics alone, so
    every button sharing a font/padding is exactly the same height regardless of
    its label; ``set_width`` lets callers give two buttons a matching width.
    """

    def __init__(self, parent, text, bg, fg, command=None,
                 radius=14, pad_x=22, pad_y=12, min_width=120,
                 font=None, parent_bg=CARD, hover_outline=None, border=None):
        super().__init__(parent, bg=parent_bg, highlightthickness=0, bd=0,
                         takefocus=0)
        self.command = command
        # Hover/press feedback mirroring the web buttons: a brand-colored border
        # fades in on hover, the fill lifts slightly, and it darkens while pressed.
        self._hover_outline = BRAND if hover_outline is None else hover_outline
        # Optional resting border (like the web .btn's 1px --border), so low-contrast
        # fills still read as a button against the surface behind them.
        self._border = border
        self._hover_t = 0.0
        self._hover_target = 0.0
        self._hover_anim = None
        self._pressed = False
        # NOTE: never assign to self._w / self._h — tkinter reserves self._w for
        # the widget's Tcl command name. Custom fields use different names.
        self._radius = radius
        self._pad_x = pad_x
        self._pad_y = pad_y
        self._min_width = min_width
        self._bg, self._fg, self._text = bg, fg, text
        # Home (fully-shown) colors, kept so set_fade() can animate toward them.
        self._home_bg, self._home_fg, self._home_parent_bg = bg, fg, parent_bg
        # A concrete Font object so measure()/metrics() match what is drawn.
        if font is None:
            self._font = tkfont.Font(family="Segoe UI Semibold", size=13)
        elif isinstance(font, tkfont.Font):
            self._font = font
        else:
            self._font = tkfont.Font(font=font)
        self._req_w = 0
        self._bw = 0
        self._bh = 0
        self._measure()
        self._render()
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Destroy>", self._on_destroy)
        self.configure(cursor="hand2")

    def _on_destroy(self, _e):
        # Cancel a pending hover animation so its after-callback can't fire against
        # the destroyed widget ("invalid command name").
        if self._hover_anim is not None:
            try:
                self.after_cancel(self._hover_anim)
            except Exception:
                pass
            self._hover_anim = None

    def _measure(self):
        text_w = self._font.measure(self._text)
        text_h = self._font.metrics("linespace")
        self._req_w = text_w + 2 * self._pad_x
        self._bh = text_h + 2 * self._pad_y
        self._bw = max(self._req_w, self._min_width)
        self.configure(width=self._bw, height=self._bh)

    @property
    def req_width(self):
        """Natural width (measured text + horizontal padding), in pixels."""
        return self._req_w

    def set_width(self, width):
        """Widen the button to a shared width (never below its own text need)."""
        self._bw = max(int(width), self._req_w)
        self.configure(width=self._bw)
        self._render()

    def _round_rect(self, x1, y1, x2, y2, r, **kw):
        points = [
            x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
            x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
            x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
        ]
        return self.create_polygon(points, smooth=True, **kw)

    def _display_fill(self):
        f = self._bg
        if self._pressed:
            return _lerp_hex(f, "#000000", 0.14)   # darken while pressed
        if self._hover_t > 0:
            return _lerp_hex(f, "#ffffff", 0.12 * self._hover_t)  # lift on hover
        return f

    def _render(self):
        self.delete("all")
        r = max(0, min(self._radius, self._bh // 2 - 1, self._bw // 2 - 1))
        fill = self._display_fill()
        # Brand-colored border fades in on hover; at rest use the optional resting
        # border (or the fill, i.e. invisible, when none was set). Width 2.
        if self._hover_t > 0:
            outline = _lerp_hex(fill, self._hover_outline, self._hover_t)
        elif self._border is not None:
            outline = self._border
        else:
            outline = fill
        self._round_rect(1, 1, self._bw - 1, self._bh - 1, r,
                         fill=fill, outline=outline, width=2)
        self.create_text(self._bw / 2, self._bh / 2, text=self._text,
                         fill=self._fg, font=self._font)

    def _on_press(self, _e):
        self._pressed = True
        self._render()

    def _on_release(self, e):
        was = self._pressed
        self._pressed = False
        self._render()
        inside = 0 <= e.x <= self._bw and 0 <= e.y <= self._bh
        if was and inside and self.command:
            self.command()

    def _set_hover(self, on):
        self._hover_target = 1.0 if on else 0.0
        if self._hover_anim is None:
            self._hover_step()

    def _hover_step(self):
        self._hover_anim = None
        cur, tgt = self._hover_t, self._hover_target
        d = tgt - cur
        if abs(d) < 0.08:
            self._hover_t = tgt
            self._render()
            return
        self._hover_t = cur + d * 0.4
        self._render()
        try:
            self._hover_anim = self.after(16, self._hover_step)
        except Exception:
            self._hover_t = tgt
            self._render()

    def set_command(self, command):
        self.command = command

    def set_text(self, text):
        self._text = text
        self._measure()
        self._render()

    def set_fade(self, t, bg0=None):
        """Fade the button from a start color (default: its own parent bg) toward
        its home colors: t=0 -> invisible (blends with bg0), t=1 -> full color."""
        bg0 = self._home_parent_bg if bg0 is None else bg0
        self._bg = _lerp_hex(bg0, self._home_bg, t)
        self._fg = _lerp_hex(bg0, self._home_fg, t)
        try:
            self.configure(bg=_lerp_hex(bg0, self._home_parent_bg, t))
        except Exception:
            pass
        self._render()


class RoundedPanel(tk.Canvas):
    """A rounded-corner box (matching the web app's boxes) holding centered,
    possibly multi-line text. It auto-sizes to its content; set_size() lets
    callers give several panels an identical size."""

    def __init__(self, parent, text, fill, fg, font, parent_bg=BG,
                 outline=BORDER, radius=14, pad_x=22, pad_y=14,
                 min_width=0, justify="center"):
        super().__init__(parent, bg=parent_bg, highlightthickness=0, bd=0,
                         takefocus=0)
        self._fill = fill
        self._outline = outline
        self._fg = fg
        self._text = text
        self._radius = radius
        self._pad_x = pad_x
        self._pad_y = pad_y
        self._min_width = min_width
        self._justify = justify
        self._font = font if isinstance(font, tkfont.Font) else tkfont.Font(font=font)
        self._bw = 0
        self._bh = 0
        self._req_w = 0
        self._req_h = 0
        self._measure()
        self._render()

    def _measure(self):
        lines = self._text.split("\n") or [""]
        text_w = max((self._font.measure(ln) for ln in lines), default=0)
        text_h = self._font.metrics("linespace") * max(1, len(lines))
        self._req_w = text_w + 2 * self._pad_x
        self._req_h = text_h + 2 * self._pad_y
        # grow-only: never shrink below a size set earlier via set_size()
        self._bw = max(self._bw, self._req_w, self._min_width)
        self._bh = max(self._bh, self._req_h)
        self.configure(width=self._bw, height=self._bh)

    @property
    def req_width(self):
        return self._req_w

    @property
    def req_height(self):
        return self._req_h

    def set_size(self, width, height):
        self._bw = max(int(width), self._req_w)
        self._bh = max(int(height), self._req_h)
        self.configure(width=self._bw, height=self._bh)
        self._render()

    def get_text(self):
        return self._text

    def set_text(self, text):
        self._text = text
        self._measure()
        self._render()

    def _round_rect(self, x1, y1, x2, y2, r, **kw):
        points = [
            x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
            x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
            x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
        ]
        return self.create_polygon(points, smooth=True, **kw)

    def _render(self):
        self.delete("all")
        r = max(0, min(self._radius, self._bh // 2 - 1, self._bw // 2 - 1))
        self._round_rect(1, 1, self._bw - 1, self._bh - 1, r,
                         fill=self._fill, outline=self._outline)
        self.create_text(self._bw / 2, self._bh / 2, text=self._text,
                         fill=self._fg, font=self._font, justify=self._justify)


class ActionDialog(tk.Toplevel):
    """A themed confirm/consent prompt shown as ITS OWN normal window: a message
    plus a negative (left) and a positive (right) button. It opens and closes like
    a standard Windows dialog (no fade animation), and on Windows 11 it gets native
    rounded corners. Closing it with the window's X or Escape runs the negative
    action."""

    def __init__(self, parent, message, pos_text, pos_bg, pos_fg,
                 neg_text, neg_bg, neg_fg, on_pos=None, on_neg=None,
                 title_text=None, single=False, auto_ms=None):
        super().__init__(parent)
        self._single = bool(single)      # notice mode: one button, X/Escape dismiss (no negative action)
        self._auto_after = None
        # Hidden until positioned: setting a position-only geometry before the window is
        # mapped doesn't stick (it maps at 0,0), so build + size it hidden, then center it
        # over the parent with a full geometry and only then show it (also avoids a flash).
        self.withdraw()
        self._on_pos = on_pos
        self._on_neg = on_neg
        self._done = False
        self._topmost_after = None
        self.bind("<Destroy>", lambda e: self._on_destroy())
        self.title(title_text or tr("agent.window.title"))
        self.configure(bg=CARD)
        self.resizable(False, False)
        # Couple the dialog to the main window ONLY while that window is visible. A
        # `transient` of a minimized/withdrawn owner is itself withdrawn — so the prompt
        # never appears — and deiconifying it drags the owner back up. When the main window
        # is hidden (minimized or in the tray) we keep the dialog fully INDEPENDENT: it maps
        # on its own, centres on the screen (see _center) and stays topmost, without
        # disturbing the main window.
        try:
            self._over_parent = bool(parent.winfo_viewable()) and parent.winfo_width() > 1
        except Exception:
            self._over_parent = False
        if self._over_parent:
            try:
                self.transient(parent)
            except Exception:
                pass
        try:  # match the main window's icon
            if getattr(parent, "_icon_imgs", None):
                self.iconphoto(False, *parent._icon_imgs)
        except Exception:
            pass

        wrap = tk.Frame(self, bg=CARD)
        wrap.pack(padx=26, pady=22)
        tk.Label(wrap, text=message, bg=CARD, fg=TEXT,
                 font=("Segoe UI", 11, "bold"), wraplength=330,
                 justify="center").pack(pady=(0, 18))
        row = tk.Frame(wrap, bg=CARD)
        row.pack()
        bfont = tkfont.Font(family="Segoe UI Semibold", size=12)
        self.pos_btn = RoundedButton(row, pos_text, pos_bg, pos_fg, font=bfont,
                                     parent_bg=CARD, command=self._choose_pos,
                                     border=BORDER)
        if self._single:
            # Notice mode: a single acknowledging button, X/Escape just dismiss it.
            self.neg_btn = None
            self.pos_btn.set_width(max(self.pos_btn.req_width, 104))
            self.pos_btn.pack()
            self.protocol("WM_DELETE_WINDOW", self._choose_pos)
            self.bind("<Escape>", lambda e: self._choose_pos())
        else:
            self.neg_btn = RoundedButton(row, neg_text, neg_bg, neg_fg, font=bfont,
                                         parent_bg=CARD, command=self._choose_neg,
                                         border=BORDER)
            w = max(self.neg_btn.req_width, self.pos_btn.req_width, 104)
            self.neg_btn.set_width(w)
            self.pos_btn.set_width(w)
            self.neg_btn.pack(side="left", padx=8)   # negative on the left
            self.pos_btn.pack(side="left", padx=8)   # positive on the right
            self.protocol("WM_DELETE_WINDOW", self._choose_neg)
            self.bind("<Escape>", lambda e: self._choose_neg())
        self.update_idletasks()
        self._center(parent)
        self.deiconify()  # now mapped at the centered geometry
        try:
            self.lift()
            self._safe_attr("-topmost", True)
            self._topmost_after = self.after(
                500, lambda: self._safe_attr("-topmost", False))
            self.grab_set()
            self.bell()
        except Exception:
            pass
        if auto_ms:
            try:
                self._auto_after = self.after(int(auto_ms), self._choose_pos)  # notice auto-dismisses
            except Exception:
                pass

    def _safe_attr(self, name, val):
        try:
            self.attributes(name, val)
        except Exception:
            pass

    def _center(self, parent):
        """Center the dialog over the parent window when it is visible; otherwise — the
        parent is minimized to the taskbar or hidden in the tray — center on the SCREEN, so
        the prompt is seen without having to restore the main window. Sets a FULL geometry
        (size + position) while hidden so it sticks when the window is shown."""
        try:
            self.update_idletasks()
            w, h = self.winfo_reqwidth(), self.winfo_reqheight()
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            # Same decision as the transient coupling above: over the parent only when it is
            # visible, otherwise on the screen centre.
            if getattr(self, "_over_parent", False):
                pw, ph = parent.winfo_width(), parent.winfo_height()
                px, py = parent.winfo_rootx(), parent.winfo_rooty()
                x = px + (pw - w) // 2
                y = py + (ph - h) // 2
            else:
                x = (sw - w) // 2
                y = (sh - h) // 2
            x = max(0, min(x, sw - w))  # keep fully on screen
            y = max(0, min(y, sh - h))
            self.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            pass

    def _on_destroy(self):
        # Cancel the pending topmost-reset so it can't fire against the destroyed
        # window ("invalid command name").
        if self._topmost_after is not None:
            try:
                self.after_cancel(self._topmost_after)
            except Exception:
                pass
            self._topmost_after = None
        if self._auto_after is not None:
            try:
                self.after_cancel(self._auto_after)
            except Exception:
                pass
            self._auto_after = None

    def _choose_pos(self):
        self._finish(self._on_pos)

    def _choose_neg(self):
        self._finish(self._on_neg)

    def _finish(self, cb):
        if self._done:
            return
        self._done = True
        try:
            self.grab_release()
        except Exception:
            pass
        if cb:
            try:
                cb()
            except Exception:
                pass
        try:
            self.destroy()
        except Exception:
            pass


class RoundedBanner(tk.Canvas):
    """Full-width top strip with square top corners and rounded BOTTOM corners,
    centered text, and a color-based fade in/out via set_fade_colors()."""

    def __init__(self, parent, parent_bg, fill, fg, font, radius=16):
        super().__init__(parent, bg=parent_bg, highlightthickness=0, bd=0,
                         takefocus=0)
        self._pbg = parent_bg
        self._radius = radius
        self._font = font if isinstance(font, tkfont.Font) else tkfont.Font(font=font)
        self._text = ""
        self._cur_fill = fill
        self._cur_fg = fg
        self.bind("<Configure>", lambda e: self._redraw())

    @staticmethod
    def _two_lines(text):
        """Split one line into two balanced lines at the space nearest the middle,
        keeping any leading bullet on the first line. Unchanged if it has no space."""
        s = text.strip()
        spaces = [i for i, c in enumerate(s) if c == " " and i > 0]
        if not spaces:
            return s
        mid = len(s) / 2
        best = min(spaces, key=lambda i: abs(i - mid))
        return s[:best] + "\n" + s[best + 1:]

    def set_text(self, text):
        self._text = self._two_lines(text)
        self._redraw()

    def set_fade_colors(self, fill, fg):
        self._cur_fill = fill
        self._cur_fg = fg
        self._redraw()

    def _redraw(self):
        self.delete("all")
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 2 or h <= 2:
            return
        r = max(0, min(self._radius, h - 1, w // 2 - 1))
        # Top corners sharp (points repeated), bottom corners rounded (smoothed).
        pts = [
            0, 0, 0, 0, 0, 0,
            w, 0, w, 0, w, 0,
            w, h - r,
            w, h, w - r, h,
            r, h, 0, h,
            0, h - r,
        ]
        self.create_polygon(pts, smooth=True, fill=self._cur_fill,
                            outline=self._cur_fill)
        self.create_text(w / 2, h / 2, text=self._text, fill=self._cur_fg,
                         font=self._font, justify="center")


class App:
    def __init__(self, args):
        self.args = args
        # Auto-accept persists across launches: the --auto-accept flag OR the saved
        # preference turns it on, so a computer left on auto-accept comes back up that way.
        self.auto_accept = bool(args.auto_accept) or _load_auto_pref()
        # PIN that gates auto-accept (generated whenever auto-accept is on; None when off).
        # A fresh viewer must present it to be admitted silently (see NetClient._challenge_pin).
        # With auto-accept on we REUSE the saved PIN so a browser's remembered PIN still
        # matches after a restart; only without a saved one do we mint a fresh PIN.
        if self.auto_accept:
            saved = _load_stable()
            self.pin = (saved.get("pin") if saved and saved.get("pin") else None) or _new_pin()
        else:
            self.pin = None
        self.q = queue.Queue()
        self.client = None
        self._anims = {}  # key -> pending after-id, for cancellable fade animations
        self._theme_choice = _THEME_CHOICE
        self._code = None            # last session code (kept across theme rebuilds)
        self._http_base = None
        self._status_text = ""
        self._status_role = "muted"
        self._connected = False      # a viewer is actively connected (streaming)
        self._approval_dialog = None
        self._interrupt_dialog = None  # the "connection interrupted" Wait/Cut dialog
        self._interrupt_grace = None   # after() id: delay before the dialog first shows
        self._interrupt_reask = None   # after() id for re-asking 10s after "Wait"
        self._window_rects = ()      # our windows' screen rects (main + any dialog);
        #                              injected clicks on them are ignored, but only where
        #                              one of our windows is actually the top-most window
        #                              (see _click_on_agent — a click on another window that
        #                              covers us is allowed through).
        self._agent_foreground = False  # an agent window has OS focus -> drop injected keys
        self._clip_seq = None         # last OS clipboard sequence number we reconciled;
        #                               a change means the local clipboard changed, and we
        #                               set it to our own writes so they don't echo back.
        self._clip_after = None       # after() id for the clipboard poll loop

        self.root = tk.Tk()
        self.root.title(tr("agent.window.title"))
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        # The window/taskbar icon and the header logo image are theme-independent,
        # so they are created once here; the rest of the UI is (re)built by
        # _build_ui(), which also runs on a live theme switch.
        self._icon_imgs = []
        for _b in (LOGO_ICONS_B64 or []):
            try:
                self._icon_imgs.append(tk.PhotoImage(data=_b))
            except Exception:
                pass
        if self._icon_imgs:
            try:
                self.root.iconphoto(True, *self._icon_imgs)
            except Exception:
                pass
        self._logo_small = None
        if LOGO_HEADER_B64:
            try:
                self._logo_small = tk.PhotoImage(data=LOGO_HEADER_B64)
            except Exception:
                self._logo_small = None

        self._drain_after = None
        self.tray = None
        self._build_ui()
        # Refresh our window rects / focus state immediately on move/resize/focus
        # change (the 80ms drain is only the backstop), so the click/key filter
        # can't be beaten by a fast window move.
        for _seq in ("<Configure>", "<FocusIn>", "<FocusOut>"):
            self.root.bind(_seq, lambda e: self._update_window_rects(), add="+")
        self._update_window_rects()
        self._drain_after = self.root.after(80, self._drain)
        # Create the system-tray icon once the UI exists (best-effort; see _build_tray).
        self._build_tray()

    def _build_ui(self):
        """Build (or, on a live theme switch, rebuild) the themed widgets. It reads
        the current theme color globals, so it reflects the active theme each time."""
        self.root.configure(bg=BG)
        self.root.resizable(True, True)  # relaxed for measurement; locked at the end

        if self._logo_small is not None:
            self.title_label = tk.Label(
                self.root, image=self._logo_small, text="  Audiobus Remote",
                compound="left", bg=BG, fg=BRAND, font=("Segoe UI Semibold", 16),
            )
        else:
            self.title_label = tk.Label(
                self.root, text="◇ Audiobus Remote", bg=BG, fg=BRAND,
                font=("Segoe UI Semibold", 16),
            )
        self.title_label.pack(pady=(18, 2))
        self.subtitle = tk.Label(
            self.root, text=tr("agent.subtitle"), bg=BG, fg=MUTED,
            font=("Segoe UI", 9),
        )
        self.subtitle.pack()

        # Reserve two lines so a long status (e.g. "Viewer disconnected. Waiting
        # for someone to connect…") wraps to fit the fixed-width window without
        # shifting the layout; short messages just use the first line.
        self.status = tk.Label(
            self.root, text=tr("agent.status.starting"), bg=BG, fg=MUTED, font=("Segoe UI", 10),
            wraplength=250, justify="center", height=2,
        )
        self.status.pack(pady=(14, 6))

        tk.Label(
            self.root, text=tr("agent.sessionCode"), bg=BG, fg=MUTED,
            font=("Segoe UI", 8, "bold"),
        ).pack()
        # Session-code box: rounded, near-black, big monospace code. padx=32
        # reproduces the previous version's box width, which is the target size
        # for both boxes.
        # Same fill as the "Connect at:" box (CARD) so both read as boxes against
        # the window background in light and dark themes.
        self.code_panel = RoundedPanel(
            self.root, "··········", fill=CARD, fg=TEXT,
            font=("Consolas", 26, "bold"), parent_bg=BG, outline=BORDER,
            pad_x=32, pad_y=14,
        )
        self.code_panel.pack(pady=(4, 6))

        # Copy button: rounded, brand-blue so it stands out (always active — the
        # copy_code handler ignores clicks while the code is still a placeholder).
        self.copy_btn = RoundedButton(
            self.root, tr("agent.btn.copy"), BRAND, COPY_FG, command=self.copy_code,
            font=("Segoe UI Semibold", 10), min_width=130, parent_bg=BG,
        )
        self.copy_btn.pack(pady=(2, 2))

        # Both boxes take the session-code box's (previous-version) size.
        shared_w = self.code_panel.req_width
        shared_h = self.code_panel.req_height

        # "Connect at:" box: same size, rounded, a different (elevated) colour.
        # The URL has no spaces to wrap at, so pick the largest font size that
        # still fits it on one line inside this width.
        _http_base, _ = normalize_server(self.args.server)
        self._http_base = _http_base
        url_line = f"{_http_base}/connect"
        url_pad_x = 10
        avail = shared_w - 2 * url_pad_x
        url_size = 11
        _uf = tkfont.Font(family="Segoe UI", size=url_size, weight="bold")
        while url_size > 6 and _uf.measure(url_line) > avail:
            url_size -= 1
            _uf = tkfont.Font(family="Segoe UI", size=url_size, weight="bold")
        self.url_panel = RoundedPanel(
            self.root, tr("agent.connectAt") + "\n" + url_line,
            fill=CARD, fg=URL_FG, font=_uf, parent_bg=BG,
            outline=BORDER, pad_x=url_pad_x, pad_y=12,
        )
        self.url_panel.pack(pady=(8, 4))

        self.code_panel.set_size(shared_w, shared_h)
        self.url_panel.set_size(shared_w, shared_h)

        self.auto_var = tk.BooleanVar(value=self.auto_accept)
        # The checkbox sits on a rounded ORANGE panel with a bold label and a bold,
        # high-contrast border so it stands clearly apart from the other boxes.
        self.auto_wrap = tk.Canvas(self.root, bg=BG, highlightthickness=0, bd=0,
                                   takefocus=0)
        self.auto_chk = tk.Checkbutton(
            self.auto_wrap, text=tr("agent.autoAccept"),
            variable=self.auto_var, command=self._toggle_auto,
            bg=CHECK_BG, fg=CHECK_FG, selectcolor=CHECK_SEL, activebackground=CHECK_BG,
            activeforeground=CHECK_FG, font=("Segoe UI", 9, "bold"), borderwidth=0,
            highlightthickness=0,
        )
        self.auto_chk.update_idletasks()
        _apx, _apy = 16, 8
        _abw = self.auto_chk.winfo_reqwidth() + 2 * _apx
        _abh = self.auto_chk.winfo_reqheight() + 2 * _apy
        self.auto_wrap.configure(width=_abw, height=_abh)
        self.auto_wrap.create_polygon(
            _round_rect_points(2, 2, _abw - 2, _abh - 2, 12),
            smooth=True, fill=CHECK_BG, outline=CHECK_BORDER, width=2,
        )
        self.auto_wrap.create_window(_abw / 2, _abh / 2, window=self.auto_chk)
        self.auto_wrap.pack(pady=(2, 6))

        # Auto-accept PIN, shown under the checkbox while auto-accept is on so the owner
        # can share it. Both lines keep a fixed height so toggling the PIN on/off never
        # changes the (fixed-size) window: height=1 each reserves the line even when blank.
        self.pin_caption = tk.Label(
            self.root, text="", bg=BG, fg=MUTED,
            font=("Segoe UI", 8, "bold"), height=1,
        )
        self.pin_caption.pack()
        self.pin_label = tk.Label(
            self.root, text="", bg=BG, fg=TEXT,
            font=("Consolas", 16, "bold"), height=1,
        )
        self.pin_label.pack(pady=(0, 6))

        # "Copy PIN" — like the code's Copy button, but for the auto-accept PIN. Shown
        # (with the PIN) only while auto-accept is on, in a fixed-height slot so the window
        # size doesn't jump when it appears/disappears.
        self.copy_pin_slot = tk.Frame(self.root, bg=BG)
        self.copy_pin_btn = RoundedButton(
            self.copy_pin_slot, tr("agent.btn.copyPin"), BRAND, COPY_FG,
            command=self.copy_pin, font=("Segoe UI Semibold", 9), min_width=0,
            pad_x=14, pad_y=5, parent_bg=BG,
        )
        self.copy_pin_btn.update_idletasks()
        self.copy_pin_slot.configure(
            width=self.copy_pin_btn.winfo_reqwidth(),
            height=self.copy_pin_btn.winfo_reqheight(),
        )
        self.copy_pin_slot.pack_propagate(False)
        self.copy_pin_slot.pack(pady=(0, 4))

        # "Rotate PIN / revoke remembered devices": mints a new PIN so every browser that
        # remembered the old one must re-enter it. It lives in a FIXED-HEIGHT slot (shown
        # only while auto-accept is on) so appearing/disappearing never resizes the locked
        # window — the same discipline the two PIN lines above use with height=1.
        self.rotate_slot = tk.Frame(self.root, bg=BG)
        # Shrink the font so the (translated, sometimes long) label fits the shared box
        # width — the same discipline the "Connect at:" URL box uses — so no language
        # widens the compact window.
        _rotate_pad_x = 12
        _r_label = tr("agent.pin.rotate")
        _r_size = 9
        _rf = tkfont.Font(family="Segoe UI", size=_r_size)
        while _r_size > 7 and _rf.measure(_r_label) + 2 * _rotate_pad_x > shared_w:
            _r_size -= 1
            _rf = tkfont.Font(family="Segoe UI", size=_r_size)
        self.rotate_btn = RoundedButton(
            self.rotate_slot, _r_label, NEUTRAL_BG, NEUTRAL_FG,
            command=self._rotate_pin_click, font=_rf, min_width=0,
            pad_x=_rotate_pad_x, pad_y=5, parent_bg=BG, border=BORDER,
        )
        self.rotate_btn.update_idletasks()
        self.rotate_slot.configure(
            width=self.rotate_btn.winfo_reqwidth(),
            height=self.rotate_btn.winfo_reqheight(),
        )
        self.rotate_slot.pack_propagate(False)   # slot keeps its height when the button hides
        self.rotate_slot.pack(pady=(0, 6))
        self._refresh_pin_label()

        # Theme selector (Auto / Light / Dark), applied live.
        self._build_theme_selector()

        # The approval prompt is shown as its own window (ActionDialog), created on
        # demand in show_approval(); it is no longer an in-window overlay.

        # Connected banner (hidden until streaming) — rounded bottom, fades in/out.
        self.banner = RoundedBanner(
            self.root, parent_bg=BG, fill=BANNER_BG, fg=BANNER_FG,
            font=tkfont.Font(family="Segoe UI Semibold", size=10),
        )

        # Session controls (Send file + Stop) share one row so they reserve a single
        # row's height in the fixed window; shown only while a viewer is connected.
        self.action_row = tk.Frame(self.root, bg=BG)
        self.send_btn = RoundedButton(
            self.action_row, tr("agent.btn.sendFile"), NEUTRAL_BG, NEUTRAL_FG,
            command=self.send_file_click,
            font=("Segoe UI Semibold", 10), min_width=0, pad_x=14, parent_bg=BG,
            border=BORDER,
        )
        self.send_btn.pack(side="left", padx=(0, 8))
        self.stop_btn = RoundedButton(
            self.action_row, tr("agent.btn.stop"), STOP_BG, STOP_FG,
            command=self.end_session_click,
            font=("Segoe UI Semibold", 10), min_width=150, parent_bg=BG,
        )
        self.stop_btn.pack(side="left")
        # Packed now so the base-layout measurement below RESERVES room for the row in
        # the fixed window height; it is pack_forget()'d again before the window is
        # shown (idle state has no controls) and re-packed in on_connected.
        self.action_row.pack(pady=(6, 14))

        # Measure the base layout (no approval prompt / no banner yet) and use it
        # as the minimum size, so the base content can never be shrunk into a
        # clip. The window still grows to fit the transient prompt/banner via
        # _refit() on each state change.
        self.root.update_idletasks()
        base_w = self.root.winfo_reqwidth()
        base_h = self.root.winfo_reqheight()
        # Fixed, compact window (Option B): the connected banner is OVERLAID on top
        # of the content with place() (full-width via relwidth), so it adds no
        # height and needs no width contribution; the approval prompt is now its own
        # window. Lock to the base layout size with a sensible minimum width.
        fixed_w = max(base_w, 274)
        fixed_h = base_h
        self.root.geometry(f"{fixed_w}x{fixed_h}")
        self.root.minsize(fixed_w, fixed_h)
        self.root.maxsize(fixed_w, fixed_h)
        self.root.resizable(False, False)

        # Height of the top region (title + subtitle) so the connected banner can
        # be sized to fully cover both. Use requested heights (valid before the
        # window is mapped) plus the title's pack padding (18 top, 2 bottom).
        self.banner_cover_h = (
            18 + self.title_label.winfo_reqheight() + 2
            + self.subtitle.winfo_reqheight() + 6
        )

        # Base layout is measured; hide the controls row so it only appears while a
        # viewer is connected (its height stays reserved in the fixed window).
        self.action_row.pack_forget()

    def _build_theme_selector(self):
        # A modern segmented control of rounded buttons (matching the app's other
        # buttons): the active choice is highlighted in brand, the rest are neutral.
        row = tk.Frame(self.root, bg=BG)
        tk.Label(row, text=tr("theme.label") + ":", bg=BG, fg=MUTED,
                 font=("Segoe UI", 9)).pack(side="left", padx=(0, 8))
        seg = tk.Frame(row, bg=BG)
        seg.pack(side="left")
        sfont = tkfont.Font(family="Segoe UI Semibold", size=9)
        labels = {"auto": tr("theme.auto"), "light": tr("theme.light"),
                  "dark": tr("theme.dark")}
        for choice in ("auto", "light", "dark"):
            active = choice == self._theme_choice
            RoundedButton(
                seg, labels[choice],
                BRAND if active else NEUTRAL_BG,
                COPY_FG if active else NEUTRAL_FG,
                font=sfont, parent_bg=BG, min_width=0, pad_x=12, pad_y=6,
                radius=9, border=(None if active else BORDER),
                command=lambda c=choice: self._on_theme_pick(c),
            ).pack(side="left", padx=2)
        row.pack(pady=(0, 10))

    def _on_theme_pick(self, choice):
        if choice == self._theme_choice:
            return
        # Defer so the clicked button isn't destroyed while handling its own event.
        self.root.after(10, lambda: self.retheme(choice))

    def _status_color(self, role):
        return {"good": GOOD, "bad": BAD, "warn": WARN}.get(role, MUTED)

    def retheme(self, choice):
        """Switch theme live by re-pointing the color globals and rebuilding the UI,
        preserving the current code / status / connected state."""
        self._theme_choice = choice
        _save_theme_choice(choice)
        _apply_theme(_resolve_theme(choice))
        code, status_text, role = self._code, self._status_text, self._status_role
        auto, connected = self.auto_var.get(), self._connected
        for aid in list(self._anims.values()):
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
        self._anims.clear()
        for w in self.root.winfo_children():
            try:
                w.destroy()
            except Exception:
                pass
        self.auto_accept = auto
        self._build_ui()
        if code:
            self.code_panel.set_text(code)
        if status_text:
            self.set_status(status_text, self._status_color(role))
        if connected:
            # Re-show the connected UI at full color (no fade on a theme switch).
            self.action_row.pack(pady=(6, 14))
            self.stop_btn.set_fade(1.0)
            self._set_banner("agent.banner.controlling")
            self.banner.set_fade_colors(BANNER_BG, BANNER_FG)
            self.banner.place(x=0, y=0, relwidth=1.0, height=self.banner_cover_h)
            tk.Misc.tkraise(self.banner)
            self.banner.update_idletasks()

    def _refit(self):
        """No-op: the window is a fixed size (sized up-front for every state),
        so it must not resize when the approval prompt or banner toggles."""
        return

    # ---- thread-safe UI updates ----
    def post(self, fn):
        self.q.put(fn)

    def _drain(self):
        try:
            while True:
                self.q.get_nowait()()
        except queue.Empty:
            pass
        self._update_window_rects()  # keep our window rects / focus state fresh
        self._drain_after = self.root.after(80, self._drain)

    def _update_window_rects(self):
        """No-op on the Tk GUI thread. The agent's own-window rects (for the click/key
        filter and the viewer's blocked-cursor hint) are computed on the NETWORK thread in
        blockrects_loop, in per-monitor-aware PHYSICAL pixels. Doing it there avoids toggling
        this (window-owning) thread's DPI context every tick, which made the window's caption
        buttons flicker on a scaled display. Kept because window-event bindings still call it."""
        return

    # ---- fade animations (color interpolation; Tk has no per-widget alpha) ----
    def _animate(self, key, draw, duration=170, steps=12, on_done=None):
        """Run draw(t) for t stepping 0..1 over `duration` ms. A new animation with
        the same key cancels the previous one (so fade-in/out never fight)."""
        prev = self._anims.pop(key, None)
        if prev is not None:
            try:
                self.root.after_cancel(prev)
            except Exception:
                pass
        interval = max(1, int(duration / steps))

        def tick(i):
            try:
                draw(i / steps)
            except Exception:
                pass
            if i < steps:
                self._anims[key] = self.root.after(interval, lambda: tick(i + 1))
            else:
                self._anims.pop(key, None)
                if on_done:
                    try:
                        on_done()
                    except Exception:
                        pass

        tick(0)

    def _fade_banner(self, show):
        def draw(t):
            tt = t if show else 1 - t
            self.banner.set_fade_colors(_lerp_hex(BG, BANNER_BG, tt),
                                        _lerp_hex(BG, BANNER_FG, tt))

        def done():
            if not show:
                self.banner.place_forget()

        self._animate("banner", draw, on_done=done)

    def _fade_stop(self, show):
        def draw(t):
            self.stop_btn.set_fade(t if show else 1 - t)

        def done():
            if not show:
                self.action_row.pack_forget()

        self._animate("stop", draw, on_done=done)

    # ---- callbacks from the network client ----
    def set_status(self, text, color=None):
        if color is None:
            color = MUTED
        self.status.config(text=text, fg=color)
        # Remember text + role so the status survives a live theme switch (the color
        # value changes with the theme, the role doesn't).
        self._status_text = text
        self._status_role = {GOOD: "good", BAD: "bad", WARN: "warn"}.get(color, "muted")

    def on_code(self, code, http_base):
        self._code = code
        self._http_base = http_base
        self.code_panel.set_text(code)
        self.url_panel.set_text(tr("agent.connectAt") + "\n" + http_base + "/connect")
        self._refresh_tray()  # show the new session code in the tray menu immediately

    def show_approval(self, ev, box):
        # The consent prompt is its own window now. The decision fires immediately
        # (unblocking the network thread), then the window fades out.
        def decide(ok):
            box["ok"] = ok
            ev.set()

        # The approval prompt is its own window and now centres on the SCREEN when the main
        # window is minimised/hidden (see ActionDialog._center), so the owner sees it
        # without the main window popping back up.
        self.set_status(tr("agent.status.asking"), WARN)
        self._approval_dialog = ActionDialog(
            self.root, tr("agent.approval.prompt"),
            tr("agent.btn.approve"), GOOD, APPROVE_FG,
            tr("agent.btn.deny"), BAD, DENY_FG,
            on_pos=lambda: decide(True), on_neg=lambda: decide(False),
        )

    def _close_approval_dialog(self):
        """Dismiss a still-open approval window (e.g. the viewer left first)."""
        dlg = getattr(self, "_approval_dialog", None)
        if dlg is not None:
            self._approval_dialog = None
            try:
                if dlg.winfo_exists() and not dlg._done:
                    dlg._choose_neg()
            except Exception:
                pass

    def on_connected(self):
        self._connected = True
        self.set_status(tr("agent.status.connected"), GOOD)
        # Show the session controls (Send file + Stop) only while a viewer is connected
        # (packed back into the normal flow, below the checkbox). Room for the row is
        # reserved in the fixed window height. The Stop button fades in from the bg.
        self.action_row.pack(pady=(6, 14))
        self._fade_stop(True)
        # Overlay the banner at the TOP of the window as a full-width strip that
        # covers the title AND the "This computer can be shared" subtitle; fade it in.
        self._set_banner("agent.banner.controlling")
        self.banner.set_fade_colors(BG, BG)  # start blended with the background
        self.banner.place(x=0, y=0, relwidth=1.0, height=self.banner_cover_h)
        tk.Misc.tkraise(self.banner)  # window-stacking raise (Canvas.tkraise is tag_raise)
        self.banner.update_idletasks()
        self._fade_banner(True)
        self._refresh_tray()  # enable the tray's Send file / Disconnect items
        # A viewer just connected: get out of the way by minimising to the taskbar. Skip it
        # when the window is already hidden in the tray (leave it there) so a tray-based
        # workflow isn't yanked back to the taskbar.
        try:
            if self.root.state() != "withdrawn":
                self.root.iconify()
        except Exception:
            pass

    def on_denied(self):
        self._connected = False
        self._refresh_tray()
        # A denial can now land AFTER a session was established (a reconnecting viewer is
        # re-prompted), so tear the controlling UI down like on_peer_left — otherwise the
        # 'controlling' banner + Stop button linger over a 'Denied' status.
        self._fade_banner(False)
        self._fade_stop(False)
        self.set_status(tr("agent.status.denied"), WARN)

    def on_pin_blocked(self):
        # Someone entered too many wrong PINs and tripped the lockout — make the owner
        # aware (an attack, or a viewer who was given the wrong/old PIN). Don't disturb a
        # live controlling session's status.
        if not self._connected:
            self.set_status(tr("agent.status.pinBlocked"), WARN)

    def on_peer_left(self, local=False):
        # local=True  -> we ended the session (Stop button / window): "you closed it"
        # local=False -> the viewer disconnected on their own.
        self._connected = False
        self._mic_shared = False   # audio/mic sharing ended with the session
        self._sys_shared = False
        self._refresh_tray()  # grey the tray's Send file / Disconnect items again
        self._close_approval_dialog()  # e.g. the viewer left before we decided
        self._fade_banner(False)
        self._fade_stop(False)
        self.set_status(
            tr("agent.status.ended") if local else tr("agent.status.viewerLeft"),
            WARN,
        )

    def on_viewer_interrupted(self):
        """Advisory: the viewer's link went quiet (its tab may be frozen/backgrounded,
        or its connection briefly dropped). We keep streaming + consent; just warn the
        owner. No-op if we aren't in a controlling session (e.g. the viewer already
        left and a stale advisory arrived)."""
        if not self._connected:
            return
        self.set_status(tr("agent.status.viewerInterrupted"), WARN)
        self._set_banner("agent.banner.viewerInterrupted")

    def on_viewer_restored(self):
        """The viewer is reachable again: restore the controlling status/banner."""
        if not self._connected:
            return
        self.set_status(tr("agent.status.connected"), GOOD)
        self._set_banner("agent.banner.controlling")

    def _audio_suffix(self):
        """A visible banner tail while the remote's audio/mic is being streamed, so the person at the
        remote always SEES it. Literal (not translated): the emoji carries the meaning. Mic first —
        it is the privacy-sensitive one."""
        parts = []
        if getattr(self, "_mic_shared", False):
            parts.append("🎤 MIC SHARED")
        if getattr(self, "_sys_shared", False):
            parts.append("🔊 AUDIO SHARED")
        return ("   ·   " + "   ·   ".join(parts)) if parts else ""

    def _set_banner(self, key):
        """Set the controlling-session banner, always re-appending the audio/mic suffix so it survives
        every banner change (connect, elevate, interrupt, theme switch)."""
        self._banner_base = key
        try:
            self.banner.set_text(tr(key) + self._audio_suffix())
        except Exception:
            pass

    def on_audio_state(self, source, on):
        """GUI thread: the viewer turned the remote's system output ('system') or microphone ('mic')
        on/off. Reflect it in the banner; a mic turning on also flashes a WARN status so it is
        unmissable."""
        if source == "mic":
            self._mic_shared = bool(on)
        elif source == "system":
            self._sys_shared = bool(on)
        else:
            return
        if not self._connected:
            return
        self._set_banner(getattr(self, "_banner_base", "agent.banner.controlling"))
        if source == "mic" and on:
            self.set_status("🎤 Your microphone is being shared", WARN)

    def on_capture_mode(self, system):
        """GUI thread: the live capture mode changed (viewer elevated/de-elevated). Show the remote
        user the privilege change — a GOOD banner while elevated (secure-desktop access granted), and a
        prominent WARN banner flash when it is DROPPED back to normal capture."""
        try:
            _click_log("[diag app on_capture_mode system=%s connected=%s]" % (bool(system), self._connected))
        except Exception:
            pass
        if not self._connected:
            return
        self._capture_elevated = bool(system)
        if system:
            self.set_status(tr("agent.status.elevated"), GOOD)
            self._set_banner("agent.banner.elevated")
        else:
            # De-elevated: revert the banner to normal, and show a centered, top-most NOTICE window (like
            # the Accept/Decline prompt) so the remote user clearly sees the privilege was dropped. It is a
            # single-OK notice that also auto-dismisses after a few seconds.
            self.set_status(tr("agent.status.deelevated"), WARN)
            self._set_banner("agent.banner.controlling")
            try:
                ActionDialog(
                    self.root, tr("agent.deelevate.body"),
                    tr("ui.ok"), NEUTRAL_BG, NEUTRAL_FG,
                    "", "", "",
                    on_pos=None, title_text=tr("agent.deelevate.title"),
                    single=True, auto_ms=6000,
                )
            except Exception:
                pass

    def on_elevation_requested(self):
        """GUI thread: the viewer asked for elevated access. Ask the LOCAL user to authorize; on
        Allow, relaunch elevated (UAC). Guarded against duplicate prompts."""
        if _is_elevated() or getattr(self, "_elev_pending", False):
            return
        self._elev_pending = True

        def on_yes():
            self._elev_pending = False
            self._elevate_self()

        def on_no():
            self._elev_pending = False
            # Clear the viewer's "waiting for approval" status: no swap runs on a decline, so no
            # capture-mode report would otherwise reach the viewer.
            cl = getattr(self, "client", None)
            if cl is not None:
                try:
                    cl.notify_elevation_settled(False)
                except Exception:
                    pass

        ActionDialog(
            self.root, tr("agent.elevate.prompt"),
            tr("agent.elevate.allow"), GOOD, APPROVE_FG,
            tr("ui.cancel"), NEUTRAL_BG, NEUTRAL_FG,
            on_pos=on_yes, on_neg=on_no,
            title_text=tr("agent.elevate.title"),
        )

    def _elevate_self(self):
        """Grant the viewer's elevation request WITHOUT restarting the agent: tell the LIVE encode
        child to swap its USER cap-worker for a SYSTEM one (secure desktop + elevated input). The
        child raises ONE UAC (its short-lived service installer); this process, the relay session and
        consent all stay up, and only the video briefly re-arms. No-op on a dev (non-frozen) run."""
        if not getattr(sys, "frozen", False) or sys.platform != "win32":
            self.set_status(tr("agent.status.elevationUnavailable"), WARN)
            return
        cl = getattr(self, "client", None)
        vc = getattr(cl, "vchild", None) if cl else None
        if vc is None:
            self.set_status(tr("agent.status.elevationUnavailable"), WARN)
            return
        self.set_status(tr("agent.status.elevating"), MUTED)
        try:
            vc.elevate_capture()
        except Exception:
            self.set_status(tr("agent.status.elevationCancelled"), WARN)
            return
        # Restore the normal controlling status shortly; the swap runs async in the child (one UAC the
        # local user approves, then the SYSTEM worker comes up). A cancelled UAC just keeps the USER
        # worker — the viewer can click Elevate again.
        self.root.after(5000, self.on_viewer_restored)

    def on_fatal(self, message):
        self.set_status(tr("agent.error.couldNotStart"), BAD)
        messagebox.showerror("Audiobus Remote", message)

    # ---- Connection-interruption dialog (same prompt as the webapp) ----

    def on_link_unstable(self):
        """First missed heartbeat(s): the link looks interrupted. Show it IMMEDIATELY —
        turn the green 'connected' label yellow with the interruption text (or, when idle,
        the offline placeholder) — before the full-drop handling and the Wait/Cut window.
        on_link_steady reverts it if the pong resumes without a full drop."""
        if self._connected:
            self.set_status(tr("ui.interrupt.status"), WARN)
        else:
            self.code_panel.set_text(CODE_PLACEHOLDER)
            self.set_status(tr("agent.status.offline"), WARN)

    def on_link_steady(self):
        """The heartbeat recovered before a full interruption: restore the normal state
        (the early-warning yellow was a brief wobble, not a real drop)."""
        if self._connected:
            self.set_status(tr("agent.status.connected"), GOOD)
        else:
            if self._code:
                self.code_panel.set_text(self._code)
            self.set_status(tr("agent.status.waiting"), WARN)

    def on_link_interrupted(self):
        """Our established link to the server dropped. The net thread is already
        reconnecting; show the Wait/Cut warning only if we're still down after a
        short grace, so a quick reconnect stays invisible."""
        if not self._connected:
            # No active session to preserve — the worker link just went quiet (e.g. the
            # internet dropped). There is nothing to "keep waiting" for, so DON'T show
            # the Wait/Cut dialog. Instead show a placeholder code (this computer isn't
            # reachable, so its code can't be used) + a quiet reconnecting status. The
            # real code is restored on reconnect (on_reconnected).
            self.code_panel.set_text(CODE_PLACEHOLDER)
            self.set_status(tr("agent.status.offline"), WARN)
            return
        # Yellow (WARN), not red: this is a recoverable interruption, not a failure.
        self.set_status(tr("ui.interrupt.status"), WARN)
        if self._interrupt_dialog is not None or self._interrupt_grace is not None:
            return  # dialog already showing or already scheduled
        self._interrupt_grace = self.root.after(
            int(HB_WARN_SECS * 1000), self._interrupt_grace_fire)

    def _interrupt_grace_fire(self):
        self._interrupt_grace = None
        self._show_interrupt_dialog()

    def _show_interrupt_dialog(self):
        dlg = self._interrupt_dialog
        if dlg is not None:
            try:
                if dlg.winfo_exists() and not dlg._done:
                    return  # already showing
            except Exception:
                pass
        self._cancel_interrupt_reask()
        self._interrupt_dialog = ActionDialog(
            self.root, tr("ui.interrupt.msg"),
            tr("ui.interrupt.cut"), STOP_BG, STOP_FG,
            tr("ui.interrupt.wait"), NEUTRAL_BG, NEUTRAL_FG,
            on_pos=self._interrupt_cut, on_neg=self._interrupt_wait,
        )

    def _interrupt_cut(self):
        # Cut: the owner chose to shut this session down during the interruption (the
        # link is down, so we can't tell the viewer right now). END the session rather
        # than quitting the agent: end_session() records it (_ended), so the moment we
        # reconnect, the held viewer is re-served and told "session-ended" (connect page
        # -> disconnected). The agent stays alive and keeps reconnecting; it is now idle
        # + offline, so it shows the placeholder, and recovers to "waiting" (same code)
        # once the worker is reachable again.
        self._interrupt_dialog = None
        self._cancel_interrupt_timers()
        self._connected = False
        if self.client:
            self.client.end_session()
        self._fade_banner(False)
        self._fade_stop(False)
        self.code_panel.set_text(CODE_PLACEHOLDER)
        self.set_status(tr("agent.status.offline"), WARN)

    def _interrupt_wait(self):
        # Wait: keep reconnecting; re-ask after 10s if still down (on_reconnected
        # cancels this).
        self._interrupt_dialog = None
        self._interrupt_reask = self.root.after(
            INTERRUPT_REASK_MS, self._interrupt_reask_fire)

    def _interrupt_reask_fire(self):
        self._interrupt_reask = None
        self._show_interrupt_dialog()

    def _cancel_interrupt_reask(self):
        if self._interrupt_reask is not None:
            try:
                self.root.after_cancel(self._interrupt_reask)
            except Exception:
                pass
            self._interrupt_reask = None

    def _cancel_interrupt_timers(self):
        self._cancel_interrupt_reask()
        if self._interrupt_grace is not None:
            try:
                self.root.after_cancel(self._interrupt_grace)
            except Exception:
                pass
            self._interrupt_grace = None

    def on_link_dismiss(self):
        """Close the interruption dialog and cancel its timers (teardown/recovery)."""
        self._cancel_interrupt_timers()
        dlg = self._interrupt_dialog
        if dlg is not None:
            self._interrupt_dialog = None
            try:
                if dlg.winfo_exists() and not dlg._done:
                    dlg._finish(None)  # close WITHOUT firing the Wait callback
            except Exception:
                pass

    def on_reconnected(self):
        """The link came back: dismiss the dialog/timers and reset to the WAITING state.
        We must NOT restore 'connected' from the pre-drop flag: the viewer may have left
        while we were away, and the server can't always tell us (it can't reliably
        distinguish a half-open agent socket from a live one). If a viewer is still held,
        the server re-serves it (viewer-joined resumed -> _on_viewer -> on_connected),
        which restores the 'controlling' banner; otherwise we correctly fall back to
        'waiting' instead of sitting on a stale 'Connected' with no viewer."""
        self.on_link_dismiss()
        self._connected = False
        self._fade_banner(False)
        self._fade_stop(False)
        # Restore the real code if a worker-link loss had replaced it with the
        # offline placeholder.
        if self._code:
            self.code_panel.set_text(self._code)
        self.set_status(tr("agent.status.waiting"), WARN)

    def on_link_failed(self):
        """Reconnection gave up (the server's grace elapsed without recovery): close
        the dialog and show a terminal 'connection lost' status."""
        self.on_link_dismiss()
        self._connected = False
        self._fade_banner(False)
        self._fade_stop(False)
        self.set_status(tr("ui.interrupt.failed"), BAD)

    def on_session_lost(self):
        """The viewer's reconnection grace elapsed during a long outage — that viewer is
        gone — but the outage itself may still recover. Unlike on_link_failed this is NOT
        terminal: the net thread keeps reconnecting (now as idle), so we drop the
        'controlling' UI and the Wait/Cut dialog and show the offline placeholder +
        'reconnecting' status. When the link returns the real code is restored
        (on_reconnected) and the agent is ready for a new viewer to join and resume."""
        self.on_link_dismiss()
        self._connected = False
        self._fade_banner(False)
        self._fade_stop(False)
        self.code_panel.set_text(CODE_PLACEHOLDER)
        self.set_status(tr("agent.status.offline"), WARN)

    def copy_code(self):
        code = self.code_panel.get_text()
        if code and "·" not in code:
            self.root.clipboard_clear()
            self.root.clipboard_append(code)
            self.copy_btn.set_text(tr("agent.btn.copied"))
            self.root.after(1500, lambda: self.copy_btn.set_text(tr("agent.btn.copy")))

    def set_remote_clipboard(self, text):
        """Apply clipboard TEXT received from the viewer onto this machine's clipboard
        (GUI thread), then record the new clipboard sequence number so the poll loop sees
        no change and doesn't bounce it back to the viewer."""
        try:
            self.root.clipboard_clear()
            if text:
                self.root.clipboard_append(text)
        except Exception:
            pass
        self._clip_seq = _clipboard_seq()

    def set_remote_clipboard_image(self, png_bytes):
        """Apply a clipboard IMAGE received from the viewer (GUI thread) via CF_DIB, then
        record the new sequence number so our own write doesn't echo back."""
        try:
            img = Image.open(io.BytesIO(png_bytes))
            img.load()
            _set_clipboard_image(img)
        except Exception:
            pass
        self._clip_seq = _clipboard_seq()

    def set_clipboard_files(self, paths):
        """Apply FILE paths the viewer pasted (Ctrl+V) to this machine's clipboard as CF_HDROP, so the
        local user can Ctrl+V them into Explorer. Record the new sequence number so the poll doesn't echo
        our own write back to the viewer as a 'remote has files' offer."""
        ok = False
        try:
            ok = _set_clipboard_files(paths)
        except Exception as e:
            try:
                _click_log("[diag set_clipboard_files raised %r]" % (e,))
            except Exception:
                pass
        try:
            _click_log("[diag set_clipboard_files n=%d ok=%s]" % (len(paths or []), ok))
        except Exception:
            pass
        self._clip_seq = _clipboard_seq()
        if ok and self.client:   # make the viewer's single Ctrl+V actually paste on the remote
            try:
                self.client.inject_paste_after()
            except Exception:
                pass

    def _clip_tick(self):
        """Watch the OS clipboard on the GUI thread and push local changes to the viewer.
        We gate on the clipboard sequence number (cheap) and only inspect the contents when
        it changes — which also avoids re-grabbing a large image every tick. On (re)connect
        we take the current sequence as the baseline WITHOUT sending, so nothing pre-existing
        is leaked; our own writes bump _clip_seq in set_remote_clipboard*, echo-guarding the
        loop for both text and images."""
        try:
            if not self._connected or not self.client:
                self._clip_seq = None  # drop the baseline; re-sync on the next session
            else:
                seq = _clipboard_seq()
                if seq != self._clip_seq:
                    first = self._clip_seq is None
                    self._clip_seq = seq
                    if not first:  # first poll of a session is just the baseline
                        self._reconcile_clipboard()
        except Exception:
            pass
        self._clip_after = self.root.after(CLIP_POLL_MS, self._clip_tick)

    def _reconcile_clipboard(self):
        """The clipboard changed locally — send its FILE list (Explorer Ctrl+C), image, or text to the
        viewer. Check grabclipboard() FIRST so a file copy is detected even if a text form is also present;
        set_clip_files([]) clears a stale file offer for the text/image cases."""
        try:
            grab = ImageGrab.grabclipboard()  # PIL image, a list of file paths, or None
        except Exception:
            grab = None
        if isinstance(grab, list) and grab:
            self.client.set_clip_files(grab)   # Explorer file copy (CF_HDROP) -> offer them to the viewer
            return
        if isinstance(grab, Image.Image):
            self.client.set_clip_files([])
            try:
                png = _encode_png(grab)
            except Exception:
                png = None
            if png and len(png) <= CLIP_IMG_MAX_BYTES:
                self.client.send_clip_image(png)
            return
        text = None
        try:
            text = self.root.clipboard_get()  # TclError if empty or non-text
        except Exception:
            text = None
        if isinstance(text, str) and text != "":
            self.client.set_clip_files([])
            if len(text.encode("utf-8")) <= CLIP_MAX_BYTES:
                self.client.send_clip(text)
            return
        self.client.set_clip_files([])

    def send_file_click(self):
        """Host->viewer: pick a local file and stream it to the connected viewer."""
        if not self._connected or not self.client:
            return
        try:
            path = filedialog.askopenfilename(
                parent=self.root, title=tr("agent.file.pickTitle"))
        except Exception:
            path = None
        if path:
            self.client.send_file(path)

    def on_file_progress(self, name, got, size, outgoing):
        """Transfer progress (either direction). Shown in the status line, throttled by
        the caller's chunk cadence; harmless if a stray late update arrives after a
        session ends (guarded by _connected)."""
        if not self._connected:
            return
        pct = int(got * 100 / size) if size else 100
        key = "agent.file.sending" if outgoing else "agent.file.receiving"
        try:
            self.set_status(tr(key).format(name=name, pct=pct), BRAND)
        except Exception:
            self.set_status(f"{name} — {pct}%", BRAND)

    def on_file_done(self, name, path, outgoing, ok):
        if ok:
            key = "agent.file.sent" if outgoing else "agent.file.received"
            color = GOOD
        else:
            key = "agent.file.failed"
            color = BAD
        try:
            self.set_status(tr(key).format(name=name), color)
        except Exception:
            self.set_status(name, color)
        self.root.after(2500, self._restore_status_after_transfer)

    def _restore_status_after_transfer(self):
        # Return to the normal connected status once no transfer is in flight.
        c = self.client
        if self._connected and c and not (c._recv_files or c._send_files):
            self.set_status(tr("agent.status.connected"), GOOD)

    def _apply_dpi_scaling(self):
        """Match Tk's point->pixel scaling to the display DPI. The process is now DPI-aware
        (see _set_dpi_awareness), so without this, point-sized fonts would render tiny on a
        scaled display (the OS no longer bitmap-stretches the window). At 100% this equals
        Tk's default, so it is a no-op there."""
        try:
            dpi = ctypes.windll.user32.GetDpiForSystem()  # Windows 10 1607+
            if dpi and dpi > 0:
                self.root.tk.call("tk", "scaling", dpi / 72.0)
        except Exception:
            pass

    def _refresh_pin_label(self):
        """Show the PIN (and the Copy PIN + rotate buttons) under the auto-accept box when
        auto-accept is on, else blank. Each button's slot keeps its height either way, so
        the window never resizes. Also refreshes the tray menu (its PIN/code labels)."""
        on = bool(self.auto_accept and self.pin)
        self.pin_caption.config(text=tr("agent.pin.caption") if on else "")
        self.pin_label.config(text=self.pin if on else "")
        for btn in (getattr(self, "copy_pin_btn", None), getattr(self, "rotate_btn", None)):
            if btn is None:
                continue
            # winfo_manager() is "pack" while shown, "" after pack_forget — unlike
            # winfo_ismapped() it tracks pack state even when the window is hidden/minimized.
            managed = bool(btn.winfo_manager())
            if on and not managed:
                btn.pack()
            elif not on and managed:
                btn.pack_forget()
        self._refresh_tray()

    def copy_pin(self):
        pin = self.pin
        if self.auto_accept and pin:
            self.root.clipboard_clear()
            self.root.clipboard_append(pin)
            self.copy_pin_btn.set_text(tr("agent.btn.copied"))
            self.root.after(1500, lambda: self.copy_pin_btn.set_text(tr("agent.btn.copyPin")))

    def _rotate_pin_click(self):
        """The rotate button: confirm, then mint a new PIN (which revokes every remembered
        device — they'll get pin-bad on their next auto-connect and must enter the new one)."""
        if not self.auto_accept:
            return
        ActionDialog(
            self.root, tr("agent.confirm.rotate"),
            tr("agent.btn.rotate"), BRAND, COPY_FG,
            tr("ui.cancel"), NEUTRAL_BG, NEUTRAL_FG,
            on_pos=self._rotate_pin, on_neg=None,
        )

    def _rotate_pin(self):
        """Mint a fresh PIN, keeping the stable code + secret, and persist it so it holds
        across restarts. A browser that remembered the old PIN then fails its silent
        auto-connect (pin-bad) and must re-enter the new PIN."""
        if not self.auto_accept:
            return
        self.pin = _new_pin()
        saved = _load_stable()
        if saved and saved.get("code") and saved.get("secret"):
            _save_stable(saved["code"], saved["secret"], self.pin)
        elif self.client is not None:
            # No saved identity yet (first bind still pending): re-bind so the new PIN is
            # the one that gets stored for this code.
            self.client.request_stable_bind(self.pin)
        if self.client is not None:
            self.client._pin_fails = 0
            self.client._pin_backoff = 0
            self.client._pin_lock_until = 0.0
        self._refresh_pin_label()
        # Rotating the PIN invalidates the CURRENT session too: throw the connected viewer out so it
        # must re-enter the NEW PIN to reconnect (_end_session sets _ended, which blocks a silent vtok
        # resume, so the reconnect is re-challenged against the fresh PIN).
        if self.client is not None and getattr(self.client, "streaming", False):
            self._do_end_session()

    def _toggle_auto(self):
        # Order the two writes so the net thread (which reads auto_accept then pin in
        # _serve_viewer) can never observe the unsafe transient auto_accept=True / pin=None:
        # when ENABLING, set the PIN first; when DISABLING, clear auto_accept first.
        on = self.auto_var.get()
        if on:
            self.pin = _new_pin()      # mint a fresh PIN before enabling
            self.auto_accept = True
        else:
            self.auto_accept = False   # disable before dropping the PIN
            self.pin = None
        # Persist the preference so the computer comes back up the same way, and keep the
        # stable-code identity in step: ENABLING binds the CURRENT code (so future launches
        # reclaim the same code and a browser's remembered PIN keeps working) and remembers
        # its PIN; DISABLING forgets the identity (next launch gets a fresh throwaway code).
        _save_auto_pref(on)
        if on:
            if self.client is not None:
                self.client.request_stable_bind(self.pin)
            # else: no net client yet — startup's _acquire_code establishes the stable
            # identity now that the preference is on.
        else:
            _clear_stable()
        # A fresh enable/disable forgives any accumulated wrong-attempt lockout + backoff.
        if self.client is not None:
            self.client._pin_fails = 0
            self.client._pin_backoff = 0
            self.client._pin_lock_until = 0.0
        self._refresh_pin_label()
        # Arm/disarm SILENT unattended elevation (S3): enabling unattended (auto-accept + PIN) installs
        # the persistent cap service via ONE UAC so later PIN sessions elevate with no UAC/dialog;
        # disabling removes it (drops the standing no-UAC SYSTEM path). Off the GUI thread so a slow or
        # cancelled UAC never freezes the toggle; best-effort — cancelling leaves auto-accept working,
        # just without silent elevation (PIN sessions then fall back to the one-UAC elevation path).
        if sys.platform == "win32":
            def _arm(enable=on):
                if enable:
                    _spawn_persistent_elevsvc_install(remove=False)
                elif _elevsvc_installed():
                    _spawn_persistent_elevsvc_install(remove=True)
            threading.Thread(target=_arm, daemon=True).start()

    def end_session_click(self):
        # "Stop session": confirm first in a separate window; only end the session
        # if the user agrees. (Closing the main window still quits via on_close.)
        ActionDialog(
            self.root, tr("agent.confirm.stop"),
            tr("agent.btn.stop"), STOP_BG, STOP_FG,
            tr("ui.cancel"), NEUTRAL_BG, NEUTRAL_FG,
            on_pos=self._do_end_session, on_neg=None,
        )

    def _do_end_session(self):
        # End the current session only — stop streaming and tell the viewer — but
        # keep the program running and connected, ready for a new connection.
        self._connected = False
        self._refresh_tray()  # grey the tray's Send file / Disconnect items again
        if self.client:
            self.client.end_session()
        self._fade_banner(False)
        self._fade_stop(False)
        self.set_status(tr("agent.status.ended"), WARN)

    # ---- System tray ------------------------------------------------------- #
    def _build_tray(self):
        """Create the tray icon + menu (best-effort). Without it the X button quits.
        The menu lets the owner see/copy the code and PIN, toggle auto-accept, rotate the
        PIN, reopen the window, or exit — all usable while the window is hidden."""
        self.tray = None
        if pystray is None:
            return
        try:
            Item, Menu = pystray.MenuItem, pystray.Menu
            menu = Menu(
                Item(self._tray_code_label, self._tray_copy_code),
                Item(self._tray_pin_label, self._tray_copy_pin,
                     visible=lambda i: bool(self.auto_accept and self.pin)),
                Menu.SEPARATOR,
                Item(tr("agent.autoAccept"), self._tray_toggle_auto,
                     checked=lambda i: bool(self.auto_accept)),
                Item(tr("agent.pin.rotate"), self._tray_rotate,
                     visible=lambda i: bool(self.auto_accept)),
                Menu.SEPARATOR,
                # Session actions — always listed, enabled only while a viewer is connected
                # (greyed out otherwise) so they're discoverable even when idle.
                Item(tr("agent.btn.sendFile"), self._tray_send_file,
                     enabled=lambda i: bool(self._connected)),
                Item(tr("ui.interrupt.cut"), self._tray_disconnect,
                     enabled=lambda i: bool(self._connected)),
                # No default item: a LEFT-click on the tray icon does nothing — the window
                # is only reopened via this right-click menu's "Show window".
                Item(tr("agent.tray.show"), self._tray_show),
                Item(tr("agent.tray.exit"), self._tray_exit),
            )
            self.tray = pystray.Icon("audiobus-remote", self._tray_image(),
                                     "Audiobus Remote", menu)
            self.tray.run_detached()
        except Exception:
            self.tray = None

    def _tray_image(self):
        from PIL import Image
        # A mid-size square app icon (embedded in logo.py) → crisp in the tray at any DPI.
        for b64 in (LOGO_ICONS_B64[6:7] + LOGO_ICONS_B64[-1:]):  # 64px, else the largest
            try:
                return Image.open(io.BytesIO(base64.b64decode(b64)))
            except Exception:
                pass
        try:
            return Image.open(_resource_path("logo.ico"))
        except Exception:
            return Image.new("RGBA", (32, 32), (91, 140, 255, 255))

    def _refresh_tray(self):
        """Re-read the tray menu's dynamic labels/enabled state after they change. pystray's
        native menu can lag applying an update_menu() right after the menu was dismissed
        (e.g. the Disconnect item staying active briefly after it's pressed), so also fire
        one debounced follow-up so the change reliably catches up. Tk-thread only."""
        if getattr(self, "tray", None) is None:
            return
        try:
            self.tray.update_menu()
        except Exception:
            pass
        try:
            if getattr(self, "_tray_refresh_after", None):
                self.root.after_cancel(self._tray_refresh_after)
        except Exception:
            pass
        try:
            self._tray_refresh_after = self.root.after(300, self._tray_refresh_followup)
        except Exception:
            self._tray_refresh_after = None

    def _tray_refresh_followup(self):
        self._tray_refresh_after = None
        if getattr(self, "tray", None) is not None:
            try:
                self.tray.update_menu()
            except Exception:
                pass

    # Dynamic menu labels (pystray evaluates these each time the menu opens / is refreshed).
    def _tray_code_label(self, item):
        return f"{tr('agent.sessionCode')}: {self._code or '··········'}"

    def _tray_pin_label(self, item):
        return f"{tr('agent.pin.caption')}: {self.pin}" if self.pin else tr("agent.pin.caption")

    # pystray fires these on ITS OWN thread → marshal onto the Tk thread via post().
    def _tray_copy_code(self, icon, item):
        self.post(self.copy_code)

    def _tray_copy_pin(self, icon, item):
        self.post(self.copy_pin)

    def _tray_toggle_auto(self, icon, item):
        self.post(self._tray_do_toggle_auto)

    def _tray_rotate(self, icon, item):
        self.post(self._tray_do_rotate)

    def _tray_show(self, icon, item):
        self.post(self._restore_window)

    def _tray_exit(self, icon, item):
        self.post(self.on_tray_exit)

    def _tray_do_toggle_auto(self):
        self.auto_var.set(not self.auto_var.get())
        self._toggle_auto()
        self._refresh_tray()

    def _tray_do_rotate(self):
        # The rotate confirm centres on the screen (ActionDialog._center) — no need to pop
        # the main window.
        self._rotate_pin_click()

    def _tray_send_file(self, icon, item):
        self.post(self._tray_do_send_file)

    def _tray_disconnect(self, icon, item):
        # End the current session straight away (a deliberate menu choice); the program
        # keeps running, ready for the next viewer. The window stays wherever it is.
        self.post(self._do_end_session)

    def _tray_do_send_file(self):
        # The native file picker appears on its own — its owner window need not be visible —
        # and the app already has foreground rights from the tray-menu click, so don't pop
        # the main window; just pick + send.
        self.send_file_click()

    def _restore_window(self):
        try:
            self.root.deiconify()
            self.root.state("normal")
            # Realise the restored geometry now, so anything that positions itself over the
            # window (e.g. the approval dialog centring) sees a valid on-screen rect.
            self.root.update_idletasks()
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    def _hide_to_tray(self):
        try:
            self.root.withdraw()
        except Exception:
            pass

    def on_tray_exit(self):
        # The real quit (from the tray's Exit). While a viewer is connected, confirm first —
        # the confirm centres on the SCREEN (no main-window pop) so Exit works whether the
        # window is minimised or in the tray.
        if not self._connected:
            self._quit()
            return
        ActionDialog(
            self.root, tr("agent.confirm.stop"),
            tr("agent.btn.stop"), STOP_BG, STOP_FG,
            tr("ui.cancel"), NEUTRAL_BG, NEUTRAL_FG,
            on_pos=self._quit, on_neg=None,
        )

    def on_close(self):
        # The window's X button: minimise to the tray (the program keeps running and a
        # live session continues) — the owner quits from the tray's "Exit". Without a tray
        # (pystray unavailable) fall back to the old behaviour: X quits, confirming while a
        # viewer is connected so an accidental close doesn't drop a live session.
        if getattr(self, "tray", None) is not None:
            self._hide_to_tray()
            return
        if not self._connected:
            self._quit()
            return
        if getattr(self, "_close_pending", False):
            return
        self._close_pending = True

        def on_yes():
            self._close_pending = False
            self._quit()

        def on_no():
            self._close_pending = False

        ActionDialog(
            self.root, tr("agent.confirm.stop"),
            tr("agent.btn.stop"), STOP_BG, STOP_FG,
            tr("ui.cancel"), NEUTRAL_BG, NEUTRAL_FG,
            on_pos=on_yes, on_neg=on_no,
        )

    def _quit(self):
        if getattr(self, "tray", None) is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None
        if self.client:
            self.client.request_stop()
        self.root.after(250, self._finish)

    def _finish(self):
        # Cancel in-flight fade animations and the drain loop so their after
        # callbacks don't fire against destroyed widgets during teardown.
        for aid in list(self._anims.values()) + [self._drain_after, self._clip_after]:
            try:
                if aid is not None:
                    self.root.after_cancel(aid)
            except Exception:
                pass
        self._anims.clear()
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        self.client = NetClient(self, self.args)
        self.client.start()
        self._wd_tick = time.time()
        self._wd_grace_until = 0.0
        self.root.after(1000, self._link_watchdog)
        self._clip_after = self.root.after(CLIP_POLL_MS, self._clip_tick)
        self.root.mainloop()

    def _link_watchdog(self):
        """Backup drop-detector on the GUI thread. The net thread normally detects a
        dropped link within ~HB_INTERRUPT_SECS, but a hung WebRTC teardown could stall
        its event loop so the warning never appears and it can't reconnect. This GUI
        thread stays responsive, so here we watch the same pong clock independently: if
        the link looks dropped (stale pong) during an active session and the net thread
        hasn't flagged it, surface the interruption and mark the link down so its
        teardown/reconnect treats it as a drop and recovers once its loop frees up."""
        now = time.time()
        # If we were ourselves frozen (device sleep), don't judge for a moment: the pong
        # is stale only because nothing was running, and the net thread needs a round-trip
        # to refresh it.
        if now - self._wd_tick > HB_INTERRUPT_SECS:
            self._wd_grace_until = now + HB_INTERRUPT_SECS
        self._wd_tick = now
        c = getattr(self, "client", None)
        if (c is not None and self._connected and now >= self._wd_grace_until
                and not getattr(c, "_link_down", False)
                and (now - getattr(c, "_last_pong", now)) > HB_INTERRUPT_SECS):
            c._link_down = True
            self.on_link_interrupted()
        self._wd_after = self.root.after(1000, self._link_watchdog)


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Audiobus Remote agent — share this computer with a session code."
    )
    p.add_argument(
        "--server",
        default=os.environ.get("AUDIOBUS_SERVER", DEFAULT_SERVER),
        help="Audiobus server URL (default: %(default)s or $AUDIOBUS_SERVER).",
    )
    p.add_argument("--fps", type=int, default=20, help="Target frames per second.")
    p.add_argument("--bitrate", type=int, default=None,
                   help="Best-effort max video bitrate in kbps (default: adaptive).")
    p.add_argument("--scale", type=float, default=None, help="Fixed downscale (0-1).")
    p.add_argument("--max-width", type=int, default=1920,
                   help="Auto-downscale so frames are at most this wide.")
    p.add_argument("--monitor", type=int, default=1,
                   help="Monitor index (1 = primary, 0 = all).")
    p.add_argument("--video-codec", dest="video_codec",
                   choices=("auto", "vp8", "h264"), default="auto",
                   help="Video codec: 'auto' (default) and 'h264' use hardware H264 (Intel "
                        "QSV / NVIDIA NVENC / AMD AMF) when it opens, else OpenH264 (software "
                        "H264 the browser can decode), else VP8 if the OpenH264 DLL is "
                        "missing; 'vp8' forces VP8.")
    p.add_argument("--auto-accept", action="store_true",
                   help="Start with the approval prompt disabled.")
    # Hidden diagnostic: validate this (possibly frozen) build's capture + VP8
    # encode/decode stack headlessly, writing the result to the given file.
    p.add_argument("--selfcheck", default=None, help=argparse.SUPPRESS)
    # Like --selfcheck but exercises the video-split path: spawns the capture/encode
    # child and streams pre-encoded VP8 through a loopback peer connection.
    p.add_argument("--selfcheck-vsplit", dest="selfcheck_vsplit", default=None,
                   help=argparse.SUPPRESS)
    # Internal: this process is the capture/encode CHILD; connect back to the parent
    # on --vport and stream pre-encoded VP8. Not for direct use.
    p.add_argument("--video-child", dest="video_child", action="store_true",
                   help=argparse.SUPPRESS)
    p.add_argument("--vport", type=int, default=0, help=argparse.SUPPRESS)
    # Capture topology. The SYSTEM cap-worker (secure desktop + UIPI input fix) is the DEFAULT now;
    # --legacy-capture falls back to the in-process mss path (escape hatch if the SYSTEM worker misbehaves
    # on a given machine). --raw-capture (encode child grabs RAW from a user-context cap-worker, no
    # SYSTEM) and --raw-system (that worker runs as SYSTEM via a LocalSystem service) stay for testing /
    # explicit selection.
    p.add_argument("--legacy-capture", dest="legacy_capture", action="store_true", help=argparse.SUPPRESS)
    # On-demand elevation: the agent relaunches itself with this flag via ShellExecute "runas" (UAC)
    # when the viewer requests elevated access and the local user allows. It then SILENTLY replaces the
    # running non-elevated copy (the user already authorized) and runs the elevated path. Not for direct use.
    p.add_argument("--elevated-takeover", dest="elevated_takeover", action="store_true",
                   help=argparse.SUPPRESS)
    # On-demand elevation (current model): a short-lived ELEVATED helper (launched via ShellExecute
    # "runas" from the non-elevated encode child) that only runs the admin `sc` steps to install the
    # SYSTEM cap-worker service, so the agent itself never restarts. Not for direct use.
    p.add_argument("--install-capsvc", dest="install_capsvc", action="store_true", help=argparse.SUPPRESS)
    # Unattended silent elevation: elevated short-lived helpers that install/remove the PERSISTENT cap
    # service (with a user-start SDDL) so later PIN sessions elevate with no UAC. Not for direct use.
    p.add_argument("--install-elevsvc", dest="install_elevsvc", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--remove-elevsvc", dest="remove_elevsvc", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--install-printer", dest="install_printer", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--printer-remove", dest="printer_remove", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--printer-port", dest="printer_port", default=None, help=argparse.SUPPRESS)
    p.add_argument("--printer-name", dest="printer_name", default=None, help=argparse.SUPPRESS)
    p.add_argument("--raw-capture", dest="raw_capture", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--raw-system", dest="raw_system", action="store_true", help=argparse.SUPPRESS)
    # Internal: the cap-worker entry point. GDI-grabs every monitor and ships RAW BGRX over loopback to
    # the encode child on --capport. Pure ctypes (no PIL/numpy/av). Not for direct use.
    p.add_argument("--cap-worker", dest="cap_worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--capport", type=int, default=0, help=argparse.SUPPRESS)
    # Internal: the SYSTEM service reads this and spawns `--cap-worker --capport N` into the console
    # session (instead of phase-1's --secure-helper). Not for direct use.
    p.add_argument("--capworker-port", dest="capworker_port", type=int, default=0,
                   help=argparse.SUPPRESS)
    # Escape hatch: keep capture+encode in-process (the old path) instead of a child.
    p.add_argument("--no-video-subprocess", dest="no_video_subprocess",
                   action="store_true", help=argparse.SUPPRESS)
    # Secure-desktop (phase 1). --secure-test (run elevated) launches --secure-helper as
    # SYSTEM via a scheduled task to validate SYSTEM capture of the (secure) desktop.
    p.add_argument("--secure-helper", dest="secure_helper",
                   action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--secure-test", dest="secure_test",
                   action="store_true", help=argparse.SUPPRESS)
    # Internal: SCM runs this as the LocalSystem service ServiceMain (via --secure-test's
    # sc create). Spawns --secure-helper into the console session as SYSTEM. Not for direct use.
    p.add_argument("--secure-service", dest="secure_service",
                   action="store_true", help=argparse.SUPPRESS)
    # Internal: user-visible log/frame paths threaded from --secure-test to the SYSTEM service and
    # helper so every process (SYSTEM included) writes the one file. Not for direct use.
    p.add_argument("--secure-log", dest="secure_log", default=None, help=argparse.SUPPRESS)
    p.add_argument("--secure-png", dest="secure_png", default=None, help=argparse.SUPPRESS)
    # Internal: unique per-run service name (AudiobusSecure_<pid>) so a leftover service still
    # 'marked for deletion' from a prior run can't block sc create. Not for direct use.
    p.add_argument("--secure-svcname", dest="secure_svcname", default=None, help=argparse.SUPPRESS)
    return p.parse_args(argv)


# --------------------------------------------------------------------------- #
# Secure-desktop capture (phase 1: validate the SYSTEM technique)
# --------------------------------------------------------------------------- #
# The UAC consent prompt, Ctrl+Alt+Del and the login/lock screen run on an ISOLATED desktop
# ("Winlogon" on WinSta0) whose access is granted only to SYSTEM. An elevated user app (our
# agent) can't see or drive it. AnyDesk/TeamViewer solve this with a LocalSystem service.
# This is the first, user-testable step: prove a SYSTEM process can attach to the interactive
# window station + the current INPUT desktop (which becomes "Winlogon" when the secure desktop
# is up) and capture it. `--secure-test` (run elevated) launches `--secure-helper` as SYSTEM
# via a one-shot scheduled task; the helper logs each step and saves the latest frame.
# Log + frame paths. CRITICAL: the SYSTEM service's os.path.expanduser("~") resolves to
# C:\Windows\System32\config\systemprofile, NOT the user's home — so if each process picked its
# own path, the whole SYSTEM side (service + its helper) would log to an invisible file. Instead
# --secure-test computes a user-visible path once and threads it to the service and helper via
# --secure-log/--secure-png, so every process (SYSTEM included; SYSTEM can write the user's dir)
# appends to the SAME file. These globals are the live paths; _set_secure_paths() overrides them.
_SECURE_LOG_PATH = os.path.join(os.path.expanduser("~"), "audiobus-secure.log")
_SECURE_TEST_PNG = os.path.join(os.path.expanduser("~"), "audiobus-secure-test.png")


def _set_secure_paths(log_path, png_path):
    global _SECURE_LOG_PATH, _SECURE_TEST_PNG
    if log_path:
        _SECURE_LOG_PATH = log_path
    if png_path:
        _SECURE_TEST_PNG = png_path


def _set_secure_svcname(name):
    global _SVC_NAME
    if name:
        _SVC_NAME = name


# T3: when non-zero, the SYSTEM service spawns `--cap-worker --capport N` into the console session
# (instead of phase-1's `--secure-helper`), re-using the same token/CreateProcessAsUser plumbing.
_CAPWORKER_PORT = 0


def _set_capworker_port(port):
    global _CAPWORKER_PORT
    if port:
        _CAPWORKER_PORT = int(port)


def _secure_log(msg):
    try:
        with open(_SECURE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def _worker_log(msg):
    """cap-worker diagnostics. The SYSTEM worker is spawned with --secure-log (its own ~ is the
    hidden systemprofile dir), so it logs to that visible path; the normal-user worker uses the
    click log."""
    if "--secure-log" in sys.argv[1:]:
        _secure_log(msg)
    else:
        _click_log(msg)


if sys.platform == "win32":
    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                    ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                    ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                    ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                    ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                    ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                    ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


def _enable_privilege(name):
    """Enable a named privilege (e.g. SeDebugPrivilege) in the current process token."""
    adv = ctypes.windll.advapi32
    k = ctypes.windll.kernel32

    class _LUID(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.LONG)]

    class _LAA(ctypes.Structure):
        _fields_ = [("Luid", _LUID), ("Attributes", wintypes.DWORD)]

    class _TP(ctypes.Structure):
        _fields_ = [("count", wintypes.DWORD), ("priv", _LAA * 1)]

    tok = wintypes.HANDLE()
    # Current-process pseudo-handle is (HANDLE)-1. Pass c_void_p(-1) directly: with
    # GetCurrentProcess.restype=HANDLE it returns 0xFFFFFFFFFFFFFFFF, which then overflows
    # ('argument 1: int too long to convert') when ctypes passes it to OpenProcessToken as a C int.
    if not adv.OpenProcessToken(ctypes.c_void_p(-1), 0x0028, ctypes.byref(tok)):
        return False
    luid = _LUID()
    if not adv.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
        return False
    tp = _TP(1, (_LAA * 1)(_LAA(luid, 0x00000002)))  # SE_PRIVILEGE_ENABLED
    adv.AdjustTokenPrivileges(tok, False, ctypes.byref(tp), 0, None, None)
    return ctypes.GetLastError() == 0


# --- LocalSystem service (the AnyDesk/TeamViewer model). The elevated agent installs this
# service (sc create, LocalSystem); the SCM runs it as SYSTEM. The service then launches the
# capture helper INTO the active console session on the target desktop ("WinSta0\\Winlogon"
# for the secure desktop) using the service's OWN token re-sessioned to that session (NOT
# another process's token) + CreateProcessAsUser. No winlogon token theft.
_SVC_NAME = "AudiobusSecure"
# Persistent cap service for SILENT (no-UAC) elevation on unattended PIN sessions. Installed once
# (ONE UAC) when the owner enables unattended mode; `sc sdset` grants Interactive Users SERVICE_START/
# STOP so a later non-elevated `sc start <svc> <port>` needs no UAC (the port rides ServiceMain argv).
# SECURITY: while installed, any interactive user (and local malware as that user) can start it to get
# SYSTEM with no UAC — inherent to "no UAC ever again"; disabling unattended mode removes it.
_ELEV_SVC = "AudiobusCapSvc"
_ELEV_SDDL = ("D:(A;;CCLCSWRPWPDTLOCRRC;;;SY)(A;;CCDCLCSWRPWPDTLOCRSDRCWDWO;;;BA)"
              "(A;;CCLCSWRPWPLORC;;;IU)(A;;CCLCSWRPWPLORC;;;SU)")
_svc_status_handle = None
_svc_main_cb = None      # keep ctypes callbacks alive for the dispatcher's whole lifetime
_svc_ctrl_cb = None
_svc_stop_evt = None     # the resident SAS loop's stop event; the SCM control handler sets it

if sys.platform == "win32":
    class _SERVICE_STATUS(ctypes.Structure):
        _fields_ = [("dwServiceType", wintypes.DWORD), ("dwCurrentState", wintypes.DWORD),
                    ("dwControlsAccepted", wintypes.DWORD), ("dwWin32ExitCode", wintypes.DWORD),
                    ("dwServiceSpecificExitCode", wintypes.DWORD), ("dwCheckPoint", wintypes.DWORD),
                    ("dwWaitHint", wintypes.DWORD)]


def _svc_set_status(state, checkpoint=0, waithint=5000):
    if not _svc_status_handle:
        return
    ss = _SERVICE_STATUS(0x10, state, 0, 0, 0, checkpoint, waithint)  # SERVICE_WIN32_OWN_PROCESS
    # The status handle is pointer-sized. Passing the raw Python int truncates it to a 32-bit C
    # int on 64-bit (OverflowError / invalid handle), so SetServiceStatus never registers RUNNING
    # and the service hangs in START_PENDING. Wrap it in c_void_p (same gotcha as the GDI handles).
    ctypes.windll.advapi32.SetServiceStatus(ctypes.c_void_p(_svc_status_handle), ctypes.byref(ss))


def _spawn_helper_in_console_session(desktop):
    """From the SYSTEM service (session 0), launch `--secure-helper` into the active CONSOLE
    session on `desktop`, still as SYSTEM: duplicate the service's OWN token, re-session it
    (SetTokenInformation TokenSessionId; needs SeTcbPrivilege) and CreateProcessAsUser. Returns
    True on success. This is the documented 'service launches interactive process' pattern."""
    adv = ctypes.windll.advapi32
    k = ctypes.windll.kernel32
    for p in ("SeTcbPrivilege", "SeAssignPrimaryTokenPrivilege", "SeIncreaseQuotaPrivilege"):
        _enable_privilege(p)
    session = k.WTSGetActiveConsoleSessionId()
    _secure_log("active console session=%s desktop=%s" % (session, desktop))
    if session == 0xFFFFFFFF:
        return False
    htok = wintypes.HANDLE()  # c_void_p(-1) = current-process pseudo-handle (avoids HANDLE overflow)
    if not adv.OpenProcessToken(ctypes.c_void_p(-1), 0x0002 | 0x0008, ctypes.byref(htok)):
        _secure_log("OpenProcessToken(self) failed err=%s" % ctypes.GetLastError())
        return False
    dup = wintypes.HANDLE()
    if not adv.DuplicateTokenEx(htok, 0x02000000, None, 2, 1, ctypes.byref(dup)):  # MAX_ALLOWED, primary
        _secure_log("DuplicateTokenEx(self) failed err=%s" % ctypes.GetLastError())
        return False
    sid = wintypes.DWORD(session)
    if not adv.SetTokenInformation(dup, 12, ctypes.byref(sid), ctypes.sizeof(sid)):  # TokenSessionId
        _secure_log("SetTokenInformation(session) failed err=%s" % ctypes.GetLastError())
    exe = sys.executable
    if _CAPWORKER_PORT:
        # T3: spawn the live cap-worker as SYSTEM into the console session. --secure-log gives it a
        # VISIBLE log path (its own ~ is the hidden systemprofile dir). It connects back to the
        # encode child on --capport and injects input via the main agent's input link.
        hargs = '--cap-worker --capport %d --secure-log "%s"' % (_CAPWORKER_PORT, _SECURE_LOG_PATH)
    else:
        hargs = ('--secure-helper --secure-log "%s" --secure-png "%s"'
                 % (_SECURE_LOG_PATH, _SECURE_TEST_PNG))
    if getattr(sys, "frozen", False):
        cmdline = '"%s" %s' % (exe, hargs)
    else:
        cmdline = '"%s" "%s" %s' % (exe, os.path.abspath(__file__), hargs)
    _secure_log("console-session child cmdline=%s" % hargs)
    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    si.lpDesktop = desktop
    pi = _PROCESS_INFORMATION()
    buf = ctypes.create_unicode_buffer(cmdline)
    # Give the worker the service's env (it needs SystemRoot/PATH/TEMP/etc.) MINUS the onefile _MEI
    # vars PLUS PYINSTALLER_RESET_ENVIRONMENT=1, so it extracts + owns its OWN _MEI. It must NOT reuse
    # the service's _MEI: the service exits right after this and its bootloader DELETES that _MEI mid-
    # load, so the worker crashed importing numpy ("[WinError 3] ...\\numpy\\_core"). Build the block
    # RAW (UTF-16-LE, embedded NULs preserved) — create_unicode_buffer() truncates at the first NUL,
    # which once gave the worker a one-variable env and aborted its input socket. On any build error,
    # fall back to the inherited env (lpEnvironment=None) so the spawn still happens.
    env_flags = 0x08000000                      # CREATE_NO_WINDOW
    env_ptr = None
    env_blk = None                              # keep a reference alive across the CreateProcessAsUser call
    try:
        _items = sorted(_child_env().items(), key=lambda kv: kv[0].upper())   # CreateProcess wants it sorted
        _raw = ("".join("%s=%s\0" % (k, v) for k, v in _items) + "\0").encode("utf-16-le")
        env_blk = (ctypes.c_char * len(_raw)).from_buffer_copy(_raw)
        env_ptr = ctypes.cast(env_blk, ctypes.c_void_p)
        env_flags |= 0x00000400                 # CREATE_UNICODE_ENVIRONMENT (the block is wide)
    except Exception as e:
        _secure_log("worker env block build failed %r; using inherited env" % (e,))
        env_ptr = None
        env_flags = 0x08000000
    ok = adv.CreateProcessAsUserW(dup, None, buf, None, None, False, env_flags,
                                  env_ptr, None, ctypes.byref(si), ctypes.byref(pi))
    _secure_log("CreateProcessAsUser ok=%s err=%s child_pid=%s"
                % (ok, ctypes.GetLastError(), pi.dwProcessId))
    if not ok:
        return 0
    try:
        if pi.hThread:
            ctypes.windll.kernel32.CloseHandle(pi.hThread)   # only the process handle is kept (waited on)
    except Exception:
        pass
    return int(pi.hProcess) if pi.hProcess else 0   # caller waits on this to know when the worker exits


def _secure_service_work():
    """What the SYSTEM service does once RUNNING: confirm it is SYSTEM and launch the capture helper
    into the console session. For the --secure-helper phase-1 test (no capport) it returns IMMEDIATELY
    — that helper runs on its own and the service must not stay alive. For the LIVE cap-worker path it
    stays resident (see _secure_service_sas_loop): SendSAS (Ctrl+Alt+Del) only fires from a real
    session-0 service, so this process must be alive to call it, keyed to the worker's lifetime."""
    try:
        ub = ctypes.create_unicode_buffer(256)
        sz = wintypes.DWORD(256)
        ctypes.windll.advapi32.GetUserNameW(ub, ctypes.byref(sz))
        _secure_log("service running as user=%s (expect SYSTEM)" % ub.value)
    except Exception as e:
        _secure_log("service GetUserName failed %r" % (e,))
    hproc = _spawn_helper_in_console_session("WinSta0\\Default")  # helper follows to Winlogon itself
    if _CAPWORKER_PORT and hproc:
        _secure_log("service spawned worker; staying resident for SAS (evt=%s)" % _sas_event_name())
        _secure_service_sas_loop(hproc)
        _secure_log("service resident loop ended; exiting")
    else:
        _secure_log("service spawned helper ok=%s; exiting (helper runs on its own)" % bool(hproc))


def _secure_service_sas_loop(hproc):
    """Resident session-0 SYSTEM service loop for the elevated session. SendSAS (Ctrl+Alt+Del) only
    works from a real service process, so the session-1 cap-worker SETs a global event and we call
    SendSAS here. Exit when the cap-worker process (hproc) exits (de-elevate / agent close) or the SCM
    stops us. The service is 'marked for deletion' meanwhile and is removed when this returns; the exe
    it holds is the already-running agent, so the lock is harmless for the session."""
    global _svc_stop_evt
    k = ctypes.windll.kernel32
    k.CreateEventW.restype = wintypes.HANDLE
    try:
        sas_evt = k.CreateEventW(None, False, False, _sas_event_name())   # auto-reset, named
        stop_evt = k.CreateEventW(None, True, False, None)                # manual-reset, unnamed
    except Exception as e:
        _secure_log("[sas-loop CreateEvent raised %r]" % (e,))
        return
    if not sas_evt or not stop_evt:
        _secure_log("[sas-loop CreateEvent returned NULL sas=%s stop=%s]" % (sas_evt, stop_evt))
        return
    _svc_stop_evt = stop_evt
    arr = (wintypes.HANDLE * 3)()
    arr[0] = sas_evt       # WAIT_OBJECT_0: a SAS was requested
    arr[1] = hproc         # +1: the cap-worker exited -> elevated session over
    arr[2] = stop_evt      # +2: the SCM asked us to stop
    try:
        while True:
            r = k.WaitForMultipleObjects(3, arr, False, 0xFFFFFFFF)  # INFINITE
            if r == 0:
                _send_sas()        # a real session-0 service -> SendSAS actually fires
            elif r == 1:
                _secure_log("[sas-loop cap-worker exited -> stop]")
                break
            else:
                _secure_log("[sas-loop end r=%s]" % r)   # stop event, or WAIT_FAILED
                break
    finally:
        _svc_stop_evt = None
        for h in (sas_evt, stop_evt, hproc):
            try:
                k.CloseHandle(ctypes.c_void_p(h))
            except Exception:
                pass


def run_secure_service():
    """Service entry (--secure-service): launched by the SCM as SYSTEM. Hand-rolled ctypes SCM
    dispatch (no pywin32). Keeps the callbacks alive and reports status, then does the work."""
    global _svc_status_handle, _svc_main_cb, _svc_ctrl_cb
    _secure_log("run_secure_service: entering dispatcher")
    adv = ctypes.windll.advapi32
    _HANDLER = ctypes.WINFUNCTYPE(wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, ctypes.c_void_p)
    _MAIN = ctypes.WINFUNCTYPE(None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR))

    def _ctrl(ctrl, evtype, evdata, ctx):
        if ctrl in (1, 5):   # SERVICE_CONTROL_STOP / SHUTDOWN
            try:
                if _svc_stop_evt:   # wake the resident SAS loop so the dispatcher returns promptly
                    ctypes.windll.kernel32.SetEvent(ctypes.c_void_p(_svc_stop_evt))
            except Exception:
                pass
            _svc_set_status(0x01)   # STOPPED
        return 0

    def _main(argc, argv):
        global _svc_status_handle
        try:
            adv.RegisterServiceCtrlHandlerExW.restype = wintypes.HANDLE
            _svc_status_handle = adv.RegisterServiceCtrlHandlerExW(_SVC_NAME, _svc_ctrl_cb, None)
            _secure_log("ServiceMain entered status_handle=%s" % _svc_status_handle)
            _svc_set_status(0x04)   # RUNNING
            # Persistent-service path: the capport is NOT baked into binPath; it arrives as a start
            # argument (`sc start <svc> <port>`) -> ServiceMain argv[1]. Pick it up so the console-
            # session worker spawn targets the right encode-child listener. (Per-PID services still
            # pass it via --capworker-port in binPath, so this is a harmless no-op there.)
            try:
                if argc and int(argc) > 1 and argv and argv[1]:
                    _set_capworker_port(int(argv[1]))
                    _secure_log("ServiceMain argv capport=%s" % argv[1])
            except Exception as e:
                _secure_log("ServiceMain argv parse raised %r" % (e,))
            _secure_service_work()
        except Exception as e:
            _secure_log("ServiceMain raised %r" % (e,))
        try:
            _svc_set_status(0x01)   # STOPPED
        except Exception as e:
            _secure_log("set STOPPED raised %r" % (e,))

    _svc_ctrl_cb = _HANDLER(_ctrl)
    _svc_main_cb = _MAIN(_main)

    class _STE(ctypes.Structure):
        _fields_ = [("lpServiceName", wintypes.LPWSTR), ("lpServiceProc", _MAIN)]

    table = (_STE * 2)(_STE(_SVC_NAME, _svc_main_cb), _STE(None, ctypes.cast(None, _MAIN)))
    if not adv.StartServiceCtrlDispatcherW(table):
        _secure_log("StartServiceCtrlDispatcher failed err=%s" % ctypes.GetLastError())


def _gdi_grab_to(path):
    """Capture the CURRENT thread's desktop via raw GDI (no window created, so it works after
    SetThreadDesktop) and save it as PNG. Explicit restype=c_void_p on handle-returning calls
    avoids 64-bit truncation."""
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    for lib, fn in ((user32, "GetDC"), (gdi32, "CreateCompatibleDC"),
                    (gdi32, "CreateCompatibleBitmap"), (gdi32, "SelectObject")):
        getattr(lib, fn).restype = ctypes.c_void_p
    x = user32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
    y = user32.GetSystemMetrics(77)
    w = user32.GetSystemMetrics(78)   # SM_CXVIRTUALSCREEN
    h = user32.GetSystemMetrics(79)
    if w <= 0 or h <= 0:
        x = y = 0
        w = user32.GetSystemMetrics(0)
        h = user32.GetSystemMetrics(1)
    hdc = user32.GetDC(0)
    memdc = gdi32.CreateCompatibleDC(ctypes.c_void_p(hdc))
    bmp = gdi32.CreateCompatibleBitmap(ctypes.c_void_p(hdc), w, h)
    gdi32.SelectObject(ctypes.c_void_p(memdc), ctypes.c_void_p(bmp))
    gdi32.BitBlt(ctypes.c_void_p(memdc), 0, 0, w, h, ctypes.c_void_p(hdc), x, y, 0x00CC0020)

    class _BMIH(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPPM", wintypes.LONG),
                    ("biYPPM", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    bi = _BMIH()
    bi.biSize = ctypes.sizeof(bi)
    bi.biWidth = w
    bi.biHeight = -h            # top-down
    bi.biPlanes = 1
    bi.biBitCount = 32
    buf = (ctypes.c_char * (w * h * 4))()
    gdi32.GetDIBits(ctypes.c_void_p(memdc), ctypes.c_void_p(bmp), 0, h, buf,
                    ctypes.byref(bi), 0)
    Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).save(path)
    gdi32.DeleteObject(ctypes.c_void_p(bmp))
    gdi32.DeleteDC(ctypes.c_void_p(memdc))
    user32.ReleaseDC(0, ctypes.c_void_p(hdc))


def _secure_av_diag():
    """T0 diagnostic: capture WHY PyAV fails to import when this process runs as SYSTEM in the
    console session (it worked in the session-0 service and as the elevated user). Decides the
    phase-2 topology: if cheaply fixable, the SYSTEM worker can capture+encode (av) directly;
    otherwise it captures RAW and a user-context child encodes."""
    import traceback as _tb
    meip = getattr(sys, "_MEIPASS", None)
    _secure_log("av-diag exe=%s frozen=%s" % (sys.executable, getattr(sys, "frozen", False)))
    _secure_log("av-diag _MEIPASS=%s" % meip)
    _secure_log("av-diag TEMP=%s TMP=%s cwd=%s"
                % (os.environ.get("TEMP"), os.environ.get("TMP"), os.getcwd()))
    try:
        import glob
        if meip:
            pyds = [os.path.basename(p) for p in glob.glob(os.path.join(meip, "av", "*.pyd"))]
            _secure_log("av-diag av/*.pyd=%s" % pyds[:12])
            avlibs = glob.glob(os.path.join(meip, "av.libs", "*")) or \
                glob.glob(os.path.join(meip, "av", ".libs", "*"))
            _secure_log("av-diag av.libs count=%s sample=%s"
                        % (len(avlibs), [os.path.basename(p) for p in avlibs[:6]]))
            _secure_log("av-diag _MEIPASS dll count=%s" % len(glob.glob(os.path.join(meip, "*.dll"))))
            # Decisive disk check: is the av/container subdir (input.pyd) actually EXTRACTED here?
            cdir = os.path.join(meip, "av", "container")
            cpyds = [os.path.basename(p) for p in glob.glob(os.path.join(cdir, "*.pyd"))]
            _secure_log("av-diag av/container exists=%s pyds=%s"
                        % (os.path.isdir(cdir), cpyds))
            inp = os.path.join(cdir, "input.pyd")
            _secure_log("av-diag input.pyd exists=%s size=%s"
                        % (os.path.exists(inp),
                           (os.path.getsize(inp) if os.path.exists(inp) else "-")))
            subdirs = [os.path.basename(p) for p in glob.glob(os.path.join(meip, "av", "*"))
                       if os.path.isdir(p)]
            _secure_log("av-diag av/ subdirs=%s" % subdirs)
    except Exception as e:
        _secure_log("av-diag listing failed %r" % (e,))
    import importlib
    for mod in ("av", "av.format", "av.codec", "av.container.input"):
        try:
            importlib.import_module(mod)
            _secure_log("av-diag import %s -> OK" % mod)
        except Exception as e:
            _secure_log("av-diag import %s -> FAIL %r" % (mod, e))
            _secure_log("av-diag %s traceback: %s" % (mod, _tb.format_exc().replace("\n", " | ")))


def run_secure_helper():
    """SYSTEM-side helper (phase 1). Joins WinSta0 and, on a FRESH thread (so SetThreadDesktop
    isn't refused with ERROR_BUSY for owning windows), follows the current INPUT desktop
    (which becomes 'Winlogon' when the secure desktop is up) and GDI-captures it for ~25 s
    into _SECURE_TEST_PNG. Logs the account + desktop + SetThreadDesktop result each change."""
    _secure_log("helper start frozen=%s pid=%s" % (getattr(sys, "frozen", False), os.getpid()))
    try:
        ub = ctypes.create_unicode_buffer(256)
        sz = wintypes.DWORD(256)
        ctypes.windll.advapi32.GetUserNameW(ub, ctypes.byref(sz))
        _secure_log("running as user=%s" % (ub.value,))   # expect 'SYSTEM'
    except Exception as e:
        _secure_log("GetUserName failed %r" % (e,))
    _secure_av_diag()
    user32 = ctypes.windll.user32
    user32.OpenWindowStationW.restype = wintypes.HANDLE
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    try:
        hws = user32.OpenWindowStationW("WinSta0", False, 0x10000000)  # GENERIC_ALL
        _secure_log("OpenWindowStation WinSta0 -> %s err=%s" % (hws, ctypes.GetLastError()))
        if hws:
            user32.SetProcessWindowStation(ctypes.c_void_p(hws))
    except Exception as e:
        _secure_log("winsta attach failed %r" % (e,))

    def _cap():
        end = time.monotonic() + 60  # long enough for the user to trigger a UAC prompt in time
        last = None
        while time.monotonic() < end:
            try:
                hdesk = user32.OpenInputDesktop(0, False, 0x0100 | 0x0001)  # SWITCHDESKTOP|READ
                name = None
                set_ok = False
                serr = 0
                if hdesk:
                    b = ctypes.create_unicode_buffer(256)
                    need = wintypes.DWORD()
                    user32.GetUserObjectInformationW(hdesk, 2, b, 512, ctypes.byref(need))
                    name = b.value
                    set_ok = bool(user32.SetThreadDesktop(ctypes.c_void_p(hdesk)))
                    serr = 0 if set_ok else ctypes.GetLastError()
                    try:
                        _gdi_grab_to(_SECURE_TEST_PNG)
                        # Keep the secure-desktop frame in its own file; the loop otherwise
                        # overwrites _SECURE_TEST_PNG with the next 'Default' frame.
                        if name and name.lower() == "winlogon":
                            wpath = _SECURE_TEST_PNG.replace(".png", "-winlogon.png")
                            _gdi_grab_to(wpath)
                            _secure_log("saved SECURE-DESKTOP frame -> %s" % wpath)
                    except Exception as e:
                        _secure_log("grab error %r" % (e,))
                    user32.CloseDesktop(ctypes.c_void_p(hdesk))
                if name != last:
                    _secure_log("input desktop=%r SetThreadDesktop=%s err=%s"
                                % (name, set_ok, serr))
                    last = name
            except Exception as e:
                _secure_log("cap loop error %r" % (e,))
            time.sleep(0.5)
        _secure_log("helper done; last desktop=%r png=%s" % (last, _SECURE_TEST_PNG))

    t = threading.Thread(target=_cap, daemon=False)
    t.start()
    t.join()


def _sc(*args):
    """Run `sc <args>`, log the result, return (returncode, output)."""
    try:
        p = subprocess.run(["sc"] + list(args), capture_output=True, text=True,
                           creationflags=0x08000000)  # CREATE_NO_WINDOW
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        _secure_log("sc %s -> rc=%s %s" % (" ".join(args), p.returncode, out[:300]))
        return p.returncode, out
    except Exception as e:
        _secure_log("sc %s raised %r" % (" ".join(args), e))
        return -1, repr(e)


def run_secure_test():
    """Elevated-agent command (--secure-test): install a LocalSystem service that runs this exe
    with `--secure-service`, start it (SCM runs it as SYSTEM), let it spawn the capture helper
    into the console session, then stop+delete the service. Trigger a UAC prompt while it runs to
    test the secure desktop. Results: _SECURE_TEST_PNG + ~/audiobus-secure.log. The service model
    is how AnyDesk/TeamViewer reach the secure desktop; elevated-admin alone cannot."""
    # Fix the log/frame paths to this (visible) user profile and thread them to the SYSTEM
    # service + helper, so their lines land here instead of the hidden systemprofile dir.
    log_path = os.path.join(os.path.expanduser("~"), "audiobus-secure.log")
    png_path = os.path.join(os.path.expanduser("~"), "audiobus-secure-test.png")
    _set_secure_paths(log_path, png_path)
    # Unique per-run service name so a leftover service still 'marked for deletion' from a prior
    # hung run (its process still alive) can't block us with ERROR 1072 on sc create.
    svc_name = "AudiobusSecure_%d" % os.getpid()
    _set_secure_svcname(svc_name)
    try:
        os.remove(_SECURE_TEST_PNG)
    except Exception:
        pass
    _secure_log("=== secure-test launched (agent elevated) svc=%s ===" % svc_name)
    exe = sys.executable
    svc_args = ('--secure-service --secure-svcname "%s" --secure-log "%s" --secure-png "%s"'
                % (svc_name, log_path, png_path))
    if getattr(sys, "frozen", False):
        bin_path = '"%s" %s' % (exe, svc_args)
    else:
        bin_path = '"%s" "%s" %s' % (exe, os.path.abspath(__file__), svc_args)
    installed = started = False
    try:
        _sc("stop", _SVC_NAME)        # clean up any leftover from a previous run
        _sc("delete", _SVC_NAME)
        rc, _ = _sc("create", _SVC_NAME, "binPath=", bin_path, "type=", "own",
                    "start=", "demand", "DisplayName=", "Audiobus Secure Capture")
        installed = (rc == 0)
        if installed:
            rc, _ = _sc("start", _SVC_NAME)
            started = (rc == 0)
            time.sleep(1.5)
            _sc("query", _SVC_NAME)   # RUNNING vs STOPPED tells us if ServiceMain lived
    except Exception as e:
        _secure_log("service install/start raised %r" % (e,))
    try:
        if started:
            messagebox.showinfo(
                "Audiobus secure-desktop test",
                "Capturing the screen as SYSTEM for ~60 seconds.\n\nTo test the secure desktop, "
                "trigger a UAC prompt NOW (right-click an app and 'Run as administrator') and leave "
                "it on screen a few seconds. Do it within ~50 s of this dialog.\n\n"
                "Then open:\n%s\nand ~\\audiobus-secure.log\n\nClick OK when done." % _SECURE_TEST_PNG)
        else:
            messagebox.showerror(
                "Audiobus secure-desktop test",
                "Could not install/start the SYSTEM service (see ~\\audiobus-secure.log). "
                "Make sure you ran the agent as administrator.")
    except Exception:
        time.sleep(27)
    finally:
        if installed:
            _sc("stop", _SVC_NAME)
            _sc("delete", _SVC_NAME)
    _secure_log("=== secure-test done ===")


def _spawn_cap_worker_as_system(capport, silent=False):
    """Bring up a LocalSystem cap-worker that CreateProcessAsUser's `--cap-worker --capport <capport>`
    into the console session, so capture+input reach the secure desktop. The worker connects back to
    the encode child (loopback, cross-session). The `sc create` needs admin: when THIS process is
    already elevated (manual --raw-system run) we install inline; otherwise — the normal on-demand
    case — we launch a short-lived ELEVATED helper (ShellExecute "runas" -> ONE UAC) that installs,
    starts and deletes the one-shot service, so the agent itself stays non-elevated and never restarts.
    Returns a service-name token the caller retires after the worker connects (an "ELEV:" prefix means
    the helper owns stop/delete), or None on failure (e.g. the user cancelled the UAC prompt)."""
    log_path = os.path.join(os.path.expanduser("~"), "audiobus-secure.log")
    _set_secure_paths(log_path, None)
    svc_name = "AudiobusCap_%d" % os.getpid()
    elevated = _is_elevated()
    _secure_log("=== cap-worker SYSTEM spawn: svc=%s capport=%s elevated=%s silent=%s ==="
                % (svc_name, capport, elevated, silent))
    exe = sys.executable
    if silent and not elevated and _elevsvc_installed():
        # Unattended PIN session: start the PERSISTENT service NON-elevated (its SDDL grants us
        # SERVICE_START) with the port as a start arg -> ServiceMain CreateProcessAsUser's the worker.
        # No UAC, no dialog. On any failure, fall through to the normal one-UAC helper path.
        _secure_log("silent elevate via persistent svc %s port=%s" % (_ELEV_SVC, capport))
        _sc("stop", _ELEV_SVC)                      # clear a prior STOPPED/leftover state (ignore rc)
        rc, _ = _sc("start", _ELEV_SVC, str(int(capport)))
        if rc == 0:
            return "ELEV:" + _ELEV_SVC              # persistent: the caller must NOT delete it
        _secure_log("silent elevate sc start failed rc=%s -> UAC helper fallback" % rc)
    if not elevated:
        # On-demand path: elevate ONLY the service install via a short-lived helper. UAC appears once.
        if getattr(sys, "frozen", False):
            params = ('--install-capsvc --capport %d --secure-svcname "%s" --secure-log "%s"'
                      % (int(capport), svc_name, log_path))
        else:
            params = ('"%s" --install-capsvc --capport %d --secure-svcname "%s" --secure-log "%s"'
                      % (os.path.abspath(__file__), int(capport), svc_name, log_path))
        try:
            shell32 = ctypes.windll.shell32
            shell32.ShellExecuteW.restype = ctypes.c_void_p
            shell32.ShellExecuteW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                              wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
            rc = shell32.ShellExecuteW(None, "runas", exe, params, None, 0)  # SW_HIDE (windowless sc work)
        except Exception as e:
            _secure_log("cap-worker elevated-install ShellExecute raised %r" % (e,))
            return None
        if rc is None or int(rc) <= 32:
            _secure_log("cap-worker elevated-install rejected rc=%s (UAC cancelled?)" % rc)
            return None
        return "ELEV:" + svc_name     # the helper installs/starts/deletes; we just await the worker
    # Already elevated: install inline (manual --raw-system path).
    svc_args = ('--secure-service --capworker-port %d --secure-svcname "%s" --secure-log "%s"'
                % (int(capport), svc_name, log_path))
    if getattr(sys, "frozen", False):
        bin_path = '"%s" %s' % (exe, svc_args)
    else:
        bin_path = '"%s" "%s" %s' % (exe, os.path.abspath(__file__), svc_args)
    try:
        _sc("stop", svc_name)        # clear any leftover ghost from a prior run
        _sc("delete", svc_name)
        rc, _ = _sc("create", svc_name, "binPath=", bin_path, "type=", "own",
                    "start=", "demand", "DisplayName=", "Audiobus Live Capture")
        if rc != 0:
            _secure_log("cap-worker service create failed rc=%s" % rc)
            return None
        rc, _ = _sc("start", svc_name)
        if rc != 0:
            _secure_log("cap-worker service start failed rc=%s" % rc)
            _sc("delete", svc_name)
            return None
        return svc_name
    except Exception as e:
        _secure_log("cap-worker service spawn raised %r" % (e,))
        return None


def _install_capsvc(capport, svc_name, log_path):
    """Elevated short-lived helper (ShellExecute "runas" target, --install-capsvc). Runs ONLY the
    admin-needing `sc` steps so the agent can stay non-elevated: install + start a LocalSystem service
    that CreateProcessAsUser's the cap-worker into the console session, give its ServiceMain a moment
    to spawn that worker, then delete the service registration and exit. `sc delete` on a running
    service only MARKS it (it is not killed), and the cap-worker is a SEPARATE CreateProcessAsUser'd
    process, so it lives on and connects to the encode child independently."""
    log_path = log_path or os.path.join(os.path.expanduser("~"), "audiobus-secure.log")
    try:
        _set_secure_paths(log_path, None)
    except Exception:
        pass
    svc_name = svc_name or ("AudiobusCap_%d" % os.getpid())
    _secure_log("=== install-capsvc: svc=%s capport=%s ===" % (svc_name, capport))
    _enable_software_sas()   # elevated: enable Ctrl+Alt+Del (SendSAS) for the SYSTEM cap-worker
    exe = sys.executable
    svc_args = ('--secure-service --capworker-port %d --secure-svcname "%s" --secure-log "%s"'
                % (int(capport), svc_name, log_path))
    if getattr(sys, "frozen", False):
        bin_path = '"%s" %s' % (exe, svc_args)
    else:
        bin_path = '"%s" "%s" %s' % (exe, os.path.abspath(__file__), svc_args)
    try:
        _sc("stop", svc_name)        # clear any leftover ghost from a prior run
        _sc("delete", svc_name)
        rc, _ = _sc("create", svc_name, "binPath=", bin_path, "type=", "own",
                    "start=", "demand", "DisplayName=", "Audiobus Live Capture")
        if rc != 0:
            _secure_log("install-capsvc create failed rc=%s" % rc)
            return
        rc, _ = _sc("start", svc_name)
        if rc != 0:
            _secure_log("install-capsvc start failed rc=%s" % rc)
            _sc("delete", svc_name)
            return
        time.sleep(2.0)              # let ServiceMain CreateProcessAsUser the worker before we drop the reg
        _sc("query", svc_name)
    except Exception as e:
        _secure_log("install-capsvc raised %r" % (e,))
    finally:
        try:
            _sc("delete", svc_name)   # worker is independent now; retire the one-shot registration
        except Exception:
            pass
    _secure_log("=== install-capsvc done ===")


def _elevsvc_installed():
    """True if the persistent silent-elevation service exists AND its binPath is THIS exe. A service left
    installed by a DIFFERENT build points at a stale exe, so its SYSTEM worker would run old code (this
    bit us: the worker ran an old build with no minimize-fg / input fixes). When stale we return False so
    silent elevation falls back to the one-UAC helper, which launches the CURRENT exe. Non-elevated-safe."""
    if sys.platform != "win32":
        return False
    try:
        rc, out = _sc("qc", _ELEV_SVC)   # qc -> config incl. BINARY_PATH_NAME
        if rc != 0:
            return False
        cur = (sys.executable or "").lower()
        if cur and cur not in (out or "").lower():
            _secure_log("elevsvc stale binPath (not this exe) -> treating as not armed; re-enable auto-accept")
            return False
        return True
    except Exception:
        return False


def _install_elevsvc(log_path):
    """Elevated helper (--install-elevsvc): install the PERSISTENT LocalSystem cap service used for
    SILENT (no-UAC) elevation on unattended PIN sessions. `sc create` (demand; NO port baked in — it
    arrives via `sc start <svc> <port>` -> ServiceMain argv) + `sc sdset` granting Interactive Users
    SERVICE_START/STOP so a later non-elevated `sc start` needs no UAC. ONE UAC pays for this once."""
    log_path = log_path or os.path.join(os.path.expanduser("~"), "audiobus-secure.log")
    try:
        _set_secure_paths(log_path, None)
    except Exception:
        pass
    _secure_log("=== install-elevsvc: svc=%s ===" % _ELEV_SVC)
    _enable_software_sas()   # elevated: enable Ctrl+Alt+Del (SendSAS) for the SYSTEM cap-worker
    exe = sys.executable
    svc_args = '--secure-service --secure-svcname "%s" --secure-log "%s"' % (_ELEV_SVC, log_path)
    if getattr(sys, "frozen", False):
        bin_path = '"%s" %s' % (exe, svc_args)
    else:
        bin_path = '"%s" "%s" %s' % (exe, os.path.abspath(__file__), svc_args)
    try:
        _sc("stop", _ELEV_SVC)        # clear any leftover from a prior install
        _sc("delete", _ELEV_SVC)
        rc, _ = _sc("create", _ELEV_SVC, "binPath=", bin_path, "type=", "own",
                    "start=", "demand", "DisplayName=", "Audiobus Live Capture")
        if rc != 0:
            _secure_log("install-elevsvc create failed rc=%s" % rc)
            return
        rc, _ = _sc("sdset", _ELEV_SVC, _ELEV_SDDL)
        if rc != 0:
            _secure_log("install-elevsvc sdset failed rc=%s (installed but not user-startable)" % rc)
    except Exception as e:
        _secure_log("install-elevsvc raised %r" % (e,))
    _secure_log("=== install-elevsvc done ===")


def _remove_elevsvc():
    """Elevated helper (--remove-elevsvc): remove the persistent cap service. Disabling unattended mode
    removes the standing no-UAC SYSTEM path."""
    try:
        _set_secure_paths(os.path.join(os.path.expanduser("~"), "audiobus-secure.log"), None)
    except Exception:
        pass
    _secure_log("=== remove-elevsvc: svc=%s ===" % _ELEV_SVC)
    try:
        _sc("stop", _ELEV_SVC)
        _sc("delete", _ELEV_SVC)
    except Exception as e:
        _secure_log("remove-elevsvc raised %r" % (e,))


# --------------------------------------------------------------------------- #
# Printer redirection (remote -> local): a "Microsoft Print to PDF" printer on the remote, bound to a Local
# Port = a file the agent watches. Remote apps print to it -> a PDF is written to that file with NO save
# prompt (verified); the agent captures it and streams it to the viewer, which downloads it to print locally.
# --------------------------------------------------------------------------- #
PRINTER_NAME = "Audiobus Remote (to your PC)"


def printer_spool_dir():
    import tempfile
    d = os.path.join(tempfile.gettempdir(), "AudiobusRemotePrint")
    os.makedirs(d, exist_ok=True)
    return d


def printer_port_path():
    """The Local Port file the redirected printer writes each PDF to (overwritten per job; the watcher grabs
    it the instant the spooler releases the lock)."""
    return os.path.join(printer_spool_dir(), "spool.pdf")


def _printer_log(msg):
    try:
        with open(os.path.join(os.path.expanduser("~"), "audiobus-print.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


def _printer_installed(name):
    """True if a printer named `name` exists (non-elevated Get-Printer check)."""
    if sys.platform != "win32":
        return False
    try:
        ps = "if (Get-Printer -Name '%s' -ErrorAction SilentlyContinue) { 'yes' }" % name.replace("'", "''")
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=12,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        return out.strip().lower() == "yes"
    except Exception:
        return False


def _install_printer(port_path, name, remove=False):
    """Elevated short-lived helper (ShellExecute "runas" target, --install-printer). Adds (or removes) a
    'Microsoft Print to PDF' printer bound to a Local Port = port_path (a file). Runs the admin-needing
    Add-PrinterPort/Add-Printer so the agent stays non-elevated. ONE UAC."""
    name = name or PRINTER_NAME
    port_path = port_path or printer_port_path()
    pn = name.replace("'", "''")
    pp = port_path.replace("'", "''")
    if remove:
        ps = ("Remove-Printer -Name '%s' -ErrorAction SilentlyContinue; "
              "Remove-PrinterPort -Name '%s' -ErrorAction SilentlyContinue" % (pn, pp))
    else:
        # Recreate idempotently. The Local Port named as a file path makes MS Print to PDF write there
        # silently (no save dialog) — verified on this platform.
        ps = ("Remove-Printer -Name '%s' -ErrorAction SilentlyContinue; "
              "Remove-PrinterPort -Name '%s' -ErrorAction SilentlyContinue; "
              "Add-PrinterPort -Name '%s'; "
              "Add-Printer -Name '%s' -DriverName 'Microsoft Print to PDF' -PortName '%s'"
              % (pn, pp, pp, pn, pp))
    _printer_log("=== install-printer remove=%s name=%s port=%s ===" % (remove, name, port_path))
    try:
        rc = subprocess.call(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                              "-Command", ps], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _printer_log("install-printer rc=%s" % rc)
    except Exception as e:
        _printer_log("install-printer raised %r" % (e,))


def _spawn_printer_install(remove=False):
    """Non-elevated: launch the elevated --install-printer helper via ShellExecute "runas" (ONE UAC).
    Returns True if the helper was launched (UAC accepted), else False."""
    if sys.platform != "win32":
        return False
    port = printer_port_path()
    name = PRINTER_NAME
    exe = sys.executable
    flag = "--install-printer" + (" --printer-remove" if remove else "")
    if getattr(sys, "frozen", False):
        params = '%s --printer-port "%s" --printer-name "%s"' % (flag, port, name)
    else:
        params = '"%s" %s --printer-port "%s" --printer-name "%s"' % (os.path.abspath(__file__), flag, port, name)
    try:
        shell32 = ctypes.windll.shell32
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        shell32.ShellExecuteW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                          wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
        rc = shell32.ShellExecuteW(None, "runas", exe, params, None, 0)  # SW_HIDE
        return rc is not None and int(rc) > 32
    except Exception as e:
        _printer_log("spawn-printer-install raised %r" % (e,))
        return False


def _spawn_persistent_elevsvc_install(remove=False):
    """Non-elevated: launch the elevated --install-elevsvc / --remove-elevsvc helper via ShellExecute
    "runas" (ONE UAC). Returns True if the helper launched (UAC accepted). Mirrors
    _spawn_printer_install; used by the unattended-mode toggle to arm/disarm silent elevation."""
    if sys.platform != "win32":
        return False
    exe = sys.executable
    log_path = os.path.join(os.path.expanduser("~"), "audiobus-secure.log")
    flag = "--remove-elevsvc" if remove else "--install-elevsvc"
    if getattr(sys, "frozen", False):
        params = '%s --secure-log "%s"' % (flag, log_path)
    else:
        params = '"%s" %s --secure-log "%s"' % (os.path.abspath(__file__), flag, log_path)
    try:
        shell32 = ctypes.windll.shell32
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        shell32.ShellExecuteW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                          wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
        rc = shell32.ShellExecuteW(None, "runas", exe, params, None, 0)  # SW_HIDE
        return rc is not None and int(rc) > 32
    except Exception as e:
        _secure_log("spawn-elevsvc-install raised %r" % (e,))
        return False


def _remove_printer_now(name=None, port=None):
    """Remove the redirected printer + its port. Works NON-elevated (verified), so it runs with NO UAC on
    toggle-off, on viewer departure, and at exit — the printer never lingers after a session."""
    if sys.platform != "win32":
        return
    name = (name or PRINTER_NAME).replace("'", "''")
    port = (port or printer_port_path()).replace("'", "''")
    ps = ("Remove-Printer -Name '%s' -ErrorAction SilentlyContinue; "
          "Remove-PrinterPort -Name '%s' -ErrorAction SilentlyContinue" % (name, port))
    try:
        subprocess.call(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _printer_log("remove-printer-now name=%s" % name)
    except Exception as e:
        _printer_log("remove-printer-now raised %r" % (e,))


def print_in_dir():
    """Temp dir for files the viewer sends to print on a REMOTE printer (local->remote)."""
    import tempfile
    d = os.path.join(tempfile.gettempdir(), "AudiobusRemotePrintIn")
    os.makedirs(d, exist_ok=True)
    return d


def list_printers():
    """Names of the remote's PHYSICAL printers, so the viewer can pick one (local->remote printing). Drops
    the redirected 'to your PC' printer AND every virtual/software printer: printing a file THROUGH a
    virtual PDF/XPS printer (Microsoft Print to PDF, PDF24, XPS, OneNote) produces a corrupt output file,
    because SumatraPDF -silent + those file-writing drivers do not hand off a clean file. The feature is
    for the remote's real printers, so those targets are filtered out. Virtual printers are identified by
    their ports (PORTPROMPT:, SHRFAX:, pipe/nul) and by known names; physical printers use IP/WSD/LPT/USB
    ports and pass through."""
    if sys.platform != "win32":
        return []
    try:
        ps = ("Get-Printer | Where-Object { "
              "$_.Name -ne '%s' -and $_.Name -ne 'Fax' -and "
              "$_.PortName -ne 'PORTPROMPT:' -and $_.PortName -ne 'SHRFAX:' -and "
              "$_.PortName -notlike '*pipe*' -and $_.PortName -notlike '*nul*' -and "
              "$_.Name -notlike '*Print to PDF*' -and $_.Name -notlike '*XPS Document Writer*' -and "
              "$_.Name -notlike '*OneNote*' -and $_.Name -notlike '*PDF24*' "
              "} | Select-Object -ExpandProperty Name" % PRINTER_NAME.replace("'", "''"))
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=12,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return [ln.strip() for ln in out.splitlines() if ln.strip()]
    except Exception:
        return []


# File types the bundled SumatraPDF can render + print silently (-print-to). Covers the viewer's
# stated scope (PDF + images). Anything else falls back to the shell "printto" verb.
_SUMATRA_EXTS = {".pdf", ".xps", ".oxps", ".cbz", ".cbr", ".cb7", ".cbt",
                 ".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff", ".bmp", ".webp", ".tga", ".jxr"}


def _sumatra_path():
    """Bundled SumatraPDF.exe (in _MEIPASS when frozen, else next to this script)."""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "SumatraPDF.exe")


def _print_file_to(path, printer):
    """Silently print `path` to the named printer. PDFs and images go through the BUNDLED SumatraPDF
    (`-print-to <printer> -silent`), which renders them itself — it does NOT rely on a shell
    "print"/"printto" verb, which the default Win11 PDF handler (MSEdgePDF) does not register (that is
    why the old printto path returned rc=31 SE_ERR_NOASSOC and nothing printed). Other file types fall
    back to the shell "printto" verb as a last resort. Non-elevated, user session. Returns True on
    apparent success."""
    if sys.platform != "win32":
        return False
    ext = os.path.splitext(path)[1].lower()
    smp = _sumatra_path()
    if ext in _SUMATRA_EXTS and os.path.exists(smp):
        try:
            # subprocess builds the command line, so the printer name (which may contain spaces) is
            # passed as a single argv element — no manual quoting. CREATE_NO_WINDOW: no console flash.
            rc = subprocess.run([smp, "-print-to", printer, "-silent", "-exit-when-done", path],
                                timeout=180,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode
            _printer_log("sumatra print rc=%s printer=%s file=%s" % (rc, printer, os.path.basename(path)))
            if rc == 0:
                return True
            # non-zero: fall through to the shell verb as a last resort
        except Exception as e:
            _printer_log("sumatra print raised %r" % (e,))
            # fall through to the shell verb as a last resort
    try:
        shell32 = ctypes.windll.shell32
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        shell32.ShellExecuteW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                          wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
        rc = shell32.ShellExecuteW(None, "printto", path, '"%s"' % printer, None, 0)  # SW_HIDE
        _printer_log("printto(fallback) rc=%s printer=%s file=%s" % (rc, printer, os.path.basename(path)))
        return rc is not None and int(rc) > 32
    except Exception as e:
        _printer_log("printto raised %r" % (e,))
        return False


def run_selfcheck(out_path):
    """Headless check that this build can grab the screen and run the full
    capture -> VP8 encode -> decode path over a loopback peer connection (no GUI).
    Writes 'OK ...' or 'FAIL ...' to out_path and returns it. Used to validate the
    frozen .exe's bundled native libraries (aiortc / PyAV / pylibsrtp)."""

    class _Args:
        fps = 10
        scale = 0.5
        max_width = 1920
        bitrate = None

    class _Client:
        def __init__(self):
            with ScreenGrabber() as sct:
                mons = [dict(m) for m in sct.monitors]
            phys = mons[1:] if len(mons) > 1 else mons[:1]
            m = phys[0]
            self.monitors = [{"i": 0, "left": m["left"], "top": m["top"],
                              "width": m["width"], "height": m["height"]}]
            self.wanted = [0]
            self.args = _Args()
            self.capture = None

        def scale_for(self, w):
            if self.args.scale:
                return self.args.scale
            return min(1.0, self.args.max_width / w) if w > 0 else 1.0

    async def _run():
        c = _Client()
        c.capture = CaptureManager(c)
        c.capture.start()
        sender = RTCPeerConnection()
        receiver = RTCPeerConnection()
        frames = []

        @receiver.on("track")
        def _on_track(track):
            async def _read():
                try:
                    for _ in range(3):
                        f = await track.recv()
                        frames.append((f.width, f.height))
                except Exception:
                    pass
            asyncio.ensure_future(_read())

        sender.addTrack(ScreenTrack(c, 0))
        await sender.setLocalDescription(await sender.createOffer())
        await receiver.setRemoteDescription(sender.localDescription)
        await receiver.setLocalDescription(await receiver.createAnswer())
        await sender.setRemoteDescription(receiver.localDescription)
        for _ in range(120):
            await asyncio.sleep(0.1)
            if len(frames) >= 2:
                break
        await sender.close()
        await receiver.close()
        c.capture.stop()
        return frames

    try:
        frames = asyncio.run(_run())
        result = ("OK frames=%s" % (frames[:2],)) if len(frames) >= 2 \
            else "FAIL no frames decoded"
    except Exception as e:
        result = "FAIL %r" % (e,)
    try:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(result)
    except Exception:
        pass
    return result


def run_selfcheck_vsplit(out_path, prefer="auto"):
    """Headless check of the process-split video path: spawn the capture/encode child,
    stream pre-encoded video (VP8 or H264 per `prefer`) through a loopback peer connection,
    confirm it decodes. On a frozen build this also proves the exe can spawn and talk to
    its own --video-child."""

    class _Args:
        fps = 10
        scale = 0.5
        max_width = 1920
        bitrate = None
        no_video_subprocess = False
        video_codec = prefer

    async def _run():
        loop = asyncio.get_event_loop()
        with ScreenGrabber() as sct:
            mons = [dict(m) for m in sct.monitors]
        phys = mons[1:] if len(mons) > 1 else mons[:1]
        m = phys[0]
        client = types.SimpleNamespace(
            loop=loop, args=_Args(), wanted=[0], streaming=True, vchild=None,
            monitors=[{"i": 0, "left": m["left"], "top": m["top"],
                       "width": m["width"], "height": m["height"]}])

        async def _stall():
            pass
        client._on_capture_stalled = _stall

        vc = VideoChild(client)
        client.vchild = vc
        if not await loop.run_in_executor(None, vc.spawn):   # spawn + child codec handshake
            return 0
        if not vc.begin():                                   # arm the session
            return 0
        sender = RTCPeerConnection()
        receiver = RTCPeerConnection()
        sender.addTrack(PreEncTrack(client, 0))
        if vc.codec_family == "h264":
            try:
                caps = [c for c in RTCRtpSender.getCapabilities("video").codecs
                        if c.mimeType == "video/H264"]
                for tcv in sender.getTransceivers():
                    if caps:
                        tcv.setCodecPreferences(caps)
            except Exception:
                pass
        frames = []

        @receiver.on("track")
        def _on_track(track):
            async def _read():
                try:
                    for _ in range(10):
                        f = await track.recv()
                        frames.append((f.width, f.height))
                except Exception:
                    pass
            asyncio.ensure_future(_read())

        await sender.setLocalDescription(await sender.createOffer())
        await receiver.setRemoteDescription(sender.localDescription)
        await receiver.setLocalDescription(await receiver.createAnswer())
        await sender.setRemoteDescription(receiver.localDescription)
        for s in sender.getSenders():
            mi = getattr(s.track, "mi", None)
            if mi is None:
                continue
            orig = s._send_keyframe
            def _w(orig=orig, mi=mi):
                try:
                    orig()
                except Exception:
                    pass
                vc.request_keyframe(mi)
            s._send_keyframe = _w
        vc.flush_and_keyframe()
        for _ in range(120):
            await asyncio.sleep(0.1)
            if len(frames) >= 3:
                break
        await loop.run_in_executor(None, vc.shutdown)
        try:
            await asyncio.wait_for(
                asyncio.gather(sender.close(), receiver.close()), timeout=4)
        except Exception:
            pass
        return len(frames)

    try:
        n = asyncio.run(_run())
        result = ("OK vsplit frames=%d" % n) if n >= 3 else ("FAIL vsplit frames=%d" % n)
    except Exception as e:
        result = "FAIL %r" % (e,)
    try:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(result)
    except Exception:
        pass
    return result


def _set_dpi_awareness():
    """Make the whole process per-monitor DPI-aware BEFORE any Tk window or ScreenGrabber
    exists, so every thread shares ONE coordinate space.

    Without this, Tk windows are created while the process is still DPI-unaware and mss
    later flips the process to per-monitor aware on the NETWORK thread (see the note at
    ScreenGrabber() in NetClient._run). On a SCALED display (e.g. 125%) that leaves the GUI
    thread's window rects in LOGICAL pixels while the click hit-test (WindowFromPoint) and
    pynput injection run in PHYSICAL pixels — so the blocked region and the actual block
    land in different places and the filter wrongly blocks clicks that reach a foreground
    app. At 100% the two spaces coincide, which is why it only shows up when scaled.

    Best-effort across Windows versions; a harmless no-op where the APIs are missing."""
    how = "none"
    try:
        # Per-Monitor-Aware v2 (Windows 10 1703+): DPI_AWARENESS_CONTEXT = (HANDLE)-4.
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            how = "ctx-v2"
        else:
            raise OSError(ctypes.get_last_error())
    except Exception as e1:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
            how = "shcore-2"
        except Exception as e2:
            try:
                ctypes.windll.user32.SetProcessDPIAware()  # system-aware fallback (Vista+)
                how = "user32-system"
            except Exception:
                how = f"FAILED ({e1!r})"
    if _CLICK_DEBUG:
        try:
            dpi = ctypes.windll.user32.GetDpiForSystem()
        except Exception:
            dpi = "?"
        _click_log(f"[diag build={_AGENT_BUILD} set_dpi_awareness={how} "
                   f"thread_dpi_ctx={_dpi_awareness_name()} GetDpiForSystem={dpi}]")


def _reap_stale_meipass():
    """We os._exit() on shutdown (see __main__) to dodge PyInstaller's onefile cleanup dialog
    ("Failed to remove temporary directory: ..._MEI..."), which the bootloader pops in windowed
    mode when a native DLL (av / ffmpeg / openh264) is still mapped as the process exits. That
    leaves our _MEIPASS behind, so remove leftover _MEI* dirs from PRIOR runs here at startup
    instead. Our own current dir, and any dir a live copy still locks, are skipped (rmtree just
    partially fails and that dir is retried next launch)."""
    if not getattr(sys, "frozen", False) or sys.platform != "win32":
        return
    try:
        import glob
        import shutil
        import tempfile
        cur = os.path.normcase(getattr(sys, "_MEIPASS", "") or "")
        tmp = os.environ.get("TEMP") or tempfile.gettempdir()
        for d in glob.glob(os.path.join(tmp, "_MEI*")):
            if not os.path.isdir(d) or os.path.normcase(d) == cur:
                continue
            shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


def _is_elevated():
    """True if this process runs with an elevated (admin) token. Non-win32 -> True (no UAC model).
    Used to pick the capture path: elevated -> SYSTEM cap-worker (secure desktop); not elevated ->
    the user cap-worker split, until the viewer requests on-demand elevation (relaunches us elevated)."""
    if sys.platform != "win32":
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _silent_replace_running_instance():
    """Kill other agent copies WITHOUT a prompt — used by --elevated-takeover, where the user already
    authorized the elevation via the agent's dialog. Only terminates when FROZEN, by exact PID, never
    our own tree (mirrors _replace_running_instance's kill without its askyesno)."""
    if not getattr(sys, "frozen", False):
        return
    try:
        for pid in _other_agent_pids():
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           creationflags=0x08000000, timeout=10, capture_output=True)
        time.sleep(0.8)   # let the old copy fully release its mutex / relay socket before we connect
    except Exception:
        pass


def _acquire_single_instance():
    """Detect/claim single-instance ownership on this machine.

    Two agent copies read the same stable {code, secret} from config.json and both claim
    the SAME relay session, so each one's connect evicts the other's socket (SessionDO
    replaces the registered agent socket on every connect). The result is an endless
    flap: the code flickers between the real code and the placeholder and no viewer can
    connect. A named mutex in the per-session namespace catches the common case — a
    fresh launch while an earlier copy is still alive (e.g. minimized to the tray).

    Returns (handle, already_running): `handle` is kept alive for the process lifetime
    (Windows frees it on exit) and, once held, makes future launches see us; it is a
    truthy sentinel on non-Windows / any error so startup always proceeds (never worse
    than before). `already_running` is True iff another copy already held the mutex.
    --selfcheck does not call this, so headless checks can always run."""
    if sys.platform != "win32":
        return True, False
    try:
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        handle = k32.CreateMutexW(None, False, "Local\\AudiobusRemoteAgent")
        err = ctypes.get_last_error()
        if not handle:
            return True, False  # couldn't create the mutex at all: don't block startup
        return handle, (err == 183)  # 183 = ERROR_ALREADY_EXISTS
    except Exception:
        return True, False


def _replace_running_instance():
    """Another copy is already running. Ask the user whether to replace it (the common
    case being a freshly downloaded update launched while the old copy sits in the tray).
    Returns True if the caller should PROCEED (we terminated the other copy), False if it
    should exit and leave the running copy in place.

    Only terminates when FROZEN, matching on our own exe name, so running from source in
    development can never kill a stray python.exe by name."""
    frozen = getattr(sys, "frozen", False)
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        if not frozen:
            # From source (dev): can't safely kill by exe name. Just inform and exit.
            messagebox.showinfo("Audiobus Remote", tr("agent.already_running"), parent=root)
            root.destroy()
            return False
        replace = messagebox.askyesno("Audiobus Remote", tr("agent.already_running"),
                                      parent=root)
        root.destroy()
    except Exception:
        return False
    if not replace:
        return False
    # Force-kill every OTHER agent process, by exact PID (never our own tree). Resolving
    # PIDs by image-name prefix closes a copy re-downloaded as 'audiobus-agent (1).exe',
    # which the previous kill-by-name missed. /T also reaps its pre-spawned video child.
    # The old copy's mutex handle, tray icon and relay socket free as it dies; the DO then
    # hands the session to our new connect (replace-on-connect).
    try:
        for pid in _other_agent_pids():
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           creationflags=0x08000000, timeout=10, capture_output=True)
        time.sleep(0.8)  # let the old process fully release its resources
    except Exception:
        pass
    return True


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    # Capture topology. The SYSTEM cap-worker (secure desktop + UIPI input fix) is the DEFAULT; pass
    # --legacy-capture to fall back to the in-process mss path. --raw-capture (user-worker, no SYSTEM)
    # stays available for testing. A child mode (--video-child / --cap-worker / --secure-*) carries its
    # own flags from the parent, so don't re-default those.
    _child_mode = any(getattr(args, a, False) for a in
                      ("video_child", "cap_worker", "secure_service", "secure_helper", "secure_test",
                       "install_capsvc"))
    if not _child_mode:
        if getattr(args, "legacy_capture", False):
            args.raw_capture = False
            args.raw_system = False
        elif getattr(args, "raw_capture", False) or getattr(args, "raw_system", False):
            pass                          # explicit flag: honor it
        elif _is_elevated():
            args.raw_system = True        # elevated: SYSTEM cap-worker (secure desktop + elevated input)
        else:
            args.raw_capture = True       # not elevated: USER cap-worker split (same smooth 3-process
            #                               pipeline, normal desktop only). NOT mss — mss shares capture
            #                               + encode on one GIL and is laggier. `--legacy-capture` forces
            #                               mss if the split misbehaves on a machine.
    if getattr(args, "raw_system", False):
        args.raw_capture = True           # --raw-system implies the split pipeline
    if getattr(args, "selfcheck", None):
        print(run_selfcheck(args.selfcheck))
        return
    if getattr(args, "selfcheck_vsplit", None):
        print(run_selfcheck_vsplit(args.selfcheck_vsplit,
                                   getattr(args, "video_codec", "auto")))
        return
    # The capture/encode child runs ONLY this and exits — before the single-instance
    # guard (it's a second copy of this exe and must not trip the mutex) and the GUI.
    if getattr(args, "video_child", False):
        run_video_child(args.vport, raw=getattr(args, "raw_capture", False),
                        system=getattr(args, "raw_system", False))
        return
    # The cap-worker (topology b): a second copy of this exe that GDI-grabs and ships RAW frames to
    # the encode child. Runs before the single-instance guard (it is not the main agent). A SYSTEM
    # worker is spawned with --secure-log, so adopt that visible path for its diagnostics.
    if getattr(args, "cap_worker", False):
        if getattr(args, "secure_log", None):
            _set_secure_paths(args.secure_log, getattr(args, "secure_png", None))
        _set_capworker_port(args.capport)   # so _sas_event_name() matches the session-0 service's
        run_cap_worker(args.capport)
        return
    # Secure-desktop phase-1 helpers (run before the single-instance guard: the helper is a
    # transient SYSTEM child and the test is a one-shot command, neither is the main agent).
    # Adopt the user-visible log/frame paths first so the SYSTEM service + helper log where we
    # can see them (their own expanduser("~") would point at the hidden systemprofile dir).
    if getattr(args, "secure_service", False) or getattr(args, "secure_helper", False):
        _set_secure_paths(getattr(args, "secure_log", None), getattr(args, "secure_png", None))
    if getattr(args, "secure_service", False):
        _set_secure_svcname(getattr(args, "secure_svcname", None))
        # T3: if a cap-worker port was threaded in, the service spawns the live cap-worker (not the
        # phase-1 --secure-helper) into the console session.
        _set_capworker_port(getattr(args, "capworker_port", 0))
        run_secure_service()
        return
    if getattr(args, "secure_helper", False):
        run_secure_helper()
        return
    if getattr(args, "secure_test", False):
        run_secure_test()
        return
    # On-demand elevation helper: elevated, short-lived, runs only the admin `sc` install steps so the
    # non-elevated agent never restarts. Runs before the single-instance guard (it is not the agent).
    if getattr(args, "install_capsvc", False):
        _install_capsvc(args.capport, getattr(args, "secure_svcname", None),
                        getattr(args, "secure_log", None))
        return
    # Unattended silent-elevation arming: install/remove the persistent cap service (elevated, one UAC).
    if getattr(args, "install_elevsvc", False):
        _install_elevsvc(getattr(args, "secure_log", None))
        return
    if getattr(args, "remove_elevsvc", False):
        _remove_elevsvc()
        return
    # On-demand printer-redirection helper: elevated, short-lived, adds/removes the redirected PDF printer.
    if getattr(args, "install_printer", False):
        _install_printer(getattr(args, "printer_port", None), getattr(args, "printer_name", None),
                         remove=getattr(args, "printer_remove", False))
        return
    # Remove leftover PyInstaller _MEI* temp dirs from prior runs (we os._exit to dodge the
    # onefile cleanup dialog, so they linger — see __main__ / _reap_stale_meipass).
    _reap_stale_meipass()
    # We hold `_instance_guard` for the whole run so a later launch sees us (and can
    # offer to replace us). If another copy is already running, offer to replace it
    # rather than silently leaving the user on the old copy (e.g. after downloading an
    # update) — see _replace_running_instance.
    _instance_guard, _already_running = _acquire_single_instance()
    if _already_running:
        if getattr(args, "elevated_takeover", False):
            # We are the elevated relaunch the user just authorized: silently replace the running
            # non-elevated copy (no "replace?" prompt), then take over as the elevated agent.
            _silent_replace_running_instance()
        elif not _replace_running_instance():
            return
    # Put the agent process at ABOVE_NORMAL so its net thread (which runs at
    # THREAD_PRIORITY_HIGHEST — the input path) sits a notch ABOVE the video-encode child
    # (also ABOVE_NORMAL). Input stays strictly on top of video even when the remote is
    # busy, so boosting the encoder for smoother video can never cost input responsiveness.
    if sys.platform == "win32":
        try:
            _k = ctypes.windll.kernel32
            _k.GetCurrentProcess.restype = wintypes.HANDLE
            _k.GetCurrentProcess.argtypes = []
            _k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            _k.SetPriorityClass.restype = wintypes.BOOL
            _k.SetPriorityClass(_k.GetCurrentProcess(), 0x00008000)  # ABOVE_NORMAL
        except Exception:
            pass
    _boost_background_process()   # also opt out of EcoQoS power throttling (non-elevated/tray)
    try:
        App(args).run()
    except Exception as e:
        try:
            messagebox.showerror("Audiobus Remote", str(e))
        except Exception:
            sys.stderr.write(str(e) + "\n")
    finally:
        os._exit(0)  # ensure the daemon network thread and executors die


if __name__ == "__main__":
    main()
    # Exit HARD so PyInstaller's onefile bootloader never runs its _MEIPASS cleanup — in windowed
    # mode a still-mapped native DLL makes that cleanup fail and pop a "Failed to remove temporary
    # directory" dialog. The leftover dir is reaped at the next launch (see _reap_stale_meipass).
    # Covers every process that reaches here: the agent, the encode child, and the cap-worker.
    if getattr(sys, "frozen", False):
        os._exit(0)
