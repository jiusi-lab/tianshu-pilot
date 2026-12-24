#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Linux & Xinchang Desktop (Ubuntu / Kylin UKUI / UOS DDE) X11 + Wayland Native UI Driver.

Explicitly handles real-world remote SSH + X11/Wayland boundaries:
  1. Remote SSH Session Discovery (single cached roundtrip):
       * Non-interactive SSH shells rarely inherit `DISPLAY`, `XAUTHORITY`,
         `WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR`, or `DBUS_SESSION_BUS_ADDRESS`.
       * Discovers active sessions via `loginctl`, `/proc/*/cmdline`, `/tmp/.X11-unix/X*`,
         `/run/user/*/wayland-*`, and candidate `XAUTHORITY` files (including LightDM/GDM/SDDM).
       * Distinguishes `active_user` desktop sessions vs `greeter` login screens vs `headless`,
         and accurately classifies SSH auth/connect errors instead of misreporting `ENV_NO_GUI_DISPLAY`.
  2. Dual X11 Backend (works on minimal Kylin V10 / UOS / CentOS servers with ZERO extra packages):
       * Preferred: `python3-mss` + `xdotool` (when installed on remote host).
       * Agentless Zero-Install Fallback: pure-RAM `ctypes` (`libX11.so.6` + `libXtst.so.6` + stdlib `zlib`),
         requiring zero remote installs and writing 0 temp files to remote disk.
  3. Wayland Security Boundary:
       * Enforces fail-closed preflight (`ENV_WAYLAND_SANDBOX_BLOCKED`) if `/dev/uinput` (`ydotoold`)
         or `grim` / Portal capture is unavailable — never silently pretends `xdotool` succeeded on Wayland!
  4. POSIX-safe `shlex.quote` + SSH ControlMaster multiplexing for low per-action latency.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image

from protocol import (
    FramePacket,
    PointerAndWindowState,
    UINode,
    WindowMeta,
    compute_dhash64_from_pil,
    create_privacy_blackout_frame,
    encode_pil_to_ram,
    is_sensitive_window,
    normalize_role,
    now_ms,
)
from ssh_auth import (
    build_ssh_command,
    classify_ssh_error as _ssh_classify_error,
    compute_control_path,
    derive_cred_id,
    normalize_auth_mode,
)

# Remote Python 3.6+ probe script: single SSH call for OS, sessions, sockets, XAUTHORITY,
# tools, and live libX11/libXtst connectivity check. Emits OMNI_JSON:<payload> to ignore MOTD noise.
_REMOTE_DISCOVERY_PY = r"""
import ctypes, ctypes.util, glob, importlib.util, json, os, pwd, re, shutil, subprocess

def _run(cmd, timeout=2.5):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        return p.stdout.decode("utf-8", errors="replace")
    except Exception:
        return ""

os_info = {}
try:
    with open("/etc/os-release", "r", encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            if "=" in ln:
                k, v = ln.strip().split("=", 1)
                os_info[k] = v.strip('"').strip("'")
except Exception:
    pass

sessions = []
raw_ls = _run(["loginctl", "list-sessions", "--no-legend"])
for ln in raw_ls.splitlines():
    cols = ln.split()
    if not cols:
        continue
    sid = cols[0]
    info = {}
    out = _run(["loginctl", "show-session", sid,
                "-p", "Name", "-p", "User", "-p", "Type", "-p", "Class",
                "-p", "Active", "-p", "Display", "-p", "State",
                "-p", "LockedHint", "-p", "Desktop", "-p", "Seat", "-p", "Remote"])
    for iln in out.splitlines():
        if "=" in iln:
            k, v = iln.split("=", 1)
            info[k.strip()] = v.strip()
    if info:
        info["Id"] = sid
        sessions.append(info)

# Scan /proc/*/cmdline for display servers, greeters, and desktop environments
x_procs = []
greeter_procs = []
de_procs = []
wayland_procs = []
greeter_kws = ("ukui-greeter", "lightdm-gtk-greeter", "sddm-greeter", "gdm-greeter", "slick-greeter", "deepin-greeter")
de_kws = ("ukui-session", "dde-desktop", "dde-session", "gnome-shell", "kwin_x11", "kwin_wayland",
          "xfce4-session", "mate-session", "lxsession", "cinnamon-session", "plasmashell")
wl_kws = ("sway", "weston", "wayfire", "hyprland", "kwin_wayland", "mutters", "Xwayland")

for pdir in glob.glob("/proc/[0-9]*"):
    try:
        with open(os.path.join(pdir, "cmdline"), "rb") as fh:
            raw = fh.read(4096)
        if not raw:
            continue
        argv = [a.decode("utf-8", errors="replace") for a in raw.split(b"\x00") if a]
        if not argv:
            continue
        exe = os.path.basename(argv[0])
        joined = " ".join(argv)
        if exe in ("Xorg", "X", "Xvfb", "Xwayland"):
            disp = ""
            auth = ""
            for i, tok in enumerate(argv):
                if re.match(r"^:\d+(\.\d+)?$", tok):
                    disp = tok
                if tok == "-auth" and i + 1 < len(argv):
                    auth = argv[i + 1]
            x_procs.append({"exe": exe, "display": disp, "auth": auth})
        if any(kw in exe or kw in joined for kw in greeter_kws):
            greeter_procs.append(exe)
        if any(kw == exe or kw in exe for kw in de_kws):
            de_procs.append(exe)
        if any(kw == exe for kw in wl_kws):
            wayland_procs.append(exe)
    except Exception:
        continue

x_sockets = []
for sp in sorted(glob.glob("/tmp/.X11-unix/X*")):
    name = os.path.basename(sp)
    if len(name) > 1 and name[1:].isdigit():
        x_sockets.append(":" + name[1:])

wl_sockets = []
for wp in sorted(glob.glob("/run/user/*/wayland-*")):
    if wp.endswith(".lock"):
        continue
    m = re.match(r"^/run/user/(\d+)/(wayland-\d+)$", wp)
    if m:
        wl_sockets.append({"uid": int(m.group(1)), "display": m.group(2), "runtime_dir": "/run/user/" + m.group(1)})

# Candidate session values in priority order: active user > greeter > env > bare socket
env_type = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
env_disp = os.environ.get("DISPLAY", "").strip()
env_wl = os.environ.get("WAYLAND_DISPLAY", "").strip()
env_auth = os.environ.get("XAUTHORITY", "").strip()
env_rt = os.environ.get("XDG_RUNTIME_DIR", "").strip()
env_dbus = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()

active_user_sess = [s for s in sessions if s.get("Class") == "user" and s.get("Type", "").lower() in ("x11", "wayland") and s.get("Active") == "yes"]
any_user_sess = [s for s in sessions if s.get("Class") == "user" and s.get("Type", "").lower() in ("x11", "wayland")]
greeter_sess = [s for s in sessions if s.get("Class") == "greeter" or s.get("Name", "") in ("lightdm", "gdm", "sddm", "mdm")]

def _uid_runtime(uid_str):
    if not uid_str or not str(uid_str).isdigit():
        return "", ""
    rt = "/run/user/" + str(uid_str)
    bus = "unix:path=" + rt + "/bus" if os.path.exists(rt + "/bus") else ""
    return (rt if os.path.isdir(rt) else ""), bus

def _collect_xauth(disp, user_name="", uid_str=""):
    cands = []
    if env_auth:
        cands.append(env_auth)
    for xp in x_procs:
        if xp.get("auth") and (not disp or not xp.get("display") or xp.get("display") == disp):
            cands.append(xp["auth"])
    if user_name:
        try:
            home = pwd.getpwnam(user_name).pw_dir
            cands.append(os.path.join(home, ".Xauthority"))
        except Exception:
            pass
    if uid_str and str(uid_str).isdigit():
        rt = "/run/user/" + str(uid_str)
        cands.append(rt + "/gdm/Xauthority")
        cands.extend(sorted(glob.glob(rt + "/xauth*")))
        cands.extend(sorted(glob.glob(rt + "/.mutter-Xwaylandauth*")))
    dnum = disp.lstrip(":") if disp else ""
    if dnum:
        cands.append("/run/lightdm/root/:" + dnum)
    cands.extend(sorted(glob.glob("/run/lightdm/root/:*")))
    cands.extend(sorted(glob.glob("/var/run/xauth/*")))
    cands.extend(sorted(glob.glob("/tmp/xauth*")))
    cands.append(os.path.expanduser("~/.Xauthority"))
    cands.append("/root/.Xauthority")
    seen = set()
    out = []
    for c in cands:
        if c and c not in seen and os.path.isfile(c):
            seen.add(c)
            out.append(c)
    return out

def _test_x11_open(disp, auth_path):
    lib_x11_name = ctypes.util.find_library("X11") or "libX11.so.6"
    lib_xtst_name = ctypes.util.find_library("Xtst") or "libXtst.so.6"
    try:
        lx = ctypes.CDLL(lib_x11_name)
    except Exception:
        return {"open": False, "error": "libX11_missing", "libx11": False, "libxtst": False}
    lx.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lx.XOpenDisplay.restype = ctypes.c_void_p
    lx.XDefaultScreen.argtypes = [ctypes.c_void_p]
    lx.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lx.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lx.XCloseDisplay.argtypes = [ctypes.c_void_p]
    old_auth = os.environ.get("XAUTHORITY")
    if auth_path:
        os.environ["XAUTHORITY"] = auth_path
    else:
        os.environ.pop("XAUTHORITY", None)
    try:
        dpy = lx.XOpenDisplay(disp.encode("utf-8"))
        if not dpy:
            return {"open": False, "error": "XOpenDisplay_failed", "libx11": True, "libxtst": False}
        try:
            scr = lx.XDefaultScreen(dpy)
            sw = int(lx.XDisplayWidth(dpy, scr))
            sh = int(lx.XDisplayHeight(dpy, scr))
            xtst_ok = False
            try:
                lt = ctypes.CDLL(lib_xtst_name)
                ev, er, mj, mn = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
                lt.XTestQueryExtension.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
                xtst_ok = bool(lt.XTestQueryExtension(dpy, ctypes.byref(ev), ctypes.byref(er), ctypes.byref(mj), ctypes.byref(mn)))
            except Exception:
                xtst_ok = False
            return {"open": True, "width": sw, "height": sh, "libx11": True, "libxtst": xtst_ok, "error": ""}
        finally:
            lx.XCloseDisplay(dpy)
    finally:
        if old_auth is not None:
            os.environ["XAUTHORITY"] = old_auth
        else:
            os.environ.pop("XAUTHORITY", None)

session_type = "headless"
desktop_state = "headless"
display = ""
wayland_display = ""
xauthority = ""
runtime_dir = env_rt
dbus_addr = env_dbus
display_user = ""
desktop_env = ""
x11_probe = {"open": False, "libx11": False, "libxtst": False, "width": 0, "height": 0, "error": ""}

chosen_user_sess = active_user_sess[0] if active_user_sess else (any_user_sess[0] if any_user_sess else None)

if chosen_user_sess:
    st = chosen_user_sess.get("Type", "").lower()
    display_user = chosen_user_sess.get("Name", "")
    desktop_env = chosen_user_sess.get("Desktop", "") or (de_procs[0] if de_procs else "")
    rt, bus = _uid_runtime(chosen_user_sess.get("User", ""))
    runtime_dir = rt or runtime_dir
    dbus_addr = bus or dbus_addr
    desktop_state = "locked" if chosen_user_sess.get("LockedHint", "").lower() == "yes" else "active_user"
    if st == "wayland":
        session_type = "wayland"
        uid_i = int(chosen_user_sess.get("User", "0") or 0) if str(chosen_user_sess.get("User", "")).isdigit() else -1
        for ws in wl_sockets:
            if uid_i < 0 or ws["uid"] == uid_i:
                wayland_display = ws["display"]
                runtime_dir = ws["runtime_dir"]
                break
        if not wayland_display and env_wl:
            wayland_display = env_wl
        display = chosen_user_sess.get("Display", "") or (x_sockets[0] if x_sockets else env_disp)
    else:
        session_type = "x11"
        display = chosen_user_sess.get("Display", "") or env_disp or (x_sockets[0] if x_sockets else ":0")
elif env_type == "wayland" or (env_wl and not x_sockets):
    session_type = "wayland"
    wayland_display = env_wl
    desktop_state = "active_user"
elif wl_sockets and not x_sockets:
    session_type = "wayland"
    wayland_display = wl_sockets[0]["display"]
    runtime_dir = wl_sockets[0]["runtime_dir"]
    desktop_state = "active_user"
elif env_disp or x_sockets or x_procs:
    session_type = "x11"
    display = env_disp or (x_sockets[0] if x_sockets else (x_procs[0].get("display") or ":0"))
    if greeter_sess or greeter_procs:
        desktop_state = "greeter"
        gs = greeter_sess[0] if greeter_sess else {}
        display_user = gs.get("Name", "") or "greeter"
        desktop_env = greeter_procs[0] if greeter_procs else "greeter"
        rt, bus = _uid_runtime(gs.get("User", ""))
        runtime_dir = rt or runtime_dir
        dbus_addr = bus or dbus_addr
    else:
        desktop_state = "active_user" if de_procs else "x11_bare"
        desktop_env = de_procs[0] if de_procs else ""

# Probe candidate XAUTHORITY files when X11 is detected
if session_type == "x11" and display:
    auth_cands = _collect_xauth(display, display_user, (chosen_user_sess or (greeter_sess[0] if greeter_sess else {})).get("User", ""))
    # Always try no-auth last (e.g. Xvfb -ac / xhost +)
    tried = auth_cands + [""]
    last_err = ""
    for ap in tried:
        if ap and not os.access(ap, os.R_OK):
            last_err = "XAUTHORITY_unreadable:" + ap
            continue
        pr = _test_x11_open(display, ap)
        if pr.get("open"):
            x11_probe = pr
            xauthority = ap
            break
        last_err = pr.get("error") or last_err
        x11_probe = pr
    if not x11_probe.get("open") and not x11_probe.get("error"):
        x11_probe["error"] = last_err

caps = {
    "mss": importlib.util.find_spec("mss") is not None,
    "PIL": importlib.util.find_spec("PIL") is not None,
    "pyatspi": importlib.util.find_spec("pyatspi") is not None,
    "Xlib": importlib.util.find_spec("Xlib") is not None,
    "xdotool": shutil.which("xdotool") is not None,
    "ydotool": shutil.which("ydotool") is not None,
    "wmctrl": shutil.which("wmctrl") is not None,
    "grim": shutil.which("grim") is not None,
    "import_cmd": shutil.which("import") is not None,
    "xwd": shutil.which("xwd") is not None,
    "xclip": shutil.which("xclip") is not None,
    "wl_copy": shutil.which("wl-copy") is not None,
    "xrandr": shutil.which("xrandr") is not None,
    "xauth": shutil.which("xauth") is not None,
    "libx11": bool(x11_probe.get("libx11") or ctypes.util.find_library("X11")),
    "libxtst": bool(x11_probe.get("libxtst") or ctypes.util.find_library("Xtst")),
    "uinput_writable": os.access("/dev/uinput", os.W_OK),
}

out = {
    "os_pretty": os_info.get("PRETTY_NAME") or os_info.get("NAME") or "Linux",
    "os_id": os_info.get("ID", ""),
    "session_type": session_type,
    "desktop_state": desktop_state,
    "display": display,
    "wayland_display": wayland_display,
    "xauthority": xauthority,
    "runtime_dir": runtime_dir,
    "dbus_addr": dbus_addr,
    "display_user": display_user,
    "desktop_env": desktop_env,
    "x11_open": bool(x11_probe.get("open")),
    "x11_error": str(x11_probe.get("error") or ""),
    "screen_w": int(x11_probe.get("width") or 0),
    "screen_h": int(x11_probe.get("height") or 0),
    "x_sockets": x_sockets,
    "wayland_sockets": [w["display"] for w in wl_sockets],
    "greeters": greeter_procs,
    "capabilities": caps,
}
print("OMNI_JSON:" + json.dumps(out, ensure_ascii=False))
"""

