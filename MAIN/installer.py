#!/usr/bin/env python3
"""
Unified self-contained installer & auto-fixer for desktop utilities and system fixes:
  Apps:
    - lockscreen-config  (KDE Plasma 6 lock screen, logout & SDDM customizer)
    - customize-dock     (KDE Plasma 6 bottom dock & top bar customizer + triple-click toggle)
    - ram-cleaner        (Linux memory & idle-process cleaner CLI)
    - uxplay-tray        (UxPlay AirPlay installer, Avahi DNS-SD auto-fix & top-bar toggle)
    - vnc-tray           (VNC 2nd Display for iPhone, krfb/viewer setup & top-bar toggle)
  System Fixers:
    - gestures           (InputActions/kwin touchpad 2-finger Alt+Tab, 3-finger window move,
                          mouse Left+Right window move & side-button Back+Forward Alt+Tab)
    - wired-audio-split  (HDA Dual-DAC indep_hp split for independent Speakers & Wired Headphones)
    - fnlock-remap       (Wayland/X11 Fn-Lock F1-F3 media remapper + Left Ctrl+Left Alt bypass
                          toggle, uinput permissions, and stuck-key / scan-lag safeguards)
"""

from __future__ import annotations

import argparse
import dataclasses
import fcntl
import grp
import gzip
import json
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_BIN_DIR = os.path.expanduser("~/.local/bin")
DEFAULT_APPS_DIR = os.path.expanduser("~/.local/share/applications")
DEFAULT_AUTOSTART_DIR = os.path.expanduser("~/.config/autostart")
DEFAULT_ICONS_DIR = os.path.expanduser("~/.local/share/icons/hicolor/scalable/apps")
USER_SHELL_DIR = os.path.expanduser("~/.local/share/plasma/shells/org.kde.plasma.desktop")
SYSTEM_SHELL_DIR = "/usr/share/plasma/shells/org.kde.plasma.desktop"

TRIPLE_CLICK_MARKERS = ("import", "helpers", "observer")
MARKER_PREFIX = "customize-dock-triple-click-"

APT_IPV4_FLAGS = ["-o", "Acquire::ForceIPv4=true"]

# ---------------------------------------------------------------------------
# Gestures (InputActions/kwin) constants & embedded config
# ---------------------------------------------------------------------------

INPUTACTIONS_REPO_URL = "https://github.com/InputActions/kwin.git"
INPUTACTIONS_SRC_DIR = Path.home() / ".local" / "src" / "InputActions-kwin"
INPUTACTIONS_CONFIG_DIR = Path.home() / ".config" / "inputactions"
INPUTACTIONS_CONFIG_PATH = INPUTACTIONS_CONFIG_DIR / "config.yaml"

INPUTACTIONS_PACKAGES = [
    "cmake",
    "extra-cmake-modules",
    "g++",
    "git",
    "kwin-dev",
    "libevdev-dev",
    "libinput-dev",
    "libkf6config-bin",
    "libkf6coreaddons-dev",
    "libkf6i18n-dev",
    "libkf6kcmutils-dev",
    "libxkbcommon-dev",
    "libyaml-cpp-dev",
    "ninja-build",
    "pkgconf",
    "qdbus-qt6",
    "qt6-base-dev",
    "qt6-tools-dev",
]

GESTURE_CONFIG_YAML = """\
device_rules:
  - conditions:
      - $touchpad
    motion_threshold_2: 14
    motion_threshold_3: 8
    swipe:
      angle_tolerance: 25

  - conditions:
      - $mouse
    motion_threshold: 8
    press_timeout: 60

mouse:
  gestures:
    # Hold left + right mouse buttons simultaneously and move -> move the window under the pointer
    - type: swipe
      direction: any
      mouse_buttons: [ left, right ]
      conditions:
        - $window_under_pointer_class != plasmashell
        - !$window_under_pointer_fullscreen
      actions:
        - on: begin
          activate_window: $window_under_pointer_id
        - on: begin
          plasma_shortcut: kwin,Window Move
        - on: end_cancel
          input:
            - mouse: [ left ]

    # Hold both side buttons (back + forward) simultaneously -> switch apps (Alt+Tab)
    # Single clicks of back or forward still work normally in folders and browsers,
    # while holding both together suppresses back/forward completely.
    - type: press
      instant: true
      mouse_buttons: [ back, forward ]
      actions:
        - on: begin
          input:
            - keyboard: [ +leftalt, tab ]
        - on: end_cancel
          input:
            - keyboard: [ -leftalt ]

    - type: swipe
      direction: any
      mouse_buttons: [ back, forward ]
      actions:
        - on: begin
          input:
            - keyboard: [ +leftalt ]
        - on: update
          interval: +35
          input:
            - keyboard: [ tab ]
        - on: end_cancel
          input:
            - keyboard: [ -leftalt ]

touchpad:
  gestures:
    # Two-finger horizontal swipe -> switch between open applications (Alt+Tab)
    - type: swipe
      fingers: 2
      direction: left_right
      actions:
        - on: begin
          input:
            - keyboard: [ +leftalt ]
        - on: update
          interval: +35
          input:
            - keyboard: [ tab ]
        - on: update
          interval: -35
          input:
            - keyboard: [ leftshift+tab ]
        - on: end_cancel
          input:
            - keyboard: [ -leftalt ]

    # Three-finger gesture -> move the currently focused window
    - type: swipe
      fingers: 3
      direction: any
      conditions:
        - $window_class != plasmashell
        - !$window_fullscreen
      actions:
        - on: begin
          plasma_shortcut: kwin,Window Move
        - on: update
          input:
            - mouse: [ move_by_delta ]
        - on: end_cancel
          input:
            - mouse: [ left ]
"""

# ---------------------------------------------------------------------------
# Fn-Lock Remapper & Input Safeguard constants
# ---------------------------------------------------------------------------

FNLOCK_REMAP_BIN_PATH = Path.home() / ".local" / "bin" / "fnlock-remap.py"
FNLOCK_REMAP_SERVICE_PATH = Path.home() / ".config" / "systemd" / "user" / "fnlock-remap.service"
FNLOCK_UINPUT_UDEV_PATH = Path("/etc/udev/rules.d/99-fnlock-uinput.rules")
FNLOCK_UINPUT_MODULES_PATH = Path("/etc/modules-load.d/uinput.conf")
FNLOCK_UINPUT_UDEV_RULE = (
    'KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", '
    'TAG+="uaccess", OPTIONS+="static_node=uinput"\n'
)

FNLOCK_REMAP_SERVICE_UNIT = """\
[Unit]
Description=Double-tap Right Ctrl Fn-Lock Remapper (F1-F3 Media Keys)
After=graphical-session-pre.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 %h/.local/bin/fnlock-remap.py
Restart=on-failure
RestartSec=2

[Install]
WantedBy=default.target
"""

