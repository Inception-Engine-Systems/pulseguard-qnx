# PulseGuard QNX v2.0

**Deterministic QNX Neutrino 8.0 Medical Infusion & 6-DOF Surgical Cobot Safety Watchdog**

PulseGuard QNX is a dual-domain hard-real-time safety arbiter built for **BlackBerry QNX Neutrino 8.0** and **Raspberry Pi 5**. It protects intensive-care pharmacokinetic infusion pumps and 6-DOF surgical collaborative robots inside a strict **500 us cycle deadline** and **<250 us solenoid cutoff budget**, isolating priority-inversion stalls, circular mutex deadlocks, joint torque spikes, Jacobian singularities, and downstream line occlusions before harm reaches a patient.

## Quick Links for Judges

- **Live Telemetry Cockpit (Zero Login)**: https://inception-engine-systems.github.io/pulseguard-qnx/
- **Public YouTube Demo Video**: https://youtu.be/XWuDlOs-FV0 (`1920x1080`, 30 fps H.264 + Kokoro TTS AAC audio, 83.4s, combining live QNX Neutrino 8.0.0 QEMU target execution and the Medical Oscilloscope cockpit; source asset in [`demo/pulseguard_qnx_demo.mp4`](./demo/pulseguard_qnx_demo.mp4))
- **QNX Neutrino 8.0 (QEMU & Raspberry Pi 5) Deployment Guide**: [`TUTORIAL_RPI5_QNX8.md`](./TUTORIAL_RPI5_QNX8.md)
- **Automated Verification**: `make test` (compiles strict C11 binary with `-Werror` and runs all 36 `unittest` cases)
- **Empirical Benchmark Runner**: `python3 benchmarks/run_benchmarks.py` (host C11 + 40-fault suite) and [`benchmarks/qnx8_neutrino_target_results.json`](./benchmarks/qnx8_neutrino_target_results.json) (live QNX Neutrino 8.0.0 QEMU target receipt)

---

## Empirical Benchmarks & Schedulability Proof

All benchmarks below were executed directly against the compiled C11 binary (`bin/pulseguard_rtos`), the 256-level QNX microkernel simulator (`src/rtos_microkernel_sim.py`), and the dual-domain safety supervisor (`src/medical_safety_envelopes.py`). Raw results are persisted in [`benchmarks/benchmark_results.json`](./benchmarks/benchmark_results.json).

| Benchmark Suite | Scale / Scope | Latency (p50 / p95 / p99 / Max) | Safety & Deadline Compliance |
| :--- | :--- | :--- | :--- |
| **Compiled C11 Arbiter (`bin/pulseguard_rtos`)** | 10,000 cycles | 0.102 us / 0.129 us / 0.140 us / 7.583 us | **0 misses** vs 500 us deadline (100.0% pass) |
| **Priority Inversion (`PTHREAD_PRIO_INHERIT` ON)** | 2,000 contended cycles | 26.731 us max contention bound | **0 misses** |
| **Unguarded Baseline (`PTHREAD_PRIO_NONE` OFF)** | 2,000 contended cycles | 808.070 us max inversion stall | **Deadline breached (>500 us)** |
| **Priority Inheritance Speedup Delta** | Guarded vs Unguarded | **781.339 us saved** | **30.23x faster** worst-case containment |
| **256-Level Kernel Simulator Inversion Test** | PI ON vs PI OFF | 130.0 us max vs 930.0 us max | **800.0 us inversion eliminated**, 0 misses |
| **Dual-Domain 10,500-Cycle Fault Storm** | 10,500 cycles, 41 faults | 142.029 us / 159.903 us / 177.522 us | **41/41 faults contained (100.0% recall)** |
| **Adversarial 40-Fault Containment Suite** | 40 injected faults (8 classes) | 180.619 us p99 cutoff | **40/40 contained (100.0% recall)**, 0 cutoff misses (>250 us) |
| **RTA Fixed-Point Schedulability Proof** | 5-task dual-domain set | Highest-priority response 40.0 us (460.0 us headroom) | **100% schedulable** with PI ON vs unschedulable with PI OFF |

### Live QNX Neutrino 8.0.0 QEMU Target Execution (`qcc 12.2.0`)

