"""PulseGuard QNX Safety Interlock & Deadline Verifier.

Validates surgical cobot joint torque/velocity bounds, medical infusion flow and
occlusion pressure envelopes, priority-inheritance mutex state, and sub-500us
real-time deadline compliance.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List

TORQUE_LIMIT_NM = 18.0
JOINT_VELOCITY_LIMIT_RAD_S = 2.2
INFUSION_MIN_ML_HR = 0.5
INFUSION_MAX_ML_HR = 120.0
OCCLUSION_MAX_PSI = 18.5
DEADLINE_BUDGET_US = 500.0


def evaluate_actuator_envelope(
    torque_nm: float,
    infusion_ml_hr: float,
    joint_velocity_rad_s: float = 0.5,
    occlusion_psi: float = 5.0,
) -> Dict[str, Any]:
    """Validate scalar surgical + infusion actuator readings against safety limits."""
    for name, val in (
        ("torque_nm", torque_nm),
        ("infusion_ml_hr", infusion_ml_hr),
        ("joint_velocity_rad_s", joint_velocity_rad_s),
        ("occlusion_psi", occlusion_psi),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise TypeError("Actuator readings must be numeric.")
        if not math.isfinite(float(val)):
            raise ValueError(f"Actuator reading {name} must be finite.")

    violations: List[str] = []
    if abs(float(torque_nm)) > TORQUE_LIMIT_NM:
        violations.append(f"TORQUE_LIMIT_EXCEEDED ({torque_nm:.2f} Nm > +/-{TORQUE_LIMIT_NM} Nm)")
    if abs(float(joint_velocity_rad_s)) > JOINT_VELOCITY_LIMIT_RAD_S:
        violations.append(
            f"VELOCITY_LIMIT_EXCEEDED ({joint_velocity_rad_s:.2f} rad/s > +/-{JOINT_VELOCITY_LIMIT_RAD_S} rad/s)"
        )
    if float(infusion_ml_hr) < INFUSION_MIN_ML_HR or float(infusion_ml_hr) > INFUSION_MAX_ML_HR:
        violations.append(
            f"INFUSION_ENVELOPE_VIOLATION ({infusion_ml_hr:.2f} mL/hr outside [{INFUSION_MIN_ML_HR}, {INFUSION_MAX_ML_HR}])"
        )
    if float(occlusion_psi) < 0.0 or float(occlusion_psi) > OCCLUSION_MAX_PSI:
        violations.append(
            f"OCCLUSION_PRESSURE_EXCEEDED ({occlusion_psi:.2f} psi > {OCCLUSION_MAX_PSI} psi)"
        )

    return {
        "safe": len(violations) == 0,
        "safe_halt_required": len(violations) > 0,
        "violations": violations,
    }


def verify_rtos_telemetry(telemetry: Dict[str, Any]) -> Dict[str, Any]:
    """Verify compiled RTOS binary telemetry against deterministic safety invariants."""
    required = {"cycles", "prio_inherit", "mean_latency_us", "max_latency_us", "deadline_misses", "fault_count"}
    missing = sorted(required - set(telemetry.keys()))
    if missing:
        raise ValueError(f"Missing telemetry fields: {missing}")

    prio_ok = bool(telemetry["prio_inherit"])
    deadline_ok = int(telemetry["deadline_misses"]) == 0 and float(telemetry["max_latency_us"]) <= DEADLINE_BUDGET_US
    fault_detected = int(telemetry["fault_count"]) > 0
    safe_halt_consistent = (not fault_detected) or bool(telemetry.get("last_safe_halt", True))

    return {
        "passed": prio_ok and deadline_ok and safe_halt_consistent,
        "prio_inherit_verified": prio_ok,
        "deadline_verified": deadline_ok,
        "safe_halt_consistent": safe_halt_consistent,
        "fault_interlock_triggered": fault_detected,
        "mean_latency_us": float(telemetry["mean_latency_us"]),
        "max_latency_us": float(telemetry["max_latency_us"]),
        "p99_latency_us": float(telemetry.get("p99_latency_us", telemetry["max_latency_us"])),
    }
