"""Worst-Case Execution Time (WCET), Jitter & Schedulability Bounds Analyzer.

Combines empirical measurements from the compiled C11 RTOS binary (`bin/pulseguard_rtos`)
with deterministic 10,000+ cycle microkernel fault-storm sweeps, quantile tail
statistics (p50, p95, p99, p99.99, max), Priority Inheritance vs Unguarded
Inversion delta quantification, and classic Response-Time Analysis (RTA)
fixed-point schedulability proofs across 256 QNX priority levels.
"""

from __future__ import annotations

import gc
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from src.medical_safety_envelopes import (
    DualDomainSafetySupervisor,
    InfusionReading,
    SurgicalRobotFrame,
)
from src.rtos_microkernel_sim import (
    QnxMicrokernelSimulator,
    simulate_priority_inversion_scenario,
)
from src.telemetry_bridge import BINARY_PATH, run_rtos_binary


DEADLINE_BUDGET_US = 500.0
CUTOFF_BUDGET_US = 250.0


@dataclass(frozen=True)
class PeriodicTaskSpec:
    """Hard-real-time periodic task specification for RTA schedulability analysis."""

    name: str
    priority: int
    period_us: float
    wcet_us: float
    blocking_us: float
    deadline_us: float


@dataclass
class LatencyDistribution:
    """Comprehensive empirical microsecond latency distribution summary."""

    sample_count: int
    min_us: float
    mean_us: float
    std_us: float
    p50_us: float
    p95_us: float
    p99_us: float
    p9999_us: float
    max_us: float
    iqr_us: float
    deadline_us: float
    deadline_misses: int
    compliance_rate: float
    wcet_probabilistic_bound_us: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "min_us": round(self.min_us, 3),
            "mean_us": round(self.mean_us, 3),
            "std_us": round(self.std_us, 3),
            "p50_us": round(self.p50_us, 3),
            "p95_us": round(self.p95_us, 3),
            "p99_us": round(self.p99_us, 3),
            "p9999_us": round(self.p9999_us, 3),
            "max_us": round(self.max_us, 3),
            "iqr_us": round(self.iqr_us, 3),
            "deadline_us": round(self.deadline_us, 1),
            "deadline_misses": self.deadline_misses,
            "compliance_rate": round(self.compliance_rate, 6),
            "wcet_probabilistic_bound_us": round(self.wcet_probabilistic_bound_us, 3),
        }