FNLOCK_REMAP_SCRIPT = r'''
#!/usr/bin/env python3
"""Global Wayland/X11 Fn-Lock remapper via evdev + uinput.

Double-tapping Right Ctrl toggles Fn-Lock Mode:
  - Enabled:  F1 -> Mute, F2 -> Volume Down, F3 -> Volume Up (unmodified)
  - Disabled: F1, F2, F3, F4 pass through normally

Clicking Left Ctrl + Left Alt (press both together and release without other keys)
toggles Master Disable/Enable for both Fn-Lock remapping (ungrabs keyboards and
removes the virtual device) and KWin InputActions gestures (`kwin_gestures`).
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import select
import signal
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

# Linux input/uinput constants (x86_64)
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
EV_MSC = 0x04
EV_LED = 0x11

SYN_REPORT = 0
MSC_SCAN = 4

LED_NUML = 0x00
LED_CAPSL = 0x01
LED_SCROLLL = 0x02

KEY_A = 30
KEY_F1 = 59
KEY_F2 = 60
KEY_F3 = 61
KEY_LEFTCTRL = 29
KEY_RIGHTCTRL = 97
KEY_LEFTALT = 56
KEY_RIGHTALT = 100
KEY_LEFTMETA = 125
KEY_RIGHTMETA = 126
KEY_MUTE = 113
KEY_VOLUMEDOWN = 114
KEY_VOLUMEUP = 115

VIRTUAL_NAME = "fnlock-virtual-keyboard"
REMAP_KEYS = {
    KEY_F1: KEY_MUTE,
    KEY_F2: KEY_VOLUMEDOWN,
    KEY_F3: KEY_VOLUMEUP,
}
MODIFIER_KEYS = {
    KEY_LEFTCTRL,
    KEY_RIGHTCTRL,
    KEY_LEFTALT,
    KEY_RIGHTALT,
    KEY_LEFTMETA,
    KEY_RIGHTMETA,
}
REQUIRED_KBD_KEYS = (KEY_A, KEY_F1, KEY_F2, KEY_F3, KEY_RIGHTCTRL)

MAX_TAP_DURATION = 0.35
DOUBLE_TAP_WINDOW = 0.40
MAX_CHORD_DURATION = 1.20
RESCAN_INTERVAL = 2.0

EVENT_STRUCT = struct.Struct("llHHi")
UINPUT_SETUP_STRUCT = struct.Struct("HHHH80sI")


def _ioc(direction: int, ioc_type: str, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord(ioc_type) << 8) | nr


def _io(ioc_type: str, nr: int) -> int:
    return _ioc(0, ioc_type, nr, 0)


def _iow(ioc_type: str, nr: int, size: int) -> int:
    return _ioc(1, ioc_type, nr, size)


def _ior(ioc_type: str, nr: int, size: int) -> int:
    return _ioc(2, ioc_type, nr, size)


EVIOCGNAME = lambda length: _ior("E", 0x06, length)  # noqa: E731
EVIOCGBIT = lambda ev, length: _ior("E", 0x20 + ev, length)  # noqa: E731
EVIOCGKEY = lambda length: _ior("E", 0x18, length)  # noqa: E731
EVIOCGRAB = _iow("E", 0x90, 4)

UI_DEV_CREATE = _io("U", 1)
UI_DEV_DESTROY = _io("U", 2)
UI_DEV_SETUP = _iow("U", 3, UINPUT_SETUP_STRUCT.size)
UI_SET_EVBIT = _iow("U", 100, 4)
UI_SET_KEYBIT = _iow("U", 101, 4)
UI_SET_MSCBIT = _iow("U", 104, 4)
UI_SET_LEDBIT = _iow("U", 105, 4)


def state_file_path() -> Path:
    """Return path to runtime state file."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime_dir) / "fnlock-remap.state"


def write_state(enabled: bool, master_enabled: bool = True) -> None:
    """Persist current lock mode or bypass state for inspection."""
    try:
        text = "bypass\n" if not master_enabled else ("enabled\n" if enabled else "disabled\n")
        state_file_path().write_text(text)
    except OSError:
        pass


def send_notification(summary: str, body: str, icon: str) -> None:
    """Send a non-blocking desktop notification."""
    try:
        subprocess.Popen(
            [
                "notify-send",
                "-a",
                "Fn Lock",
                "-i",
                icon,
                "-t",
                "1500",
                "-h",
                "string:x-canonical-private-synchronous:fnlock-remap",
                summary,
                body,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def notify_toggle(enabled: bool) -> None:
    """Notify user of Fn-Lock mode change."""
    summary = "Fn Lock: ENABLED" if enabled else "Fn Lock: DISABLED"
    body = (
        "F1=Mute, F2=Vol-, F3=Vol+ (F4 normal)"
        if enabled
        else "F1-F4 normal function keys"
    )
    icon = "audio-volume-high" if enabled else "input-keyboard"
    send_notification(summary, body, icon)


def notify_master_toggle(master_enabled: bool, lock_mode: bool) -> None:
    """Notify user when all input tweaks (fnlock-remap + kwin_gestures) toggle."""
    if master_enabled:
        summary = "Input Tweaks: ENABLED"
        body = (
            f"Fn-Lock ({'ON' if lock_mode else 'OFF'}) & InputActions gestures active"
        )
        icon = "input-keyboard"
    else:
        summary = "Input Tweaks: DISABLED"
        body = "Fn-Lock & InputActions gestures off (raw keyboards)"
        icon = "dialog-information"
    send_notification(summary, body, icon)


def set_kwin_gestures(enabled: bool) -> None:
    """Load or unload KWin InputActions effect (`kwin_gestures`) via D-Bus."""
    method = "loadEffect" if enabled else "unloadEffect"
    try:
        subprocess.Popen(
            ["qdbus6", "org.kde.KWin", "/Effects", method, "kwin_gestures"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def create_uinput_device() -> int:
    """Create and register the virtual uinput keyboard device."""
    fd = os.open("/dev/uinput", os.O_RDWR | os.O_NONBLOCK)
    try:
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_MSC)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_LED)

        for keycode in range(1, 249):
            fcntl.ioctl(fd, UI_SET_KEYBIT, keycode)

        fcntl.ioctl(fd, UI_SET_MSCBIT, MSC_SCAN)
        for led in (LED_NUML, LED_CAPSL, LED_SCROLLL):
            fcntl.ioctl(fd, UI_SET_LEDBIT, led)

        setup = UINPUT_SETUP_STRUCT.pack(
            0x03,  # BUS_USB
            0x1209,
            0x0001,
            1,
            VIRTUAL_NAME.encode("ascii"),
            0,
        )
        fcntl.ioctl(fd, UI_DEV_SETUP, setup)
        fcntl.ioctl(fd, UI_DEV_CREATE)
        return fd
    except Exception:
        os.close(fd)
        raise


def get_device_name(fd: int) -> str:
    """Read evdev device name."""
    buf = bytearray(256)
    length = fcntl.ioctl(fd, EVIOCGNAME(len(buf)), buf)
    return bytes(buf[:length]).split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def is_target_keyboard(fd: int) -> tuple[bool, str]:
    """Check whether fd is a physical full keyboard (not our virtual device or mouse)."""
    name = get_device_name(fd)
    if name == VIRTUAL_NAME:
        return False, name

    ev_buf = bytearray(8)
    fcntl.ioctl(fd, EVIOCGBIT(0, len(ev_buf)), ev_buf)
    ev_mask = int.from_bytes(ev_buf, "little")

    if not ((ev_mask >> EV_KEY) & 1):
        return False, name
    if ((ev_mask >> EV_REL) & 1) or ((ev_mask >> EV_ABS) & 1):
        return False, name

    key_buf = bytearray(96)
    fcntl.ioctl(fd, EVIOCGBIT(EV_KEY, len(key_buf)), key_buf)
    key_mask = int.from_bytes(key_buf, "little")

    if not all((key_mask >> code) & 1 for code in REQUIRED_KBD_KEYS):
        return False, name
    return True, name


@dataclass
class GrabbedDevice:
    fd: int
    path: str
    name: str
    grabbed: bool = True
    frame: list[tuple[int, int, int, int, int]] = field(default_factory=list)


class MasterChordDetector:
    """Detects a clean Left Ctrl + Left Alt click (without other keys pressed)."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.left_ctrl_down = False
        self.left_alt_down = False
        self.both_down = False
        self.dirty = False
        self.start_time: float | None = None

    def update(self, code: int, value: int, now: float) -> bool:
        """Process a key event and return True when a clean Left Ctrl + Left Alt click finishes."""
        if value == 2:
            return False

        if code in (KEY_LEFTCTRL, KEY_LEFTALT):
            if value == 1:
                if not self.left_ctrl_down and not self.left_alt_down:
                    self.start_time = now
                    self.dirty = False
                if code == KEY_LEFTCTRL:
                    self.left_ctrl_down = True
                else:
                    self.left_alt_down = True
                if self.left_ctrl_down and self.left_alt_down:
                    self.both_down = True
                return False

            if value == 0:
                if code == KEY_LEFTCTRL:
                    self.left_ctrl_down = False
                else:
                    self.left_alt_down = False

                if not self.left_ctrl_down and not self.left_alt_down:
                    triggered = (
                        self.both_down
                        and not self.dirty
                        and self.start_time is not None
                        and (now - self.start_time) <= MAX_CHORD_DURATION
                    )
                    self.reset()
                    return triggered
            return False

        if value == 1 and (self.left_ctrl_down or self.left_alt_down or self.both_down):
            self.dirty = True
        return False


class FnLockRemapper:
    """Manages keyboards, Left Ctrl + Left Alt master toggle, double-tap Right Ctrl, and F1-F3 remapping."""

    def __init__(self, uinput_fd: int | None) -> None:
        self.uinput_fd: int | None = uinput_fd
        self.master_enabled = uinput_fd is not None
        self.devices: dict[int, GrabbedDevice] = {}
        self.paths: set[str] = set()
        self.ignored_paths: set[str] = set()
        self.lock_mode = False
        self.held_modifiers: set[tuple[int, int]] = set()
        self.active_remaps: dict[tuple[int, int], int] = {}
        self.pressed_out_keys: dict[tuple[int, int], int] = {}
        self.rctrl_down_time: float | None = None
        self.rctrl_dirty = False
        self.last_tap_up_time: float | None = None
        self.chord = MasterChordDetector()
        write_state(self.lock_mode, self.master_enabled)

    def scan_devices(self) -> None:
        """Discover and open target keyboards (grabbed when enabled, passive when disabled)."""
        try:
            entries = sorted(
                (p for p in os.listdir("/dev/input") if re.fullmatch(r"event\d+", p)),
                key=lambda s: int(s[5:]),
            )
        except OSError:
            return

        current_paths = {f"/dev/input/{entry}" for entry in entries}
        self.ignored_paths.intersection_update(current_paths)

        for entry in entries:
            path = f"/dev/input/{entry}"
            if path in self.paths or path in self.ignored_paths:
                continue
            try:
                fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            except OSError:
                continue

            try:
                ok, name = is_target_keyboard(fd)
                if not ok:
                    self.ignored_paths.add(path)
                    os.close(fd)
                    continue
                if self.master_enabled:
                    fcntl.ioctl(fd, EVIOCGRAB, 1)
                self.devices[fd] = GrabbedDevice(
                    fd=fd, path=path, name=name, grabbed=self.master_enabled
                )
                self.paths.add(path)
                mode_label = "Grabbed" if self.master_enabled else "Watching (passive)"
                print(f"{mode_label} {path}: {name}", flush=True)
            except OSError as exc:
                print(f"Skip {path}: {exc}", file=sys.stderr, flush=True)
                os.close(fd)

    def _emit_raw(self, sec: int, usec: int, ev_type: int, code: int, value: int) -> None:
        if self.uinput_fd is None:
            return
        os.write(self.uinput_fd, EVENT_STRUCT.pack(sec, usec, ev_type, code, value))

    def _release_device_keys(self, dev_fd: int) -> None:
        to_release = [k for k in self.pressed_out_keys if k[0] == dev_fd]
        if to_release and self.uinput_fd is not None:
            now = time.time()
            sec = int(now)
            usec = int((now - sec) * 1_000_000)
            for key in to_release:
                out_code = self.pressed_out_keys.pop(key)
                self._emit_raw(sec, usec, EV_KEY, out_code, 0)
            self._emit_raw(sec, usec, EV_SYN, SYN_REPORT, 0)
        else:
            for key in to_release:
                self.pressed_out_keys.pop(key, None)

        for key in [k for k in self.active_remaps if k[0] == dev_fd]:
            del self.active_remaps[key]
        for key in [k for k in self.held_modifiers if k[0] == dev_fd]:
            self.held_modifiers.discard(key)

    def _sync_device_keys(self, dev: GrabbedDevice) -> None:
        """Resync tracked pressed keys against physical kernel state after SYN_DROPPED."""
        try:
            key_buf = bytearray(96)
            fcntl.ioctl(dev.fd, EVIOCGKEY(len(key_buf)), key_buf)
            key_mask = int.from_bytes(key_buf, "little")
        except OSError:
            self._release_device_keys(dev.fd)
            return

        to_release = [
            (fd, code)
            for (fd, code) in self.pressed_out_keys
            if fd == dev.fd and not ((key_mask >> code) & 1)
        ]
        if to_release and self.uinput_fd is not None:
            now = time.time()
            sec = int(now)
            usec = int((now - sec) * 1_000_000)
            for key in to_release:
                out_code = self.pressed_out_keys.pop(key)
                self._emit_raw(sec, usec, EV_KEY, out_code, 0)
                self.active_remaps.pop(key, None)
                self.held_modifiers.discard(key)
            self._emit_raw(sec, usec, EV_SYN, SYN_REPORT, 0)

    def remove_device(self, dev_fd: int, ungrab: bool = False) -> None:
        """Ungrab (if grabbed and requested) and close a keyboard device."""
        dev = self.devices.pop(dev_fd, None)
        if dev is None:
            return
        self.paths.discard(dev.path)
        self._release_device_keys(dev_fd)
        if ungrab and dev.grabbed:
            try:
                fcntl.ioctl(dev_fd, EVIOCGRAB, 0)
            except OSError:
                pass
        try:
            os.close(dev_fd)
        except OSError:
            pass
        print(f"Released {dev.path}: {dev.name}", flush=True)

    def _destroy_uinput(self) -> None:
        if self.uinput_fd is None:
            return
        try:
            fcntl.ioctl(self.uinput_fd, UI_DEV_DESTROY)
        except OSError:
            pass
        try:
            os.close(self.uinput_fd)
        except OSError:
            pass
        self.uinput_fd = None

    def cleanup(self) -> None:
        """Release all keyboards and destroy virtual device."""
        for dev_fd in list(self.devices):
            self.remove_device(dev_fd, ungrab=True)
        self._destroy_uinput()
        try:
            state_file_path().unlink(missing_ok=True)
        except OSError:
            pass

    def toggle_lock_mode(self) -> None:
        """Flip Fn-Lock mode, persist state, and notify user."""
        if not self.master_enabled:
            return
        self.lock_mode = not self.lock_mode
        write_state(self.lock_mode, self.master_enabled)
        notify_toggle(self.lock_mode)
        print(
            f"Lock mode {'ENABLED' if self.lock_mode else 'DISABLED'}",
            flush=True,
        )

    @staticmethod
    def _drain_fd(fd: int) -> None:
        while True:
            try:
                if not os.read(fd, EVENT_STRUCT.size * 64):
                    break
            except OSError:
                break

    def set_master_enabled(self, enabled: bool) -> None:
        """Enable or disable virtual remapping and KWin InputActions gestures."""
        if enabled == self.master_enabled:
            return

        self.rctrl_down_time = None
        self.rctrl_dirty = False
        self.last_tap_up_time = None

        if enabled:
            self.uinput_fd = create_uinput_device()
            self.master_enabled = True
            for dev_fd in list(self.devices):
                dev = self.devices.get(dev_fd)
                if dev is None:
                    continue
                dev.frame.clear()
                self._drain_fd(dev.fd)
                try:
                    if not dev.grabbed:
                        fcntl.ioctl(dev.fd, EVIOCGRAB, 1)
                        dev.grabbed = True
                        print(f"Grabbed {dev.path}: {dev.name}", flush=True)
                except OSError:
                    self.remove_device(dev_fd, ungrab=False)
            self.scan_devices()
        else:
            for dev_fd in list(self.devices):
                dev = self.devices.get(dev_fd)
                if dev is None:
                    continue
                self._release_device_keys(dev_fd)
                dev.frame.clear()
                if dev.grabbed:
                    try:
                        fcntl.ioctl(dev.fd, EVIOCGRAB, 0)
                    except OSError:
                        pass
                    dev.grabbed = False
                    print(f"Ungrabbed (passive) {dev.path}: {dev.name}", flush=True)
            self._destroy_uinput()
            self.master_enabled = False

        set_kwin_gestures(enabled)
        write_state(self.lock_mode, self.master_enabled)
        notify_master_toggle(self.master_enabled, self.lock_mode)
        print(
            f"Master input tweaks {'ENABLED' if self.master_enabled else 'DISABLED'}",
            flush=True,
        )

    def toggle_master(self) -> None:
        """Toggle master enabled/disabled state."""
        self.set_master_enabled(not self.master_enabled)

    def _update_double_tap(self, code: int, value: int, now: float) -> None:
        if code == KEY_RIGHTCTRL:
            if value == 1:
                self.rctrl_down_time = now
                self.rctrl_dirty = False
            elif value == 0:
                down_t = self.rctrl_down_time
                dirty = self.rctrl_dirty
                self.rctrl_down_time = None
                self.rctrl_dirty = False

                if down_t is not None and not dirty and (now - down_t) <= MAX_TAP_DURATION:
                    if (
                        self.last_tap_up_time is not None
                        and (down_t - self.last_tap_up_time) <= DOUBLE_TAP_WINDOW
                    ):
                        self.last_tap_up_time = None
                        self.toggle_lock_mode()
                    else:
                        self.last_tap_up_time = now
                else:
                    self.last_tap_up_time = None
            return

        if value == 1:
            if self.rctrl_down_time is not None:
                self.rctrl_dirty = True
            self.last_tap_up_time = None

    def _process_frame(self, dev: GrabbedDevice) -> None:
        if not dev.frame:
            return
        now = time.monotonic()
        master_toggled = False

        if not self.master_enabled:
            for _, _, ev_type, code, value in dev.frame:
                if ev_type == EV_KEY and self.chord.update(code, value, now):
                    master_toggled = True
            dev.frame.clear()
            if master_toggled:
                self.toggle_master()
            return

        remapped_in_frame = False
        output_events: list[tuple[int, int, int, int, int]] = []

        for sec, usec, ev_type, code, value in dev.frame:
            if ev_type != EV_KEY:
                output_events.append((sec, usec, ev_type, code, value))
                continue

            if value == 2:
                # Let the compositor handle key repeat cleanly instead of forwarding raw repeats
                continue

            if code in MODIFIER_KEYS:
                if value == 0:
                    self.held_modifiers.discard((dev.fd, code))
                else:
                    self.held_modifiers.add((dev.fd, code))

            if self.chord.update(code, value, now):
                master_toggled = True

            self._update_double_tap(code, value, now)

            if value == 1:
                if self.lock_mode and code in REMAP_KEYS and not self.held_modifiers:
                    out_code = REMAP_KEYS[code]
                    self.active_remaps[(dev.fd, code)] = out_code
                    remapped_in_frame = True
                else:
                    out_code = code
                self.pressed_out_keys[(dev.fd, code)] = out_code
            else:
                if (dev.fd, code) in self.active_remaps:
                    out_code = self.active_remaps[(dev.fd, code)]
                    remapped_in_frame = True
                    del self.active_remaps[(dev.fd, code)]
                else:
                    out_code = code
                self.pressed_out_keys.pop((dev.fd, code), None)

            output_events.append((sec, usec, EV_KEY, out_code, value))

        if any(ev_type == EV_KEY for _, _, ev_type, _, _ in output_events):
            for sec, usec, ev_type, code, value in output_events:
                if remapped_in_frame and ev_type == EV_MSC and code == MSC_SCAN:
                    continue
                self._emit_raw(sec, usec, ev_type, code, value)

        dev.frame.clear()
        if master_toggled:
            self.toggle_master()

    def handle_device_read(self, dev: GrabbedDevice) -> None:
        """Read pending input_event packets from a watched device."""
        chunk_size = EVENT_STRUCT.size * 64
        while dev.fd in self.devices:
            try:
                data = os.read(dev.fd, chunk_size)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                self.remove_device(dev.fd, ungrab=False)
                return

            if not data:
                self.remove_device(dev.fd, ungrab=False)
                return

            usable = len(data) - (len(data) % EVENT_STRUCT.size)
            for offset in range(0, usable, EVENT_STRUCT.size):
                if dev.fd not in self.devices:
                    return
                sec, usec, ev_type, code, value = EVENT_STRUCT.unpack_from(data, offset)
                if ev_type == EV_SYN and code == 3:  # SYN_DROPPED
                    dev.frame.clear()
                    if self.master_enabled:
                        self._sync_device_keys(dev)
                    continue
                dev.frame.append((sec, usec, ev_type, code, value))
                if ev_type == EV_SYN and code == SYN_REPORT:
                    was_enabled = self.master_enabled
                    self._process_frame(dev)
                    if self.master_enabled != was_enabled:
                        return

    def handle_uinput_led(self) -> None:
        """Forward EV_LED updates from compositor to all grabbed keyboards."""
        if self.uinput_fd is None:
            return
        while True:
            try:
                data = os.read(self.uinput_fd, EVENT_STRUCT.size * 16)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                return
            if not data:
                return
            usable = len(data) - (len(data) % EVENT_STRUCT.size)
            for offset in range(0, usable, EVENT_STRUCT.size):
                pkt = data[offset : offset + EVENT_STRUCT.size]
                _, _, ev_type, _, _ = EVENT_STRUCT.unpack(pkt)
                if ev_type == EV_LED:
                    for dev_fd in list(self.devices):
                        try:
                            os.write(dev_fd, pkt)
                        except OSError:
                            pass


def main() -> int:
    if "--status" in sys.argv:
        try:
            print(state_file_path().read_text().strip())
        except OSError:
            print("stopped")
        return 0

    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    uinput_fd = create_uinput_device()
    remapper = FnLockRemapper(uinput_fd)
    running = True
    pending_lock_toggle = False
    pending_master_toggle = False

    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)

    def stop_handler(_signum: int, _frame: object) -> None:
        nonlocal running
        running = False

    def toggle_handler(_signum: int, _frame: object) -> None:
        nonlocal pending_lock_toggle
        pending_lock_toggle = True

    def master_toggle_handler(_signum: int, _frame: object) -> None:
        nonlocal pending_master_toggle
        pending_master_toggle = True

    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGUSR1, toggle_handler)
    signal.signal(signal.SIGUSR2, master_toggle_handler)

    try:
        time.sleep(0.15)
        remapper.scan_devices()
        last_scan = time.monotonic()

        while running:
            watch_fds = [wake_r, *remapper.devices.keys()]
            if remapper.uinput_fd is not None:
                watch_fds.append(remapper.uinput_fd)
            try:
                readable, _, _ = select.select(watch_fds, [], [], RESCAN_INTERVAL)
            except InterruptedError:
                readable = []

            for fd in readable:
                if fd == wake_r:
                    try:
                        os.read(wake_r, 64)
                    except OSError:
                        pass
                elif remapper.uinput_fd is not None and fd == remapper.uinput_fd:
                    remapper.handle_uinput_led()
                elif fd in remapper.devices:
                    remapper.handle_device_read(remapper.devices[fd])

            if pending_master_toggle:
                pending_master_toggle = False
                remapper.toggle_master()
            if pending_lock_toggle:
                pending_lock_toggle = False
                remapper.toggle_lock_mode()

            now = time.monotonic()
            if (now - last_scan) >= RESCAN_INTERVAL:
                remapper.scan_devices()
                last_scan = now
    finally:
        signal.set_wakeup_fd(-1)
        for pfd in (wake_r, wake_w):
            try:
                os.close(pfd)
            except OSError:
                pass
        remapper.cleanup()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

# ---------------------------------------------------------------------------
# Wired Audio Split (HDA indep_hp) constants
# ---------------------------------------------------------------------------

AUDIO_MANIFEST_PATH = Path("/etc/split-wired-audio/manifest.json")
FIRMWARE_PATCH_NAME = "hda-indep-hp.fw"
FIRMWARE_PATCH_PATH = Path("/lib/firmware") / FIRMWARE_PATCH_NAME
MODPROBE_CONF_PATH = Path("/etc/modprobe.d/hda-indep-hp.conf")
AUDIO_SPLIT_PROFILE_NAME = "output:analog-speaker+output:analog-headphones+input:analog-mic"

# ---------------------------------------------------------------------------
# Bundled desktop applications metadata
# ---------------------------------------------------------------------------

APPS = {
    "lockscreen-config": {
        "description": "KDE Plasma 6 Lock Screen, Logout & SDDM Customizer (Qt6 GUI)",
        "binary_rel": os.path.join("lockscreen-config", "lockscreen-config"),
        "desktop_rel": os.path.join("lockscreen-config", "lockscreen-config.desktop"),
        "python_deps": [("PyQt6", "python3-pyqt6", "PyQt6")],
    },
    "customize-dock": {
        "description": "KDE Plasma 6 Bottom Dock & Top Bar Customizer (Qt6 GUI + CLI)",
        "binary_rel": os.path.join("customize-dock", "customize-dock"),
        "desktop_rel": os.path.join("customize-dock", "customize-dock.desktop"),
        "panel_qml_rel": os.path.join("customize-dock", "Panel.qml"),
        "compact_applet_qml_rel": os.path.join("customize-dock", "CompactApplet.qml"),
        "python_deps": [("PyQt6", "python3-pyqt6", "PyQt6")],
        "apply_dock": True,
    },
    "ram-cleaner": {
        "description": "RAM Cleaner & Memory Optimizer CLI",
        "binary_rel": os.path.join("ram-cleaner", "ram-cleaner"),
        "desktop_rel": None,
        "python_deps": [("psutil", "python3-psutil", "psutil")],
    },
    "uxplay-tray": {
        "description": "UxPlay AirPlay Mirroring Top-Bar Toggle & GUI Name Editor (Qt6)",
        "binary_rel": os.path.join("uxplay-tray", "uxplay-tray"),
        "desktop_rel": os.path.join("uxplay-tray", "uxplay-tray.desktop"),
        "icon_rel": os.path.join("uxplay-tray", "uxplay-tray.svg"),
        "autostart": True,
        "python_deps": [("PyQt6", "python3-pyqt6", "PyQt6")],
        "system_deps": [
            "uxplay",
            "avahi-daemon",
            "avahi-utils",
            "gstreamer1.0-plugins-base",
            "gstreamer1.0-plugins-good",
            "gstreamer1.0-plugins-bad",
            "gstreamer1.0-libav",
        ],
        "enable_avahi": True,
        "pin_tray_id": "UxPlay AirPlay",
        "start_tray": True,
    },
    "vnc-tray": {
        "description": "VNC 2nd Display & iPhone Control Server Top-Bar Toggle + GUI Configurator (Qt6)",
        "binary_rel": os.path.join("vnc-tray", "vnc-tray"),
        "desktop_rel": os.path.join("vnc-tray", "vnc-tray.desktop"),
        "icon_rel": os.path.join("vnc-tray", "vnc-tray.svg"),
        "autostart": True,
        "python_deps": [("PyQt6", "python3-pyqt6", "PyQt6")],
        "system_deps": [
            "krfb",
            "tigervnc-viewer",
            "avahi-daemon",
            "avahi-utils",
            "libkf6config-bin",
            "libkscreen-bin",
        ],
        "enable_avahi": True,
        "sync_config_flag": "--sync-config",
        "pin_tray_id": "VNC 2nd Display",
        "start_tray": True,
    },
}

SYSTEM_FIXERS = ("gestures", "wired-audio-split", "fnlock-remap")
ALL_COMPONENTS = (*APPS.keys(), *SYSTEM_FIXERS)


# ---------------------------------------------------------------------------
# Common process / package helpers
# ---------------------------------------------------------------------------

def run_privileged(cmd: list[str], *, check: bool = False, capture: bool = False, input_text: Optional[str] = None) -> subprocess.CompletedProcess[str]:
    """Run a command directly as root or prefixed with sudo."""
    full_cmd = cmd if os.geteuid() == 0 else ["sudo", *cmd]
    return subprocess.run(full_cmd, check=check, capture_output=capture, text=True, input=input_text)


def run_cmd_capture(
    cmd: list[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[dict[str, str]] = None,
    check: bool = True,
    input_text: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command and capture UTF-8 output."""
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        input=input_text,
        text=True,
        capture_output=True,
        check=check,
    )


def is_module_available(module_name: str) -> bool:
    """Return True if a Python module can be imported in the current interpreter."""
    try:
        __import__(module_name)
        return True
    except ImportError:
        return False


def is_deb_package_installed(pkg_name: str) -> bool:
    """Return True if an apt/dpkg package is installed on Debian-based systems."""
    res = subprocess.run(
        ["dpkg-query", "-W", "-f=${Status}", pkg_name],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0 and "install ok installed" in res.stdout


def apt_install_packages(packages: list[str]) -> bool:
    """Install missing Debian packages over IPv4, refreshing apt lists once if needed."""
    if not packages:
        return True
    apt_env = os.environ.copy()
    apt_env["DEBIAN_FRONTEND"] = "noninteractive"

    def _run_apt(subcmd: list[str]) -> subprocess.CompletedProcess[str]:
        full = ["apt-get", *APT_IPV4_FLAGS, *subcmd]
        if os.geteuid() != 0:
            full = ["sudo", *full]
        return subprocess.run(full, env=apt_env, check=False)

    res = _run_apt(["install", "-y", *packages])
    if res.returncode != 0:
        _run_apt(["update"])
        res = _run_apt(["install", "-y", *packages])
    return res.returncode == 0


def ensure_system_dependencies(selected_apps: list[str], dry_run: bool = False) -> bool:
    """Install required system apt packages (such as uxplay & avahi-daemon)."""
    required: list[str] = []
    for app_name in selected_apps:
        for pkg in APPS[app_name].get("system_deps", []):
            if pkg not in required:
                required.append(pkg)

    if not required:
        return True

    if not shutil.which("dpkg-query") or not shutil.which("apt-get"):
        print(f"[!] Non-apt system detected; ensure these packages are installed: {', '.join(required)}")
        return True

    missing = [pkg for pkg in required if not is_deb_package_installed(pkg)]
    if not missing:
        print("[✓] All required system packages are already installed.")
        return True

    print(f"[*] Missing system packages: {', '.join(missing)}")
    if dry_run:
        print(f"    [dry-run] Would install via apt: {' '.join(missing)}")
        return True

    print(f"[*] Installing system packages via apt: {' '.join(missing)}")
    if apt_install_packages(missing) and all(is_deb_package_installed(pkg) for pkg in missing):
        print("[✓] System packages installed via apt.")
        return True

    print(
        f"[!] Could not install all system packages automatically.\n"
        f"    Install manually with: sudo apt install {' '.join(missing)}"
    )
    return False


def ensure_dependencies(selected_apps: list[str], dry_run: bool = False) -> bool:
    """Check required Python modules for selected apps and install missing ones."""
    required: dict[str, tuple[str, str]] = {}
    for app_name in selected_apps:
        for mod_name, apt_pkg, pip_pkg in APPS[app_name]["python_deps"]:
            required[mod_name] = (apt_pkg, pip_pkg)

    missing = [
        (mod, apt_pkg, pip_pkg)
        for mod, (apt_pkg, pip_pkg) in required.items()
        if not is_module_available(mod)
    ]
    if not missing:
        print("[✓] All Python dependencies are already installed.")
        return True

    apt_pkgs = [apt_pkg for _, apt_pkg, _ in missing]
    pip_pkgs = [pip_pkg for _, _, pip_pkg in missing]
    print(f"[*] Missing Python modules: {', '.join(m[0] for m in missing)}")

    if dry_run:
        print(f"    [dry-run] Would install via apt ({' '.join(apt_pkgs)}) or pip ({' '.join(pip_pkgs)})")
        return True

    if shutil.which("apt-get"):
        print(f"[*] Installing dependencies via apt: {' '.join(apt_pkgs)}")
        if apt_install_packages(apt_pkgs) and all(is_module_available(m) for m, _, _ in missing):
            print("[✓] Dependencies installed via apt.")
            return True

    if shutil.which("pip3") or shutil.which("pip"):
        pip_cmd = [sys.executable, "-m", "pip", "install", "--user", *pip_pkgs]
        print(f"[*] Falling back to pip: {' '.join(pip_pkgs)}")
        if subprocess.run(pip_cmd, check=False).returncode == 0:
            print("[✓] Dependencies installed via pip.")
            return True

    print(
        f"[!] Could not automatically install: {', '.join(m[0] for m in missing)}\n"
        f"    Install manually with: sudo apt install {' '.join(apt_pkgs)}  (or pip install {' '.join(pip_pkgs)})"
    )
    return False


# ---------------------------------------------------------------------------
# Desktop utility installation helpers
# ---------------------------------------------------------------------------

def remove_existing_path(path: str) -> None:
    """Remove an existing file or symlink (including broken symlinks)."""
    if os.path.lexists(path):
        os.unlink(path)


def files_identical(src: str, dst: str) -> bool:
    """Return True if both files exist and have identical contents."""
    if not (os.path.isfile(src) and os.path.isfile(dst)):
        return False
    with open(src, "rb") as f1, open(dst, "rb") as f2:
        return f1.read() == f2.read()


def install_binary(app_name: str, src_path: str, bin_dir: str, dry_run: bool = False) -> str:
    """Copy an executable script into bin_dir and mark it 0755."""
    dest_path = os.path.join(bin_dir, app_name)
    if dry_run:
        print(f"    [dry-run] Would install binary: {src_path} -> {dest_path}")
        return dest_path

    os.makedirs(bin_dir, exist_ok=True)
    remove_existing_path(dest_path)
    shutil.copy2(src_path, dest_path)
    mode = os.stat(dest_path).st_mode
    os.chmod(dest_path, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"    [✓] Installed binary: {dest_path}")
    return dest_path


def install_desktop_entry(src_desktop: str, apps_dir: str, exec_target: str, dry_run: bool = False) -> None:
    """Install a .desktop launcher with Exec= updated to the target binary path."""
    dest_desktop = os.path.join(apps_dir, os.path.basename(src_desktop))
    with open(src_desktop, "r", encoding="utf-8") as f:
        lines = f.readlines()

    updated_lines = []
    replaced_exec = False
    for line in lines:
        if line.startswith("Exec="):
            updated_lines.append(f"Exec={exec_target}\n")
            replaced_exec = True
        else:
            updated_lines.append(line)
    if not replaced_exec:
        updated_lines.append(f"Exec={exec_target}\n")

    if dry_run:
        print(f"    [dry-run] Would install launcher: {dest_desktop} (Exec={exec_target})")
        return

    os.makedirs(apps_dir, exist_ok=True)
    remove_existing_path(dest_desktop)
    with open(dest_desktop, "w", encoding="utf-8") as f:
        f.writelines(updated_lines)
    os.chmod(dest_desktop, 0o644)
    print(f"    [✓] Installed launcher: {dest_desktop}")


def ensure_user_shell_dir(dry_run: bool = False) -> None:
    """Ensure the user Plasma desktop shell override directory exists."""
    if os.path.exists(USER_SHELL_DIR) or not os.path.exists(SYSTEM_SHELL_DIR):
        return
    if dry_run:
        print(f"    [dry-run] Would copy Plasma shell base: {SYSTEM_SHELL_DIR} -> {USER_SHELL_DIR}")
        return
    shutil.copytree(SYSTEM_SHELL_DIR, USER_SHELL_DIR)


def backup_existing_file(path: str) -> None:
    """Create a one-time .bak copy before overwriting an existing file."""
    if not os.path.lexists(path):
        return
    backup = path + ".bak"
    if not os.path.exists(backup):
        shutil.copy2(path, backup)
    remove_existing_path(path)


def install_shell_file(src_qml: str, rel_dest: str, label: str, dry_run: bool = False) -> bool:
    """Install a Plasma shell QML override file and return True if modified."""
    dest_qml = os.path.join(USER_SHELL_DIR, rel_dest)
    if dry_run:
        if files_identical(src_qml, dest_qml):
            print(f"    [✓] Plasma {label} override already up to date: {dest_qml}")
            return False
        print(f"    [dry-run] Would install Plasma {label} override: {dest_qml}")
        return True

    ensure_user_shell_dir(dry_run=False)
    os.makedirs(os.path.dirname(dest_qml), exist_ok=True)
    if files_identical(src_qml, dest_qml):
        print(f"    [✓] Plasma {label} override already up to date: {dest_qml}")
        return False

    backup_existing_file(dest_qml)
    shutil.copy2(src_qml, dest_qml)
    os.chmod(dest_qml, 0o644)
    print(f"    [✓] Installed Plasma {label} override: {dest_qml}")
    return True


def _marker_regex(name: str) -> re.Pattern[str]:
    start = re.escape(f"// >>> {MARKER_PREFIX}{name}")
    end = re.escape(f"// <<< {MARKER_PREFIX}{name}")
    return re.compile(rf"\n?{start}\n.*?\n{end}", re.DOTALL)


def extract_marked_blocks(qml_text: str) -> dict[str, str]:
    """Extract the marked triple-click QML blocks from the bundled CompactApplet.qml."""
    blocks: dict[str, str] = {}
    for name in TRIPLE_CLICK_MARKERS:
        start = f"// >>> {MARKER_PREFIX}{name}"
        end = f"// <<< {MARKER_PREFIX}{name}"
        match = re.search(rf"({re.escape(start)}\n.*?\n{re.escape(end)})", qml_text, re.DOTALL)
        if not match:
            raise ValueError(f"Missing marker block '{name}' in bundled CompactApplet.qml")
        blocks[name] = match.group(1)
    return blocks


def strip_marked_blocks(qml_text: str) -> str:
    """Remove any previously injected triple-click marker blocks from CompactApplet.qml."""
    cleaned = qml_text
    for name in TRIPLE_CLICK_MARKERS:
        cleaned = _marker_regex(name).sub("", cleaned)
    return cleaned


def apply_compact_applet_patch(base_text: str, blocks: dict[str, str]) -> Optional[str]:
    """Inject triple-click blocks into a Plasma 6 CompactApplet.qml; return None if anchors fail."""
    cleaned = strip_marked_blocks(base_text)
    anchors = [
        ("import", "import org.kde.kirigami as Kirigami"),
        ("helpers", "    property PlasmoidItem plasmoidItem"),
    ]
    patched = cleaned
    for name, anchor in anchors:
        if patched.count(anchor) != 1:
            return None
        patched = patched.replace(anchor, f"{anchor}\n{blocks[name]}", 1)

    keys_anchor = (
        "        Keys.onPressed: event => {\n"
        "            switch (event.key) {\n"
        "            case Qt.Key_Space:\n"
        "            case Qt.Key_Enter:\n"
        "            case Qt.Key_Return:\n"
        "            case Qt.Key_Select:\n"
        "                Plasmoid.activated();\n"
        "                break;\n"
        "            }\n"
        "        }"
    )
    focus_anchor = (
        "    FocusScope {\n"
        "        id: compactRepresentationParent\n"
        "        anchors.fill: parent"
    )
    if patched.count(keys_anchor) == 1:
        patched = patched.replace(keys_anchor, f"{keys_anchor}\n{blocks['observer']}", 1)
    elif patched.count(focus_anchor) == 1:
        patched = patched.replace(focus_anchor, f"{focus_anchor}\n{blocks['observer']}", 1)
    else:
        return None
    return patched


def install_compact_applet_qml(src_qml: str, dry_run: bool = False) -> bool:
    """Patch target PC's CompactApplet.qml with triple-click toggle (or copy fallback)."""
    rel_dest = os.path.join("contents", "applet", "CompactApplet.qml")
    dest_qml = os.path.join(USER_SHELL_DIR, rel_dest)
    sys_qml = os.path.join(SYSTEM_SHELL_DIR, rel_dest)

    with open(src_qml, "r", encoding="utf-8") as f:
        blocks = extract_marked_blocks(f.read())

    read_path = dest_qml if os.path.isfile(dest_qml) else (sys_qml if dry_run and os.path.isfile(sys_qml) else None)
    if read_path is None:
        return install_shell_file(src_qml, rel_dest, "CompactApplet.qml", dry_run=dry_run)

    with open(read_path, "r", encoding="utf-8") as f:
        current_text = f.read()

    patched_text = apply_compact_applet_patch(current_text, blocks)
    if patched_text is None:
        return install_shell_file(src_qml, rel_dest, "CompactApplet.qml", dry_run=dry_run)

    if os.path.isfile(dest_qml) and current_text == patched_text:
        print(f"    [✓] Plasma CompactApplet.qml triple-click toggle already up to date: {dest_qml}")
        return False

    if dry_run:
        print(f"    [dry-run] Would patch Plasma CompactApplet.qml triple-click toggle: {dest_qml}")
        return True

    ensure_user_shell_dir(dry_run=False)
    os.makedirs(os.path.dirname(dest_qml), exist_ok=True)
    backup_existing_file(dest_qml)
    with open(dest_qml, "w", encoding="utf-8") as f:
        f.write(patched_text)
    os.chmod(dest_qml, 0o644)
    print(f"    [✓] Installed Plasma CompactApplet.qml triple-click toggle: {dest_qml}")
    return True


def uninstall_compact_applet_qml(dry_run: bool = False) -> bool:
    """Remove injected triple-click blocks from CompactApplet.qml if present."""
    dest_qml = os.path.join(USER_SHELL_DIR, "contents", "applet", "CompactApplet.qml")
    if not os.path.isfile(dest_qml):
        return False
    with open(dest_qml, "r", encoding="utf-8") as f:
        current_text = f.read()
    stripped_text = strip_marked_blocks(current_text)
    if stripped_text == current_text:
        return False
    if dry_run:
        print(f"    [dry-run] Would remove triple-click toggle patch from: {dest_qml}")
        return True
    with open(dest_qml, "w", encoding="utf-8") as f:
        f.write(stripped_text)
    os.chmod(dest_qml, 0o644)
    print(f"    [✓] Removed triple-click toggle patch from: {dest_qml}")
    return True


def restart_plasmashell_if_running(dry_run: bool = False) -> None:
    """Reload plasma-plasmashell so shell QML overrides take effect immediately."""
    if dry_run:
        print("[dry-run] Would restart plasma-plasmashell.service if running.")
        return
    if shutil.which("systemctl"):
        check = subprocess.run(["systemctl", "--user", "is-active", "--quiet", "plasma-plasmashell"], check=False)
        if check.returncode == 0:
            subprocess.run(["systemctl", "--user", "reset-failed", "plasma-plasmashell"], check=False)
            if subprocess.run(["systemctl", "--user", "restart", "plasma-plasmashell"], check=False).returncode == 0:
                print("[✓] Reloaded KDE Plasma shell (plasma-plasmashell.service).")
                return
    print("[!] Restart plasmashell or log out and back in for Plasma QML overrides to take effect.")


def link_globally(app_name: str, bin_path: str, dry_run: bool = False) -> None:
    """Create a symlink in /usr/local/bin so the tool works under sudo secure_path."""
    global_path = os.path.join("/usr/local/bin", app_name)
    if dry_run:
        print(f"    [dry-run] Would symlink {bin_path} -> {global_path}")
        return

    if os.geteuid() == 0:
        remove_existing_path(global_path)
        os.symlink(bin_path, global_path)
        print(f"    [✓] Linked globally: {global_path}")
    else:
        res = run_privileged(["ln", "-sf", bin_path, global_path])
        if res.returncode == 0:
            print(f"    [✓] Linked globally: {global_path}")
        else:
            print(f"    [!] Failed to create global symlink: {global_path}")


def install_icon(src_icon: str, icons_dir: str, dry_run: bool = False) -> str:
    """Install a scalable SVG application icon into the user's hicolor theme."""
    dest_icon = os.path.join(icons_dir, os.path.basename(src_icon))
    if dry_run:
        print(f"    [dry-run] Would install icon: {src_icon} -> {dest_icon}")
        return dest_icon

    os.makedirs(icons_dir, exist_ok=True)
    remove_existing_path(dest_icon)
    shutil.copy2(src_icon, dest_icon)
    os.chmod(dest_icon, 0o644)
    if shutil.which("gtk-update-icon-cache"):
        theme_root = os.path.dirname(os.path.dirname(icons_dir))
        subprocess.run(
            ["gtk-update-icon-cache", "-f", "-t", theme_root],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    print(f"    [✓] Installed icon: {dest_icon}")
    return dest_icon


def ensure_avahi_dns_sd(dry_run: bool = False) -> bool:
    """Enable and start avahi-daemon to prevent UxPlay No DNS-SD Server errors."""
    if not shutil.which("systemctl"):
        print("    [!] systemctl not found; ensure avahi-daemon is running manually.")
        return False

    enabled = subprocess.run(["systemctl", "is-enabled", "--quiet", "avahi-daemon"], check=False).returncode == 0
    active = subprocess.run(["systemctl", "is-active", "--quiet", "avahi-daemon"], check=False).returncode == 0
    dbus_alias = os.path.exists("/etc/systemd/system/dbus-org.freedesktop.Avahi.service")

    if enabled and active and dbus_alias:
        print("    [✓] Avahi DNS-SD service is already enabled and running.")
        return True

    if dry_run:
        print("    [dry-run] Would enable and start avahi-daemon (systemctl enable --now avahi-daemon)")
        return True

    print("    [*] Enabling and starting avahi-daemon (fixes UxPlay DNS-SD error)...")
    res = run_privileged(["systemctl", "enable", "--now", "avahi-daemon"])
    if res.returncode == 0:
        print("    [✓] Avahi DNS-SD service enabled and started.")
        return True

    print("    [!] Failed to enable/start avahi-daemon automatically.\n        Run manually: sudo systemctl enable --now avahi-daemon")
    return False


def pin_plasma_tray_item(item_id: str, dry_run: bool = False) -> None:
    """Ensure a StatusNotifierItem ID is pinned visible in the KDE Plasma top system tray."""
    qdbus_bin = shutil.which("qdbus6") or shutil.which("qdbus")
    if not qdbus_bin:
        return
    if dry_run:
        print(f"    [dry-run] Would pin '{item_id}' in KDE Plasma top bar System Tray")
        return

    js_item = json.dumps(item_id)
    script = (
        "var changed = false;\n"
        "for (var p of panels()) {\n"
        "  for (var w of p.widgets()) {\n"
        "    if (w.type === 'org.kde.plasma.systemtray') {\n"
        "      w.currentConfigGroup = ['General'];\n"
        "      var shown = String(w.readConfig('shownItems') || '').split(',').filter(Boolean);\n"
        "      var hidden = String(w.readConfig('hiddenItems') || '').split(',').filter(Boolean);\n"
        f"      var target = {js_item};\n"
        "      if (shown.indexOf(target) === -1) {\n"
        "        shown.push(target);\n"
        "        w.writeConfig('shownItems', shown.join(','));\n"
        "        changed = true;\n"
        "      }\n"
        "      var idx = hidden.indexOf(target);\n"
        "      if (idx !== -1) {\n"
        "        hidden.splice(idx, 1);\n"
        "        w.writeConfig('hiddenItems', hidden.join(','));\n"
        "        changed = true;\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n"
        "print(changed ? 'PINNED' : 'ALREADY_PINNED');\n"
    )
    res = subprocess.run(
        [qdbus_bin, "org.kde.plasmashell", "/PlasmaShell", "org.kde.PlasmaShell.evaluateScript", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode == 0:
        print(f"    [✓] Pinned '{item_id}' in KDE Plasma top bar System Tray.")


def _find_running_app_pids(app_name: str) -> list[int]:
    """Return PIDs running app_name via /proc/<pid>/cmdline (handles python3 shebangs safely)."""
    pids: list[int] = []
    self_pid = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == self_pid:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            continue
        args = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
        if not args:
            continue
        first_base = os.path.basename(args[0])
        is_python = first_base.startswith("python")
        if first_base == app_name or (is_python and len(args) > 1 and os.path.basename(args[1]) == app_name):
            pids.append(pid)
    return pids


def stop_tray_service(app_name: str, dry_run: bool = False) -> None:
    """Stop any running systemd-run, XDG autostart, or standalone instance of the tray utility."""
    if dry_run:
        print(f"    [dry-run] Would stop running {app_name} tray instance")
        return

    if shutil.which("systemctl"):
        escaped = app_name.replace("-", r"\x2d")
        for unit in (f"{app_name}.service", f"app-{escaped}@autostart.service"):
            subprocess.run(
                ["systemctl", "--user", "stop", unit],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    remaining = _find_running_app_pids(app_name)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    if remaining:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and _find_running_app_pids(app_name):
            time.sleep(0.1)
        for pid in _find_running_app_pids(app_name):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def apply_dock_customization(bin_path: str, dry_run: bool = False) -> bool:
    """Apply bottom dock and top bar configuration via customize-dock."""
    if dry_run:
        print(f"    [dry-run] Would apply bottom dock and top bar settings ({bin_path} --apply)")
        return True

    print("    [*] Applying settings to bottom dock and top bar...")
    res = subprocess.run([bin_path, "--apply"], capture_output=True, text=True, check=False)
    if res.returncode == 0:
        print("    [✓] Applied bottom dock and top bar settings.")
        return True

    err = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
    print(f"    [!] Warning applying dock settings: {err}")
    return False


def sync_app_config(app_name: str, bin_path: str, flag: str, dry_run: bool = False) -> None:
    """Pre-sync application and backend config (e.g. krfbrc password keys) during install."""
    if dry_run:
        print(f"    [dry-run] Would sync {app_name} configuration ({bin_path} {flag})")
        return

    res = subprocess.run([bin_path, flag], capture_output=True, text=True, check=False)
    if res.returncode == 0:
        print(f"    [✓] Synced {app_name} config & krfb password keys (unattendedPassword / desktopPassword).")
    else:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
        print(f"    [!] Config sync warning for {app_name}: {detail}")


def start_tray_service(app_name: str, bin_path: str, dry_run: bool = False) -> None:
    """Launch or restart the tray icon inside the active graphical user session."""
    if dry_run:
        print(f"    [dry-run] Would launch {bin_path} in the active desktop session")
        return

    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        print(f"    [*] No active GUI display detected; {app_name} will auto-start on next desktop login.")
        return

    stop_tray_service(app_name, dry_run=False)
    if shutil.which("systemd-run"):
        res = subprocess.run(
            ["systemd-run", "--user", "--unit", app_name, "--collect", f"--description={app_name} top-bar toggle", bin_path],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            print(f"    [✓] Started {app_name} in top bar ({app_name}.service).")
            return

    subprocess.Popen(
        [bin_path],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print(f"    [✓] Started {app_name} in top bar.")


def refresh_desktop_cache(apps_dir: str, dry_run: bool = False) -> None:
    """Refresh desktop launcher and KDE service caches when tools are available."""
    if dry_run:
        return
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", apps_dir], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if shutil.which("kbuildsycoca6"):
        subprocess.run(["kbuildsycoca6"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------------------
# Embedded Fixer 1: Touchpad & Mouse Gestures (InputActions / kwin_gestures)
# ---------------------------------------------------------------------------

def _user_in_input_group() -> bool:
    username = pwd.getpwuid(os.getuid()).pw_name
    try:
        input_group = grp.getgrnam("input")
    except KeyError:
        return True
    user_groups = {g.gr_name for g in grp.getgrall() if username in g.gr_mem}
    primary_gid = pwd.getpwuid(os.getuid()).pw_gid
    user_groups.add(grp.getgrgid(primary_gid).gr_name)
    return input_group.gr_name in user_groups


def _is_kwin_gestures_loaded() -> bool:
    if not shutil.which("qdbus6"):
        return False
    res = subprocess.run(
        ["qdbus6", "org.kde.KWin", "/Effects", "org.kde.kwin.Effects.isEffectLoaded", "kwin_gestures"],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0 and res.stdout.strip().lower() == "true"


def _is_kwin_gestures_installed() -> bool:
    candidates: list[Path] = []
    if shutil.which("qtpaths6"):
        res = subprocess.run(
            ["qtpaths6", "--query", "QT_INSTALL_PLUGINS"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            candidates.append(Path(res.stdout.strip()) / "kwin" / "effects" / "plugins" / "kwin_gestures.so")
    candidates.extend([
        Path("/usr/lib/x86_64-linux-gnu/qt6/plugins/kwin/effects/plugins/kwin_gestures.so"),
        Path("/usr/lib/qt6/plugins/kwin/effects/plugins/kwin_gestures.so"),
    ])
    return any(p.is_file() for p in candidates)


def _sync_and_build_inputactions() -> bool:
    INPUTACTIONS_SRC_DIR.parent.mkdir(parents=True, exist_ok=True)
    if not (INPUTACTIONS_SRC_DIR / ".git").exists():
        print(f"    [*] Cloning {INPUTACTIONS_REPO_URL} into {INPUTACTIONS_SRC_DIR}...")
        if subprocess.run(["git", "clone", "--recurse-submodules", INPUTACTIONS_REPO_URL, str(INPUTACTIONS_SRC_DIR)], check=False).returncode != 0:
            return False
    else:
        print(f"    [*] Updating InputActions source at {INPUTACTIONS_SRC_DIR}...")
        subprocess.run(["git", "pull", "--ff-only"], cwd=str(INPUTACTIONS_SRC_DIR), check=False)
        subprocess.run(["git", "submodule", "update", "--init", "--recursive"], cwd=str(INPUTACTIONS_SRC_DIR), check=False)

    build_dir = INPUTACTIONS_SRC_DIR / "build"
    cache_file = build_dir / "CMakeCache.txt"
    if cache_file.exists() and "Ninja" not in cache_file.read_text(errors="ignore"):
        shutil.rmtree(build_dir)

    print("    [*] Configuring & building InputActions/kwin...")
    if subprocess.run(
        ["cmake", "-B", str(build_dir), "-S", str(INPUTACTIONS_SRC_DIR), "-G", "Ninja", "-DCMAKE_INSTALL_PREFIX=/usr", "-DCMAKE_BUILD_TYPE=Release"],
        check=False,
    ).returncode != 0:
        return False

    jobs = str(os.cpu_count() or 4)
    if subprocess.run(["cmake", "--build", str(build_dir), "-j", jobs], check=False).returncode != 0:
        return False

    print("    [*] Installing kwin_gestures plugin...")
    return run_privileged(["cmake", "--install", str(build_dir)]).returncode == 0


def install_gestures_fixer(dry_run: bool = False, rebuild: bool = False) -> bool:
    """Install/configure InputActions touchpad & mouse gestures on KDE Plasma Wayland."""
    print("\n==> Configuring Touchpad & Mouse Gestures (InputActions / kwin_gestures)")

    if os.geteuid() == 0:
        print("    [!] Run installer.py as your normal desktop user (not root) to configure KDE Wayland gestures.")
        return False

    if subprocess.run(["pgrep", "-x", "kwin_wayland"], capture_output=True, check=False).returncode != 0:
        print("    [!] kwin_wayland is not running; skipping Wayland gestures setup.")
        return False

    was_loaded = _is_kwin_gestures_loaded()
    already_installed = was_loaded or _is_kwin_gestures_installed()
    missing_pkgs = [pkg for pkg in INPUTACTIONS_PACKAGES if not is_deb_package_installed(pkg)]
    need_group = not _user_in_input_group()
    need_build = rebuild or not already_installed

    if dry_run:
        if missing_pkgs:
            print(f"    [dry-run] Would install missing gesture build packages: {' '.join(missing_pkgs)}")
        if need_group:
            print("    [dry-run] Would add current user to 'input' group")
        if need_build:
            print(f"    [dry-run] Would clone/build/install {INPUTACTIONS_REPO_URL}")
        else:
            print("    [✓] kwin_gestures is already installed and loaded.")
        if INPUTACTIONS_CONFIG_PATH.exists() and INPUTACTIONS_CONFIG_PATH.read_text(encoding="utf-8") == GESTURE_CONFIG_YAML:
            print(f"    [✓] Gesture config already up to date: {INPUTACTIONS_CONFIG_PATH}")
        else:
            print(f"    [dry-run] Would write touchpad & mouse gesture config to {INPUTACTIONS_CONFIG_PATH}")
        return True

    if missing_pkgs:
        print(f"    [*] Installing gesture build dependencies: {' '.join(missing_pkgs)}")
        if not apt_install_packages(missing_pkgs):
            print("    [!] Failed to install InputActions build dependencies.")
            return False

    added_group = False
    if need_group:
        username = pwd.getpwuid(os.getuid()).pw_name
        print(f"    [*] Adding '{username}' to the 'input' group...")
        if run_privileged(["usermod", "-aG", "input", username]).returncode == 0:
            added_group = True

    if need_build:
        if not _sync_and_build_inputactions():
            print("    [!] Failed to build/install InputActions/kwin.")
            return False
    else:
        print("    [✓] kwin_gestures is already installed and loaded; updating config without rebuilding.")

    INPUTACTIONS_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if INPUTACTIONS_CONFIG_PATH.exists():
        current = INPUTACTIONS_CONFIG_PATH.read_text(encoding="utf-8")
        if current == GESTURE_CONFIG_YAML:
            print(f"    [✓] {INPUTACTIONS_CONFIG_PATH} already matches target configuration.")
        else:
            backup = INPUTACTIONS_CONFIG_DIR / f"config.yaml.bak.{int(time.time())}"
            shutil.copy2(INPUTACTIONS_CONFIG_PATH, backup)
            print(f"    [*] Backed up previous gesture config to {backup}")
            INPUTACTIONS_CONFIG_PATH.write_text(GESTURE_CONFIG_YAML, encoding="utf-8")
            print(f"    [✓] Wrote {INPUTACTIONS_CONFIG_PATH}")
    else:
        INPUTACTIONS_CONFIG_PATH.write_text(GESTURE_CONFIG_YAML, encoding="utf-8")
        print(f"    [✓] Wrote {INPUTACTIONS_CONFIG_PATH}")

    if shutil.which("kwriteconfig6"):
        subprocess.run(
            ["kwriteconfig6", "--file", "kwinrc", "--group", "Plugins", "--key", "kwin_gesturesEnabled", "true"],
            check=False,
        )

    if was_loaded:
        subprocess.run(["qdbus6", "org.inputactions", "/", "org.inputactions.reloadConfig"], check=False)
    else:
        subprocess.run(["qdbus6", "org.kde.KWin", "/Effects", "org.kde.kwin.Effects.loadEffect", "kwin_gestures"], check=False)

    time.sleep(0.8)
    if not _is_kwin_gestures_loaded():
        print("    [!] kwin_gestures did not report as loaded in KWin.")
        return False

    issues = run_cmd_capture(["qdbus6", "org.inputactions", "/", "org.inputactions.issues"], check=False)
    if issues.stdout.strip():
        print(f"    [!] InputActions reported config issues:\n{issues.stdout.strip()}")
        return False

    print("    [✓] kwin_gestures is active in KWin with 0 config issues:")
    print("        - 2-finger left/right swipe (touchpad): Alt+Tab app switcher")
    print("        - 3-finger swipe (touchpad): Move focused window")
    print("        - Hold Left + Right mouse buttons + move: Activate & move window under pointer")
    print("        - Hold Back + Forward side buttons: Alt+Tab switch (single clicks stay Back/Forward)")
    if added_group:
        print("    [!] Note: Log out & back in once so 'input' group membership takes full effect.")
    return True


def uninstall_gestures_fixer(dry_run: bool = False) -> None:
    """Disable and unload kwin_gestures from KWin."""
    print("\n==> Disabling Touchpad & Mouse Gestures (kwin_gestures)")
    if dry_run:
        print("    [dry-run] Would disable kwin_gestures in kwinrc and unload KWin effect")
        return
    if shutil.which("kwriteconfig6"):
        subprocess.run(
            ["kwriteconfig6", "--file", "kwinrc", "--group", "Plugins", "--key", "kwin_gesturesEnabled", "false"],
            check=False,
        )
    if shutil.which("qdbus6"):
        subprocess.run(["qdbus6", "org.kde.KWin", "/Effects", "org.kde.kwin.Effects.unloadEffect", "kwin_gestures"], check=False)
    print("    [✓] Disabled and unloaded kwin_gestures.")


# ---------------------------------------------------------------------------
# Embedded Fixer 3: Fn-Lock Remapper & Input Safeguards (fnlock-remap)
# ---------------------------------------------------------------------------

def _find_stuck_input_keys() -> list[tuple[str, str, list[int]]]:
    """Scan /dev/input/event* via EVIOCGKEY and return any devices with keys held down."""
    eviocgname = (2 << 30) | (256 << 16) | (ord("E") << 8) | 0x06
    eviocgkey = (2 << 30) | (96 << 16) | (ord("E") << 8) | 0x18
    stuck: list[tuple[str, str, list[int]]] = []
    input_dir = Path("/dev/input")
    if not input_dir.is_dir():
        return stuck
    entries = sorted(
        (p.name for p in input_dir.iterdir() if re.fullmatch(r"event\d+", p.name)),
        key=lambda s: int(s[5:]),
    )
    for entry in entries:
        path = f"/dev/input/{entry}"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            nbuf = bytearray(256)
            nlen = fcntl.ioctl(fd, eviocgname, nbuf)
            name = bytes(nbuf[:nlen]).split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            if name == "fnlock-virtual-keyboard":
                continue
            kbuf = bytearray(96)
            fcntl.ioctl(fd, eviocgkey, kbuf)
            kmask = int.from_bytes(kbuf, "little")
            pressed = [code for code in range(768) if (kmask >> code) & 1]
            if pressed:
                stuck.append((path, name, pressed))
        except OSError:
            pass
        finally:
            os.close(fd)
    return stuck


def install_fnlock_remap_fixer(dry_run: bool = False) -> bool:
    """Install/repair hardened fnlock-remap daemon, uinput udev rules, and stuck-key checks."""
    print("\n==> Configuring Fn-Lock Remapper & Keyboard Input Safeguards (fnlock-remap)")

    if os.geteuid() == 0:
        print("    [!] Run installer.py as your normal desktop user (not root) to configure user systemd units.")
        return False

    need_group = not _user_in_input_group()
    need_udev = not (FNLOCK_UINPUT_UDEV_PATH.is_file() and _read_text_safe(FNLOCK_UINPUT_UDEV_PATH) == FNLOCK_UINPUT_UDEV_RULE.strip())
    need_mod_conf = not (FNLOCK_UINPUT_MODULES_PATH.is_file() and _read_text_safe(FNLOCK_UINPUT_MODULES_PATH) == "uinput")
    need_modprobe = not Path("/dev/uinput").exists()
    script_text = FNLOCK_REMAP_SCRIPT.lstrip("\n")
    if not script_text.endswith("\n"):
        script_text += "\n"
    need_script = not (FNLOCK_REMAP_BIN_PATH.is_file() and FNLOCK_REMAP_BIN_PATH.read_text(encoding="utf-8", errors="replace") == script_text)
    need_unit = not (FNLOCK_REMAP_SERVICE_PATH.is_file() and FNLOCK_REMAP_SERVICE_PATH.read_text(encoding="utf-8", errors="replace") == FNLOCK_REMAP_SERVICE_UNIT)

    if dry_run:
        if need_group:
            print("    [dry-run] Would add current user to 'input' group")
        if need_mod_conf or need_modprobe:
            print(f"    [dry-run] Would ensure uinput kernel module and {FNLOCK_UINPUT_MODULES_PATH}")
        if need_udev:
            print(f"    [dry-run] Would install uinput udev rule at {FNLOCK_UINPUT_UDEV_PATH}")
        if need_script:
            print(f"    [dry-run] Would install/update hardened {FNLOCK_REMAP_BIN_PATH}")
        else:
            print(f"    [✓] {FNLOCK_REMAP_BIN_PATH} already up to date.")
        if need_unit:
            print(f"    [dry-run] Would install/update {FNLOCK_REMAP_SERVICE_PATH}")
        else:
            print(f"    [✓] {FNLOCK_REMAP_SERVICE_PATH} already up to date.")
        print("    [dry-run] Would enable/restart fnlock-remap.service and check for stuck input keys")
        return True

    added_group = False
    uinput_accessible = os.access("/dev/uinput", os.R_OK | os.W_OK)
    if need_group or need_udev or need_mod_conf or need_modprobe:
        try:
            if need_group:
                username = pwd.getpwuid(os.getuid()).pw_name
                print(f"    [*] Adding '{username}' to the 'input' group...")
                if run_privileged(["usermod", "-aG", "input", username]).returncode == 0:
                    added_group = True
            if need_mod_conf:
                _write_root_file(FNLOCK_UINPUT_MODULES_PATH, "uinput\n", "0644")
            if need_modprobe:
                run_privileged(["modprobe", "uinput"], check=False)
            if need_udev:
                _write_root_file(FNLOCK_UINPUT_UDEV_PATH, FNLOCK_UINPUT_UDEV_RULE, "0644")
                run_privileged(["udevadm", "control", "--reload-rules"], check=False)
                run_privileged(["udevadm", "trigger", "--subsystem-match=misc", "--name-match=uinput"], check=False)
        except subprocess.CalledProcessError as exc:
            if uinput_accessible:
                print(f"    [!] Privileged uinput setup skipped ({exc}); /dev/uinput is currently accessible.")
            else:
                print(f"    [!] Failed to configure /dev/uinput permissions: {exc}")
                return False

    FNLOCK_REMAP_BIN_PATH.parent.mkdir(parents=True, exist_ok=True)
    if need_script:
        FNLOCK_REMAP_BIN_PATH.write_text(script_text, encoding="utf-8")
        os.chmod(FNLOCK_REMAP_BIN_PATH, 0o755)
        print(f"    [✓] Installed/updated {FNLOCK_REMAP_BIN_PATH}")
    else:
        print(f"    [✓] {FNLOCK_REMAP_BIN_PATH} already matches hardened version.")

    FNLOCK_REMAP_SERVICE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if need_unit:
        FNLOCK_REMAP_SERVICE_PATH.write_text(FNLOCK_REMAP_SERVICE_UNIT, encoding="utf-8")
        print(f"    [✓] Installed/updated {FNLOCK_REMAP_SERVICE_PATH}")
    else:
        print(f"    [✓] {FNLOCK_REMAP_SERVICE_PATH} already up to date.")

    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        if need_script or need_unit:
            subprocess.run(["systemctl", "--user", "enable", "fnlock-remap.service"], check=False)
            subprocess.run(["systemctl", "--user", "restart", "fnlock-remap.service"], check=False)
        else:
            subprocess.run(["systemctl", "--user", "enable", "--now", "fnlock-remap.service"], check=False)
        time.sleep(0.5)
        active = run_cmd_capture(["systemctl", "--user", "is-active", "fnlock-remap.service"], check=False)
        if active.stdout.strip() != "active":
            print("    [!] fnlock-remap.service is not active; check 'journalctl --user -u fnlock-remap.service'.")
            return False
        print("    [✓] fnlock-remap.service is active (Double-tap Right Ctrl = Fn-Lock, Left Ctrl+Left Alt = Master Bypass).")

    stuck = _find_stuck_input_keys()
    if stuck:
        print("    [!] Warning: physical input device(s) currently reporting held keys:")
        for path, name, codes in stuck:
            print(f"        - {path} ({name}): keycodes={codes}")
        print("        If you aren't holding those keys, unplug/replug that USB receiver to clear stuck firmware state.")
    else:
        print("    [✓] Stuck-key check passed: 0 physical input devices holding phantom keys.")

    if added_group:
        print("    [!] Note: Log out & back in once so 'input' group membership takes full effect.")
    return True


def uninstall_fnlock_remap_fixer(dry_run: bool = False) -> None:
    """Stop, disable, and remove fnlock-remap service and uinput rules."""
    print("\n==> Removing Fn-Lock Remapper (fnlock-remap)")
    if dry_run:
        for p in (FNLOCK_REMAP_SERVICE_PATH, FNLOCK_REMAP_BIN_PATH, FNLOCK_UINPUT_UDEV_PATH, FNLOCK_UINPUT_MODULES_PATH):
            if p.exists():
                print(f"    [dry-run] Would remove {p}")
        return

    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "disable", "--now", "fnlock-remap.service"], check=False)
    for path in (FNLOCK_REMAP_SERVICE_PATH, FNLOCK_REMAP_BIN_PATH):
        if path.exists():
            path.unlink()
            print(f"    [✓] Removed {path}")
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)

    udev_removed = False
    for root_path in (FNLOCK_UINPUT_UDEV_PATH, FNLOCK_UINPUT_MODULES_PATH):
        if root_path.exists():
            run_privileged(["rm", "-f", str(root_path)], check=False)
            print(f"    [✓] Removed {root_path}")
            udev_removed = True
    if udev_removed:
        run_privileged(["udevadm", "control", "--reload-rules"], check=False)
    print("    [✓] Removed fnlock-remap.")


# ---------------------------------------------------------------------------
# Embedded Fixer 2: Wired Audio Split (HDA indep_hp)
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class CodecInfo:
    card_idx: int
    address: int
    codec_name: str
    vendor_id: str
    subsystem_id: str
    pci_subsys_vendor: str
    pci_subsys_device: str
    speaker_dacs: list[str]
    headphone_dacs: list[str]
    all_dac_nodes: list[str]

    @property
    def slug(self) -> str:
        token = self.codec_name.split()[-1] if self.codec_name else f"card{self.card_idx}"
        cleaned = re.sub(r"[^a-z0-9]+", "-", token.lower()).strip("-")
        return cleaned or f"hda-card{self.card_idx}"

    @property
    def sysfs_hw_dir(self) -> Path:
        return Path(f"/sys/class/sound/hwC{self.card_idx}D{self.address}")


@dataclasses.dataclass
class PcmLayout:
    analog_dev: int
    alt_analog_dev: Optional[int]
    hdmi_devs: list[int]


@dataclasses.dataclass
class MixerInfo:
    has_indep_hp: bool
    indep_hp_enabled: bool
    has_auto_mute: bool
    has_master: bool
    has_speaker: bool
    has_headphone: bool
    hp_jack_name: Optional[str]


@dataclasses.dataclass
class AudioServerInfo:
    server_kind: str
    card_name: str
    active_profile: str
    acp_dir: Path
    user_services_available: bool


@dataclasses.dataclass
class UserSession:
    username: str
    uid: int
    gid: int
    env: dict[str, str]


def _resolve_user_session() -> UserSession:
    if os.geteuid() == 0 and os.environ.get("SUDO_USER"):
        username = os.environ["SUDO_USER"]
        pw = pwd.getpwnam(username)
    else:
        pw = pwd.getpwuid(os.getuid())
        username = pw.pw_name

    env = os.environ.copy()
    runtime_dir = f"/run/user/{pw.pw_uid}"
    if Path(runtime_dir).is_dir():
        env.setdefault("XDG_RUNTIME_DIR", runtime_dir)
        bus_path = Path(runtime_dir) / "bus"
        if bus_path.exists():
            env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus_path}")
    return UserSession(username=username, uid=pw.pw_uid, gid=pw.pw_gid, env=env)


def _run_as_user(cmd: list[str], session: UserSession, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    if os.geteuid() == session.uid:
        return run_cmd_capture(cmd, env=session.env, check=check)

    def _drop_privs() -> None:
        os.setgid(session.gid)
        os.setuid(session.uid)

    return subprocess.run(cmd, env=session.env, text=True, capture_output=True, check=check, preexec_fn=_drop_privs)


def _write_root_file(path: Path, content: str, mode: str = "0644") -> None:
    run_privileged(["mkdir", "-p", str(path.parent)], check=True)
    run_privileged(["tee", str(path)], check=True, capture=True, input_text=content)
    run_privileged(["chmod", mode, str(path)], check=True)


def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _parse_codec_file(codec_path: Path) -> Optional[CodecInfo]:
    text = _read_text_safe(codec_path)
    if not text:
        return None
    card_match = re.search(r"/card(\d+)/codec#(\d+)$", str(codec_path))
    if not card_match:
        return None
    card_idx = int(card_match.group(1))

    codec_m = re.search(r"^Codec:\s*(.+)$", text, re.MULTILINE)
    addr_m = re.search(r"^Address:\s*(\d+)$", text, re.MULTILINE)
    vendor_m = re.search(r"^Vendor Id:\s*(0x[0-9a-fA-F]+)$", text, re.MULTILINE)
    subsys_m = re.search(r"^Subsystem Id:\s*(0x[0-9a-fA-F]+)$", text, re.MULTILINE)
    if not (codec_m and addr_m and vendor_m and subsys_m):
        return None

    all_dacs: list[str] = []
    speaker_dacs: list[str] = []
    headphone_dacs: list[str] = []
    has_speaker_pin = False
    has_hp_pin = False

    for block in re.split(r"(?=^Node 0x[0-9a-fA-F]+ )", text, flags=re.MULTILINE):
        header = re.match(r"^Node (0x[0-9a-fA-F]+) \[([^\]]+)\]", block)
        if not header:
            continue
        nid, widget_type = header.group(1), header.group(2)
        if widget_type == "Audio Output" and "Digital" not in block.splitlines()[0]:
            all_dacs.append(nid)
        if widget_type != "Pin Complex":
            continue
        conns_m = re.search(r"Connection:\s*\d+\s*\n\s*(.+)", block)
        conns = [c.rstrip("*") for c in conns_m.group(1).split()] if conns_m else []
        pin_default = re.search(r"Pin Default\s+0x[0-9a-fA-F]+:\s*\[([^\]]+)\]\s*(.+)", block)
        if not pin_default or pin_default.group(1) == "N/A":
            continue
        pin_desc = pin_default.group(2)
        if "Speaker" in pin_desc:
            has_speaker_pin = True
            speaker_dacs.extend(conns)
        if "HP Out" in pin_desc or "Headphone" in pin_desc:
            has_hp_pin = True
            headphone_dacs.extend(conns)

    if not (has_speaker_pin and has_hp_pin):
        return None

    dev_dir = Path(f"/sys/class/sound/card{card_idx}/device")
    return CodecInfo(
        card_idx=card_idx,
        address=int(addr_m.group(1)),
        codec_name=codec_m.group(1).strip(),
        vendor_id=vendor_m.group(1).lower(),
        subsystem_id=subsys_m.group(1).lower(),
        pci_subsys_vendor=_read_text_safe(dev_dir / "subsystem_vendor").lower(),
        pci_subsys_device=_read_text_safe(dev_dir / "subsystem_device").lower(),
        speaker_dacs=sorted(set(speaker_dacs)),
        headphone_dacs=sorted(set(headphone_dacs)),
        all_dac_nodes=sorted(set(all_dacs)),
    )


def _discover_hda_codec() -> Optional[CodecInfo]:
    for path in sorted(Path("/proc/asound").glob("card*/codec#*")):
        info = _parse_codec_file(path)
        if info is not None:
            return info
    return None


def _parse_pcm_devices(card_idx: int) -> PcmLayout:
    analog_dev: Optional[int] = None
    alt_analog_dev: Optional[int] = None
    hdmi_devs: list[int] = []

    prefix = f"{card_idx:02d}-"
    for line in _read_text_safe(Path("/proc/asound/pcm")).splitlines():
        if not line.startswith(prefix) or "playback" not in line:
            continue
        m = re.match(r"^\d+-(\d+):\s*([^:]+):", line)
        if not m:
            continue
        dev_num = int(m.group(1))
        name = m.group(2).strip()
        if "Alt Analog" in name:
            alt_analog_dev = dev_num
        elif "HDMI" in name or "DisplayPort" in name:
            hdmi_devs.append(dev_num)
        elif analog_dev is None:
            analog_dev = dev_num

    return PcmLayout(
        analog_dev=0 if analog_dev is None else analog_dev,
        alt_analog_dev=alt_analog_dev,
        hdmi_devs=sorted(hdmi_devs),
    )


def _inspect_amixer(card_idx: int) -> MixerInfo:
    scontrols = run_cmd_capture(["amixer", "-c", str(card_idx), "scontrols"], check=False).stdout
    contents = run_cmd_capture(["amixer", "-c", str(card_idx), "contents"], check=False).stdout

    indep_hp_enabled = False
    indep_m = re.search(r"name='Independent HP'.*?Item #1 'Enabled'.*?:\s*values=(\d+)", contents, re.DOTALL)
    if indep_m:
        indep_hp_enabled = indep_m.group(1) == "1"

    hp_jack_name: Optional[str] = None
    for candidate in ("Headphone Jack", "Front Headphone Jack", "Headphone Mic Jack", "Headphone Phantom Jack"):
        if f"name='{candidate}'" in contents:
            hp_jack_name = candidate.removesuffix(" Jack")
            break

    return MixerInfo(
        has_indep_hp="'Independent HP'" in scontrols,
        indep_hp_enabled=indep_hp_enabled,
        has_auto_mute="'Auto-Mute Mode'" in scontrols,
        has_master="'Master'" in scontrols,
        has_speaker="'Speaker'" in scontrols,
        has_headphone="'Headphone'" in scontrols,
        hp_jack_name=hp_jack_name,
    )


def _detect_audio_server(card_idx: int, session: UserSession) -> AudioServerInfo:
    pactl_info = _run_as_user(["pactl", "info"], session, check=False).stdout
    server_kind = "pipewire" if "PipeWire" in pactl_info else "pulseaudio"

    cards_out = _run_as_user(["pactl", "list", "cards"], session, check=False).stdout
    card_name = ""
    active_profile = ""
    for block in re.split(r"(?=^Card #\d+)", cards_out, flags=re.MULTILINE):
        if f'alsa.card = "{card_idx}"' not in block:
            continue
        name_m = re.search(r"^\s*Name:\s*(\S+)", block, re.MULTILINE)
        prof_m = re.search(r"^\s*Active Profile:\s*(\S+)", block, re.MULTILINE)
        if name_m:
            card_name = name_m.group(1)
        if prof_m:
            active_profile = prof_m.group(1)
        break

    acp_candidates = [Path("/usr/share/alsa-card-profile/mixer"), Path("/usr/share/pulseaudio/alsa-mixer")]
    acp_dir = next((p for p in acp_candidates if p.is_dir()), acp_candidates[0])
    units = _run_as_user(["systemctl", "--user", "list-units", "--type=service,socket", "--no-pager"], session, check=False).stdout
    has_pw_units = "pipewire.service" in units or "wireplumber.service" in units

    return AudioServerInfo(server_kind, card_name, active_profile, acp_dir, has_pw_units)


def _stop_user_audio_stack(audio: AudioServerInfo, session: UserSession) -> None:
    if audio.server_kind == "pipewire" and audio.user_services_available:
        _run_as_user(
            ["systemctl", "--user", "stop", "wireplumber.service", "pipewire-pulse.service", "pipewire-pulse.socket", "pipewire.service", "pipewire.socket"],
            session,
            check=False,
        )
    elif shutil.which("pulseaudio"):
        _run_as_user(["pulseaudio", "--kill"], session, check=False)


def _start_user_audio_stack(audio: AudioServerInfo, session: UserSession) -> None:
    if audio.server_kind == "pipewire" and audio.user_services_available:
        _run_as_user(["systemctl", "--user", "start", "pipewire.socket", "pipewire-pulse.socket", "wireplumber.service"], session, check=False)
        time.sleep(1.0)
    elif shutil.which("pulseaudio"):
        _run_as_user(["pulseaudio", "--start"], session, check=False)
        time.sleep(1.0)


def _test_enable_indep_hp_live(
    codec: CodecInfo, pcm: PcmLayout, mixer: MixerInfo, audio: AudioServerInfo, session: UserSession
) -> tuple[PcmLayout, MixerInfo]:
    if pcm.alt_analog_dev is None or not mixer.has_indep_hp:
        print("    [*] Applying temporary `indep_hp = true` hint via sysfs reconfig...")
        hints_file = codec.sysfs_hw_dir / "hints"
        reconfig_file = codec.sysfs_hw_dir / "reconfig"
        if not (hints_file.exists() and reconfig_file.exists()):
            raise RuntimeError(f"Sysfs HDA reconfig interface missing under {codec.sysfs_hw_dir}")

        _stop_user_audio_stack(audio, session)
        try:
            run_privileged(["sh", "-c", f"printf 'indep_hp = true\\n' > '{hints_file}' && printf '1\\n' > '{reconfig_file}'"], check=True)
            run_privileged(["amixer", "-c", str(codec.card_idx), "-q", "cset", "name=Independent HP", "1"])
            run_privileged(["amixer", "-c", str(codec.card_idx), "-q", "cset", "name=Auto-Mute Mode", "0"])
        finally:
            _start_user_audio_stack(audio, session)

        pcm = _parse_pcm_devices(codec.card_idx)
        mixer = _inspect_amixer(codec.card_idx)
        if pcm.alt_analog_dev is None or not mixer.has_indep_hp:
            raise RuntimeError("Kernel did not expose `Alt Analog` device or `Independent HP` control.")

    if not mixer.indep_hp_enabled:
        print("    [*] Enabling `Independent HP` control...")
        if audio.card_name:
            _run_as_user(["pactl", "set-card-profile", audio.card_name, "off"], session, check=False)
            time.sleep(0.2)
        run_privileged(["amixer", "-c", str(codec.card_idx), "-q", "cset", "name=Independent HP", "1"], check=True)
        if mixer.has_auto_mute:
            run_privileged(["amixer", "-c", str(codec.card_idx), "-q", "cset", "name=Auto-Mute Mode", "0"])
        mixer = _inspect_amixer(codec.card_idx)
        if not mixer.indep_hp_enabled:
            raise RuntimeError("Failed to switch `Independent HP` to Enabled.")

    return pcm, mixer


def _build_audio_split_files(codec: CodecInfo, pcm: PcmLayout, mixer: MixerInfo, audio: AudioServerInfo) -> list[tuple[Path, str, str]]:
    slug = codec.slug
    paths_dir = audio.acp_dir / "paths"
    profiles_dir = audio.acp_dir / "profile-sets"

    speaker_path_name = f"{slug}-split-speaker"
    hp_path_name = f"{slug}-split-headphones"
    profile_set_name = f"{slug}-split.conf"

    speaker_path_file = paths_dir / f"{speaker_path_name}.conf"
    hp_path_file = paths_dir / f"{hp_path_name}.conf"
    profile_set_file = profiles_dir / profile_set_name
    helper_script_file = Path(f"/usr/local/sbin/{slug}-indep-hp")
    udev_rules_file = Path(f"/etc/udev/rules.d/91-{slug}-split.rules")

    firmware_content = f"[codec]\n{codec.vendor_id} {codec.subsystem_id} {codec.address}\n\n[hint]\nindep_hp = true\n"
    modprobe_content = f"options snd-hda-intel patch={FIRMWARE_PATCH_NAME}\n"

    master_block = "[Element Master]\nswitch = on\nvolume = zero\n\n" if mixer.has_master else ""
    auto_mute_block = (
        "[Element Auto-Mute Mode]\nenumeration = select\n\n"
        "[Option Auto-Mute Mode:Disabled]\nname = analog-output-speaker\n\n"
        if mixer.has_auto_mute
        else ""
    )

    speaker_path_content = (
        "[General]\npriority = 100\ndescription-key = analog-output-speaker\n\n"
        "[Properties]\ndevice.icon_name = audio-speakers\n\n"
        "[Jack Speaker Phantom]\nrequired-any = any\nstate.plugged = unknown\nstate.unplugged = unknown\n\n"
        f"{master_block}{auto_mute_block}"
        "[Element Speaker]\nrequired-any = any\nswitch = mute\nvolume = merge\n"
        "override-map.1 = all\noverride-map.2 = all-left,all-right\n"
    )

    jack_section = (
        f"[Jack {mixer.hp_jack_name}]\nrequired-any = any\nstate.plugged = yes\nstate.unplugged = unknown\n\n"
        if mixer.hp_jack_name
        else ""
    )
    hp_path_content = (
        "[General]\npriority = 99\ndescription-key = analog-output-headphones\n\n"
        "[Properties]\ndevice.icon_name = audio-headphones\n\n"
        f"{jack_section}{master_block}"
        "[Element Headphone]\nrequired-any = any\nswitch = mute\nvolume = merge\n"
        "override-map.1 = all\noverride-map.2 = all-left,all-right\n"
    )

    hdmi_blocks: list[str] = []
    for idx, _dev in enumerate(pcm.hdmi_devs):
        suffix = "" if idx == 0 else f"-extra{idx}"
        dev_str = "hdmi:%f" if idx == 0 else f"hdmi:%f,{idx}"
        label = "Digital Stereo (HDMI)" if idx == 0 else f"Digital Stereo (HDMI {idx + 1})"
        prio = 9 if idx == 0 else 7
        hdmi_blocks.append(
            f"[Mapping hdmi-stereo{suffix}]\ndescription = {label}\ndevice-strings = {dev_str}\n"
            f"paths-output = hdmi-output-{idx}\nchannel-map = left,right\npriority = {prio}\ndirection = output\n"
        )

    profile_set_content = (
        "[General]\nauto-profiles = yes\n\n"
        f"[Mapping analog-speaker]\ndescription = Speakers\ndevice-strings = hw:%f,{pcm.analog_dev}\n"
        f"channel-map = left,right\npaths-output = {speaker_path_name}\ndirection = output\npriority = 15\n\n"
        f"[Mapping analog-headphones]\ndescription = Wired Headphones\ndevice-strings = hw:%f,{pcm.alt_analog_dev}\n"
        f"channel-map = left,right\npaths-output = {hp_path_name}\ndirection = output\npriority = 14\n\n"
        f"[Mapping analog-mic]\ndescription = Microphone\ndevice-strings = hw:%f,{pcm.analog_dev}\n"
        "channel-map = left,right\n"
        "paths-input = analog-input-internal-mic analog-input-headset-mic analog-input-headphone-mic analog-input-mic\n"
        "direction = input\npriority = 15\n\n"
        + ("\n".join(hdmi_blocks) + "\n" if hdmi_blocks else "")
        + f"[Profile {AUDIO_SPLIT_PROFILE_NAME}]\n"
        "description = Speakers + Wired Headphones (Independent) + Mic\n"
        "output-mappings = analog-speaker analog-headphones\n"
        "input-mappings = analog-mic\npriority = 10000\n"
    )

    amixer_bin = shutil.which("amixer") or "/usr/bin/amixer"
    helper_content = (
        f"#!/bin/sh\ncard=\"${{1:-{codec.card_idx}}}\"\n"
        f"{amixer_bin} -c \"$card\" -q cset \"name=Independent HP\" 1\n"
        + (f"{amixer_bin} -c \"$card\" -q cset \"name=Auto-Mute Mode\" 0\n" if mixer.has_auto_mute else "")
    )

    match_attrs = (
        f'ATTRS{{subsystem_vendor}}=="{codec.pci_subsys_vendor}", ATTRS{{subsystem_device}}=="{codec.pci_subsys_device}"'
        if codec.pci_subsys_vendor and codec.pci_subsys_device
        else f'ATTR{{number}}=="{codec.card_idx}"'
    )
    udev_content = (
        f'ACTION=="add", SUBSYSTEM=="sound", KERNEL=="controlC*", {match_attrs}, '
        f'RUN+="{helper_script_file} $attr{{device/number}}"\n\n'
        f'ACTION=="add|change", SUBSYSTEM=="sound", KERNEL=="card*", {match_attrs}, '
        f'ENV{{ACP_PROFILE_SET}}="{profile_set_name}"\n'
    )

    return [
        (FIRMWARE_PATCH_PATH, firmware_content, "0644"),
        (MODPROBE_CONF_PATH, modprobe_content, "0644"),
        (speaker_path_file, speaker_path_content, "0644"),
        (hp_path_file, hp_path_content, "0644"),
        (profile_set_file, profile_set_content, "0644"),
        (helper_script_file, helper_content, "0755"),
        (udev_rules_file, udev_content, "0644"),
    ]


def _is_audio_split_already_active(pcm: PcmLayout, mixer: MixerInfo, audio: AudioServerInfo) -> bool:
    if not (AUDIO_MANIFEST_PATH.is_file() and pcm.alt_analog_dev is not None and mixer.indep_hp_enabled):
        return False
    if audio.active_profile != AUDIO_SPLIT_PROFILE_NAME:
        return False
    try:
        data = json.loads(AUDIO_MANIFEST_PATH.read_text(encoding="utf-8"))
        return all(Path(p).exists() for p in data.get("created_files", []))
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def install_wired_audio_split_fixer(dry_run: bool = False, force: bool = False) -> bool:
    """Auto-detect dual-DAC HDA codec and split wired headphones & speakers into separate Sinks."""
    print("\n==> Configuring Wired Audio Split (Speakers + Wired Headphones)")
    session = _resolve_user_session()
    codec = _discover_hda_codec()
    if codec is None:
        print("    [*] No analog HDA codec with both Speaker and Headphone pins found; skipping audio split.")
        return True

    pcm = _parse_pcm_devices(codec.card_idx)
    mixer = _inspect_amixer(codec.card_idx)
    audio = _detect_audio_server(codec.card_idx, session)
    supported = pcm.alt_analog_dev is not None or len(codec.all_dac_nodes) >= 2

    if not supported:
        print(f"    [*] Codec '{codec.codec_name}' shares a single analog DAC; hardware split unsupported (skipping).")
        return True

    if not force and _is_audio_split_already_active(pcm, mixer, audio):
        print(f"    [✓] Wired audio split is already active on {codec.codec_name} ({audio.card_name}).")
        return True

    if dry_run:
        print(f"    [dry-run] Would configure independent Speakers & Headphones split for {codec.codec_name} (card {codec.card_idx}).")
        return True

    try:
        pcm, mixer = _test_enable_indep_hp_live(codec, pcm, mixer, audio, session)
        files = _build_audio_split_files(codec, pcm, mixer, audio)
        created_paths: list[str] = []
        for path, content, mode in files:
            print(f"    [*] Writing {path}")
            _write_root_file(path, content, mode)
            created_paths.append(str(path))

        manifest = {"card_idx": codec.card_idx, "card_name": audio.card_name, "created_files": created_paths}
        _write_root_file(AUDIO_MANIFEST_PATH, json.dumps(manifest, indent=2) + "\n", "0644")

        run_privileged(["udevadm", "control", "--reload-rules"], check=True)
        run_privileged(["udevadm", "trigger", "--subsystem-match=sound", "--action=change"], check=True)
        time.sleep(0.5)

        if audio.server_kind == "pipewire" and audio.user_services_available:
            _run_as_user(["systemctl", "--user", "restart", "wireplumber.service"], session, check=False)
            time.sleep(1.2)
        elif shutil.which("pulseaudio"):
            _run_as_user(["pulseaudio", "-k"], session, check=False)
            time.sleep(1.5)

        audio = _detect_audio_server(codec.card_idx, session)
        if audio.card_name:
            _run_as_user(["pactl", "set-card-profile", audio.card_name, AUDIO_SPLIT_PROFILE_NAME], session, check=False)
            time.sleep(0.5)

        run_privileged(["alsactl", "store"])
        print(f"    [✓] Wired audio split active on {codec.codec_name}: Speakers and Wired Headphones are now separate Sinks.")
        return True
    except Exception as exc:
        print(f"    [!] Wired audio split warning: {exc}")
        return False


def uninstall_wired_audio_split_fixer(dry_run: bool = False) -> None:
    """Remove wired audio split configuration and restore default stereo profile."""
    print("\n==> Reverting Wired Audio Split")
    session = _resolve_user_session()
    paths_to_remove: list[Path] = []
    card_idx = 0
    card_name = ""

    if AUDIO_MANIFEST_PATH.is_file():
        try:
            data = json.loads(AUDIO_MANIFEST_PATH.read_text(encoding="utf-8"))
            paths_to_remove = [Path(p) for p in data.get("created_files", [])]
            card_idx = int(data.get("card_idx", 0))
            card_name = data.get("card_name", "")
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    if not paths_to_remove:
        codec = _discover_hda_codec()
        if not codec:
            print("    [*] No wired audio split manifest or HDA codec found.")
            return
        slug = codec.slug
        card_idx = codec.card_idx
        paths_to_remove = [
            FIRMWARE_PATCH_PATH,
            MODPROBE_CONF_PATH,
            Path(f"/usr/local/sbin/{slug}-indep-hp"),
            Path(f"/etc/udev/rules.d/91-{slug}-split.rules"),
            Path(f"/usr/share/alsa-card-profile/mixer/paths/{slug}-split-speaker.conf"),
            Path(f"/usr/share/alsa-card-profile/mixer/paths/{slug}-split-headphones.conf"),
            Path(f"/usr/share/alsa-card-profile/mixer/profile-sets/{slug}-split.conf"),
        ]

    if dry_run:
        for p in paths_to_remove:
            if p.exists():
                print(f"    [dry-run] Would remove {p}")
        return

    for path in paths_to_remove:
        if path.exists():
            run_privileged(["rm", "-f", str(path)])
            print(f"    [✓] Removed {path}")

    if AUDIO_MANIFEST_PATH.exists():
        run_privileged(["rm", "-f", str(AUDIO_MANIFEST_PATH)])
        run_privileged(["rmdir", "--ignore-fail-on-non-empty", str(AUDIO_MANIFEST_PATH.parent)])

    run_privileged(["udevadm", "control", "--reload-rules"])
    run_privileged(["udevadm", "trigger", "--subsystem-match=sound", "--action=change"])
    time.sleep(0.5)

    audio = _detect_audio_server(card_idx, session)
    if audio.server_kind == "pipewire" and audio.user_services_available:
        _run_as_user(["systemctl", "--user", "restart", "wireplumber.service"], session, check=False)
        time.sleep(1.0)
    target_card = card_name or audio.card_name
    if target_card:
        _run_as_user(["pactl", "set-card-profile", target_card, "off"], session, check=False)
        time.sleep(0.2)
        run_privileged(["amixer", "-c", str(card_idx), "-q", "cset", "name=Independent HP", "0"])
        _run_as_user(["pactl", "set-card-profile", target_card, "output:analog-stereo+input:analog-stereo"], session, check=False)
    run_privileged(["alsactl", "store"])
    print("    [✓] Reverted wired audio split.")


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

def install_all(args: argparse.Namespace) -> int:
    selected_all = args.only or list(ALL_COMPONENTS)
    selected_apps = [c for c in selected_all if c in APPS]
    run_gestures = ("gestures" in selected_all) and not args.skip_gestures
    run_audio_split = ("wired-audio-split" in selected_all) and not args.skip_audio_split
    run_fnlock_remap = ("fnlock-remap" in selected_all) and not args.skip_fnlock_remap

    print(f"[*] Unified Installer & Auto-Fixer from: {SCRIPT_DIR}")
    print(f"[*] Target bin directory    : {args.bin_dir}")
    print(f"[*] Target desktop entries  : {args.apps_dir}\n")

    if selected_apps and not args.skip_deps:
        ensure_system_dependencies(selected_apps, dry_run=args.dry_run)
        ensure_dependencies(selected_apps, dry_run=args.dry_run)

    qml_changed = False
    plasmashell_restarted = False
    for app_name in selected_apps:
        meta = APPS[app_name]
        print(f"\n==> Installing {app_name}: {meta['description']}")

        src_bin = os.path.join(SCRIPT_DIR, meta["binary_rel"])
        if not os.path.isfile(src_bin):
            print(f"    [!] Missing source file: {src_bin}", file=sys.stderr)
            return 1

        dest_bin = install_binary(app_name, src_bin, args.bin_dir, dry_run=args.dry_run)

        if meta.get("icon_rel"):
            src_icon = os.path.join(SCRIPT_DIR, meta["icon_rel"])
            if os.path.isfile(src_icon):
                install_icon(src_icon, DEFAULT_ICONS_DIR, dry_run=args.dry_run)

        if meta.get("desktop_rel"):
            src_desktop = os.path.join(SCRIPT_DIR, meta["desktop_rel"])
            if os.path.isfile(src_desktop):
                install_desktop_entry(src_desktop, args.apps_dir, dest_bin, dry_run=args.dry_run)
                if meta.get("autostart"):
                    install_desktop_entry(src_desktop, DEFAULT_AUTOSTART_DIR, dest_bin, dry_run=args.dry_run)

        if meta.get("panel_qml_rel") and not args.skip_qml:
            src_qml = os.path.join(SCRIPT_DIR, meta["panel_qml_rel"])
            if os.path.isfile(src_qml):
                qml_changed |= install_shell_file(
                    src_qml, os.path.join("contents", "views", "Panel.qml"), "Panel.qml", dry_run=args.dry_run
                )

        if meta.get("compact_applet_qml_rel") and not args.skip_qml:
            src_compact_qml = os.path.join(SCRIPT_DIR, meta["compact_applet_qml_rel"])
            if os.path.isfile(src_compact_qml):
                qml_changed |= install_compact_applet_qml(src_compact_qml, dry_run=args.dry_run)

        if meta.get("apply_dock") and not args.skip_dock_apply:
            if apply_dock_customization(dest_bin, dry_run=args.dry_run):
                plasmashell_restarted = True

        if args.global_link:
            link_globally(app_name, dest_bin, dry_run=args.dry_run)

        if meta.get("enable_avahi"):
            ensure_avahi_dns_sd(dry_run=args.dry_run)

        if meta.get("sync_config_flag"):
            if meta.get("start_tray"):
                stop_tray_service(app_name, dry_run=args.dry_run)
            sync_app_config(app_name, dest_bin, meta["sync_config_flag"], dry_run=args.dry_run)

        if meta.get("pin_tray_id"):
            pin_plasma_tray_item(meta["pin_tray_id"], dry_run=args.dry_run)

        if meta.get("start_tray"):
            start_tray_service(app_name, dest_bin, dry_run=args.dry_run)

    if selected_apps:
        refresh_desktop_cache(args.apps_dir, dry_run=args.dry_run)
        if qml_changed and not plasmashell_restarted:
            restart_plasmashell_if_running(dry_run=args.dry_run)

    if run_gestures:
        install_gestures_fixer(dry_run=args.dry_run, rebuild=args.rebuild_gestures)

    if run_audio_split:
        install_wired_audio_split_fixer(dry_run=args.dry_run, force=args.force_audio_split)

    if run_fnlock_remap:
        install_fnlock_remap_fixer(dry_run=args.dry_run)

    path_entries = [os.path.normpath(p) for p in os.environ.get("PATH", "").split(":") if p]
    if selected_apps and os.path.normpath(args.bin_dir) not in path_entries:
        print(
            f"\n[!] Note: '{args.bin_dir}' is not currently in your PATH.\n"
            f"    Add this to ~/.bashrc or ~/.zshrc:\n"
            f"      export PATH=\"{args.bin_dir}:$PATH\""
        )

    print("\n[✓] All selected installations and auto-fixes complete!")
    installed_summary = (
        selected_apps
        + (["gestures"] if run_gestures else [])
        + (["wired-audio-split"] if run_audio_split else [])
        + (["fnlock-remap"] if run_fnlock_remap else [])
    )
    for item in installed_summary:
        print(f"    - {item}")
    return 0


def uninstall_all(args: argparse.Namespace) -> int:
    selected_all = args.only or list(ALL_COMPONENTS)
    selected_apps = [c for c in selected_all if c in APPS]
    print(f"[*] Uninstalling: {', '.join(selected_all)}")

    qml_changed = False
    for app_name in selected_apps:
        meta = APPS[app_name]
        if meta.get("start_tray"):
            stop_tray_service(app_name, dry_run=args.dry_run)

        bin_path = os.path.join(args.bin_dir, app_name)
        if os.path.lexists(bin_path):
            if args.dry_run:
                print(f"    [dry-run] Would remove: {bin_path}")
            else:
                remove_existing_path(bin_path)
                print(f"    [✓] Removed: {bin_path}")

        if meta.get("desktop_rel"):
            desktop_name = os.path.basename(meta["desktop_rel"])
            for target_dir in ([args.apps_dir, DEFAULT_AUTOSTART_DIR] if meta.get("autostart") else [args.apps_dir]):
                desktop_path = os.path.join(target_dir, desktop_name)
                if os.path.lexists(desktop_path):
                    if args.dry_run:
                        print(f"    [dry-run] Would remove: {desktop_path}")
                    else:
                        remove_existing_path(desktop_path)
                        print(f"    [✓] Removed: {desktop_path}")

        if meta.get("icon_rel"):
            icon_path = os.path.join(DEFAULT_ICONS_DIR, os.path.basename(meta["icon_rel"]))
            if os.path.lexists(icon_path):
                if args.dry_run:
                    print(f"    [dry-run] Would remove: {icon_path}")
                else:
                    remove_existing_path(icon_path)
                    print(f"    [✓] Removed: {icon_path}")

        if meta.get("compact_applet_qml_rel") and not args.skip_qml:
            qml_changed |= uninstall_compact_applet_qml(dry_run=args.dry_run)

        global_path = os.path.join("/usr/local/bin", app_name)
        if args.global_link and os.path.lexists(global_path):
            if args.dry_run:
                print(f"    [dry-run] Would remove global symlink: {global_path}")
            else:
                run_privileged(["rm", "-f", global_path])
                print(f"    [✓] Removed global symlink: {global_path}")

    if selected_apps:
        refresh_desktop_cache(args.apps_dir, dry_run=args.dry_run)
        if qml_changed:
            restart_plasmashell_if_running(dry_run=args.dry_run)

    if "gestures" in selected_all and not args.skip_gestures:
        uninstall_gestures_fixer(dry_run=args.dry_run)

    if "wired-audio-split" in selected_all and not args.skip_audio_split:
        uninstall_wired_audio_split_fixer(dry_run=args.dry_run)

    if "fnlock-remap" in selected_all and not args.skip_fnlock_remap:
        uninstall_fnlock_remap_fixer(dry_run=args.dry_run)

    print("[✓] Uninstall finished.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "All-in-one self-contained installer & auto-fixer for desktop utilities, "
            "touchpad/mouse gestures, and wired headphone/speaker audio splitting."
        )
    )
    parser.add_argument(
        "--only",
        nargs="+",
        choices=list(ALL_COMPONENTS),
        help="Install or uninstall only specific components",
    )
    parser.add_argument(
        "--bin-dir",
        default=DEFAULT_BIN_DIR,
        help=f"Directory to install executables (default: {DEFAULT_BIN_DIR})",
    )
    parser.add_argument(
        "--apps-dir",
        default=DEFAULT_APPS_DIR,
        help=f"Directory to install .desktop launchers (default: {DEFAULT_APPS_DIR})",
    )
    parser.add_argument(
        "--global",
        dest="global_link",
        action="store_true",
        help="Also create symlinks in /usr/local/bin (requires sudo)",
    )
    parser.add_argument("--skip-deps", action="store_true", help="Skip Python/system dependency checks for apps")
    parser.add_argument("--skip-qml", action="store_true", help="Skip KDE Plasma shell QML overrides for customize-dock")
    parser.add_argument("--skip-dock-apply", action="store_true", help="Skip applying customize-dock styling")
    parser.add_argument("--skip-gestures", action="store_true", help="Skip touchpad & mouse gesture setup")
    parser.add_argument("--skip-audio-split", action="store_true", help="Skip wired headphone/speaker audio split setup")
    parser.add_argument("--skip-fnlock-remap", action="store_true", help="Skip Fn-Lock remapper & keyboard input safeguard setup")
    parser.add_argument("--rebuild-gestures", action="store_true", help="Force rebuilding InputActions/kwin even if loaded")
    parser.add_argument("--force-audio-split", action="store_true", help="Force re-applying wired audio split even if active")
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without modifying any files")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed utilities and revert system fixers")
    args = parser.parse_args()

    if args.uninstall:
        return uninstall_all(args)
    return install_all(args)


if __name__ == "__main__":
    raise SystemExit(main())