# Pure-RAM, zero-dependency libX11 + libXtst helper run via `python3 -c` over SSH.
# Handles capture (zlib-compressed raw XImage), pointer/active-window, window list, click, hover,
# scroll, drag, hotkey, and ASCII typing on Python 3.6+ with ZERO third-party packages.
_X11_CTYPES_PY = r"""
import ctypes, ctypes.util, json, os, sys, time, zlib

class _XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
        ("obdata", ctypes.c_void_p),
        ("f_create_image", ctypes.c_void_p),
        ("f_destroy_image", ctypes.c_void_p),
    ]

_DESTROY_FN = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(_XImage))

def _open():
    lx = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
    lt = ctypes.CDLL(ctypes.util.find_library("Xtst") or "libXtst.so.6")
    lx.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lx.XOpenDisplay.restype = ctypes.c_void_p
    lx.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lx.XDefaultScreen.argtypes = [ctypes.c_void_p]
    lx.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lx.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lx.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    lx.XDefaultRootWindow.restype = ctypes.c_ulong
    lx.XGetImage.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int]
    lx.XGetImage.restype = ctypes.POINTER(_XImage)
    lx.XQueryPointer.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_uint),
    ]
    lx.XQueryPointer.restype = ctypes.c_int
    lx.XGetInputFocus.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int)]
    lx.XFetchName.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_char_p)]
    lx.XFetchName.restype = ctypes.c_int
    lx.XFree.argtypes = [ctypes.c_void_p]
    lx.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lx.XInternAtom.restype = ctypes.c_ulong
    lx.XGetWindowProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long,
        ctypes.c_int, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p),
    ]
    lx.XGetWindowProperty.restype = ctypes.c_int
    lx.XGetGeometry.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
    ]
    lx.XGetGeometry.restype = ctypes.c_int
    lx.XTranslateCoordinates.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong),
    ]
    lx.XTranslateCoordinates.restype = ctypes.c_int
    lx.XQueryTree.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint),
    ]
    lx.XQueryTree.restype = ctypes.c_int
    lx.XStringToKeysym.argtypes = [ctypes.c_char_p]
    lx.XStringToKeysym.restype = ctypes.c_ulong
    lx.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lx.XKeysymToKeycode.restype = ctypes.c_ubyte
    lx.XFlush.argtypes = [ctypes.c_void_p]
    lx.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lx.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lx.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    lt.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
    lt.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    lt.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    dpy = lx.XOpenDisplay(None)
    if not dpy:
        raise RuntimeError("XOpenDisplay_failed")
    return lx, lt, dpy

def _get_prop(lx, dpy, win, atom_name, max_longs=256):
    atom = lx.XInternAtom(dpy, atom_name.encode("ascii"), 1)
    if not atom:
        return 0, 0, b""
    actual_type = ctypes.c_ulong()
    actual_fmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    prop_p = ctypes.c_void_p()
    rc = lx.XGetWindowProperty(dpy, win, atom, 0, max_longs, 0, 0,
                               ctypes.byref(actual_type), ctypes.byref(actual_fmt),
                               ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(prop_p))
    if rc != 0 or not prop_p.value:
        return 0, 0, b""
    try:
        nbytes = 0
        if actual_fmt.value == 8:
            nbytes = nitems.value
        elif actual_fmt.value == 16:
            nbytes = nitems.value * 2
        elif actual_fmt.value == 32:
            nbytes = nitems.value * ctypes.sizeof(ctypes.c_long)
        data = ctypes.string_at(prop_p.value, nbytes) if nbytes else b""
        return actual_fmt.value, nitems.value, data
    finally:
        lx.XFree(prop_p)

def _win_title(lx, dpy, win):
    fmt, _, data = _get_prop(lx, dpy, win, "_NET_WM_NAME", 128)
    if fmt == 8 and data:
        return data.decode("utf-8", errors="replace").strip("\x00 ")
    name_p = ctypes.c_char_p()
    if lx.XFetchName(dpy, win, ctypes.byref(name_p)) and name_p.value:
        try:
            return name_p.value.decode("utf-8", errors="replace").strip()
        finally:
            lx.XFree(name_p)
    return ""

def _win_pid(lx, dpy, win):
    fmt, nitems, data = _get_prop(lx, dpy, win, "_NET_WM_PID", 2)
    if fmt == 32 and nitems >= 1 and len(data) >= ctypes.sizeof(ctypes.c_long):
        return int(ctypes.c_long.from_buffer_copy(data[:ctypes.sizeof(ctypes.c_long)]).value)
    return 0

def _win_geom(lx, dpy, root, win):
    rr = ctypes.c_ulong()
    x, y = ctypes.c_int(), ctypes.c_int()
    w, h, bw, dp = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
    if not lx.XGetGeometry(dpy, win, ctypes.byref(rr), ctypes.byref(x), ctypes.byref(y),
                           ctypes.byref(w), ctypes.byref(h), ctypes.byref(bw), ctypes.byref(dp)):
        return None
    dx, dy = ctypes.c_int(), ctypes.c_int()
    child = ctypes.c_ulong()
    lx.XTranslateCoordinates(dpy, win, root, 0, 0, ctypes.byref(dx), ctypes.byref(dy), ctypes.byref(child))
    return (int(dx.value), int(dy.value), int(w.value), int(h.value))

_KEYSYM_MAP = {
    "ctrl": "Control_L", "control": "Control_L", "cmd": "Control_L", "command": "Control_L",
    "shift": "Shift_L", "alt": "Alt_L", "option": "Alt_L", "meta": "Super_L", "win": "Super_L", "super": "Super_L",
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "backspace": "BackSpace", "delete": "Delete", "space": "space",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "pageup": "Page_Up", "pagedown": "Page_Down",
}
_CHAR_MAP = {
    " ": ("space", False), "\n": ("Return", False), "\r": ("Return", False), "\t": ("Tab", False),
    "!": ("exclam", True), "@": ("at", True), "#": ("numbersign", True), "$": ("dollar", True),
    "%": ("percent", True), "^": ("asciicircum", True), "&": ("ampersand", True), "*": ("asterisk", True),
    "(": ("parenleft", True), ")": ("parenright", True), "-": ("minus", False), "_": ("underscore", True),
    "=": ("equal", False), "+": ("plus", True), "[": ("bracketleft", False), "{": ("braceleft", True),
    "]": ("bracketright", False), "}": ("braceright", True), "\\": ("backslash", False), "|": ("bar", True),
    ";": ("semicolon", False), ":": ("colon", True), "'": ("apostrophe", False), '"': ("quotedbl", True),
    ",": ("comma", False), "<": ("less", True), ".": ("period", False), ">": ("greater", True),
    "/": ("slash", False), "?": ("question", True), "`": ("grave", False), "~": ("asciitilde", True),
}

def _press_key_name(lx, lt, dpy, name, shift=False):
    ks = lx.XStringToKeysym(name.encode("ascii"))
    if not ks:
        return False
    kc = lx.XKeysymToKeycode(dpy, ks)
    if not kc:
        return False
    sh_kc = lx.XKeysymToKeycode(dpy, lx.XStringToKeysym(b"Shift_L")) if shift else 0
    if shift and sh_kc:
        lt.XTestFakeKeyEvent(dpy, sh_kc, 1, 0)
    lt.XTestFakeKeyEvent(dpy, kc, 1, 0)
    lt.XTestFakeKeyEvent(dpy, kc, 0, 0)
    if shift and sh_kc:
        lt.XTestFakeKeyEvent(dpy, sh_kc, 0, 0)
    return True

req = json.loads(sys.stdin.read() or "{}")
op = req.get("op", "")
lx, lt, dpy = _open()
try:
    scr = lx.XDefaultScreen(dpy)
    root = lx.XDefaultRootWindow(dpy)
    if op == "capture":
        sw = int(lx.XDisplayWidth(dpy, scr))
        sh = int(lx.XDisplayHeight(dpy, scr))
        img_p = lx.XGetImage(dpy, root, 0, 0, sw, sh, 0xFFFFFFFFFFFFFFFF, 2)  # ZPixmap=2
        if not img_p:
            raise RuntimeError("XGetImage_failed")
        try:
            im = img_p.contents
            size = im.bytes_per_line * im.height
            raw = ctypes.string_at(im.data, size)
            comp = zlib.compress(raw, 1)
            meta = {
                "w": im.width, "h": im.height, "bpl": im.bytes_per_line,
                "bpp": im.bits_per_pixel, "depth": im.depth, "byte_order": im.byte_order,
                "rmask": int(im.red_mask), "gmask": int(im.green_mask), "bmask": int(im.blue_mask),
                "zlen": len(comp),
            }
            sys.stdout.buffer.write(("OMNI_FRAME:" + json.dumps(meta) + "\n").encode("ascii"))
            sys.stdout.buffer.write(comp)
            sys.stdout.buffer.flush()
        finally:
            if img_p.contents.f_destroy_image:
                _DESTROY_FN(img_p.contents.f_destroy_image)(img_p)
    elif op == "pointer":
        r_ret, c_ret = ctypes.c_ulong(), ctypes.c_ulong()
        rx, ry, wx, wy = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        mask = ctypes.c_uint()
        lx.XQueryPointer(dpy, root, ctypes.byref(r_ret), ctypes.byref(c_ret),
                         ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(wx), ctypes.byref(wy), ctypes.byref(mask))
        win = 0
        fmt, nitems, data = _get_prop(lx, dpy, root, "_NET_ACTIVE_WINDOW", 2)
        if fmt == 32 and nitems >= 1 and len(data) >= ctypes.sizeof(ctypes.c_long):
            win = int(ctypes.c_ulong.from_buffer_copy(data[:ctypes.sizeof(ctypes.c_ulong)]).value)
        if not win:
            fw = ctypes.c_ulong()
            rev = ctypes.c_int()
            lx.XGetInputFocus(dpy, ctypes.byref(fw), ctypes.byref(rev))
            if fw.value and fw.value != 1:
                win = int(fw.value)
        title = _win_title(lx, dpy, win) if win else ""
        pid = _win_pid(lx, dpy, win) if win else 0
        print("OMNI_JSON:" + json.dumps({"cx": int(rx.value), "cy": int(ry.value), "pid": pid, "title": title}, ensure_ascii=False))
    elif op == "windows":
        wins = []
        fmt, nitems, data = _get_prop(lx, dpy, root, "_NET_CLIENT_LIST", 256)
        wids = []
        if fmt == 32 and nitems > 0:
            sz = ctypes.sizeof(ctypes.c_ulong)
            for i in range(int(nitems)):
                chunk = data[i * sz:(i + 1) * sz]
                if len(chunk) == sz:
                    wids.append(int(ctypes.c_ulong.from_buffer_copy(chunk).value))
        else:
            rr, pr = ctypes.c_ulong(), ctypes.c_ulong()
            children_p = ctypes.c_void_p()
            nch = ctypes.c_uint()
            if lx.XQueryTree(dpy, root, ctypes.byref(rr), ctypes.byref(pr), ctypes.byref(children_p), ctypes.byref(nch)) and children_p.value:
                try:
                    arr_t = ctypes.c_ulong * nch.value
                    wids = [int(v) for v in ctypes.cast(children_p, ctypes.POINTER(arr_t)).contents]
                finally:
                    lx.XFree(children_p)
        for wid in wids[:120]:
            title = _win_title(lx, dpy, wid)
            if not title:
                continue
            g = _win_geom(lx, dpy, root, wid)
            if not g or g[2] <= 2 or g[3] <= 2:
                continue
            wins.append({"wid": hex(wid), "pid": _win_pid(lx, dpy, wid), "title": title, "bounds": list(g)})
        print("OMNI_JSON:" + json.dumps({"windows": wins}, ensure_ascii=False))
    elif op == "click":
        x, y = int(req["x"]), int(req["y"])
        btn = int(req.get("button", 1))
        cnt = max(1, int(req.get("count", 1)))
        lt.XTestFakeMotionEvent(dpy, -1, x, y, 0)
        for i in range(cnt):
            lt.XTestFakeButtonEvent(dpy, btn, 1, 0)
            lx.XSync(dpy, 0)
            time.sleep(0.015)
            lt.XTestFakeButtonEvent(dpy, btn, 0, 0)
            lx.XSync(dpy, 0)
            if i + 1 < cnt:
                time.sleep(0.02)
        print("OMNI_JSON:" + json.dumps({"ok": True}))
    elif op == "hover":
        lt.XTestFakeMotionEvent(dpy, -1, int(req["x"]), int(req["y"]), 0)
        lx.XSync(dpy, 0)
        print("OMNI_JSON:" + json.dumps({"ok": True}))
    elif op == "scroll":
        lt.XTestFakeMotionEvent(dpy, -1, int(req["x"]), int(req["y"]), 0)
        btn_y = 5 if req.get("dy", 0) > 0 else 4
        btn_x = 7 if req.get("dx", 0) > 0 else 6
        for _ in range(int(req.get("ticks_y", 0))):
            lt.XTestFakeButtonEvent(dpy, btn_y, 1, 0)
            lt.XTestFakeButtonEvent(dpy, btn_y, 0, 0)
        for _ in range(int(req.get("ticks_x", 0))):
            lt.XTestFakeButtonEvent(dpy, btn_x, 1, 0)
            lt.XTestFakeButtonEvent(dpy, btn_x, 0, 0)
        lx.XSync(dpy, 0)
        print("OMNI_JSON:" + json.dumps({"ok": True}))
    elif op == "drag":
        x1, y1, x2, y2 = int(req["x1"]), int(req["y1"]), int(req["x2"]), int(req["y2"])
        dur = max(0.05, int(req.get("duration_ms", 240)) / 1000.0)
        lt.XTestFakeMotionEvent(dpy, -1, x1, y1, 0)
        lt.XTestFakeButtonEvent(dpy, 1, 1, 0)
        lx.XSync(dpy, 0)
        steps = 10
        for i in range(1, steps + 1):
            lt.XTestFakeMotionEvent(dpy, -1, int(round(x1 + (x2 - x1) * i / steps)), int(round(y1 + (y2 - y1) * i / steps)), 0)
            lx.XFlush(dpy)
            time.sleep(dur / steps)
        lt.XTestFakeButtonEvent(dpy, 1, 0, 0)
        lx.XSync(dpy, 0)
        print("OMNI_JSON:" + json.dumps({"ok": True}))
    elif op == "type_ascii":
        text = req.get("text", "")
        for ch in text:
            if ch in _CHAR_MAP:
                nm, sh = _CHAR_MAP[ch]
                _press_key_name(lx, lt, dpy, nm, shift=sh)
            elif "a" <= ch <= "z":
                _press_key_name(lx, lt, dpy, ch, shift=False)
            elif "A" <= ch <= "Z":
                _press_key_name(lx, lt, dpy, ch.lower(), shift=True)
            elif "0" <= ch <= "9":
                _press_key_name(lx, lt, dpy, ch, shift=False)
            else:
                raise RuntimeError("unsupported_non_ascii_char")
            lx.XFlush(dpy)
            time.sleep(0.004)
        lx.XSync(dpy, 0)
        print("OMNI_JSON:" + json.dumps({"ok": True}))
    elif op == "hotkey":
        keys = req.get("keys") or []
        codes = []
        for k in keys:
            low = str(k).strip().lower()
            nm = _KEYSYM_MAP.get(low, low if len(low) == 1 else k)
            ks = lx.XStringToKeysym(str(nm).encode("ascii"))
            kc = lx.XKeysymToKeycode(dpy, ks) if ks else 0
            if not kc:
                raise RuntimeError("unknown_keysym:" + str(k))
            codes.append(kc)
        for kc in codes:
            lt.XTestFakeKeyEvent(dpy, kc, 1, 0)
        for kc in reversed(codes):
            lt.XTestFakeKeyEvent(dpy, kc, 0, 0)
        lx.XSync(dpy, 0)
        print("OMNI_JSON:" + json.dumps({"ok": True}))
    elif op == "focus":
        target = str(req.get("app", "")).lower()
        fmt, nitems, data = _get_prop(lx, dpy, root, "_NET_CLIENT_LIST", 256)
        found = False
        if fmt == 32 and nitems > 0:
            sz = ctypes.sizeof(ctypes.c_ulong)
            for i in range(int(nitems)):
                wid = int(ctypes.c_ulong.from_buffer_copy(data[i * sz:(i + 1) * sz]).value)
                if target in _win_title(lx, dpy, wid).lower():
                    lx.XRaiseWindow(dpy, wid)
                    lx.XSetInputFocus(dpy, wid, 1, 0)
                    lx.XSync(dpy, 0)
                    found = True
                    break
        print("OMNI_JSON:" + json.dumps({"ok": found}))
    else:
        raise RuntimeError("unknown_op:" + op)
finally:
    lx.XCloseDisplay(dpy)
"""


