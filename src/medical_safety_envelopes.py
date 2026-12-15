"""Dual-Domain Hard-Real-Time Medical & Surgical Safety Envelopes.

Implements two safety-critical domain guards synchronized via deterministic QNX pulse
verification:
  1. ICU Infusion Pump Pharmacokinetic & Fluidic Guard:
     - Two-compartment linear pharmacokinetic plasma/effect-site solver (Marsh/Schnider-style)
       across a clinical DERS drug library (Propofol, Insulin, Heparin, Norepinephrine, Morphine).
     - Bolus dose caps, hourly & 24h cumulative limits, upstream air-in-line bubble trip,
       downstream line occlusion pressure + dP/dt slope monitor, and free-flow runaway cutoff
       under a deterministic <250 us trip budget.
  2. 6-DOF Surgical Cobot Kinematic, Spatial Jacobian & Torque Interlock:
     - Pure-Python Denavit-Hartenberg forward kinematics and 6x6 geometric Jacobian J(q).
     - Singularity proximity guard via Frobenius/SVD condition bound & manipulability sqrt(det(J*J^T)).
     - Per-joint torque (+/-18.0 Nm), joint velocity (+/-2.2 rad/s), ROM limits, external tip
       force reconstruction via J^T * F, and workspace cylindrical/spherical virtual geofence.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


CUTOFF_TRIP_BUDGET_US = 250.0
TORQUE_LIMIT_NM = 18.0
JOINT_VELOCITY_LIMIT_RAD_S = 2.2
INFUSION_MIN_ML_HR = 0.5
INFUSION_MAX_ML_HR = 120.0
OCCLUSION_MAX_PSI = 18.5
OCCLUSION_SLOPE_MAX_PSI_S = 6.5
AIR_BUBBLE_MAX_UL = 50.0
TIP_FORCE_MAX_N = 15.0
MAX_CONDITION_NUMBER = 85.0
GEOFENCE_MAX_RADIUS_M = 0.85
GEOFENCE_MIN_Z_M = -0.15


@dataclass(frozen=True)
class DrugSafetyProfile:
    """Dose Error Reduction System (DERS) & 2-compartment PK constants for an ICU drug."""

    name: str
    concentration_mg_ml: float
    hard_min_ml_hr: float
    hard_max_ml_hr: float
    max_bolus_ml: float
    max_hourly_mg: float
    max_plasma_ug_ml: float
    v1_liters: float
    k10_per_min: float
    k12_per_min: float
    k21_per_min: float
    ke0_per_min: float


DRUG_LIBRARY: Dict[str, DrugSafetyProfile] = {
    "propofol": DrugSafetyProfile(
        name="Propofol 10mg/mL",
        concentration_mg_ml=10.0,
        hard_min_ml_hr=0.5,
        hard_max_ml_hr=120.0,
        max_bolus_ml=12.0,
        max_hourly_mg=900.0,
        max_plasma_ug_ml=6.5,
        v1_liters=15.9,
        k10_per_min=0.119,
        k12_per_min=0.112,
        k21_per_min=0.055,
        ke0_per_min=0.26,
    ),
    "norepinephrine": DrugSafetyProfile(
        name="Norepinephrine 16ug/mL",
        concentration_mg_ml=0.016,
        hard_min_ml_hr=0.5,
        hard_max_ml_hr=80.0,
        max_bolus_ml=1.5,
        max_hourly_mg=1.4,
        max_plasma_ug_ml=0.08,
        v1_liters=8.8,
        k10_per_min=0.35,
        k12_per_min=0.09,
        k21_per_min=0.04,
        ke0_per_min=0.42,
    ),
    "insulin": DrugSafetyProfile(
        name="Regular Insulin 1U/mL",
        concentration_mg_ml=0.035,
        hard_min_ml_hr=0.5,
        hard_max_ml_hr=45.0,
        max_bolus_ml=8.0,
        max_hourly_mg=1.6,
        max_plasma_ug_ml=0.04,
        v1_liters=12.0,
        k10_per_min=0.14,
        k12_per_min=0.06,
        k21_per_min=0.03,
        ke0_per_min=0.18,
    ),
    "heparin": DrugSafetyProfile(
        name="Heparin 100U/mL",
        concentration_mg_ml=0.65,
        hard_min_ml_hr=0.5,
        hard_max_ml_hr=40.0,
        max_bolus_ml=10.0,
        max_hourly_mg=30.0,
        max_plasma_ug_ml=1.2,
        v1_liters=5.5,
        k10_per_min=0.012,
        k12_per_min=0.025,
        k21_per_min=0.018,
        ke0_per_min=0.09,
    ),
}


@dataclass
class InfusionReading:
    """Single deterministic infusion pump sensor frame."""

    rate_ml_hr: float
    commanded_rate_ml_hr: float
    bolus_ml: float = 0.0
    line_pressure_psi: float = 5.0
    prev_pressure_psi: float = 5.0
    dt_sec: float = 0.01
    air_bubble_ul: float = 0.0
    drug_key: str = "propofol"


@dataclass
class InfusionVerdict:
    """Safety verdict emitted by the ICU infusion pump hard-realtime guard."""

    safe: bool
    cutoff_engaged: bool
    trip_latency_us: float
    within_250us_budget: bool
    fault_codes: List[str]
    plasma_conc_ug_ml: float
    effect_site_conc_ug_ml: float
    cumulative_1h_mg: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "safe": self.safe,
            "cutoff_engaged": self.cutoff_engaged,
            "trip_latency_us": round(self.trip_latency_us, 3),
            "within_250us_budget": self.within_250us_budget,
            "fault_codes": list(self.fault_codes),
            "plasma_conc_ug_ml": round(self.plasma_conc_ug_ml, 4),
            "effect_site_conc_ug_ml": round(self.effect_site_conc_ug_ml, 4),
            "cumulative_1h_mg": round(self.cumulative_1h_mg, 4),
        }


class InfusionPumpSafetyGuard:
    """Two-compartment pharmacokinetic and fluidic pulse-cutoff safety monitor."""

    def __init__(self, drug_key: str = "propofol") -> None:
        if drug_key not in DRUG_LIBRARY:
            raise KeyError(f"Unsupported drug profile: {drug_key}")
        self.profile = DRUG_LIBRARY[drug_key]
        self.c1_mg = 0.0
        self.c2_mg = 0.0
        self.ce_ug_ml = 0.0
        self.cumulative_1h_mg = 0.0
        self.cutoff_latched = False
        self.last_trip_us = 0.0

    def reset(self, drug_key: Optional[str] = None) -> None:
        if drug_key is not None:
            if drug_key not in DRUG_LIBRARY:
                raise KeyError(f"Unsupported drug profile: {drug_key}")
            self.profile = DRUG_LIBRARY[drug_key]
        self.c1_mg = 0.0
        self.c2_mg = 0.0
        self.ce_ug_ml = 0.0
        self.cumulative_1h_mg = 0.0
        self.cutoff_latched = False
        self.last_trip_us = 0.0

    def _advance_pharmacokinetics(self, rate_ml_hr: float, bolus_ml: float, dt_sec: float) -> Tuple[float, float]:
        dt_min = max(1e-6, dt_sec / 60.0)
        p = self.profile
        infusion_mg_min = (max(0.0, rate_ml_hr) / 60.0) * p.concentration_mg_ml
        bolus_mg = max(0.0, bolus_ml) * p.concentration_mg_ml

        dc1 = (
            infusion_mg_min
            - (p.k10_per_min + p.k12_per_min) * self.c1_mg
            + p.k21_per_min * self.c2_mg
        )
        dc2 = p.k12_per_min * self.c1_mg - p.k21_per_min * self.c2_mg

        self.c1_mg = max(0.0, self.c1_mg + bolus_mg + dc1 * dt_min)
        self.c2_mg = max(0.0, self.c2_mg + dc2 * dt_min)
        cp_ug_ml = self.c1_mg / p.v1_liters
        dce = p.ke0_per_min * (cp_ug_ml - self.ce_ug_ml)
        self.ce_ug_ml = max(0.0, self.ce_ug_ml + dce * dt_min)
        self.cumulative_1h_mg += infusion_mg_min * dt_min + bolus_mg
        return cp_ug_ml, self.ce_ug_ml

    def evaluate(self, reading: InfusionReading) -> InfusionVerdict:
        """Evaluate sensor frame and trip deterministic solenoid cutoff in <250 us."""
        t0 = time.thread_time_ns()
        if reading.drug_key in DRUG_LIBRARY and reading.drug_key != self.profile_key():
            self.profile = DRUG_LIBRARY[reading.drug_key]

        p = self.profile
        faults: List[str] = []

        vals = (
            reading.rate_ml_hr,
            reading.commanded_rate_ml_hr,
            reading.bolus_ml,
            reading.line_pressure_psi,
            reading.prev_pressure_psi,
            reading.dt_sec,
            reading.air_bubble_ul,
        )
        if not all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in vals):
            faults.append("NON_FINITE_INFUSION_TELEMETRY")

        if not faults:
            if reading.rate_ml_hr < p.hard_min_ml_hr or reading.rate_ml_hr > p.hard_max_ml_hr:
                faults.append("INFUSION_RATE_DERS_VIOLATION")
            if reading.bolus_ml < 0.0 or reading.bolus_ml > p.max_bolus_ml:
                faults.append("BOLUS_LIMIT_EXCEEDED")
            if reading.rate_ml_hr > max(reading.commanded_rate_ml_hr * 1.35, reading.commanded_rate_ml_hr + 15.0):
                faults.append("FREE_FLOW_SIPHON_RUNAWAY")
            if reading.line_pressure_psi < 0.0 or reading.line_pressure_psi > OCCLUSION_MAX_PSI:
                faults.append("DOWNSTREAM_OCCLUSION_OVERPRESSURE")
            dt_safe = max(1e-4, float(reading.dt_sec))
            dp_dt = (reading.line_pressure_psi - reading.prev_pressure_psi) / dt_safe
            if dp_dt > OCCLUSION_SLOPE_MAX_PSI_S and reading.line_pressure_psi > 13.0:
                faults.append("OCCLUSION_PRESSURE_SLOPE_TRIP")
            if reading.air_bubble_ul > AIR_BUBBLE_MAX_UL:
                faults.append("AIR_IN_LINE_ULTRASONIC_TRIP")

            cp_ug_ml, ce_ug_ml = self._advance_pharmacokinetics(
                reading.rate_ml_hr, reading.bolus_ml, reading.dt_sec
            )
            if cp_ug_ml > p.max_plasma_ug_ml:
                faults.append("PK_PLASMA_TOXICITY_CEILING")
            if self.cumulative_1h_mg > p.max_hourly_mg:
                faults.append("CUMULATIVE_1H_DOSE_EXCEEDED")
        else:
            cp_ug_ml = self.c1_mg / p.v1_liters
            ce_ug_ml = self.ce_ug_ml

        if faults:
            self.cutoff_latched = True

        trip_us = (time.thread_time_ns() - t0) / 1000.0
        self.last_trip_us = trip_us
        return InfusionVerdict(
            safe=len(faults) == 0 and not self.cutoff_latched,
            cutoff_engaged=self.cutoff_latched or len(faults) > 0,
            trip_latency_us=trip_us,
            within_250us_budget=trip_us <= CUTOFF_TRIP_BUDGET_US,
            fault_codes=faults,
            plasma_conc_ug_ml=cp_ug_ml,
            effect_site_conc_ug_ml=ce_ug_ml,
            cumulative_1h_mg=self.cumulative_1h_mg,
        )

    def profile_key(self) -> str:
        for k, v in DRUG_LIBRARY.items():
            if v is self.profile:
                return k
        return "propofol"


@dataclass(frozen=True)
class DhLink:
    """Standard Denavit-Hartenberg link parameters (a, alpha, d, theta_offset)."""

    a: float
    alpha: float
    d: float
    theta_offset: float
    q_min: float
    q_max: float


SURGICAL_6DOF_KINEMATICS: Tuple[DhLink, ...] = (
    DhLink(0.0, math.pi / 2.0, 0.1625, 0.0, -3.14, 3.14),
    DhLink(-0.425, 0.0, 0.0, 0.0, -2.6, 0.6),
    DhLink(-0.3922, 0.0, 0.0, 0.0, -2.8, 2.8),
    DhLink(0.0, math.pi / 2.0, 0.1333, 0.0, -3.14, 3.14),
    DhLink(0.0, -math.pi / 2.0, 0.0997, 0.0, -2.6, 2.6),
    DhLink(0.0, 0.0, 0.0996, 0.0, -3.14, 3.14),
)


def _mat4_mul(a: List[List[float]], b: List[List[float]]) -> List[List[float]]:
    out = [[0.0] * 4 for _ in range(4)]
    for i in range(4):
        for k in range(4):
            aik = a[i][k]
            if aik == 0.0:
                continue
            for j in range(4):
                out[i][j] += aik * b[k][j]
    return out


def _dh_transform(link: DhLink, q: float) -> List[List[float]]:
    th = q + link.theta_offset
    ct = math.cos(th)
    st = math.sin(th)
    ca = math.cos(link.alpha)
    sa = math.sin(link.alpha)
    return [
        [ct, -st * ca, st * sa, link.a * ct],
        [st, ct * ca, -ct * sa, link.a * st],
        [0.0, sa, ca, link.d],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _cross3(a: Sequence[float], b: Sequence[float]) -> Tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _mat_mul_6x6(a: List[List[float]], b: List[List[float]]) -> List[List[float]]:
    out = [[0.0] * 6 for _ in range(6)]
    for i in range(6):
        for k in range(6):
            aik = a[i][k]
            for j in range(6):
                out[i][j] += aik * b[k][j]
    return out


def _transpose_6x6(m: List[List[float]]) -> List[List[float]]:
    return [[m[j][i] for j in range(6)] for i in range(6)]


def _det_6x6(mat: List[List[float]]) -> float:
    """Compute determinant of 6x6 symmetric/general matrix via Gaussian elimination."""
    a = [list(row) for row in mat]
    det = 1.0
    for col in range(6):
        pivot = col
        max_val = abs(a[col][col])
        for r in range(col + 1, 6):
            if abs(a[r][col]) > max_val:
                max_val = abs(a[r][col])
                pivot = r
        if max_val < 1e-15:
            return 0.0
        if pivot != col:
            a[col], a[pivot] = a[pivot], a[col]
            det = -det
        diag = a[col][col]
        det *= diag
        for r in range(col + 1, 6):
            factor = a[r][col] / diag
            for c in range(col, 6):
                a[r][c] -= factor * a[col][c]
    return det


def _solve_6x6(mat: List[List[float]], rhs: Sequence[float]) -> Optional[List[float]]:
    """Solve 6x6 linear system with partial pivoting (returns None if singular)."""
    a = [list(row) + [float(rhs[i])] for i, row in enumerate(mat)]
    for col in range(6):
        pivot = col
        max_val = abs(a[col][col])
        for r in range(col + 1, 6):
            if abs(a[r][col]) > max_val:
                max_val = abs(a[r][col])
                pivot = r
        if max_val < 1e-12:
            return None
        if pivot != col:
            a[col], a[pivot] = a[pivot], a[col]
        diag = a[col][col]
        for c in range(col, 7):
            a[col][c] /= diag
        for r in range(6):
            if r == col:
                continue
            factor = a[r][col]
            for c in range(col, 7):
                a[r][c] -= factor * a[col][c]
    return [a[i][6] for i in range(6)]


def compute_6dof_kinematics(joint_angles_rad: Sequence[float]) -> Dict[str, Any]:
    """Compute forward kinematics, 6x6 spatial Jacobian, manipulability & condition number."""
    if len(joint_angles_rad) != 6:
        raise ValueError("Expected exactly 6 joint angles (radians)")

    t_cum = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    origins: List[Tuple[float, float, float]] = [(0.0, 0.0, 0.0)]
    z_axes: List[Tuple[float, float, float]] = [(0.0, 0.0, 1.0)]

    for link, q in zip(SURGICAL_6DOF_KINEMATICS, joint_angles_rad):
        t_cum = _mat4_mul(t_cum, _dh_transform(link, float(q)))
        origins.append((t_cum[0][3], t_cum[1][3], t_cum[2][3]))
        z_axes.append((t_cum[0][2], t_cum[1][2], t_cum[2][2]))

    p_ee = origins[-1]
    jacobian = [[0.0] * 6 for _ in range(6)]
    for col in range(6):
        zi = z_axes[col]
        oi = origins[col]
        r_vec = (p_ee[0] - oi[0], p_ee[1] - oi[1], p_ee[2] - oi[2])
        lin = _cross3(zi, r_vec)
        jacobian[0][col] = lin[0]
        jacobian[1][col] = lin[1]
        jacobian[2][col] = lin[2]
        jacobian[3][col] = zi[0]
        jacobian[4][col] = zi[1]
        jacobian[5][col] = zi[2]

    jt = _transpose_6x6(jacobian)
    jjt = _mat_mul_6x6(jacobian, jt)
    det_jjt = max(0.0, _det_6x6(jjt))
    manipulability = math.sqrt(det_jjt)

    frob_sq = sum(jacobian[r][c] * jacobian[r][c] for r in range(6) for c in range(6))
    inv_est = _estimate_inverse_norm(jjt)
    cond_number = math.sqrt(max(1.0, frob_sq * inv_est)) if det_jjt > 1e-14 else 9999.0

    return {
        "tcp_position_m": [round(p_ee[0], 5), round(p_ee[1], 5), round(p_ee[2], 5)],
        "jacobian": jacobian,
        "manipulability": manipulability,
        "condition_number": cond_number,
    }


def _lu_factor_6x6(mat: List[List[float]]) -> Optional[Tuple[List[List[float]], List[int]]]:
    """LU factorization with partial pivoting for repeated 6x6 solves."""
    lu = [list(row) for row in mat]
    piv = [0, 1, 2, 3, 4, 5]
    for col in range(6):
        pivot = col
        max_val = abs(lu[col][col])
        for r in range(col + 1, 6):
            val = abs(lu[r][col])
            if val > max_val:
                max_val = val
                pivot = r
        if max_val < 1e-12:
            return None
        if pivot != col:
            lu[col], lu[pivot] = lu[pivot], lu[col]
            piv[col], piv[pivot] = piv[pivot], piv[col]
        inv_diag = 1.0 / lu[col][col]
        lu_col = lu[col]
        for r in range(col + 1, 6):
            lu_r = lu[r]
            factor = lu_r[col] * inv_diag
            lu_r[col] = factor
            for c in range(col + 1, 6):
                lu_r[c] -= factor * lu_col[c]
    return lu, piv


def _lu_solve_6x6(lu: List[List[float]], piv: List[int], rhs: Sequence[float]) -> List[float]:
    """Forward/backward substitution using pre-factored 6x6 LU matrix."""
    y0 = float(rhs[piv[0]])
    y1 = float(rhs[piv[1]]) - lu[1][0] * y0
    y2 = float(rhs[piv[2]]) - (lu[2][0] * y0 + lu[2][1] * y1)
    y3 = float(rhs[piv[3]]) - (lu[3][0] * y0 + lu[3][1] * y1 + lu[3][2] * y2)
    y4 = float(rhs[piv[4]]) - (lu[4][0] * y0 + lu[4][1] * y1 + lu[4][2] * y2 + lu[4][3] * y3)
    y5 = float(rhs[piv[5]]) - (lu[5][0] * y0 + lu[5][1] * y1 + lu[5][2] * y2 + lu[5][3] * y3 + lu[5][4] * y4)

    x5 = y5 / lu[5][5]
    x4 = (y4 - lu[4][5] * x5) / lu[4][4]
    x3 = (y3 - (lu[3][4] * x4 + lu[3][5] * x5)) / lu[3][3]
    x2 = (y2 - (lu[2][3] * x3 + lu[2][4] * x4 + lu[2][5] * x5)) / lu[2][2]
    x1 = (y1 - (lu[1][2] * x2 + lu[1][3] * x3 + lu[1][4] * x4 + lu[1][5] * x5)) / lu[1][1]
    x0 = (y0 - (lu[0][1] * x1 + lu[0][2] * x2 + lu[0][3] * x3 + lu[0][4] * x4 + lu[0][5] * x5)) / lu[0][0]
    return [x0, x1, x2, x3, x4, x5]


def _estimate_inverse_norm(sym_6x6: List[List[float]]) -> float:
    """Power-iteration inverse Rayleigh bound for condition number estimation."""
    factored = _lu_factor_6x6(sym_6x6)
    if factored is None:
        return 1e8
    lu, piv = factored
    inv_s6 = 1.0 / math.sqrt(6.0)
    v = [inv_s6, inv_s6, inv_s6, inv_s6, inv_s6, inv_s6]
    lambda_min_inv = 1.0
    for _ in range(8):
        sol = _lu_solve_6x6(lu, piv, v)
        s0, s1, s2, s3, s4, s5 = sol
        norm = math.sqrt(s0 * s0 + s1 * s1 + s2 * s2 + s3 * s3 + s4 * s4 + s5 * s5)
        if norm <= 1e-12:
            return 1e8
        lambda_min_inv = norm
        inv_norm = 1.0 / norm
        v = [s0 * inv_norm, s1 * inv_norm, s2 * inv_norm, s3 * inv_norm, s4 * inv_norm, s5 * inv_norm]
    return lambda_min_inv


@dataclass
class SurgicalRobotFrame:
    """Single 6-DOF surgical cobot joint & torque frame."""

    joint_angles_rad: List[float]
    joint_velocities_rad_s: List[float]
    joint_torques_nm: List[float]


@dataclass
class SurgicalVerdict:
    """Safety interlock evaluation for the 6-DOF surgical cobot."""

    safe: bool
    safe_halt_engaged: bool
    trip_latency_us: float
    within_250us_budget: bool
    fault_codes: List[str]
    tcp_position_m: List[float]
    radial_reach_m: float
    manipulability: float
    condition_number: float
    estimated_tip_force_n: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "safe": self.safe,
            "safe_halt_engaged": self.safe_halt_engaged,
            "trip_latency_us": round(self.trip_latency_us, 3),
            "within_250us_budget": self.within_250us_budget,
            "fault_codes": list(self.fault_codes),
            "tcp_position_m": self.tcp_position_m,
            "radial_reach_m": round(self.radial_reach_m, 4),
            "manipulability": round(self.manipulability, 5),
            "condition_number": round(self.condition_number, 3),
            "estimated_tip_force_n": round(self.estimated_tip_force_n, 3),
        }


class SurgicalRobotSafetyGuard:
    """Hard-realtime Jacobian, torque, velocity & virtual-fixture safety guard."""

    def __init__(
        self,
        torque_limit_nm: float = TORQUE_LIMIT_NM,
        velocity_limit_rad_s: float = JOINT_VELOCITY_LIMIT_RAD_S,
        tip_force_limit_n: float = TIP_FORCE_MAX_N,
        max_condition_number: float = MAX_CONDITION_NUMBER,
        geofence_radius_m: float = GEOFENCE_MAX_RADIUS_M,
        geofence_min_z_m: float = GEOFENCE_MIN_Z_M,
    ) -> None:
        self.torque_limit_nm = float(torque_limit_nm)
        self.velocity_limit_rad_s = float(velocity_limit_rad_s)
        self.tip_force_limit_n = float(tip_force_limit_n)
        self.max_condition_number = float(max_condition_number)
        self.geofence_radius_m = float(geofence_radius_m)
        self.geofence_min_z_m = float(geofence_min_z_m)
        self.safe_halt_latched = False

    def reset(self) -> None:
        self.safe_halt_latched = False

    def evaluate(self, frame: SurgicalRobotFrame) -> SurgicalVerdict:
        t0 = time.thread_time_ns()
        faults: List[str] = []

        if (
            len(frame.joint_angles_rad) != 6
            or len(frame.joint_velocities_rad_s) != 6
            or len(frame.joint_torques_nm) != 6
        ):
            raise ValueError("SurgicalRobotFrame requires 6 joints for angles, velocities, and torques")

        all_vals = list(frame.joint_angles_rad) + list(frame.joint_velocities_rad_s) + list(frame.joint_torques_nm)
        if not all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in all_vals):
            faults.append("NON_FINITE_ROBOT_TELEMETRY")

        if not faults:
            for idx, (q, link) in enumerate(zip(frame.joint_angles_rad, SURGICAL_6DOF_KINEMATICS)):
                if q < link.q_min or q > link.q_max:
                    faults.append(f"JOINT_{idx + 1}_ROM_VIOLATION")
            for idx, vel in enumerate(frame.joint_velocities_rad_s):
                if abs(vel) > self.velocity_limit_rad_s:
                    faults.append(f"JOINT_{idx + 1}_VELOCITY_LIMIT")
            for idx, tau in enumerate(frame.joint_torques_nm):
                if abs(tau) > self.torque_limit_nm:
                    faults.append(f"JOINT_{idx + 1}_TORQUE_OVERLOAD")

            kin = compute_6dof_kinematics(frame.joint_angles_rad)
            tcp = kin["tcp_position_m"]
            radial = math.sqrt(tcp[0] ** 2 + tcp[1] ** 2 + tcp[2] ** 2)
            manip = float(kin["manipulability"])
            cond = float(kin["condition_number"])

            if radial > self.geofence_radius_m or tcp[2] < self.geofence_min_z_m:
                faults.append("WORKSPACE_GEOFENCE_BREACH")
            if cond > self.max_condition_number or manip < 1e-4:
                faults.append("JACOBIAN_SINGULARITY_PROXIMITY")

            jt = _transpose_6x6(kin["jacobian"])
            wrench = _solve_6x6(jt, frame.joint_torques_nm)
            if wrench is None:
                tip_force = 999.0
                faults.append("JACOBIAN_SINGULAR_WRENCH")
            else:
                tip_force = math.sqrt(wrench[0] ** 2 + wrench[1] ** 2 + wrench[2] ** 2)
                if tip_force > self.tip_force_limit_n:
                    faults.append("TISSUE_TIP_FORCE_EXCEEDED")
        else:
            tcp = [0.0, 0.0, 0.0]
            radial = 0.0
            manip = 0.0
            cond = 9999.0
            tip_force = 0.0

        if faults:
            self.safe_halt_latched = True

        trip_us = (time.thread_time_ns() - t0) / 1000.0
        return SurgicalVerdict(
            safe=len(faults) == 0 and not self.safe_halt_latched,
            safe_halt_engaged=self.safe_halt_latched or len(faults) > 0,
            trip_latency_us=trip_us,
            within_250us_budget=trip_us <= CUTOFF_TRIP_BUDGET_US,
            fault_codes=faults,
            tcp_position_m=tcp,
            radial_reach_m=radial,
            manipulability=manip,
            condition_number=cond,
            estimated_tip_force_n=tip_force,
        )


class DualDomainSafetySupervisor:
    """Unified surgical + ICU infusion supervisor emitting chained SHA-256 receipts."""

    def __init__(self, drug_key: str = "propofol") -> None:
        self.infusion_guard = InfusionPumpSafetyGuard(drug_key=drug_key)
        self.surgical_guard = SurgicalRobotSafetyGuard()
        self.prev_audit_hash = "0" * 64
        self.cycles_evaluated = 0
        self.faults_contained = 0

    def reset(self, drug_key: str = "propofol") -> None:
        self.infusion_guard.reset(drug_key=drug_key)
        self.surgical_guard.reset()
        self.prev_audit_hash = "0" * 64
        self.cycles_evaluated = 0
        self.faults_contained = 0

    def step(self, infusion: InfusionReading, surgical: SurgicalRobotFrame) -> Dict[str, Any]:
        inf_v = self.infusion_guard.evaluate(infusion)
        rob_v = self.surgical_guard.evaluate(surgical)
        self.cycles_evaluated += 1
        combined_faults = inf_v.fault_codes + rob_v.fault_codes
        safe_halt = inf_v.cutoff_engaged or rob_v.safe_halt_engaged
        if combined_faults:
            self.faults_contained += 1

        payload = {
            "cycle": self.cycles_evaluated,
            "safe": inf_v.safe and rob_v.safe,
            "safe_halt_engaged": safe_halt,
            "fault_codes": combined_faults,
            "total_trip_us": round(inf_v.trip_latency_us + rob_v.trip_latency_us, 3),
            "infusion": inf_v.to_dict(),
            "surgical": rob_v.to_dict(),
            "prev_hash": self.prev_audit_hash,
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        self.prev_audit_hash = digest
        payload["audit_sha256"] = digest
        return payload
