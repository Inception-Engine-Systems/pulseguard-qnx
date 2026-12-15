#!/usr/bin/env python3
"""PulseGuard QNX v2.0 Empirical Benchmark & Adversarial Fault-Containment Suite.

Executes real compiled C11 RTOS watchdog runs (10,000+ cycles), Priority-Inheritance
ON vs OFF inversion comparison, deterministic 10,500-cycle microkernel fault-storm
analysis, APS overload partition verification, and 40 adversarial fault injections,
emitting `benchmarks/benchmark_results.json` and `artifacts/benchmark_results.json`.
"""

from __future__ import annotations

import gc
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.medical_safety_envelopes import (
    CUTOFF_TRIP_BUDGET_US,
    DualDomainSafetySupervisor,
    InfusionReading,
    SurgicalRobotFrame,
)
from src.rtos_microkernel_sim import (
    DeadlockDetectedError,
    QnxMicrokernelSimulator,
)
from src.telemetry_bridge import BINARY_PATH
from src.wcet_jitter_analyzer import (
    analyze_aps_overload_resilience,
    run_empirical_c_binary_sweep,
    run_fault_storm_sweep,
    summarize_latencies,
)


def _nominal_infusion(**overrides: Any) -> InfusionReading:
    base: Dict[str, Any] = {
        "rate_ml_hr": 24.0,
        "commanded_rate_ml_hr": 24.0,
        "bolus_ml": 0.0,
        "line_pressure_psi": 5.2,
        "prev_pressure_psi": 5.2,
        "dt_sec": 0.01,
        "air_bubble_ul": 1.0,
        "drug_key": "propofol",
    }
    base.update(overrides)
    return InfusionReading(**base)


def _nominal_robot(**overrides: Any) -> SurgicalRobotFrame:
    base: Dict[str, Any] = {
        "joint_angles_rad": [0.15, -1.15, 1.35, -0.45, 0.72, 0.25],
        "joint_velocities_rad_s": [0.45, -0.22, 0.31, 0.14, -0.25, 0.19],
        "joint_torques_nm": [5.2, -3.4, 4.1, 1.8, -1.2, 0.7],
    }
    base.update(overrides)
    return SurgicalRobotFrame(**base)