Cross-compiled with official QNX SDP 8.0 `qcc 12.2.0` (`-Vgcc_ntox86_64` and `-Vgcc_ntoaarch64le`, `-O2 -Wall -Wextra -Werror -std=c11 -pthread`, ELF interpreter `/usr/lib/ldqnx-64.so.2`) and executed inside a live **QNX Neutrino 8.0.0** QEMU KVM target (`uname -a`: `QNX qnx8-target 8.0.0 2026/10/30-09:10:05EDT x86pc x86_64`, `pidin info`: `CPU:X86_64 Release:8.0.0 FreeMem:868MB/1023MB Processes: 18, Threads: 109`). Raw transcript and ELF verification receipts live in [`benchmarks/qnx8_neutrino_target_results.json`](./benchmarks/qnx8_neutrino_target_results.json).

| QNX 8.0 Target Run | Cycles & QNX Pulse IPC | Latency (p50 / p95 / p99 / Max) | Safety & Deadline Compliance |
| :--- | :--- | :--- | :--- |
| **Nominal 10k Sweep (`QNX_NEUTRINO_8`)** | 10,000 cycles / 10,000 pulses | 4.426 us / 4.557 us / 5.877 us / 26.488 us | **0 misses** vs 500 us deadline (100.0% pass) |
| **Contended Priority Inheritance ON** | 2,000 cycles / 2,000 pulses | 4.349 us / 4.461 us / 5.546 us / 30.282 us | **0 misses** (`29.000 us` inversion bound) |
| **Unguarded Priority Inheritance OFF** | 2,000 cycles / 2,000 pulses | 4.229 us / 4.330 us / 5.415 us / 1205.507 us | **1 deadline miss** (`1203.796 us` stall; **39.81x slower**) |
| **4-Axis Adversarial Fault Quad** | 1,000 cycles / 1,000 pulses | 4.785 us / 15.331 us / 16.232 us / 38.035 us | **4/4 contained**, `14.575 us` cutoff (<250 us) |

### QNX Adaptive Partitioning Scheduler (APS) Overload Resilience

Under 140% simulated CPU demand (simultaneous clinical telemetry and diagnostic network packet floods), the QNX APS window protects the `safety_critical` 65% floor with **0 deadline misses** (`40.0 us` worst-case response) on the actuator watchdog loop, throttling non-critical telemetry and diagnostic threads instead.

---

## System Architecture

```mermaid
flowchart LR
    subgraph Hardware["QNX Neutrino 8.0 / POSIX RT Layer"]
        C["src/pulseguard_rtos.c\nCLOCK_MONOTONIC + PTHREAD_PRIO_INHERIT"]
        IPC["QNX Pulse IPC\nChannelCreate -> ConnectAttach -> MsgSendPulse"]
        C --> IPC
    end

    subgraph Kernel["256-Level Microkernel & WCET Prover"]
        SIM["src/rtos_microkernel_sim.py\nAPS Partitions + Deadlock Cycle Detector"]
        WCET["src/wcet_jitter_analyzer.py\np50/p95/p99/p99.99 + RTA Fixed-Point Proof"]
        SIM --> WCET
    end

    subgraph Safety["Dual-Domain Hard-Realtime Guards"]
        PK["ICU Infusion Guard\n2-Compartment PK + Occlusion + Air-in-Line (<250 us)"]
        ROB["6-DOF Surgical Cobot Guard\nDH Kinematics + 6x6 Jacobian + Tip Force + Geofence"]
        CHAIN["SHA-256 Tamper-Evident Audit Chain"]
        PK --> CHAIN
        ROB --> CHAIN
    end

    subgraph Cockpit["Zero-Login Server & Medical Oscilloscope UI"]
        SRV["src/telemetry_server.py\nHTTP + JSON-RPC 2.0 (/rpc, /api/run, /api/fault-inject)"]
        UI["web/index.html + web/app.mjs\nDual-Trace Canvas Scope + Benchmarks Drawer"]
        SRV --> UI
    end

    Hardware --> Kernel
    Hardware --> Cockpit
    Safety --> Cockpit
```

---

## Key Engineering Modules

### 1. Portable C11 RTOS Arbiter (`src/pulseguard_rtos.c`)
- Compiles cleanly with `-O2 -Wall -Wextra -Werror -std=c11 -pthread` for both native **BlackBerry QNX Neutrino 8.0** (`__QNXNTO__` via `qcc -Vgcc_ntoaarch64le` / `qcc -Vgcc_ntox86_64`) and POSIX sandbox verification.
- Implements real `__QNXNTO__` `ChannelCreate(_NTO_CHF_PRIVATE)`, `ConnectAttach(ND_LOCAL_NODE, ...)`, `MsgSendPulse`, and `MsgReceivePulse` zero-allocation pulse delivery.
- Guards surgical torque (`+/-18.0 Nm`), joint velocity (`+/-2.2 rad/s`), infusion rate (`0.5..120.0 mL/hr`), and line pressure (`<= 18.5 psi`), reporting `p50`, `p95`, `p99`, `p99.99`, and `max` microsecond latencies alongside `--disable-prio-inherit` baseline comparisons.