def compute_percentile(sorted_samples: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile over pre-sorted latency samples."""
    n = len(sorted_samples)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_samples[0])
    rank = (pct / 100.0) * float(n - 1)
    lo = int(rank)
    hi = min(n - 1, lo + 1)
    frac = rank - float(lo)
    return float(sorted_samples[lo] + frac * (sorted_samples[hi] - sorted_samples[lo]))


def summarize_latencies(
    samples_us: Sequence[float],
    deadline_us: float = DEADLINE_BUDGET_US,
) -> LatencyDistribution:
    """Compute exact tail quantiles, jitter IQR, and EVT/Chebyshev WCET margin."""
    if not samples_us:
        raise ValueError("Latency sample list cannot be empty")
    clean = sorted(float(x) for x in samples_us)
    n = len(clean)
    mean_v = sum(clean) / float(n)
    var_v = sum((x - mean_v) ** 2 for x in clean) / float(max(1, n - 1))
    std_v = math.sqrt(var_v)
    p25 = compute_percentile(clean, 25.0)
    p50 = compute_percentile(clean, 50.0)
    p75 = compute_percentile(clean, 75.0)
    p95 = compute_percentile(clean, 95.0)
    p99 = compute_percentile(clean, 99.0)
    p9999 = compute_percentile(clean, 99.99)
    max_v = clean[-1]
    misses = sum(1 for x in clean if x > deadline_us)
    compliance = 1.0 - (misses / float(n))
    wcet_bound = max(max_v * 1.15, p9999 + 3.5 * std_v)

    return LatencyDistribution(
        sample_count=n,
        min_us=clean[0],
        mean_us=mean_v,
        std_us=std_v,
        p50_us=p50,
        p95_us=p95,
        p99_us=p99,
        p9999_us=p9999,
        max_us=max_v,
        iqr_us=p75 - p25,
        deadline_us=deadline_us,
        deadline_misses=misses,
        compliance_rate=compliance,
        wcet_probabilistic_bound_us=wcet_bound,
    )


def prove_rta_schedulability(tasks: Sequence[PeriodicTaskSpec]) -> Dict[str, Any]:
    """Solve fixed-point response-time equations R_i = C_i + B_i + sum ceil(R_i/T_j)*C_j."""
    ordered = sorted(tasks, key=lambda t: -t.priority)
    results: List[Dict[str, Any]] = []
    all_schedulable = True
    total_util = sum(t.wcet_us / t.period_us for t in ordered)

    for idx, task in enumerate(ordered):
        higher = ordered[:idx]
        r_curr = task.wcet_us + task.blocking_us
        converged = False
        iterations = 0
        while iterations < 200:
            iterations += 1
            interference = sum(math.ceil(r_curr / h.period_us) * h.wcet_us for h in higher)
            r_next = task.wcet_us + task.blocking_us + interference
            if r_next > task.deadline_us:
                r_curr = r_next
                break
            if abs(r_next - r_curr) < 1e-6:
                r_curr = r_next
                converged = True
                break
            r_curr = r_next

        sched = converged and r_curr <= task.deadline_us
        if not sched:
            all_schedulable = False
        results.append(
            {
                "name": task.name,
                "priority": task.priority,
                "wcet_us": task.wcet_us,
                "blocking_us": task.blocking_us,
                "deadline_us": task.deadline_us,
                "worst_case_response_us": round(r_curr, 3),
                "headroom_us": round(task.deadline_us - r_curr, 3),
                "schedulable": sched,
                "iterations": iterations,
            }
        )

    return {
        "all_schedulable": all_schedulable,
        "cpu_utilization": round(total_util, 4),
        "tasks": results,
    }


def default_pulseguard_taskset(prio_inherit_enabled: bool = True) -> List[PeriodicTaskSpec]:
    """Canonical dual-domain PulseGuard taskset under QNX Neutrino 8.0."""
    blocking_us = 18.0 if prio_inherit_enabled else 420.0
    return [
        PeriodicTaskSpec(
            name="cobot_torque_interlock",
            priority=245,
            period_us=500.0,
            wcet_us=22.0,
            blocking_us=blocking_us,
            deadline_us=500.0,
        ),
        PeriodicTaskSpec(
            name="infusion_pk_cutoff_guard",
            priority=235,
            period_us=500.0,
            wcet_us=18.5,
            blocking_us=blocking_us * 0.5,
            deadline_us=250.0,
        ),
        PeriodicTaskSpec(
            name="qnx_pulse_watchdog_server",
            priority=220,
            period_us=1000.0,
            wcet_us=14.0,
            blocking_us=8.0,
            deadline_us=500.0,
        ),
        PeriodicTaskSpec(
            name="clinical_telemetry_bridge",
            priority=96,
            period_us=5000.0,
            wcet_us=110.0,
            blocking_us=12.0,
            deadline_us=2500.0,
        ),
        PeriodicTaskSpec(
            name="network_diagnostics_codec",
            priority=32,
            period_us=10000.0,
            wcet_us=420.0,
            blocking_us=10.0,
            deadline_us=8000.0,
        ),
    ]


def run_empirical_c_binary_sweep(
    cycles: int = 10000,
    binary_path: Path = BINARY_PATH,
) -> Dict[str, Any]:
    """Execute the compiled C11 binary across nominal and inversion comparison runs."""
    nominal = run_rtos_binary(cycles=cycles, binary_path=binary_path)
    pi_contended = run_rtos_binary(
        cycles=max(250, min(cycles, 2000)),
        inject_prio_inversion=True,
        disable_prio_inherit=False,
        binary_path=binary_path,
    )
    unguarded = run_rtos_binary(
        cycles=max(250, min(cycles, 2000)),
        inject_prio_inversion=True,
        disable_prio_inherit=True,
        binary_path=binary_path,
    )
    multi_fault = run_rtos_binary(
        cycles=1000,
        inject_torque_fault=True,
        inject_infusion_fault=True,
        inject_occlusion_fault=True,
        inject_velocity_fault=True,
        binary_path=binary_path,
    )

    pi_max = float(pi_contended["max_latency_us"])
    unguarded_max = float(unguarded["max_latency_us"])
    inversion_delta_us = round(unguarded_max - pi_max, 3)

    return {
        "nominal_10k": nominal,
        "prio_inheritance_contended": pi_contended,
        "unguarded_inversion": unguarded,
        "multi_fault_quad": multi_fault,
        "inversion_delta_us": inversion_delta_us,
        "speedup_ratio": round(unguarded_max / max(0.001, pi_max), 2),
    }


def run_fault_storm_sweep(
    total_cycles: int = 10500,
    fault_interval: int = 250,
) -> Dict[str, Any]:
    """Run deterministic 10,000+ cycle dual-domain safety + microkernel fault storm."""
    if total_cycles < 100:
        raise ValueError("total_cycles must be >= 100")

    supervisor = DualDomainSafetySupervisor(drug_key="propofol")
    latencies_us: List[float] = []
    faults_injected = 0
    faults_detected = 0
    fault_trip_samples_us: List[float] = []

    q_nom = [0.15, -1.15, 1.35, -0.45, 0.72, 0.25]
    v_nom = [0.22, -0.18, 0.31, 0.14, -0.25, 0.19]

    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        for i in range(total_cycles):
            phase = i * 0.04
            torque = [
                4.2 * math.sin(phase + j * 0.5) for j in range(6)
            ]
            vel = [v_nom[j] + 0.15 * math.cos(phase + j) for j in range(6)]
            q = [q_nom[j] + 0.08 * math.sin(phase * 0.5 + j) for j in range(6)]

            rate = 24.0 + 3.0 * math.sin(phase * 0.3)
            cmd_rate = rate
            pressure = 5.2 + 1.1 * math.cos(phase * 0.2)
            prev_pressure = pressure
            bolus = 0.0
            air_ul = 2.0

            is_fault_cycle = (i > 0) and (i % fault_interval == 0)
            if is_fault_cycle:
                faults_injected += 1
                mode = (faults_injected - 1) % 6
                if mode == 0:
                    torque[2] = 26.8
                elif mode == 1:
                    rate = 172.0
                elif mode == 2:
                    pressure = 23.4
                    prev_pressure = 8.0
                elif mode == 3:
                    vel[1] = 3.45
                elif mode == 4:
                    air_ul = 125.0
                else:
                    bolus = 28.0

            inf_reading = InfusionReading(
                rate_ml_hr=rate,
                commanded_rate_ml_hr=cmd_rate,
                bolus_ml=bolus,
                line_pressure_psi=pressure,
                prev_pressure_psi=prev_pressure,
                dt_sec=0.01,
                air_bubble_ul=air_ul,
                drug_key="propofol",
            )
            rob_frame = SurgicalRobotFrame(
                joint_angles_rad=q,
                joint_velocities_rad_s=vel,
                joint_torques_nm=torque,
            )

            verdict = supervisor.step(inf_reading, rob_frame)
            trip_us = float(verdict["total_trip_us"])
            latencies_us.append(trip_us)

            if is_fault_cycle:
                if verdict["fault_codes"] and verdict["safe_halt_engaged"]:
                    faults_detected += 1
                    fault_trip_samples_us.append(trip_us)
                supervisor.reset(drug_key="propofol")
    finally:
        if gc_was_enabled:
            gc.enable()

    dist = summarize_latencies(latencies_us, deadline_us=DEADLINE_BUDGET_US)
    trip_dist = summarize_latencies(
        fault_trip_samples_us if fault_trip_samples_us else [0.0],
        deadline_us=CUTOFF_BUDGET_US,
    )

    sim_pi_on = simulate_priority_inversion_scenario(prio_inherit_enabled=True)
    sim_pi_off = simulate_priority_inversion_scenario(prio_inherit_enabled=False)

    rta_pi_on = prove_rta_schedulability(default_pulseguard_taskset(prio_inherit_enabled=True))
    rta_pi_off = prove_rta_schedulability(default_pulseguard_taskset(prio_inherit_enabled=False))

    return {
        "total_cycles": total_cycles,
        "faults_injected": faults_injected,
        "faults_detected": faults_detected,
        "fault_containment_recall": round(faults_detected / float(max(1, faults_injected)), 6),
        "cycle_latency_distribution": dist.to_dict(),
        "fault_cutoff_distribution": trip_dist.to_dict(),
        "microkernel_inversion_comparison": {
            "pi_enabled": sim_pi_on,
            "pi_disabled": sim_pi_off,
            "inversion_reduction_us": round(
                float(sim_pi_off["watchdog_max_response_us"])
                - float(sim_pi_on["watchdog_max_response_us"]),
                3,
            ),
        },
        "rta_schedulability": {
            "pi_enabled": rta_pi_on,
            "pi_disabled": rta_pi_off,
        },
        "final_audit_sha256": supervisor.prev_audit_hash,
    }


def analyze_aps_overload_resilience(ticks: int = 400) -> Dict[str, Any]:
    """Verify QNX Adaptive Partitioning Scheduler protects 65% safety budget under overload."""
    sim = QnxMicrokernelSimulator(tick_duration_us=10.0, aps_window_ticks=100, prio_inherit_enabled=True, aps_enforced=True)
    sim.reset_partitions([
        ("safety_critical", 65.0),
        ("clinical_telemetry", 25.0),
        ("diagnostics_net", 10.0),
    ])
    sim.create_thread("safety_loop", priority=240, partition_name="safety_critical", period_ticks=10, wcet_ticks=4, deadline_ticks=10)
    sim.create_thread("telemetry_flood", priority=110, partition_name="clinical_telemetry", period_ticks=10, wcet_ticks=5, deadline_ticks=10)
    sim.create_thread("diag_flood", priority=60, partition_name="diagnostics_net", period_ticks=10, wcet_ticks=5, deadline_ticks=10)
    summary = sim.run(ticks)
    return summary.to_dict()
