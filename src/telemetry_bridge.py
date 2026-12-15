"""PulseGuard QNX Telemetry Bridge.

Executes the compiled deterministic C11 RTOS watchdog binary (`bin/pulseguard_rtos`),
exposes multi-fault and frame-streaming flags, and normalizes hardware/POSIX pulse
telemetry for safety verification and server export.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List


ROOT_DIR = Path(__file__).resolve().parent.parent
BINARY_PATH = ROOT_DIR / "bin" / "pulseguard_rtos"


def run_rtos_binary(
    cycles: int = 250,
    inject_torque_fault: bool = False,
    inject_infusion_fault: bool = False,
    inject_occlusion_fault: bool = False,
    inject_velocity_fault: bool = False,
    inject_prio_inversion: bool = False,
    disable_prio_inherit: bool = False,
    emit_frames: bool = False,
    binary_path: Path = BINARY_PATH,
) -> Dict[str, Any]:
    """Invoke compiled C11 RTOS arbiter binary and return parsed telemetry JSON."""
    if not binary_path.exists():
        raise FileNotFoundError(f"RTOS binary missing at {binary_path}")

    cmd: List[str] = [str(binary_path), "--cycles", str(int(cycles))]
    if inject_torque_fault:
        cmd.append("--inject-torque-fault")
    if inject_infusion_fault:
        cmd.append("--inject-infusion-fault")
    if inject_occlusion_fault:
        cmd.append("--inject-occlusion-fault")
    if inject_velocity_fault:
        cmd.append("--inject-velocity-fault")
    if inject_prio_inversion:
        cmd.append("--inject-prio-inversion")
    if disable_prio_inherit:
        cmd.append("--disable-prio-inherit")
    if emit_frames:
        cmd.append("--emit-frames")

    proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=20)
    payload = json.loads(proc.stdout.strip())
    payload["verified_bridge"] = True

    if emit_frames and proc.stderr.strip():
        frames: List[Dict[str, Any]] = []
        for raw_line in proc.stderr.strip().splitlines():
            line = raw_line.strip()
            if line.startswith("{"):
                frames.append(json.loads(line))
        payload["frames"] = frames

    return payload