### 2. 256-Priority Microkernel Simulator (`src/rtos_microkernel_sim.py`)
- Models all 256 QNX priority levels (`0..255`), priority-ordered pulse queues, transitive `PTHREAD_PRIO_INHERIT` priority elevation across multi-mutex dependency chains, and wait-for graph DFS circular deadlock detection (`DeadlockDetectedError`).
- Enforces **QNX Adaptive Partitioning Scheduler (APS)** sliding-window CPU budgets (`safety_critical` 65%, `clinical_telemetry` 25%, `diagnostics_net` 10%).

### 3. Dual-Domain Medical & Surgical Safety Supervisor (`src/medical_safety_envelopes.py`)
- **ICU Infusion Pump Guard**: Solves a two-compartment pharmacokinetic model (Propofol, Norepinephrine, Insulin, Heparin DERS profiles) for plasma ($C_p$) and effect-site ($C_e$) concentrations, detects free-flow siphon runaways, bolus overdoses, `dP/dt` downstream occlusions, and ultrasonic air-in-line bubbles inside `<250 us`.
- **6-DOF Surgical Cobot Guard**: Computes exact Denavit-Hartenberg forward kinematics, a 6x6 spatial geometric Jacobian $J(q)$, manipulability $w = \sqrt{\det(JJ^T)}$, condition number $\kappa(J)$, external tissue tip force via $J^T F = \tau$, and spherical/planar virtual-fixture geofence bounds.
- Chains every evaluation frame into a tamper-evident SHA-256 audit log.

### 4. WCET Jitter & RTA Analyzer (`src/wcet_jitter_analyzer.py`)
- Runs 10,000+ cycle empirical sweeps on `bin/pulseguard_rtos` and 10,500-cycle deterministic fault storms.
- Solves the hard-real-time Response-Time Analysis (RTA) fixed-point recurrence $R_i = C_i + B_i + \sum_{j \in hp(i)} \lceil R_i / T_j \rceil C_j$ across the full 5-task clinical system.

### 5. Zero-Dependency HTTP & JSON-RPC 2.0 Server (`src/telemetry_server.py`)
- Exposes `GET /healthz`, `GET /api/scenarios`, `GET /api/benchmarks`, `POST /api/run`, `POST /api/fault-inject`, and `POST /rpc` (`pulseguard.runScenario`, `pulseguard.injectFault`, `pulseguard.verifyTelemetry`, `pulseguard.inspectKernelState`, `pulseguard.getSafetyLimits`, `pulseguard.runBenchmarkSuite`).
- Serves the **Medical Oscilloscope** browser cockpit (`web/index.html`) in `#0D1113` obsidian surface, `#18C99E` biometric emerald, and `#EDF4F2` ink (`Space Grotesk` + `JetBrains Mono`), verified at `100/100` taste score and `7/7` Playwright viewports (`360x640` through `3840x2160`) with `0px` horizontal overflow.

---

## Quick Start & Verification

### Compile and Run All 36 Automated Tests
```bash
make test
```

### Run the 10,000-Cycle Benchmark & 40 Adversarial Fault Suite
```bash
python3 benchmarks/run_benchmarks.py
```

### Launch the Live HTTP + JSON-RPC Telemetry Cockpit
```bash
python3 -m src.telemetry_server --host 127.0.0.1 --port 8081
```
Then open `http://127.0.0.1:8081/` in Chromium or any modern browser.

### HTTP & JSON-RPC 2.0 API Contract

| Endpoint / Method | Protocol | Purpose |
| :--- | :--- | :--- |
| `GET /healthz` | HTTP JSON | Reports server uptime, compiled binary readiness, and budget thresholds |
| `GET /api/scenarios` | HTTP JSON | Lists all 6 clinical & robotic safety presets |
| `POST /api/run` | HTTP JSON | Executes compiled `bin/pulseguard_rtos` + dual-domain supervisor + RTA proof |
| `POST /api/fault-inject` | HTTP JSON | Injects custom torque, infusion, occlusion, air-bubble, geofence, or deadlock faults |
| `POST /rpc` (`pulseguard.runScenario`) | JSON-RPC 2.0 | Deterministic scenario execution with chained SHA-256 receipts |
| `POST /rpc` (`pulseguard.inspectKernelState`) | JSON-RPC 2.0 | Returns live APS overload resilience and PI-on vs PI-off comparison |
| `POST /rpc` (`pulseguard.getSafetyLimits`) | JSON-RPC 2.0 | Exposes surgical Jacobian & clinical drug DERS safety envelopes |

