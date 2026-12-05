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
"""

from __future__ import annotations

import argparse
import dataclasses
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
        - on: end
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

SYSTEM_FIXERS = ("gestures", "wired-audio-split")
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
    missing_pkgs = [pkg for pkg in INPUTACTIONS_PACKAGES if not is_deb_package_installed(pkg)]
    need_group = not _user_in_input_group()
    need_build = rebuild or not was_loaded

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

    path_entries = [os.path.normpath(p) for p in os.environ.get("PATH", "").split(":") if p]
    if selected_apps and os.path.normpath(args.bin_dir) not in path_entries:
        print(
            f"\n[!] Note: '{args.bin_dir}' is not currently in your PATH.\n"
            f"    Add this to ~/.bashrc or ~/.zshrc:\n"
            f"      export PATH=\"{args.bin_dir}:$PATH\""
        )

    print("\n[✓] All selected installations and auto-fixes complete!")
    for item in selected_apps + (["gestures"] if run_gestures else []) + (["wired-audio-split"] if run_audio_split else []):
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