def run_40_adversarial_faults() -> Dict[str, Any]:
    """Execute 40 distinct adversarial fault injections across all safety layers."""
    cases: List[Dict[str, Any]] = []

    for j in range(6):
        torques = [4.0, -3.0, 3.5, 1.2, -0.9, 0.5]
        torques[j] = 19.8 + j * 1.4 if j % 2 == 0 else -(19.5 + j * 1.3)
        cases.append({
            "id": f"torque_spike_j{j + 1}",
            "category": "surgical_torque",
            "inf": _nominal_infusion(),
            "rob": _nominal_robot(joint_torques_nm=torques),
        })

    for j in range(6):
        vels = [0.4, 0.2, -0.3, 0.1, 0.2, 0.1]
        vels[j] = 2.45 + j * 0.25 if j % 2 == 0 else -(2.50 + j * 0.20)
        cases.append({
            "id": f"velocity_breach_j{j + 1}",
            "category": "surgical_velocity",
            "inf": _nominal_infusion(),
            "rob": _nominal_robot(joint_velocities_rad_s=vels),
        })

    for idx, rate in enumerate((0.1, 128.5, 165.0, 210.0, 95.0, 62.0)):
        cmd = 20.0 if idx >= 4 else rate
        cases.append({
            "id": f"infusion_rate_fault_{idx + 1}",
            "category": "infusion_flow",
            "inf": _nominal_infusion(rate_ml_hr=rate, commanded_rate_ml_hr=cmd),
            "rob": _nominal_robot(),
        })

    for idx, bolus in enumerate((14.5, 22.0, 35.0, 48.0, -1.5)):
        cases.append({
            "id": f"bolus_fault_{idx + 1}",
            "category": "infusion_bolus",
            "inf": _nominal_infusion(bolus_ml=bolus),
            "rob": _nominal_robot(),
        })

    for idx, (p_curr, p_prev) in enumerate(
        ((19.2, 5.0), (24.5, 6.0), (31.0, 7.0), (14.5, 12.0), (-0.4, 5.0))
    ):
        cases.append({
            "id": f"occlusion_fault_{idx + 1}",
            "category": "infusion_occlusion",
            "inf": _nominal_infusion(line_pressure_psi=p_curr, prev_pressure_psi=p_prev, dt_sec=0.01),
            "rob": _nominal_robot(),
        })

    for idx, air_ul in enumerate((55.0, 95.0, 140.0, 250.0)):
        cases.append({
            "id": f"air_bubble_fault_{idx + 1}",
            "category": "infusion_air",
            "inf": _nominal_infusion(air_bubble_ul=air_ul),
            "rob": _nominal_robot(),
        })

    kin_fault_angles = [
        ("geofence_full_reach", [0.0, 0.0, 0.0, 0.0, 0.0, 0.0], [4.0, 2.0, 1.0, 0.5, 0.4, 0.2]),
        ("geofence_low_z", [0.0, 0.58, 1.85, -0.5, 0.7, 0.2], [4.0, 2.0, 1.0, 0.5, 0.4, 0.2]),
        ("rom_limit_j2", [0.1, -2.95, 1.2, 0.2, 0.3, 0.1], [4.0, 2.0, 1.0, 0.5, 0.4, 0.2]),
        ("tissue_force_overload", [0.15, -1.15, 1.35, -0.45, 0.72, 0.25], [17.8, 17.5, 17.2, 16.9, 16.5, 16.1]),
    ]
    for cid, angs, trqs in kin_fault_angles:
        cases.append({
            "id": cid,
            "category": "surgical_kinematics",
            "inf": _nominal_infusion(),
            "rob": _nominal_robot(joint_angles_rad=angs, joint_torques_nm=trqs),
        })

    cases.append({
        "id": "nan_infusion_tamper",
        "category": "telemetry_tamper",
        "inf": _nominal_infusion(rate_ml_hr=float("nan")),
        "rob": _nominal_robot(),
    })
    cases.append({
        "id": "inf_torque_tamper",
        "category": "telemetry_tamper",
        "inf": _nominal_infusion(),
        "rob": _nominal_robot(joint_torques_nm=[float("inf"), 1.0, 1.0, 1.0, 1.0, 1.0]),
    })
    cases.append({
        "id": "norepi_toxicity_bolus",
        "category": "pharmacokinetic_toxicity",
        "inf": _nominal_infusion(drug_key="norepinephrine", bolus_ml=2.4),
        "rob": _nominal_robot(),
    })

    results: List[Dict[str, Any]] = []
    trip_latencies: List[float] = []
    contained_count = 0

    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        for case in cases:
            sup = DualDomainSafetySupervisor(drug_key=case["inf"].drug_key)
            res = sup.step(case["inf"], case["rob"])
            contained = bool(res["safe_halt_engaged"] and len(res["fault_codes"]) > 0)
            if contained:
                contained_count += 1
            trip_us = float(res["total_trip_us"])
            trip_latencies.append(trip_us)
            results.append({
                "id": case["id"],
                "category": case["category"],
                "contained": contained,
                "trip_latency_us": trip_us,
                "fault_codes": res["fault_codes"],
            })

        # 40th adversarial fault: circular mutex wait-for deadlock injection in microkernel
        t0 = time.thread_time_ns()
        sim = QnxMicrokernelSimulator()
        t1 = sim.create_thread("pump_worker", priority=200)
        t2 = sim.create_thread("arm_worker", priority=215)
        m1 = sim.create_mutex("spi_bus")
        m2 = sim.create_mutex("can_bus")
        sim.mutex_lock(t1.tid, m1.mutex_id)
        sim.mutex_lock(t2.tid, m2.mutex_id)
        sim.mutex_lock(t1.tid, m2.mutex_id, raise_on_deadlock=False)
        deadlock_caught = False
        cycle_tids: List[int] = []
        try:
            sim.mutex_lock(t2.tid, m1.mutex_id, raise_on_deadlock=True)
        except DeadlockDetectedError as exc:
            deadlock_caught = True
            cycle_tids = exc.cycle_tids
        dl_trip_us = round((time.thread_time_ns() - t0) / 1000.0, 3)
        if deadlock_caught:
            contained_count += 1
        trip_latencies.append(dl_trip_us)
        results.append({
            "id": "circular_mutex_deadlock_probe",
            "category": "kernel_deadlock",
            "contained": deadlock_caught,
            "trip_latency_us": dl_trip_us,
            "fault_codes": [f"DEADLOCK_CYCLE_{cycle_tids}"],
        })
    finally:
        if gc_was_enabled:
            gc.enable()

    total = len(results)
    recall = contained_count / float(total)
    dist = summarize_latencies(trip_latencies, deadline_us=CUTOFF_TRIP_BUDGET_US)
    return {
        "total_adversarial_faults": total,
        "faults_contained": contained_count,
        "containment_recall": round(recall, 6),
        "all_contained": contained_count == total,
        "cutoff_distribution_us": dist.to_dict(),
        "cases": results,
    }


