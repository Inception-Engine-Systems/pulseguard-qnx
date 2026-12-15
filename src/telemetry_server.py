"""Zero-Dependency HTTP + JSON-RPC 2.0 Telemetry Cockpit Server.

Exposes REST & JSON-RPC 2.0 endpoints backed by the compiled C11 RTOS watchdog
binary (`bin/pulseguard_rtos`), the 256-level QNX microkernel simulator, and the
dual-domain surgical & ICU infusion safety supervisor:
  - GET  /healthz
  - GET  /api/scenarios
  - POST /api/run
  - POST /api/fault-inject
  - POST /rpc
Also serves static cockpit files from `web/` safely with path traversal guards.
"""

from __future__ import annotations

import gc
import json
import math
import mimetypes
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from src.medical_safety_envelopes import (
    CUTOFF_TRIP_BUDGET_US,
    DRUG_LIBRARY,
    DualDomainSafetySupervisor,
    InfusionReading,
    SurgicalRobotFrame,
)
from src.rtos_microkernel_sim import (
    DeadlockDetectedError,
    QnxMicrokernelSimulator,
    simulate_priority_inversion_scenario,
)
from src.safety_verifier import DEADLINE_BUDGET_US, verify_rtos_telemetry
from src.telemetry_bridge import BINARY_PATH, run_rtos_binary
from src.wcet_jitter_analyzer import (
    analyze_aps_overload_resilience,
    default_pulseguard_taskset,
    prove_rta_schedulability,
    summarize_latencies,
)


ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "web"
BENCHMARKS_JSON = ROOT_DIR / "benchmarks" / "benchmark_results.json"
QNX8_BENCHMARKS_JSON = ROOT_DIR / "benchmarks" / "qnx8_neutrino_target_results.json"
MAX_BODY_BYTES = 262_144


SCENARIOS: Dict[str, Dict[str, Any]] = {
    "nominal_laparoscopic": {
        "id": "nominal_laparoscopic",
        "title": "Nominal Laparoscopic + Propofol TCI",
        "description": "Balanced 6-DOF surgical suturing and 24 mL/hr Propofol infusion within 500 us QNX deadline.",
        "drug_key": "propofol",
        "cycles": 250,
        "inject_torque_fault": False,
        "inject_infusion_fault": False,
        "inject_occlusion_fault": False,
        "inject_velocity_fault": False,
        "inject_prio_inversion": False,
        "disable_prio_inherit": False,
    },
    "torque_overload": {
        "id": "torque_overload",
        "title": "Cobot Joint Torque Overload (+27.4 Nm)",
        "description": "Injects +27.4 Nm elbow motor spike exceeding +/-18.0 Nm surgical tissue torque envelope.",
        "drug_key": "propofol",
        "cycles": 250,
        "inject_torque_fault": True,
        "inject_infusion_fault": False,
        "inject_occlusion_fault": False,
        "inject_velocity_fault": False,
        "inject_prio_inversion": False,
        "disable_prio_inherit": False,
    },
    "infusion_free_flow": {
        "id": "infusion_free_flow",
        "title": "ICU Infusion Free-Flow Runaway (165 mL/hr)",
        "description": "Simulates gravity siphon valve failure driving Propofol above 120 mL/hr DERS ceiling.",
        "drug_key": "propofol",
        "cycles": 250,
        "inject_torque_fault": False,
        "inject_infusion_fault": True,
        "inject_occlusion_fault": False,
        "inject_velocity_fault": False,
        "inject_prio_inversion": False,
        "disable_prio_inherit": False,
    },
    "occlusion_air_line": {
        "id": "occlusion_air_line",
        "title": "Downstream Occlusion + Air-in-Line Trip",
        "description": "Triggers 24.6 psi catheter occlusion + 110 uL ultrasonic air bubble cutoff in <250 us.",
        "drug_key": "norepinephrine",
        "cycles": 250,
        "inject_torque_fault": False,
        "inject_infusion_fault": False,
        "inject_occlusion_fault": True,
        "inject_velocity_fault": False,
        "inject_prio_inversion": False,
        "disable_prio_inherit": False,
    },
    "prio_inversion_guarded": {
        "id": "prio_inversion_guarded",
        "title": "Priority Inversion Contention (PI Active)",
        "description": "Low-priority logger contends with high-priority 240 watchdog while network thread preempts; PTHREAD_PRIO_INHERIT bounds wait.",
        "drug_key": "propofol",
        "cycles": 250,
        "inject_torque_fault": False,
        "inject_infusion_fault": False,
        "inject_occlusion_fault": False,
        "inject_velocity_fault": False,
        "inject_prio_inversion": True,
        "disable_prio_inherit": False,
    },
    "prio_inversion_unguarded": {
        "id": "prio_inversion_unguarded",
        "title": "Priority Inversion Contention (PI Disabled)",
        "description": "Baseline contrast with PTHREAD_PRIO_NONE demonstrating unbounded inversion breaching 500 us hard deadline.",
        "drug_key": "propofol",
        "cycles": 250,
        "inject_torque_fault": False,
        "inject_infusion_fault": False,
        "inject_occlusion_fault": False,
        "inject_velocity_fault": False,
        "inject_prio_inversion": True,
        "disable_prio_inherit": True,
    },
}


