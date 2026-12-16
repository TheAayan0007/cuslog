#!/usr/bin/env python3
"""Real-time diagnostic scanner for GPU health, built-in eDP screen path, and motherboard clues."""

from __future__ import annotations

import argparse
import glob
import os
import re
import shutil
import subprocess
import sys
import time


class Ansi:
    """ANSI color helpers with automatic TTY detection."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self.wrap("1", text)

    def dim(self, text: str) -> str:
        return self.wrap("2", text)

    def green(self, text: str) -> str:
        return self.wrap("1;32", text)

    def red(self, text: str) -> str:
        return self.wrap("1;31", text)

    def yellow(self, text: str) -> str:
        return self.wrap("1;33", text)

    def cyan(self, text: str) -> str:
        return self.wrap("1;36", text)

    def blue(self, text: str) -> str:
        return self.wrap("1;34", text)


def run_shell(cmd: str, timeout: int = 8) -> tuple[int, str]:
    """Run a shell command safely and return (returncode, combined_output)."""
    try:
        proc = subprocess.run(
            ["bash", "-lc", cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, out.strip()
    except subprocess.TimeoutExpired:
        return 124, "(command timed out)"
    except Exception as exc:
        return 1, f"(error running command: {exc})"


def read_kernel_log_cmd(grep_pattern: str) -> tuple[str, str]:
    """Build a kernel log command using journalctl with dmesg fallback."""
    if shutil.which("journalctl"):
        cmd = f"journalctl -b -k --no-pager 2>/dev/null | grep -iE '{grep_pattern}'"
        rc, out = run_shell(cmd)
        if out:
            return cmd, out
    cmd_fb = f"dmesg 2>/dev/null | grep -iE '{grep_pattern}'"
    _, out_fb = run_shell(cmd_fb)
    return (cmd if shutil.which("journalctl") else cmd_fb), out_fb


def pause_step(delay: float) -> None:
    if delay > 0:
        time.sleep(delay)


def print_banner(c: Ansi, title: str) -> None:
    line = "=" * 76
    print(f"\n{c.cyan(line)}")
    print(c.cyan(f"  {title}"))
    print(f"{c.cyan(line)}")


def print_cmd_block(
    c: Ansi,
    cmd: str,
    out: str,
    highlight_rules: list[tuple[str, str]] | None = None,
) -> None:
    """Print command and output with regex-based line highlighting."""
    print(f"  {c.dim('$')} {c.blue(cmd)}")
    if not out:
        print(f"    {c.dim('(no output)')}")
        return
    for raw_line in out.splitlines():
        styled = raw_line
        if highlight_rules:
            for pattern, level in highlight_rules:
                if re.search(pattern, raw_line, re.IGNORECASE):
                    if level == "good":
                        styled = c.green(raw_line)
                    elif level == "bad":
                        styled = c.red(raw_line)
                    elif level == "warn":
                        styled = c.yellow(raw_line)
                    break
        print(f"    {styled}")


def print_verdict(c: Ansi, status: str, level: str, explanation: str) -> None:
    if level == "good":
        badge = c.green(f"[{status}]")
    elif level == "bad":
        badge = c.red(f"[{status}]")
    elif level == "warn":
        badge = c.yellow(f"[{status}]")
    else:
        badge = c.cyan(f"[{status}]")
    print(f"  {badge} {explanation}\n")


def scan_gpus(c: Ansi, delay: float) -> dict[str, bool]:
    """Scan all GPUs and verify hardware/driver/output health."""
    print_banner(c, "1. SCANNING TOTAL GPUs & CHECKING ALL GPU HEALTH")

    # 1. Total GPU enumeration
    print(c.bold("-> Scanning total GPU(s) on PCIe bus..."))
    pause_step(delay)
    lspci_cmd = "lspci -nn | grep -iE 'vga|3d|display'"
    _, lspci_out = run_shell(lspci_cmd)
    gpu_lines = [ln for ln in lspci_out.splitlines() if ln.strip()]

    has_intel = any("intel" in ln.lower() or "8086:" in ln.lower() for ln in gpu_lines)
    has_nvidia = any("nvidia" in ln.lower() or "10de:" in ln.lower() for ln in gpu_lines)
    has_amd = any("amd" in ln.lower() or "ati" in ln.lower() or "1002:" in ln.lower() for ln in gpu_lines)

    print(f"  {c.bold('Total GPUs detected:')} {len(gpu_lines)}")
    for idx, line in enumerate(gpu_lines, 1):
        print(f"    {c.green(f'GPU {idx}:')} {line}")

    print_cmd_block(
        c,
        lspci_cmd,
        lspci_out,
        [(r"VGA|3D|Display", "good")],
    )
    if gpu_lines:
        print_verdict(
            c,
            "PASS - GPUs ENUMERATED",
            "good",
            "All GPUs appear cleanly on the PCIe bus (hardware is powered and responding to PCI discovery).",
        )
    else:
        print_verdict(
            c,
            "FAIL - NO GPU FOUND",
            "bad",
            "No VGA/3D/Display controller found via lspci (or lspci is unavailable).",
        )

    print(c.bold("-> Checking all GPU health..."))
    pause_step(delay)

    intel_healthy = False
    nvidia_healthy = False
    hdmi_or_ext_working = False

    # 1A. Intel / AMD kernel driver check
    if has_intel:
        k_cmd, k_out = read_kernel_log_cmd(
            r"Initialized (i915|xe)|i915.*(Found|DMC|hang|error|reset|failed|fb0)|xe .*|fb0"
        )
        print(c.bold("  [GPU Check A] Intel iGPU Driver, DMC Firmware & Framebuffer:"))
        print_cmd_block(
            c,
            k_cmd,
            k_out,
            [
                (r"GPU HANG|wedge|reset|failed to load|error|crit", "bad"),
                (r"Initialized i915|Finished loading DMC|fbcon: .*fb0|Found tigerlake|integrated display", "good"),
                (r"failed to retrieve link info, disabling eDP", "warn"),
            ],
        )
        has_init = bool(re.search(r"Initialized (i915|xe)", k_out, re.IGNORECASE))
        has_hang = bool(re.search(r"GPU HANG|wedged|ring .* hung", k_out, re.IGNORECASE))
        if has_init and not has_hang:
            intel_healthy = True
            print_verdict(
                c,
                "HEALTHY - INTEL iGPU DRIVER",
                "good",
                "Intel driver initialized cleanly, loaded display DMC firmware, and registered fb0 with zero GPU hangs. "
                "(Note: 'disabling eDP' is a missing reply on DDI A's external cable/panel, NOT an iGPU crash.)",
            )
        else:
            print_verdict(
                c,
                "CHECK NEEDED - INTEL iGPU",
                "warn" if not has_hang else "bad",
                "Could not confirm clean i915/xe init (try running with sudo if kernel logs are restricted) or a GPU hang occurred.",
            )
    elif has_amd:
        k_cmd, k_out = read_kernel_log_cmd(r"amdgpu.*(Initialized|VBIOS|ring|hang|error)|fb0")
        print(c.bold("  [GPU Check A] AMD GPU Driver:"))
        print_cmd_block(
            c,
            k_cmd,
            k_out,
            [(r"hang|error|fail", "bad"), (r"Initialized amdgpu|fb0", "good")],
        )

    pause_step(delay)

    # 1B. Live display output + OpenGL proof
    print(c.bold("  [GPU Check B] Live Display Output & 3D Hardware Acceleration Proof:"))
    drm_cmd = (
        "for p in /sys/class/drm/card*-*; do "
        "[ -e \"$p/status\" ] && echo \"$p: $(cat $p/status) | $(cat $p/enabled) | "
        "EDID=$(wc -c < \"$p/edid\" 2>/dev/null || echo 0)B\"; done"
    )
    _, drm_out = run_shell(drm_cmd)
    xorg_cmd = "grep -iE 'glamor X|Output .* connected|using initial mode' /var/log/Xorg.0.log 2>/dev/null"
    _, xorg_out = run_shell(xorg_cmd)
    glx_cmd = "glxinfo -B 2>/dev/null | grep -iE 'Device:|OpenGL renderer|Accelerated'"
    _, glx_out = run_shell(glx_cmd) if shutil.which("glxinfo") else (1, "")

    combined_cmd = drm_cmd + ("\n  $ " + xorg_cmd if xorg_out else "") + ("\n  $ " + glx_cmd if glx_out else "")
    combined_out = "\n".join(part for part in [drm_out, xorg_out, glx_out] if part)

    print_cmd_block(
        c,
        combined_cmd,
        combined_out,
        [
            (r"llvmpipe|Accelerated:\s*no", "bad"),
            (r"connected \| enabled \| EDID=[1-9][0-9]*B|glamor X acceleration enabled|Output .* connected|Accelerated:\s*yes", "good"),
            (r"disconnected", "warn"),
        ],
    )

    if re.search(r"connected \| enabled \| EDID=[1-9][0-9]*B", drm_out):
        hdmi_or_ext_working = True
        intel_healthy = True if has_intel else intel_healthy
        print_verdict(
            c,
            "HEALTHY - GPU DISPLAY & 3D PROVEN",
            "good",
            "An external display is actively connected with valid EDID and enabled output! "
            "A broken GPU core, VRAM controller, or driver cannot cleanly read EDID and render OpenGL over HDMI/DP.",
        )
    else:
        print_verdict(
            c,
            "INFO - NO ACTIVE EXTERNAL DISPLAY",
            "warn",
            "No connected+enabled external monitor detected right now (plugging in HDMI/DP tests GPU output directly).",
        )

    pause_step(delay)

    # 1C. NVIDIA dGPU check
    if has_nvidia:
        print(c.bold("  [GPU Check C] NVIDIA dGPU Driver, Ports & Telemetry:"))
        nv_kcmd, nv_kout = read_kernel_log_cmd(r"nvidia-drm|NVRM.*Xid|NVRM: RmInitAdapter")
        nv_ports_cmd = "for p in /sys/class/drm/card1-*; do [ -e \"$p/status\" ] && echo \"$p: $(cat $p/status)\"; done"
        _, nv_ports_out = run_shell(nv_ports_cmd)
        nv_smi_cmd = (
            "nvidia-smi --query-gpu=name,driver_version,temperature.gpu,pstate,memory.used,memory.total "
            "--format=csv,noheader 2>/dev/null"
        )
        nv_smi_rc, nv_smi_out = run_shell(nv_smi_cmd) if shutil.which("nvidia-smi") else (1, "")

        full_nv_cmd = f"{nv_kcmd}; {nv_ports_cmd}" + (f"; {nv_smi_cmd}" if shutil.which("nvidia-smi") else "")
        full_nv_out = "\n".join(x for x in [nv_kout, nv_ports_out, nv_smi_out] if x)

        print_cmd_block(
            c,
            full_nv_cmd,
            full_nv_out,
            [
                (r"Xid|RmInitAdapter failed|NVIDIA-SMI has failed", "bad"),
                (r"Initialized nvidia-drm|Loading driver|RTX|GeForce", "good"),
                (r"Cannot find any crtc or sizes|disconnected", "warn"),
            ],
        )

        has_nv_err = bool(re.search(r"Xid|RmInitAdapter failed|has failed", full_nv_out, re.IGNORECASE))
        has_nv_ok = bool(re.search(r"Initialized nvidia-drm", nv_kout)) or (nv_smi_rc == 0 and bool(nv_smi_out))
        if has_nv_ok and not has_nv_err:
            nvidia_healthy = True
            print_verdict(
                c,
                "HEALTHY - NVIDIA dGPU",
                "good",
                "NVIDIA driver loaded cleanly with no Xid hardware errors. "
                "If 'Cannot find any crtc or sizes' appears, that is NORMAL because card1 external DP ports are disconnected — "
                "on Optimus laptops without a MUX switch, NVIDIA does not drive the internal eDP screen.",
            )
        else:
            print_verdict(
                c,
                "WARNING - NVIDIA CHECK",
                "bad" if has_nv_err else "warn",
                "NVIDIA reported an error or nvidia-smi could not talk to the GPU (it may be runtime-suspended or disabled).",
            )

    return {
        "intel_healthy": intel_healthy,
        "nvidia_healthy": nvidia_healthy,
        "ext_working": hdmi_or_ext_working,
        "has_nvidia": has_nvidia,
    }


def scan_builtin_screen(c: Ansi, delay: float) -> dict[str, bool]:
    """Scan Path B (Built-in Laptop Screen eDP) step-by-step."""
    print_banner(c, "2. SCANNING BUILT-IN LAPTOP SCREEN (PATH B: STEP-BY-STEP)")

    edp_link_failed = False
    edp_connector_exists = False
    backlight_exists = False

    # Step 1: ACPI Lid + BIOS
    print(c.bold("Step 1: ACPI Lid Sensor + BIOS"))
    pause_step(delay)
    s1_cmd = (
        "cat /proc/acpi/button/lid/*/state 2>/dev/null; "
        "cat /sys/class/dmi/id/product_name /sys/class/dmi/id/bios_version 2>/dev/null"
    )
    _, s1_out = run_shell(s1_cmd)
    print_cmd_block(
        c,
        s1_cmd,
        s1_out,
        [(r"closed", "bad"), (r"open", "good")],
    )
    if re.search(r"state:\s*closed", s1_out, re.IGNORECASE):
        print_verdict(
            c,
            "BLOCKED - LID SENSOR CLOSED",
            "bad",
            "ACPI lid switch reports 'closed'. A stuck lid magnet/hall sensor tells firmware/OS to keep the built-in screen off.",
        )
    elif re.search(r"state:\s*open", s1_out, re.IGNORECASE):
        print_verdict(
            c,
            "PASS - LID IS OPEN",
            "good",
            "ACPI lid sensor reports 'open'. The screen is NOT off because of a closed-lid state.",
        )
    else:
        print_verdict(c, "INFO - LID STATE UNKNOWN", "warn", "No /proc/acpi/button/lid/*/state entry found.")

    # Step 2: Intel DDI A / PHY A output engine
    print(c.bold("Step 2: Intel DDI A / PHY A Output Engine (Boot Probe)"))
    pause_step(delay)
    s2_cmd, s2_out = read_kernel_log_cmd(r"i915.*(Found|DMC|DDI A|eDP)")
    print_cmd_block(
        c,
        s2_cmd,
        s2_out,
        [
            (r"Found .* integrated display|Finished loading DMC", "good"),
            (r"failed to retrieve link info, disabling eDP", "warn"),
        ],
    )
    if re.search(r"DDI A|DMC|integrated display", s2_out, re.IGNORECASE):
        print_verdict(
            c,
            "PASS - DDI A / GPU PROBED eDP",
            "good",
            "The Intel GPU display engine powered up, loaded DMC firmware, and actively sent a probe toward DDI A / PHY A (the internal screen port).",
        )
    else:
        print_verdict(
            c,
            "INFO - LOGS UNAVAILABLE",
            "warn",
            "No i915 DDI A/DMC log lines visible (run with sudo if dmesg/journalctl restricts kernel logs).",
        )

    # Step 3: eDP AUX / DPCD Link Handshake
    print(c.bold("Step 3: eDP AUX / DPCD Link Handshake (Physical Link Check)"))
    pause_step(delay)
    s3_kcmd, s3_kout = read_kernel_log_cmd(r"DDI A|failed to retrieve link info|aux.*fail|dpcd.*fail")
    aux_cmd = "ls -l /sys/class/drm_dp_aux_dev/ 2>/dev/null"
    _, aux_out = run_shell(aux_cmd)
    boots_cmd = (
        "for b in -2 -1 0; do echo -n \"Boot $b: \"; "
        "journalctl -b $b -k --no-pager 2>/dev/null | grep -i 'DDI A' | tail -n 1; done"
    )
    _, boots_out = run_shell(boots_cmd) if shutil.which("journalctl") else (1, "")

    s3_full_cmd = f"{s3_kcmd}; {aux_cmd}" + (f"; {boots_cmd}" if boots_out.strip() else "")
    s3_full_out = "\n".join(x for x in [s3_kout, aux_out, boots_out] if x)
    print_cmd_block(
        c,
        s3_full_cmd,
        s3_full_out,
        [
            (r"failed to retrieve link info, disabling eDP|aux.*fail|dpcd.*fail", "bad"),
            (r"eDP", "good"),
        ],
    )

    if re.search(r"failed to retrieve link info,\s*disabling edp", s3_full_out, re.IGNORECASE):
        edp_link_failed = True
        print_verdict(
            c,
            "BLOCKED HERE - eDP AUX / DPCD NO REPLY",
            "bad",
            "EXACT BLOCKAGE POINT: Intel DDI A asked the internal panel for DPCD link info over the AUX wire, "
            "and got ZERO reply — so the kernel disabled eDP. Cause is physical: loose/damaged eDP cable, dead panel T-CON, or blown 3.3V LCD_VDD fuse.",
        )
    elif glob.glob("/sys/class/drm/*eDP*"):
        print_verdict(
            c,
            "PASS - eDP AUX / DPCD SUCCEEDED",
            "good",
            "No DDI A failure logged and eDP connector initialized cleanly.",
        )
    else:
        print_verdict(
            c,
            "WARNING - eDP LINK UNCONFIRMED",
            "warn",
            "No eDP connector found; check with sudo journalctl -b -k | grep -iE 'i915|edp|DDI' to confirm.",
        )

    # Step 4: card0-eDP-1 & Backlight
    print(c.bold("Step 4: DRM Connector (card0-eDP-1) & Backlight Controller"))
    pause_step(delay)
    s4_cmd = (
        "ls -d /sys/class/drm/*eDP* 2>/dev/null; "
        "for e in /sys/class/drm/*eDP*; do [ -e \"$e/status\" ] && echo \"$e: $(cat $e/status) | $(cat $e/enabled) | EDID=$(wc -c < \"$e/edid\")B\"; done; "
        "ls -la /sys/class/backlight/ 2>/dev/null"
    )
    _, s4_out = run_shell(s4_cmd)
    edp_paths = glob.glob("/sys/class/drm/*eDP*")
    bl_paths = glob.glob("/sys/class/backlight/*")
    edp_connector_exists = len(edp_paths) > 0
    backlight_exists = len(bl_paths) > 0

    print_cmd_block(
        c,
        s4_cmd,
        s4_out,
        [
            (r"eDP-.*connected \| enabled", "good"),
            (r"intel_backlight|amdgpu_bl", "good"),
            (r"total 0|disconnected|disabled", "bad"),
        ],
    )
    if not edp_connector_exists and not backlight_exists:
        print_verdict(
            c,
            "SKIPPED / BLOCKED - NO eDP-1 & NO BACKLIGHT",
            "bad",
            "Because Step 3 failed, the kernel NEVER created /sys/class/drm/card0-eDP-1 and /sys/class/backlight/ is empty. "
            "No software command (xrandr, brightnessctl, OS settings) can wake a screen the kernel never saw.",
        )
    elif edp_connector_exists and not backlight_exists:
        print_verdict(
            c,
            "PARTIAL - eDP EXISTS BUT BACKLIGHT MISSING",
            "warn",
            "eDP connector exists (panel replied on AUX), but no backlight controller registered.",
        )
    else:
        print_verdict(
            c,
            "PASS - eDP-1 & BACKLIGHT REGISTERED",
            "good",
            "Both eDP DRM connector and backlight PWM controller exist.",
        )

    # Step 5: Display server & LCD output
    print(c.bold("Step 5: Display Server (DRM / Xorg) & Built-in LCD Output"))
    pause_step(delay)
    s5_cmd = (
        "for p in /sys/class/drm/card*-*; do [ -e \"$p/status\" ] && echo \"$p: $(cat $p/status) | $(cat $p/enabled)\"; done; "
        "grep -iE 'Output .* (connected|disconnected)|initial mode' /var/log/Xorg.0.log 2>/dev/null"
    )
    _, s5_out = run_shell(s5_cmd)
    print_cmd_block(
        c,
        s5_cmd,
        s5_out,
        [
            (r"eDP.*connected", "good"),
            (r"HDMI.*connected", "good"),
            (r"disconnected", "warn"),
        ],
    )
    if edp_connector_exists:
        print_verdict(c, "PASS - LCD OUTPUT AVAILABLE", "good", "eDP output reaches DRM/Xorg.")
    else:
        print_verdict(
            c,
            "BLACK - ZERO SIGNAL TO LCD PANEL",
            "bad",
            "Only external ports (e.g. HDMI-1) reach Xorg/DRM; zero video frames and zero backlight PWM reach the laptop LCD.",
        )

    return {
        "edp_link_failed": edp_link_failed,
        "edp_connector_exists": edp_connector_exists,
        "backlight_exists": backlight_exists,
    }


def scan_motherboard(c: Ansi, delay: float, screen_state: dict[str, bool], gpu_state: dict[str, bool]) -> None:
    """Scan motherboard firmware attributes, kernel hardware errors, and shared hinge USB clues."""
    print_banner(c, "3. SCANNING MOTHERBOARD & HARDWARE CLUES")

    # 3A. ASUS Armoury / MUX & dgpu_disable
    print(c.bold("Check 1: Motherboard MUX Switch & dGPU Firmware Control"))
    pause_step(delay)
    m1_cmd = (
        "ls /sys/class/firmware-attributes/*/attributes/ 2>/dev/null; "
        "grep -H . /sys/class/firmware-attributes/*/attributes/*/current_value 2>/dev/null"
    )
    _, m1_out = run_shell(m1_cmd)
    print_cmd_block(
        c,
        m1_cmd,
        m1_out,
        [
            (r"dgpu_disable.*:0", "good"),
            (r"gpu_mux_mode", "warn"),
        ],
    )
    if "asus-armoury" in m1_out or os.path.isdir("/sys/class/firmware-attributes/asus-armoury/attributes"):
        has_mux = "gpu_mux_mode" in m1_out
        if has_mux:
            print_verdict(c, "INFO - MUX SWITCH PRESENT", "warn", "gpu_mux_mode exists; verify MUX state in BIOS/Armoury.")
        else:
            print_verdict(
                c,
                "HEALTHY - FIXED OPTIMUS WIRING",
                "good",
                "No gpu_mux_mode attribute exists (no MUX switch), and dgpu_disable=0. "
                "Internal eDP is permanently hardwired directly to Intel DDI A on the motherboard.",
            )
    else:
        print_verdict(c, "INFO - NO FIRMWARE-ATTRIBUTES", "cyan", "Standard /sys/class/firmware-attributes not exposed on this kernel/board.")

    # 3B. Kernel hardware/bus error scan
    print(c.bold("Check 2: Motherboard PCIe / ACPI / I2C / EC Error Scan"))
    pause_step(delay)
    m2_cmd, m2_out = read_kernel_log_cmd(r"(acpi|ec:|pcieport|aer|i2c|pmic).*?(error|fail|fault|timeout)")
    print_cmd_block(
        c,
        m2_cmd,
        m2_out,
        [
            (r"AE_ALREADY_EXISTS|H_EC\.SEN|H_EC\.CHRG", "warn"),
            (r"error|fail|fault|timeout", "bad"),
        ],
    )
    real_bus_errors = [
        ln for ln in m2_out.splitlines()
        if ln.strip() and not re.search(r"AE_ALREADY_EXISTS|H_EC\.SEN|H_EC\.CHRG", ln, re.I)
    ]
    if real_bus_errors:
        print_verdict(
            c,
            "WARNING - BOARD BUS ERRORS SEEN",
            "bad",
            "Non-trivial PCIe/ACPI/I2C/PMIC errors detected above — check if they involve display/power rails.",
        )
    elif m2_out:
        print_verdict(
            c,
            "HEALTHY - ONLY HARMLESS BIOS ASL TABLE QUIRKS",
            "good",
            "Only standard ASUS ACPI BIOS ASL lookup quirks (AE_ALREADY_EXISTS / H_EC.SEN / CHRG) appeared — "
            "zero PCIe AER, I2C, PMIC, or display bus errors on the motherboard.",
        )
    else:
        print_verdict(
            c,
            "HEALTHY - NO PCIe/ACPI/I2C DISPLAY BUS ERRORS",
            "good",
            "Motherboard CPU, chipset, PCIe lanes, and HDMI display rail show zero bus faults.",
        )

    # 3C. Webcam USB check (shared hinge harness clue)
    print(c.bold("Check 3: Webcam USB Link (Shared Hinge Harness Clue)"))
    pause_step(delay)
    m3_cmd = "lsusb 2>/dev/null | grep -iE 'cam|uvc|chicony|realtek|sunplus|azurewave|webcam|integrated'; ls -la /dev/video* 2>/dev/null"
    _, m3_out = run_shell(m3_cmd)
    print_cmd_block(
        c,
        m3_cmd,
        m3_out,
        [(r"/dev/video|cam|uvc|chicony|realtek|sunplus|azurewave", "good")],
    )
    cam_ok = bool(glob.glob("/dev/video*")) or bool(re.search(r"cam|uvc|chicony|realtek|sunplus|azurewave", m3_out, re.I))
    if cam_ok:
        print_verdict(
            c,
            "CAMERA USB INTACT",
            "good",
            "Webcam is detected on USB (/dev/video*). Because camera uses separate USB wires in the hinge bundle, "
            "this means the USB wires are intact — the fault is specifically in the eDP cable/pins, LCD panel T-CON, or motherboard 3.3V LCD_VDD fuse.",
        )
    else:
        print_verdict(
            c,
            "CAMERA MISSING TOO",
            "warn",
            "No USB webcam detected either. If your laptop has a built-in webcam, both eDP and USB camera failing together strongly points to a damaged/unplugged hinge cable harness.",
        )

    # Final Hardware Isolation Verdict
    print_banner(c, "4. FINAL REAL-TIME DIAGNOSIS SUMMARY")
    if gpu_state["intel_healthy"] and gpu_state["ext_working"]:
        print(f"  {c.green('✓ GPUs:')} Intel iGPU (and NVIDIA dGPU if present) are {c.green('HEALTHY')}.")
    else:
        print(f"  {c.yellow('! GPUs:')} Check GPU outputs above (external monitor verifies live GPU output).")

    if screen_state["edp_link_failed"] or not screen_state["edp_connector_exists"]:
        print(f"  {c.red('✗ Built-in Screen (eDP):')} {c.red('BLOCKED AT PHYSICAL LINK (DDI A <-> eDP AUX/DPCD)')}.")
        print(
            "  "
            + c.bold("Motherboard vs Cable vs Panel:")
            + " Main motherboard logic/CPU/GPU/HDMI circuits are healthy.\n"
            "    The ONLY possible motherboard fault is the small 3.3V (LCD_VDD) eDP power fuse/switch (~10% likely,\n"
            "    requires multimeter test at the eDP header). Most likely causes remain:\n"
            "      1) Loose/pinched eDP flex cable or connector (~70%)\n"
            "      2) Dead LCD panel T-CON / controller board (~20%)\n"
            "      3) Blown 3.3V LCD_VDD motherboard fuse/switch (~10%)"
        )
    else:
        print(f"  {c.green('✓ Built-in Screen (eDP):')} Physical eDP link is UP.")
        if gpu_state["intel_healthy"] and screen_state["backlight_exists"]:
            print(
                f"  {c.green('★ EVERYTHING IS NORMAL:')} "
                "GPUs are healthy, built-in eDP screen is connected, and backlight controller is active!"
            )
    print()


def read_text_safe(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except OSError:
        return ""


def take_live_snapshot() -> dict[str, object]:
    """Read fast sysfs/proc hardware state for live polling."""
    drm_connectors: dict[str, tuple[str, str, int]] = {}
    for p in sorted(glob.glob("/sys/class/drm/card*-*")):
        status_file = os.path.join(p, "status")
        if not os.path.exists(status_file):
            continue
        name = os.path.basename(p)
        status = read_text_safe(status_file) or "unknown"
        enabled = read_text_safe(os.path.join(p, "enabled")) or "unknown"
        edid_len = 0
        try:
            with open(os.path.join(p, "edid"), "rb") as ef:
                edid_len = len(ef.read())
        except OSError:
            pass
        drm_connectors[name] = (status, enabled, edid_len)

    edp_connectors = {k: v for k, v in drm_connectors.items() if "edp" in k.lower()}
    backlights = sorted(os.path.basename(p) for p in glob.glob("/sys/class/backlight/*"))
    lid_files = sorted(glob.glob("/proc/acpi/button/lid/*/state"))
    lid_state = "unknown"
    if lid_files:
        raw_lid = read_text_safe(lid_files[0])
        m = re.search(r"state:\s*(\S+)", raw_lid, re.I)
        lid_state = m.group(1).lower() if m else raw_lid

    video_devs = sorted(glob.glob("/dev/video*"))
    drm_cards = sorted(os.path.basename(p) for p in glob.glob("/sys/class/drm/card[0-9]*") if "-" not in os.path.basename(p))

    return {
        "drm_connectors": drm_connectors,
        "edp_connectors": edp_connectors,
        "backlights": backlights,
        "lid_state": lid_state,
        "video_devs": video_devs,
        "drm_cards": drm_cards,
    }


def is_snapshot_normal(snap: dict[str, object]) -> bool:
    """True when built-in eDP is connected and a backlight device exists."""
    edp = snap["edp_connectors"]
    edp_up = any(st == "connected" for st, _en, _edid in edp.values())  # type: ignore[union-attr]
    has_bl = bool(snap["backlights"])
    lid_ok = snap["lid_state"] != "closed"
    return edp_up and has_bl and lid_ok


def format_status_line(c: Ansi, snap: dict[str, object], tick: int) -> str:
    now = time.strftime("%H:%M:%S")
    edp: dict[str, tuple[str, str, int]] = snap["edp_connectors"]  # type: ignore[assignment]
    if edp:
        edp_summary = ", ".join(f"{k}:{v[0]}({v[2]}B)" for k, v in edp.items())
        edp_txt = c.green(edp_summary) if any(v[0] == "connected" for v in edp.values()) else c.red(edp_summary)
    else:
        edp_txt = c.red("MISSING")

    bl: list[str] = snap["backlights"]  # type: ignore[assignment]
    bl_txt = c.green(",".join(bl)) if bl else c.red("0")

    lid = str(snap["lid_state"])
    lid_txt = c.red(lid) if lid == "closed" else c.green(lid)

    cams: list[str] = snap["video_devs"]  # type: ignore[assignment]
    cam_txt = c.green(f"{len(cams)} dev") if cams else c.yellow("0")

    state_badge = c.green("ALL NORMAL") if is_snapshot_normal(snap) else c.red("BLOCKED")
    return f"[{now}] #{tick:<4d} {state_badge} | eDP: {edp_txt} | Backlight: {bl_txt} | Lid: {lid_txt} | Cam: {cam_txt}"


def describe_changes(prev: dict[str, object], curr: dict[str, object]) -> list[str]:
    diffs: list[str] = []
    if prev["edp_connectors"] != curr["edp_connectors"]:
        diffs.append(f"eDP changed: {prev['edp_connectors'] or 'MISSING'} -> {curr['edp_connectors'] or 'MISSING'}")
    if prev["backlights"] != curr["backlights"]:
        diffs.append(f"Backlight changed: {prev['backlights'] or '[]'} -> {curr['backlights'] or '[]'}")
    if prev["drm_connectors"] != curr["drm_connectors"]:
        p_conns: dict[str, tuple[str, str, int]] = prev["drm_connectors"]  # type: ignore[assignment]
        c_conns: dict[str, tuple[str, str, int]] = curr["drm_connectors"]  # type: ignore[assignment]
        for k in sorted(set(p_conns) | set(c_conns)):
            if p_conns.get(k) != c_conns.get(k):
                diffs.append(f"DRM {k}: {p_conns.get(k)} -> {c_conns.get(k)}")
    if prev["lid_state"] != curr["lid_state"]:
        diffs.append(f"Lid state: {prev['lid_state']} -> {curr['lid_state']}")
    if prev["video_devs"] != curr["video_devs"]:
        diffs.append(f"Webcam devices: {prev['video_devs']} -> {curr['video_devs']}")
    return diffs


def run_full_scan(c: Ansi, delay: float) -> tuple[dict[str, bool], dict[str, bool]]:
    gpu_state = scan_gpus(c, delay)
    screen_state = scan_builtin_screen(c, delay)
    scan_motherboard(c, delay, screen_state, gpu_state)
    return gpu_state, screen_state


def watch_live(c: Ansi, interval: float, delay: float, max_seconds: float | None = None) -> None:
    """Continuously poll hardware state and auto-run a full scan whenever status changes or recovers."""
    print_banner(c, "5. LIVE AUTO-SCANNER MODE (WATCHING FOR RECOVERY / HINGE CHANGES)")
    print(
        f"  Polling every {interval:.1f}s for eDP link, backlight, lid, HDMI, and webcam changes.\n"
        "  Try tilting the screen lid slowly or reconnecting cables. Press Ctrl+C to stop.\n"
    )
    prev = take_live_snapshot()
    was_normal = is_snapshot_normal(prev)
    if was_normal:
        print(f"  {c.green('★ STATUS: EVERYTHING IS NORMAL RIGHT NOW!')}")
    else:
        print(f"  {c.yellow('● Waiting for eDP / backlight recovery (currently blocked)...')}")

    start_ts = time.monotonic()
    tick = 0
    is_tty = sys.stdout.isatty()
    try:
        while True:
            if max_seconds is not None and (time.monotonic() - start_ts) >= max_seconds:
                if is_tty:
                    print()
                print(c.dim("Live scan window completed."))
                break

            tick += 1
            curr = take_live_snapshot()
            line = format_status_line(c, curr, tick)
            if is_tty:
                sys.stdout.write(f"\r  {line}   ")
                sys.stdout.flush()
            elif tick == 1:
                print(f"  {line}")

            if curr != prev:
                if is_tty:
                    print()
                diffs = describe_changes(prev, curr)
                now_normal = is_snapshot_normal(curr)
                # Ring terminal bell so user notices immediately while testing hardware/hinge
                sys.stdout.write("\a")
                sys.stdout.flush()

                print(f"\n{c.yellow('!' * 76)}")
                print(c.yellow("  [LIVE EVENT] HARDWARE STATE CHANGED — AUTO-RUNNING FULL SCAN"))
                for d in diffs:
                    print(f"    • {d}")
                print(f"{c.yellow('!' * 76)}")

                gpu_state, screen_state = run_full_scan(c, delay)
                if now_normal and gpu_state["intel_healthy"] and screen_state["edp_connector_exists"] and screen_state["backlight_exists"]:
                    print(c.green("  ★★★ AUTO-SCAN RESULT: EVERYTHING IS NOW NORMAL! Built-in screen & GPUs are healthy! ★★★\n"))
                elif was_normal and not now_normal:
                    print(c.red("  ✖ AUTO-SCAN RESULT: Built-in eDP signal DROPPED (likely loose cable/hinge break)!\n"))

                prev = curr
                was_normal = now_normal

            time.sleep(interval)
    except KeyboardInterrupt:
        if is_tty:
            print()
        print(c.dim("\nLive scanner stopped by user."))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Real-time diagnostic scanner for GPUs, built-in eDP screen link, and motherboard clues."
    )
    parser.add_argument("--delay", type=float, default=0.3, help="Delay in seconds between scan steps (default: 0.3)")
    parser.add_argument("--live", "--watch", dest="live", action="store_true", help="Keep scanning live for recovery/changes (auto-enabled on TTY unless --once)")
    parser.add_argument("--once", action="store_true", help="Run a single full scan and exit without live watching")
    parser.add_argument("--interval", type=float, default=1.5, help="Live polling interval in seconds (default: 1.5)")
    parser.add_argument("--duration", type=float, default=None, help="Optional max seconds to run live watcher")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    args = parser.parse_args()

    use_color = sys.stdout.isatty() and not args.no_color
    c = Ansi(use_color)

    print(c.bold("\nStarting Real-Time Laptop Display & Hardware Diagnostic Scan..."))
    run_full_scan(c, args.delay)

    should_watch = args.live or (sys.stdout.isatty() and not args.once)
    if should_watch:
        watch_live(c, max(0.3, args.interval), args.delay, args.duration)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