def _extract_sentinel_json(stdout_bytes: bytes, marker: str = "OMNI_JSON:") -> Optional[Dict[str, Any]]:
    text = stdout_bytes.decode("utf-8", errors="replace")
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith(marker):
            try:
                parsed = json.loads(stripped[len(marker):])
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return None
    return None


def _classify_ssh_error(
    returncode: int,
    stderr_bytes: bytes,
    stdout_bytes: bytes = b"",
    *,
    used_password: bool = False,
    ssh_target: str = "",
    ssh_port: int = 22,
) -> Tuple[str, str]:
    code, msg, _ = _ssh_classify_error(
        returncode,
        stderr_bytes,
        stdout_bytes,
        used_password=used_password,
        ssh_target=ssh_target,
        ssh_port=ssh_port,
    )
    return code, msg


def _decode_ximage_to_pil(meta: Dict[str, Any], raw_bytes: bytes) -> Image.Image:
    w = int(meta["w"])
    h = int(meta["h"])
    bpl = int(meta["bpl"])
    bpp = int(meta["bpp"])
    rmask = int(meta.get("rmask", 0xFF0000))
    gmask = int(meta.get("gmask", 0x00FF00))
    bmask = int(meta.get("bmask", 0x0000FF))
    byte_order = int(meta.get("byte_order", 0))  # 0=LSBFirst, 1=MSBFirst

    if bpp == 32:
        if byte_order == 0 and rmask == 0xFF0000 and gmask == 0x00FF00 and bmask == 0x0000FF:
            return Image.frombuffer("RGB", (w, h), raw_bytes, "raw", "BGRX", bpl, 1).copy()
        if byte_order == 0 and rmask == 0x0000FF and gmask == 0x00FF00 and bmask == 0xFF0000:
            return Image.frombuffer("RGB", (w, h), raw_bytes, "raw", "RGBX", bpl, 1).copy()
        if byte_order == 1 and rmask == 0xFF0000 and gmask == 0x00FF00 and bmask == 0x0000FF:
            return Image.frombuffer("RGB", (w, h), raw_bytes, "raw", "XRGB", bpl, 1).copy()
    if bpp == 24:
        if byte_order == 0 and rmask == 0xFF0000 and gmask == 0x00FF00 and bmask == 0x0000FF:
            return Image.frombuffer("RGB", (w, h), raw_bytes, "raw", "BGR", bpl, 1).copy()
        return Image.frombuffer("RGB", (w, h), raw_bytes, "raw", "RGB", bpl, 1).copy()

    # Fallback bitmask unpack for unusual 16bpp / non-standard pixel formats
    step = max(1, bpp // 8)
    rgb = bytearray(w * h * 3)
    endian = "little" if byte_order == 0 else "big"

    def _shift_for(mask: int) -> Tuple[int, int]:
        if not mask:
            return 0, 255
        s = (mask & -mask).bit_length() - 1
        return s, max(1, mask >> s)

    rs, rm = _shift_for(rmask)
    gs, gm = _shift_for(gmask)
    bs, bm = _shift_for(bmask)
    idx = 0
    for y in range(h):
        row = y * bpl
        for x in range(w):
            px = int.from_bytes(raw_bytes[row + x * step: row + (x + 1) * step], endian)
            rgb[idx] = ((px & rmask) >> rs) * 255 // rm
            rgb[idx + 1] = ((px & gmask) >> gs) * 255 // gm
            rgb[idx + 2] = ((px & bmask) >> bs) * 255 // bm
            idx += 3
    return Image.frombytes("RGB", (w, h), bytes(rgb))


class LinuxDriver:
    platform_name = "linux"

    def __init__(
        self,
        ssh_target: Optional[str] = None,
        ssh_port: int = 22,
        ssh_cred_id: Optional[str] = None,
        ssh_auth_mode: Optional[str] = None,
        ssh_key_path: Optional[str] = None,
        privacy_guard: bool = True,
        max_long_edge: int = 1280,
        session_cache_ttl_sec: float = 15.0,
    ) -> None:
        self.ssh_target = (ssh_target or "").strip() or None
        self.ssh_port = int(ssh_port or 22)
        self.ssh_cred_id = derive_cred_id(ssh_cred_id, self.ssh_target, self.ssh_port)
        self.ssh_auth_mode = normalize_auth_mode(ssh_auth_mode)
        self.ssh_key_path = (ssh_key_path or "").strip() or None
        self.privacy_guard = privacy_guard
        self.max_long_edge = max_long_edge
        self.session_cache_ttl_sec = max(1.0, float(session_cache_ttl_sec))
        self.last_synthetic_cursor: Optional[Tuple[float, float]] = None
        self._ctx_cache: Optional[Dict[str, Any]] = None
        self._ctx_ts: float = 0.0
        self._last_ssh_error: Optional[Tuple[str, str, str]] = None
        self._last_auth_used: str = "key"
        self._ctrl_path: Optional[str] = compute_control_path(self.ssh_target, self.ssh_port, self.ssh_cred_id) if self.ssh_target else None

    def _build_ssh_invocation(self, remote_cmd: str, *, use_mux: bool = True) -> Tuple[List[str], Optional[Dict[str, str]], str, Optional[str]]:
        assert self.ssh_target is not None
        cmd, env, eff_mode, cfg_err = build_ssh_command(
            self.ssh_target,
            self.ssh_port,
            cred_id=self.ssh_cred_id,
            auth_mode=self.ssh_auth_mode,
            key_path=self.ssh_key_path,
            connect_timeout=6,
            use_mux=use_mux,
        )
        self._last_auth_used = eff_mode
        if cfg_err:
            return [], None, eff_mode, cfg_err
        return cmd + [remote_cmd], env, eff_mode, None

    def _build_env_prefix(self) -> str:
        ctx = self._ctx_cache or {}
        pairs: List[str] = []
        for env_k, ctx_k in (
            ("DISPLAY", "display"),
            ("XAUTHORITY", "xauthority"),
            ("WAYLAND_DISPLAY", "wayland_display"),
            ("XDG_RUNTIME_DIR", "runtime_dir"),
            ("DBUS_SESSION_BUS_ADDRESS", "dbus_addr"),
        ):
            val = str(ctx.get(ctx_k) or "").strip()
            if val:
                pairs.append(f"{env_k}={shlex.quote(val)}")
        return ("env " + " ".join(pairs) + " ") if pairs else ""

    def _exec(
        self,
        args: List[str],
        input_bytes: Optional[bytes] = None,
        timeout: float = 10.0,
        *,
        with_gui_env: bool = False,
    ) -> subprocess.CompletedProcess:
        if self.ssh_target:
            quoted = " ".join(shlex.quote(a) for a in args)
            if with_gui_env:
                quoted = self._build_env_prefix() + quoted
            cmd, env_ssh, _, cfg_err = self._build_ssh_invocation(quoted)
            if cfg_err:
                return subprocess.CompletedProcess(args, 255, b"", cfg_err.encode("utf-8"))
            return subprocess.run(
                cmd,
                input=input_bytes,
                stdin=subprocess.DEVNULL if input_bytes is None else None,
                capture_output=True,
                timeout=timeout,
                check=False,
                env=env_ssh,
            )
        env = None
        if with_gui_env and self._ctx_cache:
            env = dict(os.environ)
            for env_k, ctx_k in (
                ("DISPLAY", "display"),
                ("XAUTHORITY", "xauthority"),
                ("WAYLAND_DISPLAY", "wayland_display"),
                ("XDG_RUNTIME_DIR", "runtime_dir"),
                ("DBUS_SESSION_BUS_ADDRESS", "dbus_addr"),
            ):
                val = str(self._ctx_cache.get(ctx_k) or "").strip()
                if val:
                    env[env_k] = val
        return subprocess.run(args, input=input_bytes, capture_output=True, timeout=timeout, check=False, env=env)

    def _exec_gui(self, args: List[str], input_bytes: Optional[bytes] = None, timeout: float = 10.0) -> subprocess.CompletedProcess:
        if self.ssh_target:
            self._get_context()
            quoted = self._build_env_prefix() + " ".join(shlex.quote(a) for a in args)
            cmd, env_ssh, _, cfg_err = self._build_ssh_invocation(quoted)
            if cfg_err:
                return subprocess.CompletedProcess(args, 255, b"", cfg_err.encode("utf-8"))
            return subprocess.run(
                cmd,
                input=input_bytes,
                stdin=subprocess.DEVNULL if input_bytes is None else None,
                capture_output=True,
                timeout=timeout,
                check=False,
                env=env_ssh,
            )
        return self._exec(args, input_bytes=input_bytes, timeout=timeout)

    def exec_remote_shell(self, command: str, timeout: float = 15.0) -> subprocess.CompletedProcess:
        """Run a shell command over the configured SSH transport (or local /bin/sh on Linux) without touching GUI/X11."""
        return self._exec(["/bin/sh", "-lc", str(command)], timeout=timeout)

    def _x11_ctypes_call(self, payload: Dict[str, Any], timeout: float = 12.0) -> subprocess.CompletedProcess:
        raw_in = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._exec_gui(["python3", "-c", _X11_CTYPES_PY], input_bytes=raw_in, timeout=timeout)

    def close(self) -> None:
        if self.ssh_target and self._ctrl_path and os.path.exists(self._ctrl_path):
            try:
                subprocess.run(
                    ["ssh", "-O", "exit", "-o", f"ControlPath={self._ctrl_path}", "-p", str(self.ssh_port), self.ssh_target],
                    capture_output=True,
                    timeout=3.0,
                    check=False,
                )
            except Exception:
                pass

    def _get_context(self, force_refresh: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        if not force_refresh and self._ctx_cache is not None and (now - self._ctx_ts) < self.session_cache_ttl_sec:
            return self._ctx_cache
        self._last_ssh_error = None
        if not self.ssh_target and os.uname().sysname.lower() != "linux":
            return {"session_type": "headless", "desktop_state": "headless", "capabilities": {}}
        try:
            proc = self._exec(["python3", "-"], input_bytes=_REMOTE_DISCOVERY_PY.encode("utf-8"), timeout=10.0)
        except subprocess.TimeoutExpired:
            self._last_ssh_error = (
                "ENV_SSH_CONNECT_FAILED",
                f"ENV_SSH_CONNECT_FAILED: SSH 探测超时 ({self.ssh_target}:{self.ssh_port})",
                f"请检查目标 IP、端口 {self.ssh_port}、网络连通性及 sshd 服务状态",
            )
            return {}
        except FileNotFoundError:
            self._last_ssh_error = ("ENV_SSH_MISSING", "ENV_SSH_MISSING: 本机未找到 ssh 客户端命令", "请安装 OpenSSH 客户端")
            return {}

        parsed = _extract_sentinel_json(proc.stdout, "OMNI_JSON:")
        if parsed is not None:
            self._ctx_cache = parsed
            self._ctx_ts = now
            return parsed

        # If SSH failed before python3 ran (or python3 is missing on remote host), report the real root cause!
        raw_err = proc.stderr.decode("utf-8", errors="replace")
        err_txt = raw_err.lower()
        if proc.returncode != 0:
            if raw_err.startswith(("ENV_SSH_PASSWORD_MISSING:", "ENV_SSH_KEY_NOT_FOUND:")):
                code_cfg = raw_err.split(":", 1)[0].strip()
                self._last_ssh_error = (code_cfg, raw_err.strip(), "请在远程节点编辑中检查认证方式、密码或私钥路径")
            elif "python3" in err_txt and ("not found" in err_txt or "no such file" in err_txt):
                self._last_ssh_error = ("ENV_REMOTE_PYTHON_MISSING", "ENV_REMOTE_PYTHON_MISSING: 远程 Linux 缺少 python3", "请在目标 Linux 安装 python3")
            else:
                self._last_ssh_error = _ssh_classify_error(
                    proc.returncode,
                    proc.stderr,
                    proc.stdout,
                    used_password=("password" in self._last_auth_used),
                    ssh_target=self.ssh_target or "",
                    ssh_port=self.ssh_port,
                )
        else:
            self._last_ssh_error = ("ENV_REMOTE_PROBE_FAILED", "ENV_REMOTE_PROBE_FAILED: 远程环境探针未返回有效 JSON", "请检查远程 SSH 登录输出是否包含异常脚本")
        return {}

    def _choose_x11_backend(self, ctx: Dict[str, Any]) -> str:
        caps = ctx.get("capabilities") or {}
        if caps.get("mss") and caps.get("PIL") and caps.get("xdotool"):
            return "mss_xdotool"
        if caps.get("import_cmd") and caps.get("xdotool"):
            return "import_xdotool"
        if ctx.get("x11_open") and caps.get("libx11") and caps.get("libxtst"):
            return "ctypes_x11"
        return "none"

    def _detect_session_type(self) -> str:
        if not self.ssh_target:
            st = os.environ.get("XDG_SESSION_TYPE", "").strip().lower()
            if st in ("x11", "wayland"):
                return st
            if os.environ.get("WAYLAND_DISPLAY"):
                return "wayland"
            if os.environ.get("DISPLAY"):
                return "x11"
            return "headless"
        ctx = self._get_context()
        return str(ctx.get("session_type") or "headless")

    def doctor(self) -> Dict[str, Any]:
        if not self.ssh_target and os.uname().sysname.lower() != "linux":
            return {
                "platform": "linux",
                "ready": False,
                "reason": "ENV_TARGET_NOT_CONNECTED: running on non-Linux host without --ssh-target",
            }
        ctx = self._get_context(force_refresh=True)
        if not ctx and self._last_ssh_error:
            code, msg, remed = self._last_ssh_error
            ssh_ok = code == "ENV_REMOTE_PYTHON_MISSING"
            return {
                "platform": "linux",
                "transport": f"ssh:{self.ssh_target}:{self.ssh_port}" if self.ssh_target else "local_linux",
                "auth_mode": self.ssh_auth_mode,
                "auth_used": self._last_auth_used,
                "session_type": "headless" if ssh_ok else "unknown",
                "desktop_state": "headless" if ssh_ok else "unreachable",
                "backend": "none",
                "ready": False,
                "gui_ready": False,
                "ssh_ready": ssh_ok,
                "ssh_only": ssh_ok,
                "error_code": code,
                "reason": msg,
                "remediation": remed,
                "capabilities": {},
            }

        session = str(ctx.get("session_type") or "headless")
        desktop_state = str(ctx.get("desktop_state") or "headless")
        caps = dict(ctx.get("capabilities") or {})
        os_pretty = str(ctx.get("os_pretty") or "Linux")
        disp = str(ctx.get("display") or "")
        sw, sh = int(ctx.get("screen_w") or 0), int(ctx.get("screen_h") or 0)
        screen_size = f"{sw}x{sh}" if sw > 0 and sh > 0 else ""
        warning = ""
        remediation = ""
        backend = "none"
        error_code = ""

        if session == "x11":
            backend = self._choose_x11_backend(ctx)
            if not ctx.get("x11_open") and ctx.get("x11_error"):
                ready = False
                error_code = "ENV_X11_AUTH_DENIED"
                reason = (
                    f"ENV_X11_AUTH_DENIED: 检测到 X11 会话 ({disp or ':0'}) 但无法连接 ({ctx.get('x11_error')})"
                )
                remediation = "请确认 SSH 用户与桌面登录用户一致，或拥有对应 XAUTHORITY 文件读权限"
            elif backend != "none":
                ready = True
                if desktop_state == "greeter":
                    greeter_lbl = ", ".join(ctx.get("greeters") or []) or "login greeter"
                    warning = f"当前停留在登录界面 ({greeter_lbl})，尚未登录用户桌面；可截屏查看/登录，操作业务桌面应用前需先登录"
                    reason = f"ok_x11_{backend}_greeter: {os_pretty} · X11 {disp}" + (f" ({screen_size})" if screen_size else "") + f" · 免装驱动就绪，当前为登录屏 ({greeter_lbl})"
                elif desktop_state == "locked":
                    warning = "远程桌面当前处于锁屏态，可截屏核验，操作应用前需先解锁"
                    reason = f"ok_x11_{backend}_locked: {os_pretty} · X11 {disp}" + (f" ({screen_size})" if screen_size else "") + " · 当前桌面已锁屏"
                else:
                    reason = f"ok_x11_{backend}: {os_pretty} · X11 {disp}" + (f" ({screen_size})" if screen_size else "")
                if backend == "ctypes_x11" and not caps.get("xdotool"):
                    hint = "当前走零安装 libX11+libXtst 纯内存引擎；如需中文键盘直注或 AT-SPI2 控件树，可选装 xdotool / xclip / python3-pyatspi"
                    warning = f"{warning}；{hint}" if warning else hint
            else:
                ready = False
                error_code = "ENV_X11_DEPS_MISSING"
                reason = "ENV_X11_DEPS_MISSING: 未检测到可用的 X11 截屏/注入后端（缺少 libX11/libXtst 或 python3-mss+xdotool）"
                remediation = "请安装 libXtst / xdotool / python3-mss / python3-pillow"
        elif session == "wayland":
            if caps.get("ydotool") and caps.get("uinput_writable") and caps.get("grim"):
                ready = True
                backend = "wayland_uinput"
                reason = f"ok_wayland_uinput: {os_pretty} · Wayland {ctx.get('wayland_display') or ''}".strip()
            else:
                ready = False
                error_code = "ENV_WAYLAND_SANDBOX_BLOCKED"
                missing = [
                    k for k, ok in (("ydotool", caps.get("ydotool")), ("/dev/uinput 写权限", caps.get("uinput_writable")), ("grim 抓帧", caps.get("grim")))
                    if not ok
                ]
                reason = f"ENV_WAYLAND_SANDBOX_BLOCKED: Wayland 禁止 xdotool，缺少 {' / '.join(missing)}"
                remediation = "启用 ydotoold 并加入 input 组赋权 /dev/uinput，安装 grim，或切换至 X11 会话登录"
        else:
            ready = False
            error_code = "ENV_NO_GUI_DISPLAY"
            reason = f"ENV_NO_GUI_DISPLAY: {os_pretty} 上未发现活动的 X11 或 Wayland 图形会话（纯命令行/无头节点）"
            remediation = "当前已就绪纯 SSH 命令行通道，可直接执行文件/目录/日志/进程等巡检；如需远程 GUI 自动化，请启动桌面会话/lightdm 或配置 Xvfb 虚拟显示器"

        return {
            "platform": "linux",
            "transport": f"ssh:{self.ssh_target}:{self.ssh_port}" if self.ssh_target else "local_linux",
            "os_pretty": os_pretty,
            "session_type": session,
            "desktop_state": desktop_state,
            "display": disp,
            "wayland_display": str(ctx.get("wayland_display") or ""),
            "xauthority": str(ctx.get("xauthority") or ""),
            "display_user": str(ctx.get("display_user") or ""),
            "desktop_env": str(ctx.get("desktop_env") or ""),
            "screen_size": screen_size,
            "screen_w": sw,
            "screen_h": sh,
            "backend": backend,
            "ready": ready,
            "gui_ready": bool(ready),
            "ssh_ready": True,
            "ssh_only": bool(not ready),
            "error_code": error_code,
            "reason": reason,
            "warning": warning,
            "remediation": remediation,
            "capabilities": caps,
        }

    def list_windows(self) -> List[WindowMeta]:
        ctx = self._get_context()
        caps = ctx.get("capabilities") or {}
        if caps.get("wmctrl"):
            proc = self._exec_gui(["sh", "-c", "wmctrl -lpG 2>/dev/null || true"])
            out: List[WindowMeta] = []
            for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                cols = line.split(None, 8)
                if len(cols) < 9:
                    continue
                wid, _, pid_s, x_s, y_s, w_s, h_s, _, title = cols
                sens, _ = is_sensitive_window("", title)
                out.append(
                    WindowMeta(
                        window_id=wid,
                        pid=int(pid_s) if pid_s.isdigit() else 0,
                        app_name="linux-x11",
                        title=title,
                        bounds=(float(x_s), float(y_s), float(w_s), float(h_s)),
                        is_sensitive=sens,
                    )
                )
            if out:
                return out
        if ctx.get("session_type") == "x11" and ctx.get("x11_open"):
            proc = self._x11_ctypes_call({"op": "windows"})
            data = _extract_sentinel_json(proc.stdout)
            out_ct: List[WindowMeta] = []
            for it in (data or {}).get("windows") or []:
                b = it.get("bounds") or [0, 0, 0, 0]
                title = str(it.get("title") or "")
                sens, _ = is_sensitive_window("", title)
                out_ct.append(
                    WindowMeta(
                        window_id=str(it.get("wid") or ""),
                        pid=int(it.get("pid") or 0),
                        app_name="linux-x11",
                        title=title,
                        bounds=(float(b[0]), float(b[1]), float(b[2]), float(b[3])),
                        is_sensitive=sens,
                    )
                )
            return out_ct
        return []

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        ctx = self._get_context()
        session = str(ctx.get("session_type") or "headless")
        caps = ctx.get("capabilities") or {}
        cx, cy, pid, title = 0.0, 0.0, 0, ""
        if session == "x11":
            if caps.get("xdotool"):
                p = self._exec_gui(["sh", "-c", "xdotool getmouselocation --shell 2>/dev/null; echo '---'; xdotool getactivewindow getwindowname 2>/dev/null"])
                txt = p.stdout.decode("utf-8", errors="replace")
                for ln in txt.splitlines():
                    if ln.startswith("X="):
                        try:
                            cx = float(ln.split("=", 1)[1])
                        except ValueError:
                            pass
                    elif ln.startswith("Y="):
                        try:
                            cy = float(ln.split("=", 1)[1])
                        except ValueError:
                            pass
                if "---" in txt:
                    title = txt.split("---", 1)[1].strip()
            elif ctx.get("x11_open"):
                p = self._x11_ctypes_call({"op": "pointer"}, timeout=6.0)
                data = _extract_sentinel_json(p.stdout)
                if data:
                    cx = float(data.get("cx") or 0.0)
                    cy = float(data.get("cy") or 0.0)
                    pid = int(data.get("pid") or 0)
                    title = str(data.get("title") or "")
        return PointerAndWindowState(cx, cy, pid, "linux", title, False)

    def check_human_takeover(self, max_drift_px: float = 24.0) -> Tuple[bool, str]:
        if self.last_synthetic_cursor is None or self._detect_session_type() != "x11":
            return False, ""
        st = self.read_pointer_and_active_window()
        drift = math.hypot(st.cursor_x - self.last_synthetic_cursor[0], st.cursor_y - self.last_synthetic_cursor[1])
        if drift > max_drift_px:
            return True, f"linux_human_mouse_takeover(drift={drift:.1f}px)"
        return False, ""

    def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
        ctx = self._get_context()
        if not ctx:
            doc = self.doctor()
            raise RuntimeError(doc.get("reason", "Linux GUI session not ready"))
        session = str(ctx.get("session_type") or "headless")
        if session == "headless":
            doc = self.doctor()
            raise RuntimeError(doc.get("reason", "ENV_NO_GUI_DISPLAY: neither DISPLAY nor WAYLAND_DISPLAY is active"))

        st = self.read_pointer_and_active_window()
        if self.privacy_guard:
            sens, reason = is_sensitive_window("", st.active_title)
            if sens:
                return FramePacket(
                    image_bytes=create_privacy_blackout_frame(),
                    mime_type="image/jpeg",
                    frame_w=640,
                    frame_h=360,
                    logical_origin_x=0.0,
                    logical_origin_y=0.0,
                    logical_w=float(ctx.get("screen_w") or 1920.0),
                    logical_h=float(ctx.get("screen_h") or 1080.0),
                    scale_factor=1.0,
                    dhash64=0,
                    timestamp_ms=now_ms(),
                    privacy_masked=True,
                    mask_reason=reason,
                )

        edge = max_long_edge if max_long_edge is not None else self.max_long_edge
        caps = ctx.get("capabilities") or {}
        if session == "wayland":
            # Pure-stdout memory capture via grim on Wayland (0 temp files on disk!)
            proc_w = self._exec_gui(["grim", "-t", "jpeg", "-q", "80", "-"])
            if proc_w.returncode != 0 or not proc_w.stdout:
                raise RuntimeError(
                    "ENV_WAYLAND_SANDBOX_BLOCKED: Wayland screen capture requires `grim` (wlroots) or authorized XDG Portal"
                )
            with Image.open(io.BytesIO(proc_w.stdout)) as pil_w:
                lx, ly = 0.0, 0.0
                lw, lh = float(pil_w.size[0]), float(pil_w.size[1])
                dhash = compute_dhash64_from_pil(pil_w)
                jpg_bytes, enc_w, enc_h = encode_pil_to_ram(pil_w, max_long_edge=edge, fmt="JPEG", quality=78)
        else:
            pil_img: Optional[Image.Image] = None
            lx, ly, lw, lh = 0.0, 0.0, 0.0, 0.0
            # Fast path 1: mss + PIL (when installed on remote host)
            if caps.get("mss") and caps.get("PIL"):
                py = (
                    "import sys, io, mss; from PIL import Image; "
                    "sct = mss.mss(); mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]; "
                    "raw = sct.grab(mon); im = Image.frombytes('RGB', raw.size, raw.rgb); "
                    "buf = io.BytesIO(); im.save(buf, format='JPEG', quality=80); "
                    "sys.stdout.buffer.write(('OMNI_MSS:' + str(mon['left']) + ',' + str(mon['top']) + ',' + str(mon['width']) + ',' + str(mon['height']) + '\\n').encode()); "
                    "sys.stdout.buffer.write(buf.getvalue())"
                )
                proc = self._exec_gui(["python3", "-c", py], timeout=12.0)
                if proc.returncode == 0 and b"OMNI_MSS:" in proc.stdout:
                    after = proc.stdout.split(b"OMNI_MSS:", 1)[1]
                    if b"\n" in after:
                        hdr, img_bytes = after.split(b"\n", 1)
                        lx, ly, lw, lh = [float(v) for v in hdr.decode("ascii").split(",")]
                        pil_img = Image.open(io.BytesIO(img_bytes))
                        pil_img.load()

            # Fast path 2: Zero-install pure-RAM libX11 XGetImage + zlib stream (works out-of-the-box on Kylin V10 / UOS!)
            if pil_img is None and ctx.get("x11_open") and caps.get("libx11"):
                proc = self._x11_ctypes_call({"op": "capture"}, timeout=15.0)
                marker = b"OMNI_FRAME:"
                if proc.returncode == 0 and marker in proc.stdout:
                    after = proc.stdout.split(marker, 1)[1]
                    if b"\n" in after:
                        hdr, zbytes = after.split(b"\n", 1)
                        meta = json.loads(hdr.decode("ascii"))
                        zlen = int(meta["zlen"])
                        raw_x = zlib.decompress(zbytes[:zlen])
                        pil_img = _decode_ximage_to_pil(meta, raw_x)
                        lx, ly = 0.0, 0.0
                        lw, lh = float(pil_img.size[0]), float(pil_img.size[1])

            # Fallback 3: ImageMagick `import` stdout stream
            if pil_img is None and caps.get("import_cmd"):
                proc = self._exec_gui(["import", "-window", "root", "jpeg:-"], timeout=12.0)
                if proc.returncode == 0 and proc.stdout:
                    pil_img = Image.open(io.BytesIO(proc.stdout))
                    pil_img.load()
                    lx, ly = 0.0, 0.0
                    lw, lh = float(pil_img.size[0]), float(pil_img.size[1])

            if pil_img is None:
                doc = self.doctor()
                raise RuntimeError(doc.get("reason", "Linux pure-RAM capture failed"))
            try:
                dhash = compute_dhash64_from_pil(pil_img)
                jpg_bytes, enc_w, enc_h = encode_pil_to_ram(pil_img, max_long_edge=edge, fmt="JPEG", quality=78)
            finally:
                pil_img.close()

        return FramePacket(
            image_bytes=jpg_bytes,
            mime_type="image/jpeg",
            frame_w=enc_w,
            frame_h=enc_h,
            logical_origin_x=lx,
            logical_origin_y=ly,
            logical_w=lw,
            logical_h=lh,
            scale_factor=1.0,
            dhash64=dhash,
            timestamp_ms=now_ms(),
        )

    def dump_ui_tree(self, app_name: Optional[str] = None, max_nodes: int = 160) -> List[UINode]:
        """Extract AT-SPI2 UI tree for Qt / GTK / UOS DTK / Kylin UKUI apps (with resolved D-Bus env)."""
        ctx = self._get_context()
        if not (ctx.get("capabilities") or {}).get("pyatspi"):
            return []
        py = f"""
import json
try:
    import pyatspi
except Exception:
    print("OMNI_JSON:" + json.dumps({{"nodes": []}})); raise SystemExit(0)
desktop = pyatspi.Registry.getDesktop(0)
out = []
target = {json.dumps(app_name or "")}.lower()
def walk(acc, depth):
    if not acc or len(out) >= {int(max_nodes)} or depth > 9:
        return
    try:
        role = acc.getRoleName()
        name = (acc.name or "").strip()
        comp = acc.queryComponent()
        ext = comp.getExtents(pyatspi.DESKTOP_COORDS)
        st = acc.getState()
        if ext.width > 2 and ext.height > 2 and (name or "text" in role or "entry" in role or "button" in role):
            out.append({{
                "role": role,
                "name": name[:120],
                "bounds": [ext.x, ext.y, ext.width, ext.height],
                "enabled": st.contains(pyatspi.STATE_ENABLED),
                "focused": st.contains(pyatspi.STATE_FOCUSED),
            }})
    except Exception:
        pass
    try:
        for i in range(acc.childCount):
            if len(out) >= {int(max_nodes)}: break
            walk(acc.getChildAtIndex(i), depth + 1)
    except Exception:
        pass
for app in desktop:
    if not app: continue
    if target and target not in (app.name or "").lower(): continue
    walk(app, 0)
print("OMNI_JSON:" + json.dumps({{"nodes": out}}, ensure_ascii=False))
"""
        proc = self._exec_gui(["python3", "-c", py])
        parsed = _extract_sentinel_json(proc.stdout)
        items = (parsed or {}).get("nodes") or []
        nodes: List[UINode] = []
        for idx, it in enumerate(items):
            b = it.get("bounds") or [0, 0, 0, 0]
            raw_r = str(it.get("role", ""))
            nodes.append(
                UINode(
                    node_id=f"lin-{idx}",
                    role=normalize_role(raw_r),
                    name=str(it.get("name", "")),
                    bounds=(float(b[0]), float(b[1]), float(b[2]), float(b[3])),
                    enabled=bool(it.get("enabled", True)),
                    focused=bool(it.get("focused", False)),
                    raw_role=raw_r,
                )
            )
        return nodes

    def focus_app(self, app_name: str) -> None:
        ctx = self._get_context()
        if (ctx.get("capabilities") or {}).get("wmctrl"):
            self._exec_gui(["wmctrl", "-a", app_name])
        elif ctx.get("session_type") == "x11" and ctx.get("x11_open"):
            self._x11_ctypes_call({"op": "focus", "app": app_name})
        time.sleep(0.1)

    def open_url(self, url: str, app_name: Optional[str] = None) -> None:
        self._exec_gui(["xdg-open", url])

    def _x11_has_xdotool(self) -> bool:
        if not self.ssh_target:
            return shutil.which("xdotool") is not None
        return bool((self._get_context().get("capabilities") or {}).get("xdotool"))

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
        session = self._detect_session_type()
        btn_code = "3" if button == "right" else "1"
        if session == "x11":
            if self._x11_has_xdotool():
                res = self._exec_gui(
                    ["xdotool", "mousemove", "--sync", str(int(lx)), str(int(ly)), "click", "--repeat", str(click_count), btn_code]
                )
                if res.returncode != 0:
                    raise RuntimeError(f"xdotool click failed on X11: {res.stderr.decode('utf-8', errors='replace')[:160]}")
            else:
                res = self._x11_ctypes_call({"op": "click", "x": int(lx), "y": int(ly), "button": int(btn_code), "count": int(click_count)})
                if res.returncode != 0 or _extract_sentinel_json(res.stdout) is None:
                    raise RuntimeError(f"libXtst click failed on X11: {res.stderr.decode('utf-8', errors='replace')[:160]}")
        elif session == "wayland":
            btn_hex = "0xC1" if button == "right" else "0xC0"
            for _ in range(click_count):
                res = self._exec(["ydotool", "mousemove", "--absolute", "-x", str(int(lx)), "-y", str(int(ly))], with_gui_env=bool(self.ssh_target))
                res2 = self._exec(["ydotool", "click", btn_hex], with_gui_env=bool(self.ssh_target))
                if res.returncode != 0 or res2.returncode != 0:
                    raise RuntimeError("ENV_WAYLAND_SANDBOX_BLOCKED: ydotool /dev/uinput injection failed")
        else:
            raise RuntimeError("ENV_NO_GUI_DISPLAY: cannot inject click without X11 or Wayland")
        self.last_synthetic_cursor = (float(lx), float(ly))

    def inject_hover(self, lx: float, ly: float) -> None:
        session = self._detect_session_type()
        if session == "x11":
            if self._x11_has_xdotool():
                res = self._exec_gui(["xdotool", "mousemove", "--sync", str(int(lx)), str(int(ly))])
                if res.returncode != 0:
                    raise RuntimeError("xdotool hover failed on X11")
            else:
                res = self._x11_ctypes_call({"op": "hover", "x": int(lx), "y": int(ly)})
                if res.returncode != 0:
                    raise RuntimeError("libXtst hover failed on X11")
        elif session == "wayland":
            res = self._exec(["ydotool", "mousemove", "--absolute", "-x", str(int(lx)), "-y", str(int(ly))], with_gui_env=bool(self.ssh_target))
            if res.returncode != 0:
                raise RuntimeError("ENV_WAYLAND_SANDBOX_BLOCKED: ydotool hover failed")
        else:
            raise RuntimeError("ENV_NO_GUI_DISPLAY")
        self.last_synthetic_cursor = (float(lx), float(ly))

    def inject_scroll(self, lx: float, ly: float, delta_x: float = 0.0, delta_y: float = 300.0) -> None:
        session = self._detect_session_type()
        ticks_y = max(1, int(round(abs(delta_y) / 100.0))) if delta_y != 0 else 0
        ticks_x = max(1, int(round(abs(delta_x) / 100.0))) if delta_x != 0 else 0
        if session == "x11":
            if self._x11_has_xdotool():
                self.inject_hover(lx, ly)
                if ticks_y:
                    btn_y = "5" if delta_y > 0 else "4"  # X11 button 5 = scroll down, 4 = scroll up
                    res = self._exec_gui(["xdotool", "click", "--repeat", str(ticks_y), "--delay", "12", btn_y])
                    if res.returncode != 0:
                        raise RuntimeError("xdotool scroll failed on X11")
                if ticks_x:
                    btn_x = "7" if delta_x > 0 else "6"
                    res = self._exec_gui(["xdotool", "click", "--repeat", str(ticks_x), "--delay", "12", btn_x])
                    if res.returncode != 0:
                        raise RuntimeError("xdotool horizontal scroll failed on X11")
            else:
                res = self._x11_ctypes_call({"op": "scroll", "x": int(lx), "y": int(ly), "dx": float(delta_x), "dy": float(delta_y), "ticks_x": ticks_x, "ticks_y": ticks_y})
                if res.returncode != 0:
                    raise RuntimeError("libXtst scroll failed on X11")
                self.last_synthetic_cursor = (float(lx), float(ly))
        elif session == "wayland":
            self.inject_hover(lx, ly)
            wy = -ticks_y if delta_y > 0 else ticks_y
            wx = ticks_x if delta_x > 0 else -ticks_x
            res = self._exec(["ydotool", "mousemove", "--wheel", "-x", str(wx), "-y", str(wy)], with_gui_env=bool(self.ssh_target))
            if res.returncode != 0:
                raise RuntimeError("ENV_WAYLAND_SANDBOX_BLOCKED: ydotool scroll failed")

    def inject_drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration_ms: int = 240,
    ) -> None:
        session = self._detect_session_type()
        if session == "x11":
            if self._x11_has_xdotool():
                res = self._exec_gui(
                    [
                        "xdotool",
                        "mousemove", "--sync", str(int(start_x)), str(int(start_y)),
                        "mousedown", "1",
                        "mousemove", "--sync", str(int(end_x)), str(int(end_y)),
                        "mouseup", "1",
                    ]
                )
                if res.returncode != 0:
                    raise RuntimeError("xdotool drag failed on X11")
            else:
                res = self._x11_ctypes_call({
                    "op": "drag", "x1": int(start_x), "y1": int(start_y),
                    "x2": int(end_x), "y2": int(end_y), "duration_ms": int(duration_ms),
                })
                if res.returncode != 0:
                    raise RuntimeError("libXtst drag failed on X11")
        elif session == "wayland":
            res1 = self._exec(["ydotool", "mousemove", "--absolute", "-x", str(int(start_x)), "-y", str(int(start_y))], with_gui_env=bool(self.ssh_target))
            res2 = self._exec(["ydotool", "click", "0x40"], with_gui_env=bool(self.ssh_target))  # left button down
            time.sleep(max(0.05, duration_ms / 1000.0))
            res3 = self._exec(["ydotool", "mousemove", "--absolute", "-x", str(int(end_x)), "-y", str(int(end_y))], with_gui_env=bool(self.ssh_target))
            res4 = self._exec(["ydotool", "click", "0x80"], with_gui_env=bool(self.ssh_target))  # left button up
            if any(r.returncode != 0 for r in (res1, res2, res3, res4)):
                raise RuntimeError("ENV_WAYLAND_SANDBOX_BLOCKED: ydotool drag failed")
        else:
            raise RuntimeError("ENV_NO_GUI_DISPLAY")
        self.last_synthetic_cursor = (float(end_x), float(end_y))

    def type_unicode_direct(self, text: str) -> None:
        session = self._detect_session_type()
        if session == "x11":
            if self._x11_has_xdotool():
                res = self._exec_gui(["xdotool", "type", "--clearmodifiers", "--delay", "4", "--", text])
                if res.returncode != 0:
                    raise RuntimeError(f"xdotool type failed on X11: {res.stderr.decode('utf-8', errors='replace')[:160]}")
            else:
                if any(ord(ch) > 127 for ch in text):
                    raise RuntimeError("ENV_X11_DEPS_MISSING: 非 ASCII/中文输入需要目标机安装 xdotool 或 xclip")
                res = self._x11_ctypes_call({"op": "type_ascii", "text": text})
                if res.returncode != 0 or _extract_sentinel_json(res.stdout) is None:
                    raise RuntimeError(f"libXtst type failed on X11: {res.stderr.decode('utf-8', errors='replace')[:160]}")
        elif session == "wayland":
            res = self._exec(["ydotool", "type", "--key-delay", "4", "--", text], with_gui_env=bool(self.ssh_target))
            if res.returncode != 0:
                raise RuntimeError("ENV_WAYLAND_SANDBOX_BLOCKED: ydotool type failed")
        else:
            raise RuntimeError("ENV_NO_GUI_DISPLAY")

    def paste_unicode_text(self, text: str, settle_ms: int = 95) -> None:
        session = self._detect_session_type()
        if session == "x11":
            caps = (self._get_context().get("capabilities") or {}) if self.ssh_target else {"xclip": shutil.which("xclip") is not None}
            if not caps.get("xclip"):
                self.type_unicode_direct(text)
            else:
                r1 = self._exec_gui(["xclip", "-selection", "clipboard"], input_bytes=text.encode("utf-8"))
                if r1.returncode != 0:
                    raise RuntimeError("xclip clipboard write failed on X11")
                self.send_hotkey(["ctrl", "v"])
        elif session == "wayland":
            r1 = self._exec(["wl-copy"], input_bytes=text.encode("utf-8"), with_gui_env=bool(self.ssh_target))
            r2 = self._exec(["ydotool", "key", "29:1", "47:1", "47:0", "29:0"], with_gui_env=bool(self.ssh_target))
            if r1.returncode != 0 or r2.returncode != 0:
                raise RuntimeError("ENV_WAYLAND_SANDBOX_BLOCKED: wl-copy/ydotool paste failed")
        time.sleep(max(0.06, settle_ms / 1000.0))

    def send_hotkey(self, keys: Sequence[str]) -> None:
        if not keys:
            return
        session = self._detect_session_type()
        if session == "x11":
            if self._x11_has_xdotool():
                combo = "+".join("ctrl" if k.lower() in ("cmd", "command") else k.lower() for k in keys)
                res = self._exec_gui(["xdotool", "key", "--clearmodifiers", combo])
                if res.returncode != 0:
                    raise RuntimeError(f"xdotool hotkey failed on X11: {res.stderr.decode('utf-8', errors='replace')[:160]}")
            else:
                res = self._x11_ctypes_call({"op": "hotkey", "keys": list(keys)})
                if res.returncode != 0 or _extract_sentinel_json(res.stdout) is None:
                    raise RuntimeError(f"libXtst hotkey failed on X11: {res.stderr.decode('utf-8', errors='replace')[:160]}")
        elif session == "wayland":
            # Linux <linux/input-event-codes.h> scancode mapping for Wayland `ydotool key`
            ev_map = {
                "esc": 1, "escape": 1, "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
                "backspace": 14, "tab": 15, "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
                "enter": 28, "return": 28, "ctrl": 29, "control": 29, "cmd": 29, "command": 29,
                "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
                "shift": 42, "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
                "alt": 56, "option": 56, "space": 57, "up": 103, "left": 105, "right": 106, "down": 108, "delete": 111, "meta": 125, "win": 125,
            }
            codes = [ev_map[k.strip().lower()] for k in keys if k.strip().lower() in ev_map]
            if not codes:
                raise RuntimeError(f"Unsupported Wayland hotkey sequence: {list(keys)}")
            seq = [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]
            res = self._exec(["ydotool", "key", *seq])
            if res.returncode != 0:
                raise RuntimeError("ENV_WAYLAND_SANDBOX_BLOCKED: ydotool key injection failed")


_READONLY_MUTATION_GUARD_RE = re.compile(
    r"(?:rm\s|mv\s|cp\s|mkdir|touch|chmod|chown|kill|systemctl|service\s|reboot|shutdown|"
    r"apt\s|yum\s|dnf\s|sed\s|awk\s|curl\s|wget\s|tee\s|dd\s|docker\s|"
    r"删除|清空|创建|新建|写入|修改|替换|安装|卸载|重启|停止|启动|杀掉|移动|复制|上传|下载|改权限|"
    r">>|>|<|;|&&|\|\||\||`|\$\(|\r|\n)",
    re.IGNORECASE,
)
_READONLY_GUI_GUARD_RE = re.compile(
    r"(?:在桌面上|桌面|打开终端|打开浏览器|打开客户端|窗口|点击|双击|右键|鼠标|按钮|图标|截图|截屏|画布|浏览器|网页|"
    r"\b(?:gui|desktop|window|browser|click|screenshot|terminal)\b)",
    re.IGNORECASE,
)
_READONLY_HOST_INTRO_RE = re.compile(
    r"^\s*(?:帮我|请帮我|麻烦帮我|请)?\s*(?:看下|看看|查看|列出|查下|查一下|统计|统计下|数下|数一下|显示|列一下)?\s*"
    r"(?:(?:在|去)?(?:这台|远程|该|[A-Za-z0-9._\-]{2,32})(?:机器|主机|服务器|节点)(?:上|的|里)?)?\s*",
    re.IGNORECASE,
)
_READONLY_DIR_LIST_RE = re.compile(
    r"^\s*(?P<prefix>(?:帮我|请)?(?:看下|看看|查看|列出|查下|查一下|显示|列一下))?\s*"
    r"(?P<path>/[A-Za-z0-9._/\-]{1,120})\s*"
    r"(?P<suffix>(?:目录)?(?:下面|下|里面|里|中)?(?:都)?(?:有)?(?:什么|哪些)?\s*(?:目录和文件|文件和目录|子目录|目录|文件|列表)"
    r"|(?:下面|下|里面|里|中)\s*(?:都)?(?:有)?(?:什么|哪些)?)?"
    r"\s*[？?。!！]*\s*$"
)
_READONLY_DIR_FILTER_RE = re.compile(
    r"^(?P<path>/[A-Za-z0-9._/\-]{1,120})\s*"
    r"(?:目录)?(?:下面|下|里面|里|中)?\s*"
    r"(?:一共|总共|共)?(?:有几个|有多少个|有多少|有哪几个|有哪些|包含哪些|什么|包含|含有|含|带)?\s*"
    r"(?:以|名称包含|名字包含|包含|含|带)?\s*"
    r"(?P<kw>[A-Za-z0-9._\-]{1,48})\s*"
    r"(?P<match_mode>开头的?|前缀的?|相关的?|字样的?|名字的?)?\s*"
    r"(?P<kind>子目录|文件夹|目录|文件|项目|项)\s*"
    r"(?:(?:一共|总共|共)?(?:有几个|有多少个|有多少|数量|列表))?"
    r"\s*[？?。!！]*\s*$",
    re.IGNORECASE,
)
_READONLY_EXPLICIT_LS_RE = re.compile(
    r"^\s*ls(?:\s+-[lahtrS]{1,6})?\s+(?P<path>/[A-Za-z0-9._/\-]{1,120})\s*$"
)
_READONLY_HOST_CMD_PATTERNS: List[Tuple[re.Pattern, List[str], str]] = [
    (re.compile(r"^\s*(?:df\s+-h|(?:帮我)?(?:看下|看看|查看|查一下)?(?:磁盘|硬盘)(?:空间|使用|情况|容量)?)\s*[？?。!！]*\s*$", re.IGNORECASE), ["df", "-h"], "df -h"),
    (re.compile(r"^\s*(?:free\s+-h|(?:帮我)?(?:看下|看看|查看|查一下)?内存(?:使用|情况|占用)?)\s*[？?。!！]*\s*$", re.IGNORECASE), ["free", "-h"], "free -h"),
    (re.compile(r"^\s*(?:uptime|(?:帮我)?(?:看下|看看|查看|查一下)?(?:系统)?(?:负载|运行时间))\s*[？?。!！]*\s*$", re.IGNORECASE), ["uptime"], "uptime"),
    (re.compile(r"^\s*(?:uname\s+-a|(?:帮我)?(?:看下|看看|查看|查一下)?(?:内核|系统)版本)\s*[？?。!！]*\s*$", re.IGNORECASE), ["uname", "-a"], "uname -a"),
]


def _resolve_readonly_ssh_spec(goal: str) -> Tuple[Optional[List[str]], str, str, Optional[Dict[str, Any]]]:
    """Return `(argv, label, block_reason, filter_spec)` for strictly allowlisted read-only SSH queries."""
    g = (goal or "").strip()
    if not g or len(g) > 160:
        return None, "", "", None
    if _READONLY_MUTATION_GUARD_RE.search(g) or _READONLY_GUI_GUARD_RE.search(g):
        return None, "", "", None
    m_ls = _READONLY_EXPLICIT_LS_RE.match(g)
    m_dir = None if m_ls else _READONLY_DIR_LIST_RE.match(g)
    if m_ls or m_dir:
        if m_dir and not (m_dir.group("prefix") or "").strip() and not (m_dir.group("suffix") or "").strip():
            return None, "", "", None
        raw_path = (m_ls.group("path") if m_ls else m_dir.group("path")).strip()  # type: ignore[union-attr]
        if "\x00" in raw_path or ".." in raw_path.split("/"):
            return None, "", "安全拦截：禁止包含 '..' 的路径穿越查询", None
        return ["ls", "-la", raw_path], f"ls -la {raw_path}", "", None

    # Filtered/counted directory queries (e.g. "帮我看下/opt下有几个demoapp目录")
    stripped_body = _READONLY_HOST_INTRO_RE.sub("", g, count=1).strip()
    m_flt = _READONLY_DIR_FILTER_RE.match(stripped_body)
    if m_flt:
        raw_path = m_flt.group("path").strip()
        kw = m_flt.group("kw").strip()
        kind_raw = (m_flt.group("kind") or "").strip()
        mode_raw = (m_flt.group("match_mode") or "").strip()
        if "\x00" in raw_path or ".." in raw_path.split("/"):
            return None, "", "安全拦截：禁止包含 '..' 的路径穿越查询", None
        if kw:
            target_kind = "dir" if kind_raw in ("目录", "子目录", "文件夹") else ("file" if kind_raw == "文件" else "any")
            match_mode = "prefix" if ("开头" in mode_raw or "前缀" in mode_raw) else "contains"
            return (
                ["ls", "-la", raw_path],
                f"ls -la {raw_path} [filter:{kw}]",
                "",
                {"path": raw_path, "keyword": kw, "kind": target_kind, "match_mode": match_mode},
            )

    if len(g) <= 40:
        for pat, argv, label in _READONLY_HOST_CMD_PATTERNS:
            if pat.match(g):
                return list(argv), label, "", None
    return None, "", "", None


def _resolve_readonly_ssh_command(goal: str) -> Tuple[Optional[List[str]], str, str]:
    """Backward-compatible wrapper returning `(argv, label, block_reason)`."""
    argv, label, block_reason, _ = _resolve_readonly_ssh_spec(goal)
    return argv, label, block_reason


def _parse_ls_la_entries(lines: Sequence[str]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("total ") or s.startswith("总用量 "):
            continue
        cols = s.split(None, 8)
        if len(cols) < 9:
            continue
        mode_str = cols[0]
        raw_name = cols[8].strip()
        name = raw_name.split(" -> ", 1)[0].strip() if mode_str.startswith("l") and " -> " in raw_name else raw_name
        if name in (".", "..", ""):
            continue
        entries.append({
            "name": name,
            "is_dir": mode_str.startswith("d"),
            "is_link": mode_str.startswith("l"),
            "line": ln,
        })
    return entries


def try_remote_linux_readonly_ssh_fastpath(
    drv: Any,
    goal: str,
    report_dir: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Execute strictly allowlisted read-only Linux SSH queries without VLM round-trips."""
    if getattr(drv, "platform_name", "") != "linux":
        return None
    ssh_target = str(getattr(drv, "ssh_target", "") or "").strip()
    if not ssh_target:
        return None
    t0 = time.perf_counter()
    argv, label, block_reason, filter_spec = _resolve_readonly_ssh_spec(goal)
    if block_reason:
        return {
            "ok": False,
            "warm_daemon": True,
            "platform": "linux",
            "status": "FAIL",
            "fast_path": "ssh_readonly",
            "command": "",
            "verdict_reason": block_reason,
            "last_thought": block_reason,
            "rounds_executed": 0,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "six_clocks_ms": {},
            "evidence": {},
            "rounds": [],
        }
    if not argv:
        return None

    cp = drv._exec(argv, timeout=10.0)
    dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    out_txt = (cp.stdout or b"").decode("utf-8", errors="replace").strip()
    err_txt = (cp.stderr or b"").decode("utf-8", errors="replace").strip()
    host_tag = ssh_target.split("@")[-1]
    if cp.returncode != 0:
        if cp.returncode == 255:
            err_code, err_msg = _classify_ssh_error(
                cp.returncode,
                cp.stderr or b"",
                cp.stdout or b"",
                used_password=(str(getattr(drv, "ssh_auth_mode", "") or "").lower() == "password"),
                ssh_target=ssh_target,
                ssh_port=int(getattr(drv, "ssh_port", 22) or 22),
            )
            msg = f"免模型直查 [{host_tag}] 连接失败 ({err_code}): {err_msg}"
            st = "ERROR"
        else:
            detail = (err_txt or out_txt or f"exit={cp.returncode}")[:240]
            msg = f"免模型直查 [{host_tag}] `{label}` 失败 (rc={cp.returncode}): {detail}"
            st = "FAIL"
        return {
            "ok": False,
            "warm_daemon": True,
            "platform": "linux",
            "status": st,
            "fast_path": "ssh_readonly",
            "command": label,
            "verdict_reason": msg,
            "last_thought": msg,
            "rounds_executed": 0,
            "duration_ms": dur_ms,
            "six_clocks_ms": {},
            "evidence": {},
            "rounds": [],
        }

    lines = out_txt.splitlines() if out_txt else []
    evidence: Dict[str, Any] = {}

    # Filtered/counted directory fastpath (zero shell injection: filtered locally in Python from `ls -la`)
    if filter_spec is not None and argv[:2] == ["ls", "-la"]:
        all_entries = _parse_ls_la_entries(lines)
        kw = str(filter_spec["keyword"])
        kw_low = kw.lower()
        kind = str(filter_spec["kind"])
        match_mode = str(filter_spec["match_mode"])
        raw_path = str(filter_spec["path"])

        def _name_hit(nm: str) -> bool:
            nl = nm.lower()
            return nl.startswith(kw_low) if match_mode == "prefix" else (kw_low in nl)

        name_matched = [e for e in all_entries if _name_hit(e["name"])]
        if kind == "dir":
            matched = [e for e in name_matched if e["is_dir"]]
            extra_links = [e for e in name_matched if e["is_link"]]
            kind_lbl = "目录"
        elif kind == "file":
            matched = [e for e in name_matched if not e["is_dir"]]
            extra_links = []
            kind_lbl = "文件"
        else:
            matched = name_matched
            extra_links = []
            kind_lbl = "项目"

        names = [e["name"] for e in matched]
        link_note = f"（另有 {len(extra_links)} 个同名软链接：{', '.join(e['name'] for e in extra_links[:8])}）" if extra_links else ""
        if names:
            shown = ", ".join(names[:20]) + (f" 等共 {len(names)} 个" if len(names) > 20 else "")
            header = f"免模型直查 [{host_tag}] {raw_path} 下匹配「{kw}」的{kind_lbl}共 {len(names)} 个：{shown}{link_note}"
            detail_lines = [e["line"] for e in (matched + extra_links)[:25]]
            reason = f"{header}\n" + "\n".join(detail_lines)
        else:
            header = f"免模型直查 [{host_tag}] {raw_path} 下未找到匹配「{kw}」的{kind_lbl}（该目录共 {len(all_entries)} 项）{link_note}"
            reason = header + ("\n" + "\n".join(e["line"] for e in extra_links[:10]) if extra_links else "")
        return {
            "ok": True,
            "warm_daemon": True,
            "platform": "linux",
            "status": "PASS",
            "fast_path": "ssh_readonly",
            "command": label,
            "match_count": len(names),
            "matched_names": names,
            "verdict_reason": reason,
            "last_thought": header,
            "rounds_executed": 0,
            "duration_ms": dur_ms,
            "six_clocks_ms": {},
            "evidence": evidence,
            "rounds": [],
        }

    preview = out_txt
    if len(lines) > 30 or len(out_txt.encode("utf-8")) > 2048:
        try:
            out_dir = Path(report_dir) if report_dir else (Path.home() / ".cache" / "omni-ui-pilot" / "reports")
            out_dir.mkdir(parents=True, exist_ok=True)
            fname = "ssh_readonly_output.txt" if report_dir else f"ssh_readonly_{int(time.time() * 1000)}.txt"
            out_p = out_dir / fname
            out_p.write_text(out_txt + "\n", encoding="utf-8")
            evidence["ssh_output_file"] = f"file://{out_p}"
        except Exception:
            pass
        preview_lines = lines[:25]
        buf_lines: List[str] = []
        char_len = 0
        for ln in preview_lines:
            if buf_lines and char_len + len(ln) + 1 > 1200:
                break
            buf_lines.append(ln)
            char_len += len(ln) + 1
        preview = "\n".join(buf_lines)
        preview += f"\n...（共 {len(lines)} 行，已截断预览）"

    if argv[:2] == ["ls", "-la"]:
        entry_lines = [
            ln for ln in lines
            if ln.strip() and not ln.startswith("total ") and not ln.startswith("总用量 ")
        ]
        entries = [ln for ln in entry_lines if ln.split()[-1] not in (".", "..")]
        header = f"免模型直查 [{host_tag}] `{label}`（共 {len(entries)} 项）"
    else:
        header = f"免模型直查 [{host_tag}] `{label}`"
    reason = f"{header}:\n{preview}" if preview else f"{header}:（空）"
    return {
        "ok": True,
        "warm_daemon": True,
        "platform": "linux",
        "status": "PASS",
        "fast_path": "ssh_readonly",
        "command": label,
        "verdict_reason": reason,
        "last_thought": header,
        "rounds_executed": 0,
        "duration_ms": dur_ms,
        "six_clocks_ms": {},
        "evidence": evidence,
        "rounds": [],
    }