### Cross-Compile for QNX 8.0 QEMU & Raspberry Pi 5 (QNX SDP 8.0)
```bash
source ~/qnx800/qnxsdp-env.sh
make qnx-x86_64
make qnx-aarch64
```
See [`TUTORIAL_RPI5_QNX8.md`](./TUTORIAL_RPI5_QNX8.md) for QNX 8.0 QEMU (`mkqnximage --type=qemu`), Raspberry Pi 5 BSP target deployment, and verified live target transcripts.

### Verification Matrix

- **C11 & QNX `qcc` Compilation**: `gcc -O2 -Wall -Wextra -Werror -std=c11 -pthread` and QNX SDP 8.0 `qcc 12.2.0` (`-Vgcc_ntox86_64`, `-Vgcc_ntoaarch64le`, `/usr/lib/ldqnx-64.so.2`) with zero warnings
- **Live QNX Neutrino 8.0.0 Target**: `10,000` real `ChannelCreate`/`ConnectAttach`/`MsgSendPulse`/`MsgReceivePulse` cycles (`5.877 us` p99, `0` misses, `39.81x` PI speedup, `14.575 us` 4-fault cutoff)
- **Automated Test Suite**: `36/36` `unittest` cases passing via `make test`
- **UI Taste & Accessibility**: `100/100` score on `index.html` and `web/index.html`
- **Cross-Viewport Playwright E2E**: `7/7` viewports (`360x640` through `3840x2160`) with `0px` horizontal overflow and `0` console errors
- **Narrated Demo Video**: `1920x1080`, `30 fps`, `1097.8 kbps` H.264 + `122.9 kbps` AAC Kokoro TTS narration (`83.43s`, real QNX 8.0 target console + live Medical Oscilloscope cockpit)

---

## Repository Structure

```text
qnx-global-2026/
├── Makefile                        # Host gcc + QNX qcc (aarch64le / x86_64) build targets
├── TUTORIAL_RPI5_QNX8.md           # Step-by-step Raspberry Pi 5 + QNX 8.0 guide
├── DEVPOST_SUBMISSION_PACKET.md    # Complete judge-ready submission dossier
├── src/
│   ├── pulseguard_rtos.c           # C11 watchdog with __QNXNTO__ pulse IPC & PI mutexes
│   ├── rtos_microkernel_sim.py     # 256-level scheduler, APS budgets & deadlock detector
│   ├── medical_safety_envelopes.py # 2-compartment PK infusion & 6-DOF Jacobian guards
│   ├── wcet_jitter_analyzer.py     # p50..p99.99 analyzer & RTA schedulability prover
│   ├── telemetry_bridge.py         # Subprocess wrapper for bin/pulseguard_rtos
│   ├── safety_verifier.py          # Actuator envelope & telemetry invariant verifier
│   └── telemetry_server.py         # Zero-dependency HTTP + JSON-RPC 2.0 backend
├── benchmarks/
│   ├── run_benchmarks.py                  # 10k-cycle C11 + 10.5k fault-storm + 40 adversarial faults
│   ├── benchmark_results.json             # Empirical host proof-of-work JSON artifact
│   └── qnx8_neutrino_target_results.json  # Live QNX Neutrino 8.0.0 QEMU target execution receipt
├── tests/
│   └── test_pulseguard.py          # 36 deterministic unittest cases (including __QNXNTO__)
├── web/
│   ├── index.html                  # Medical Oscilloscope cockpit (100/100 taste score)
│   ├── styles.css                  # #0D1113 / #18C99E / #EDF4F2 responsive stylesheet
│   └── app.mjs                     # Dual-trace canvas scope + live JSON-RPC & offline engine
└── demo/
    ├── generate_demo.py            # Playwright + Kokoro TTS + ffmpeg 1080p30 demo generator
    └── pulseguard_qnx_demo.mp4     # 1080p30 H.264 + AAC narrated walkthrough video
```

## License

Licensed under the Apache License, Version 2.0. See [`LICENSE`](./LICENSE).
