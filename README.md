# Desktop Utilities & Linux System Auto-Fixers (`cuslog`)

Self-contained collection of KDE Plasma 6 desktop utilities, Wayland/audio/keyboard system auto-fixers, and diagnostics inside `MAIN/` and the repo root.

## Desktop Apps (`MAIN/`)
- **`lockscreen-config`** (`MAIN/lockscreen-config/`): KDE Plasma 6 Breeze lock screen, logout screen, and SDDM login customizer (`PyQt6`).
- **`customize-dock`** (`MAIN/customize-dock/`): KDE Plasma 6 bottom dock & top bar customizer (`PyQt6` GUI + CLI), `Panel.qml` shell view override for independent top-bar styling, and `CompactApplet.qml` override to triple-click the Application Launcher to toggle the bottom dock between **Dodge Windows** and **Auto Hide**.
- **`ram-cleaner`** (`MAIN/ram-cleaner/`): Memory & idle-process cleaner CLI (`psutil`).
- **`uxplay-tray`** (`MAIN/uxplay-tray/`): Installs `uxplay`, `avahi-daemon`, and GStreamer plugins, auto-fixes `No DNS-SD Server found` (`avahi-daemon`), and pins a top-bar AirPlay toggle button.
- **`vnc-tray`** (`MAIN/vnc-tray/`): Installs `krfb`, `tigervnc-viewer`, `avahi-daemon`, `libkf6config-bin`, and `libkscreen-bin`, pre-syncs KDE `krfbrc` remote-control config, and pins a top-bar **VNC 2nd Display** button for iPhone screen sharing/control.

## Embedded System Fixers (`MAIN/installer.py`)
- **`gestures`** (`InputActions / kwin_gestures`): Builds/configures KWin Wayland touchpad & mouse gestures:
  - 2-finger left/right touchpad swipe → `Alt+Tab` app switcher
  - 3-finger touchpad swipe → Move focused window
  - Hold Left + Right mouse buttons + move → Activate & move window under pointer
  - Hold Back + Forward mouse side buttons → `Alt+Tab` switch (single clicks stay Back/Forward; `on: end_cancel` prevents stuck `LeftAlt`)
- **`wired-audio-split`** (`HDA Dual-DAC indep_hp`): Configures ALSA/PipeWire/PulseAudio split profiles and udev rules so Speakers and Wired Headphones appear as independent output sinks.
- **`fnlock-remap`** (`evdev + uinput` daemon + safeguards):
  - **Double-tap Right Ctrl**: Toggles Fn-Lock mode (`F1` = Mute, `F2` = Vol-, `F3` = Vol+, `F4` = normal).
  - **Click Left Ctrl + Left Alt** *(without other keys)*: Master bypass toggle that ungrabs physical keyboards, removes the virtual keyboard device, and unloads `kwin_gestures` (click again to re-enable all).
  - Includes cached device scanning (prevents periodic scan stalls/key auto-repeat glitches), raw `EV_KEY value==2` repeat filtering, `SYN_DROPPED` key resync via `EVIOCGKEY`, `/dev/uinput` udev rules (`99-fnlock-uinput.rules`) + `uinput` module autoload, and a stuck-key hardware diagnostic check.

## Standalone Diagnostics
- **`scan_display.py`**: Real-time diagnostic scanner for GPU health, built-in eDP display path, and motherboard clues.

## Install & Usage
Install all apps and system auto-fixers:
```bash
python3 MAIN/installer.py
```

### Useful Options
- Preview without modifying files:
  ```bash
  python3 MAIN/installer.py --dry-run
  ```
- Also symlink app binaries into `/usr/local/bin`:
  ```bash
  python3 MAIN/installer.py --global
  ```
- Install only specific apps or system fixers:
  ```bash
  python3 MAIN/installer.py --only customize-dock gestures fnlock-remap
  ```
- Skip specific system fixers:
  ```bash
  python3 MAIN/installer.py --skip-gestures --skip-audio-split --skip-fnlock-remap
  ```
- Force rebuild/re-apply fixers:
  ```bash
  python3 MAIN/installer.py --rebuild-gestures --force-audio-split
  ```
- Uninstall apps and revert system fixers:
  ```bash
  python3 MAIN/installer.py --uninstall
  ```

---

## About
Made by **Aayan Singh**, a highschool student.