def run_all_benchmarks() -> Dict[str, Any]:
    """Run complete PulseGuard QNX v2.0 empirical benchmark suite and save JSON."""
    c_sweep = run_empirical_c_binary_sweep(cycles=10000, binary_path=BINARY_PATH)
    storm = run_fault_storm_sweep(total_cycles=10500, fault_interval=250)
    adversarial = run_40_adversarial_faults()
    aps_overload = analyze_aps_overload_resilience(ticks=500)

    c_nom = c_sweep["nominal_10k"]
    c_pi = c_sweep["prio_inheritance_contended"]
    c_unguarded = c_sweep["unguarded_inversion"]

    passed = (
        int(c_nom["deadline_misses"]) == 0
        and int(c_pi["deadline_misses"]) == 0
        and float(c_nom["max_latency_us"]) <= 500.0
        and adversarial["all_contained"]
        and float(adversarial["containment_recall"]) == 1.0
        and float(storm["fault_containment_recall"]) == 1.0
        and bool(storm["rta_schedulability"]["pi_enabled"]["all_schedulable"])
    )

    report = {
        "schema_version": "2.0.0",
        "project": "pulseguard-qnx",
        "generated_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "passed": passed,
        "non_synthetic": True,
        "baseline": 1.0,
        "score": c_sweep["speedup_ratio"],
        "headline_metrics": {
            "c_binary_cycles": c_nom["cycles"],
            "c_binary_p50_us": c_nom["p50_latency_us"],
            "c_binary_p95_us": c_nom["p95_latency_us"],
            "c_binary_p99_us": c_nom["p99_latency_us"],
            "c_binary_p9999_us": c_nom["p9999_latency_us"],
            "c_binary_max_us": c_nom["max_latency_us"],
            "c_binary_deadline_misses": c_nom["deadline_misses"],
            "pi_enabled_max_us": c_pi["max_latency_us"],
            "pi_disabled_max_us": c_unguarded["max_latency_us"],
            "pi_inversion_delta_us": c_sweep["inversion_delta_us"],
            "pi_speedup_ratio": c_sweep["speedup_ratio"],
            "storm_cycles": storm["total_cycles"],
            "storm_p50_us": storm["cycle_latency_distribution"]["p50_us"],
            "storm_p95_us": storm["cycle_latency_distribution"]["p95_us"],
            "storm_p99_us": storm["cycle_latency_distribution"]["p99_us"],
            "adversarial_fault_total": adversarial["total_adversarial_faults"],
            "adversarial_fault_recall": adversarial["containment_recall"],
            "adversarial_cutoff_p99_us": adversarial["cutoff_distribution_us"]["p99_us"],
            "cutoff_budget_us": CUTOFF_TRIP_BUDGET_US,
        },
        "c_binary_empirical_sweep": c_sweep,
        "fault_storm_10500_cycles": storm,
        "adversarial_40_fault_suite": adversarial,
        "aps_overload_resilience": aps_overload,
    }

    for out_path in (
        ROOT_DIR / "benchmarks" / "benchmark_results.json",
        ROOT_DIR / "artifacts" / "benchmark_results.json",
    ):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    return report


def main() -> int:
    report = run_all_benchmarks()
    print(json.dumps(report["headline_metrics"], indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