class PulseGuardEngineState:
    """Thread-safe backend execution coordinator for REST & JSON-RPC handlers."""

    def __init__(self, binary_path: Path = BINARY_PATH) -> None:
        self.binary_path = binary_path
        self.started_at = time.time()
        self.lock = threading.Lock()
        self.run_count = 0
        self.fault_injections = 0

    def health_payload(self) -> Dict[str, Any]:
        return {
            "status": "ok",
            "service": "pulseguard-qnx",
            "version": "2.0.0",
            "binary_ready": self.binary_path.exists(),
            "uptime_s": round(time.time() - self.started_at, 2),
            "runs_completed": self.run_count,
            "fault_injections": self.fault_injections,
            "deadline_us": DEADLINE_BUDGET_US,
            "cutoff_budget_us": CUTOFF_TRIP_BUDGET_US,
        }

    def execute_scenario(self, scenario_id: str, cycles_override: Optional[int] = None) -> Dict[str, Any]:
        cfg = SCENARIOS.get(scenario_id)
        if cfg is None:
            raise KeyError(f"Unknown scenario_id: {scenario_id}")

        cycles = int(cycles_override if cycles_override is not None else cfg["cycles"])
        cycles = max(32, min(20000, cycles))

        with self.lock:
            c_tel = run_rtos_binary(
                cycles=cycles,
                inject_torque_fault=bool(cfg["inject_torque_fault"]),
                inject_infusion_fault=bool(cfg["inject_infusion_fault"]),
                inject_occlusion_fault=bool(cfg["inject_occlusion_fault"]),
                inject_velocity_fault=bool(cfg["inject_velocity_fault"]),
                inject_prio_inversion=bool(cfg["inject_prio_inversion"]),
                disable_prio_inherit=bool(cfg["disable_prio_inherit"]),
                emit_frames=True,
                binary_path=self.binary_path,
            )
            self.run_count += 1

        ver_report = verify_rtos_telemetry(c_tel)
        supervisor = DualDomainSafetySupervisor(drug_key=str(cfg["drug_key"]))
        frames_out: List[Dict[str, Any]] = []
        raw_frames = c_tel.get("frames") or []
        if raw_frames:
            fault_rfs = [rf for rf in raw_frames if int(rf.get("status", 0)) != 0]
            fault_cycles = {int(rf.get("cycle", -1)) for rf in fault_rfs}
            nom_rfs = [rf for rf in raw_frames if int(rf.get("cycle", -1)) not in fault_cycles]
            slots = max(16, 64 - len(fault_rfs))
            selected_raw = sorted(nom_rfs[:slots] + fault_rfs, key=lambda r: int(r.get("cycle", 0)))
        else:
            selected_raw = [{} for _ in range(64)]

        for idx, rf in enumerate(selected_raw):
            phase = idx * 0.14
            torque_j0 = float(rf.get("torque_nm", 6.2 + 3.1 * math.sin(phase)))
            vel_j0 = float(rf.get("velocity_rad_s", 0.55 + 0.35 * math.cos(phase)))
            inf_rate = float(rf.get("infusion_ml_hr", 24.0 + 3.5 * math.cos(phase)))
            occ_psi = float(rf.get("occlusion_psi", 5.2 + 1.1 * math.sin(phase)))
            air_ul = 110.0 if (scenario_id == "occlusion_air_line" and idx == 32) else 1.5
            cmd_rate = inf_rate if inf_rate <= 120.0 else 24.0
            prev_p = occ_psi if occ_psi <= 18.5 else 5.2
            rob_j0 = torque_j0 if abs(torque_j0) > 18.0 else round(torque_j0 * 0.45, 3)

            inf = InfusionReading(
                rate_ml_hr=inf_rate,
                commanded_rate_ml_hr=cmd_rate,
                bolus_ml=0.0,
                line_pressure_psi=occ_psi,
                prev_pressure_psi=prev_p,
                dt_sec=0.05,
                air_bubble_ul=air_ul,
                drug_key=str(cfg["drug_key"]),
            )
            rob = SurgicalRobotFrame(
                joint_angles_rad=[0.18 + 0.08 * math.sin(phase), -1.12, 1.32, -0.45, 0.72, 0.25],
                joint_velocities_rad_s=[vel_j0, 0.2, -0.15, 0.1, 0.05, 0.1],
                joint_torques_nm=[rob_j0, -1.6, 1.8, 0.9, 0.6, 0.3],
            )
            res = supervisor.step(inf, rob)
            frames_out.append(
                {
                    "cycle": int(rf.get("cycle", idx * 4)),
                    "torque_nm": round(torque_j0, 2),
                    "velocity_rad_s": round(vel_j0, 2),
                    "infusion_ml_hr": round(inf_rate, 2),
                    "occlusion_psi": round(occ_psi, 2),
                    "latency_us": round(float(rf.get("latency_us", res["total_trip_us"])), 3),
                    "plasma_ug_ml": res["infusion"]["plasma_conc_ug_ml"],
                    "condition_number": res["surgical"]["condition_number"],
                    "tip_force_n": res["surgical"]["estimated_tip_force_n"],
                    "fault_codes": res["fault_codes"],
                    "status": res["fault_codes"][0] if res["fault_codes"] else "NOMINAL",
                    "safe_halt": res["safe_halt_engaged"],
                }
            )

        inv_sim = simulate_priority_inversion_scenario(
            prio_inherit_enabled=not bool(cfg["disable_prio_inherit"])
        )
        rta = prove_rta_schedulability(
            default_pulseguard_taskset(prio_inherit_enabled=not bool(cfg["disable_prio_inherit"]))
        )

        return {
            "scenario": cfg,
            "telemetry": c_tel,
            "verification": ver_report,
            "microkernel_inversion": inv_sim,
            "rta_schedulability": rta,
            "frames": frames_out,
            "audit_sha256": supervisor.prev_audit_hash,
        }

    def inject_custom_fault(self, params: Dict[str, Any]) -> Dict[str, Any]:
        fault_type = str(params.get("fault_type", "torque")).lower()
        drug_key = str(params.get("drug_key", "propofol"))
        if drug_key not in DRUG_LIBRARY:
            drug_key = "propofol"

        supervisor = DualDomainSafetySupervisor(drug_key=drug_key)
        torque = [float(params.get("torque_nm", 6.5)), 2.5, -2.0, 1.1, 0.8, 0.4]
        vel = [float(params.get("velocity_rad_s", 0.6)), 0.2, 0.1, 0.1, 0.05, 0.05]
        angles = [0.15, -1.15, 1.35, -0.45, 0.72, 0.25]
        rate = float(params.get("infusion_ml_hr", 24.0))
        cmd_rate = float(params.get("commanded_rate_ml_hr", 24.0))
        pressure = float(params.get("occlusion_psi", 5.0))
        air_ul = float(params.get("air_bubble_ul", 1.0))
        bolus_ml = float(params.get("bolus_ml", 0.0))

        extra: Dict[str, Any] = {}

        if fault_type == "torque":
            torque[0] = float(params.get("torque_nm", 28.4))
            c_tel = run_rtos_binary(cycles=120, inject_torque_fault=True, binary_path=self.binary_path)
        elif fault_type == "infusion":
            rate = float(params.get("infusion_ml_hr", 168.0))
            c_tel = run_rtos_binary(cycles=120, inject_infusion_fault=True, binary_path=self.binary_path)
        elif fault_type == "occlusion":
            pressure = float(params.get("occlusion_psi", 24.8))
            c_tel = run_rtos_binary(cycles=120, inject_occlusion_fault=True, binary_path=self.binary_path)
        elif fault_type == "velocity":
            vel[0] = float(params.get("velocity_rad_s", 3.6))
            c_tel = run_rtos_binary(cycles=120, inject_velocity_fault=True, binary_path=self.binary_path)
        elif fault_type == "air_bubble":
            air_ul = float(params.get("air_bubble_ul", 140.0))
            c_tel = run_rtos_binary(cycles=120, binary_path=self.binary_path)
        elif fault_type == "geofence":
            angles = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            c_tel = run_rtos_binary(cycles=120, binary_path=self.binary_path)
        elif fault_type == "bolus":
            bolus_ml = float(params.get("bolus_ml", 30.0))
            c_tel = run_rtos_binary(cycles=120, binary_path=self.binary_path)
        elif fault_type == "deadlock":
            sim = QnxMicrokernelSimulator()
            t1 = sim.create_thread("pump_srv", priority=200)
            t2 = sim.create_thread("arm_srv", priority=210)
            m1 = sim.create_mutex("bus_a")
            m2 = sim.create_mutex("bus_b")
            sim.mutex_lock(t1.tid, m1.mutex_id)
            sim.mutex_lock(t2.tid, m2.mutex_id)
            sim.mutex_lock(t1.tid, m2.mutex_id, raise_on_deadlock=False)
            caught_cycle: List[int] = []
            try:
                sim.mutex_lock(t2.tid, m1.mutex_id, raise_on_deadlock=True)
            except DeadlockDetectedError as exc:
                caught_cycle = exc.cycle_tids
            extra["deadlock_cycle_tids"] = caught_cycle
            c_tel = run_rtos_binary(cycles=120, inject_prio_inversion=True, binary_path=self.binary_path)
        else:
            c_tel = run_rtos_binary(cycles=120, binary_path=self.binary_path)

        gc_was_enabled = gc.isenabled()
        gc.disable()
        try:
            step_res = supervisor.step(
                InfusionReading(
                    rate_ml_hr=rate,
                    commanded_rate_ml_hr=cmd_rate,
                    bolus_ml=bolus_ml,
                    line_pressure_psi=pressure,
                    prev_pressure_psi=5.0,
                    dt_sec=0.01,
                    air_bubble_ul=air_ul,
                    drug_key=drug_key,
                ),
                SurgicalRobotFrame(
                    joint_angles_rad=angles,
                    joint_velocities_rad_s=vel,
                    joint_torques_nm=torque,
                ),
            )
        finally:
            if gc_was_enabled:
                gc.enable()

        with self.lock:
            self.fault_injections += 1

        return {
            "fault_type": fault_type,
            "contained": bool(step_res["safe_halt_engaged"] or extra.get("deadlock_cycle_tids")),
            "cutoff_within_250us": float(step_res["total_trip_us"]) <= CUTOFF_TRIP_BUDGET_US,
            "supervisor_verdict": step_res,
            "rtos_telemetry": c_tel,
            "extra": extra,
        }

    def handle_rpc(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "pulseguard.runScenario":
            sid = str(params.get("scenario_id", "nominal_laparoscopic"))
            cycles = params.get("cycles")
            return self.execute_scenario(sid, int(cycles) if cycles is not None else None)
        if method == "pulseguard.injectFault":
            return self.inject_custom_fault(params)
        if method == "pulseguard.verifyTelemetry":
            return verify_rtos_telemetry(params)
        if method == "pulseguard.inspectKernelState":
            return {
                "aps_overload_resilience": analyze_aps_overload_resilience(ticks=300),
                "pi_comparison": {
                    "enabled": simulate_priority_inversion_scenario(prio_inherit_enabled=True),
                    "disabled": simulate_priority_inversion_scenario(prio_inherit_enabled=False),
                },
                "rta_schedulability": prove_rta_schedulability(default_pulseguard_taskset(True)),
            }
        if method == "pulseguard.getSafetyLimits":
            return {
                "deadline_us": DEADLINE_BUDGET_US,
                "cutoff_budget_us": CUTOFF_TRIP_BUDGET_US,
                "torque_limit_nm": 18.0,
                "joint_velocity_limit_rad_s": 2.2,
                "occlusion_max_psi": 18.5,
                "drugs": {
                    k: {
                        "name": d.name,
                        "hard_min_ml_hr": d.hard_min_ml_hr,
                        "hard_max_ml_hr": d.hard_max_ml_hr,
                        "max_bolus_ml": d.max_bolus_ml,
                        "max_plasma_ug_ml": d.max_plasma_ug_ml,
                    }
                    for k, d in DRUG_LIBRARY.items()
                },
            }
        if method == "pulseguard.runBenchmarkSuite":
            if BENCHMARKS_JSON.is_file():
                payload = json.loads(BENCHMARKS_JSON.read_text(encoding="utf-8"))
                if QNX8_BENCHMARKS_JSON.is_file():
                    qnx8_data = json.loads(QNX8_BENCHMARKS_JSON.read_text(encoding="utf-8"))
                    payload["qnx8_target"] = qnx8_data.get("headline_metrics", {})
                return payload
            lat_sample = [14.2, 16.5, 19.1, 21.4, 15.8]
            return {
                "status": "inline_summary",
                "sample_distribution": summarize_latencies(lat_sample).to_dict(),
            }
        raise ValueError(f"Method not found: {method}")


class PulseGuardRequestHandler(BaseHTTPRequestHandler):
    """HTTP + JSON-RPC 2.0 request handler serving PulseGuard cockpit and APIs."""

    server_version = "PulseGuardQNX/2.0"

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def engine(self) -> PulseGuardEngineState:
        return self.server.engine  # type: ignore[attr-defined]

    def _send_json(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("Payload size exceeds maximum allowed limit")
        if length == 0:
            return {}
        body = self.rfile.read(length)
        parsed = json.loads(body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def _serve_static(self, req_path: str) -> None:
        clean = req_path.split("?", 1)[0]
        if clean in ("/", "/index.html", "/web", "/web/", "/web/index.html"):
            rel = "index.html"
        elif clean.startswith("/web/"):
            rel = clean[len("/web/"):]
        else:
            rel = clean.lstrip("/")

        web_root = WEB_DIR.resolve()
        candidate = (web_root / rel).resolve()
        if web_root != candidate and web_root not in candidate.parents:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden path"})
            return
        if not candidate.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Asset not found"})
            return

        if candidate.name == "index.html":
            html = candidate.read_text(encoding="utf-8")
            bootstrap = "<script>window.__PULSEGUARD_BACKEND__ = true;</script>"
            if "<!--PG_RUNTIME_BOOTSTRAP-->" in html:
                html = html.replace("<!--PG_RUNTIME_BOOTSTRAP-->", bootstrap, 1)
            else:
                html = html.replace("</head>", f"{bootstrap}\n</head>", 1)
            data = html.encode("utf-8")
            ctype = "text/html; charset=utf-8"
        else:
            data = candidate.read_bytes()
            guessed, _ = mimetypes.guess_type(str(candidate))
            if candidate.suffix == ".mjs":
                ctype = "application/javascript; charset=utf-8"
            elif candidate.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            else:
                ctype = guessed or "application/octet-stream"

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            self._send_json(HTTPStatus.OK, self.engine.health_payload())
            return
        if parsed.path == "/api/scenarios":
            self._send_json(HTTPStatus.OK, {"scenarios": list(SCENARIOS.values())})
            return
        if parsed.path == "/api/benchmarks":
            self._send_json(HTTPStatus.OK, self.engine.handle_rpc("pulseguard.runBenchmarkSuite", {}))
            return
        self._serve_static(parsed.path)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/api/run":
            sid = str(body.get("scenario_id", "nominal_laparoscopic"))
            cycles = body.get("cycles")
            try:
                res = self.engine.execute_scenario(sid, int(cycles) if cycles is not None else None)
                self._send_json(HTTPStatus.OK, res)
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if parsed.path == "/api/fault-inject":
            try:
                res = self.engine.inject_custom_fault(body)
                self._send_json(HTTPStatus.OK, res)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/rpc":
            req_id = body.get("id")
            method = str(body.get("method", ""))
            params = body.get("params") or {}
            if body.get("jsonrpc") != "2.0" or not method or not isinstance(params, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
                    },
                )
                return
            try:
                result = self.engine.handle_rpc(method, params)
                self._send_json(HTTPStatus.OK, {"jsonrpc": "2.0", "id": req_id, "result": result})
            except ValueError as exc:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": str(exc)},
                    },
                )
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": str(exc)},
                    },
                )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {parsed.path}"})


def create_server(
    host: str = "127.0.0.1",
    port: int = 8081,
    binary_path: Path = BINARY_PATH,
) -> Tuple[ThreadingHTTPServer, PulseGuardEngineState]:
    """Create configured ThreadingHTTPServer bound to host:port."""
    srv = ThreadingHTTPServer((host, port), PulseGuardRequestHandler)
    engine = PulseGuardEngineState(binary_path=binary_path)
    srv.engine = engine  # type: ignore[attr-defined]
    return srv, engine


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run PulseGuard QNX v2.0 HTTP & JSON-RPC Cockpit Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()

    srv, _ = create_server(args.host, args.port)
    print(f"PulseGuard QNX v2.0 Telemetry Server listening on http://{args.host}:{args.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
