# Devpost Submission Packet: PulseGuard QNX v2.0

- **Competition**: BlackBerry QNX Global Hackathon 2026 ($50,000 Prize Pool)
- **Primary Category (Select on Submission Form)**: `Robotics & Medical`
- **Eligible Prize Tracks**: Grand Prize ($10,000), Best of Robotics & Medical ($4,000 / $2,000 Runner-Up), Best Use of QNX-specific Technologies ($3,500), Best Codelab / Tutorial ($3,500), Honorable Mention, Community Choice
- **Project Name**: `PulseGuard QNX v2.0`
- **Elevator Pitch (Tagline <= 200 chars)**: `Deterministic C11 QNX Neutrino 8.0 safety watchdog guarding 6-DOF surgical cobot Jacobian torque and ICU infusion pharmacokinetics inside a 500 us deadline.`
- **Live Cockpit URL**: `https://inception-engine-systems.github.io/pulseguard-qnx/`
- **Public YouTube Demo URL**: `https://youtu.be/XWuDlOs-FV0` (also bundled locally in `demo/pulseguard_qnx_demo.mp4`, `1920x1080`, 30 fps H.264 + AAC Kokoro TTS narration, 83.4s, combining live QNX Neutrino 8.0.0 QEMU target execution and the Medical Oscilloscope cockpit)
- **Public GitHub Repository**: `https://github.com/Inception-Engine-Systems/pulseguard-qnx`
- **Best Codelab / Tutorial Bonus URL**: `https://github.com/Inception-Engine-Systems/pulseguard-qnx/blob/main/TUTORIAL_RPI5_QNX8.md`
- **Built With Tags**: `qnx, c11, raspberry-pi, rtos, qemu, python, robotics, medical-devices, html5`

---

## Copy-Paste Devpost Written Answers

### Inspiration
Surgical collaborative robots and ICU infusion pumps execute life-critical control loops alongside lower-priority clinical loggers and network telemetry codecs. A single unbounded priority inversion, circular mutex wait, free-flow gravity siphon failure, or surgical joint torque spike can harm a patient within milliseconds, long before a cloud dashboard receives a log event. We built PulseGuard QNX v2.0 to prove how BlackBerry QNX Neutrino 8.0 pulse IPC, `PTHREAD_PRIO_INHERIT` mutexes, Adaptive Partitioning budgets, and deterministic dual-domain envelopes isolate faults within a strict 500 microsecond cycle deadline and sub-250 microsecond solenoid cutoff budget.

### What It Does
1. **Deterministic C11 QNX Real-Time Arbiter (`src/pulseguard_rtos.c`)**: Compiles cleanly with `-O2 -Wall -Wextra -Werror -std=c11` via QNX SDP 8.0 `qcc 12.2.0` (`-Vgcc_ntox86_64`, `-Vgcc_ntoaarch64le`, ELF interpreter `/usr/lib/ldqnx-64.so.2`) and host `gcc`. Uses real `__QNXNTO__` `ChannelCreate`, `ConnectAttach`, `MsgSendPulse`, and `MsgReceivePulse` calls on a `SCHED_FIFO` watchdog thread alongside `CLOCK_MONOTONIC` and `PTHREAD_PRIO_INHERIT` mutexes to validate +/-18.0 Nm surgical torque, +/-2.2 rad/s joint velocity, 0.5 to 120.0 mL/hr infusion rate, and <=18.5 psi occlusion pressure. Executed live on **QNX Neutrino 8.0.0 QEMU** (`uname -a`: `QNX qnx8-target 8.0.0 2026/10/30-09:10:05EDT x86pc x86_64`), achieving `5.877 us` p99 / `26.488 us` max latency, `10,000` verified QNX IPC pulses, `0` deadline misses, `39.81x` priority-inheritance speedup (`30.282 us` guarded vs `1205.507 us` unguarded), and `14.575 us` 4-axis fault cutoff (`0.140 us` p99 / `7.583 us` max on host POSIX RT).
2. **256-Priority QNX Microkernel Simulator (`src/rtos_microkernel_sim.py`)**: Models all 256 priority levels, priority-ordered pulse channels, transitive priority elevation across multi-mutex chains, wait-for graph circular deadlock detection, and Adaptive Partitioning Scheduler (APS) budget enforcement protecting the 65% safety-critical floor under 140% CPU overload.
3. **Dual-Domain Medical & Surgical Safety Envelopes (`src/medical_safety_envelopes.py`)**: Combines a two-compartment pharmacokinetic infusion monitor (Propofol, Norepinephrine, Insulin, Heparin DERS profiles, bolus caps, `dP/dt` occlusion slope, and ultrasonic air-in-line detection) with pure-Python 6-DOF Denavit-Hartenberg forward kinematics, a 6x6 spatial Jacobian $J(q)$, manipulability/singularity checks, tissue tip-force estimation, and virtual-fixture workspace geofencing, chained via SHA-256 tamper-evident audit hashes.
4. **Empirical WCET & RTA Bounds Prover (`src/wcet_jitter_analyzer.py`, `benchmarks/run_benchmarks.py`)**: Quantifies `781.339 us` worst-case inversion latency saved (`30.23x` speedup vs `PTHREAD_PRIO_NONE`), solves fixed-point Response-Time Analysis (RTA) schedulability across the 5-task clinical system, and achieves `40/40` (`100%`) containment recall across adversarial fault injections under the `<250 us` cutoff budget.
5. **Interactive Medical Oscilloscope Cockpit & JSON-RPC 2.0 Server (`src/telemetry_server.py`, `web/index.html`)**: Zero-login browser instrument featuring a dual-trace live `<canvas>` oscilloscope, interactive pointer probe, real C11 + Python REST/JSON-RPC endpoints (`/rpc`, `/api/run`, `/api/fault-inject`, `/healthz`), Chrome built-in `LanguageModel` summaries with offline fallback, and `TUTORIAL_RPI5_QNX8.md` for Raspberry Pi 5 deployment.

### How We Built It
We built the hard-real-time kernel in strict C11 (`src/pulseguard_rtos.c` + `Makefile` supporting `qcc -Vgcc_ntoaarch64le`, `qcc -Vgcc_ntox86_64`, and host `gcc`), engineered modular Python microkernel, kinematic, pharmacokinetic, WCET, and HTTP/JSON-RPC 2.0 layers (`>3,000` Python LOC), validated every invariant with 36 automated `unittest` cases (`make test`), and crafted a bespoke `#0D1113` / `#18C99E` / `#EDF4F2` Medical Oscilloscope cockpit verified at `100/100` visual quality and `7/7` Playwright viewports (`360x640` through `3840x2160`).

### Challenges We Ran Into
1. Demonstrating genuine priority-inversion containment deterministically without OS sleep-timer jitter distorting the guarded path required isolating `PTHREAD_PRIO_INHERIT` vs `PTHREAD_PRIO_NONE` critical sections cleanly with `CLOCK_MONOTONIC` bounds while keeping identical pulse validation paths across `__QNXNTO__` and POSIX targets.
2. Computing 6x6 geometric Jacobians, condition numbers, and $J^T F$ tissue tip-force inversions in zero-dependency pure Python fast enough to maintain `<250 us` solenoid trip latency alongside two-compartment pharmacokinetic updates required tight matrix solvers with zero external library overhead.

### Accomplishments That We Are Proud Of
- **Live QNX Neutrino 8.0.0 Target Execution**: `5.877 us` p99 / `26.488 us` max latency, `10,000` verified QNX IPC pulses, `0` deadline misses, `39.81x` priority-inheritance speedup (`30.282 us` guarded vs `1205.507 us` unguarded miss, saving `1,175.225 us`), and `14.575 us` 4-axis fault cutoff inside QNX 8.0 QEMU (`benchmarks/qnx8_neutrino_target_results.json`).
- **Host C11 Reference Sweep**: `0.140 us` p99 / `7.583 us` max latency, `0` deadline misses across `10,000` compiled cycles (`500 us` hard budget), and `30.23x` priority-inversion speedup (`26.731 us` vs `808.070 us`).
- **100% fault containment recall (40/40 adversarial faults)** across torque spikes, joint velocity breaches, free-flow runaways, occlusions, air bubbles, workspace geofence breaches, non-finite tampers, and circular deadlocks.
- **36/36 passing unit tests**, including automated `-D__QNXNTO__` pulse-IPC compilation and verification, plus `7/7` zero-overflow Playwright E2E viewports and `100/100` UI taste compliance.

### Evidence of QNX 8.0 Use
- **Native QNX Neutrino 8.0 Source & Pulse IPC (`src/pulseguard_rtos.c`)**: Compiles directly against `<sys/neutrino.h>` and `<sys/netmgr.h>` under `__QNXNTO__`, executing `ChannelCreate(_NTO_CHF_PRIVATE)`, `ConnectAttach(ND_LOCAL_NODE, 0, chid, _NTO_SIDE_CHANNEL, 0)`, `MsgSendPulse`, and `MsgReceivePulse` on a `SCHED_FIFO` watchdog thread (`PG_WATCHDOG_PRIO = 21`) paired with `PTHREAD_PRIO_INHERIT` mutexes and `CLOCK_MONOTONIC` microsecond bounds.
- **Official QNX SDP 8.0 Cross-Compilation (`Makefile`, `TUTORIAL_RPI5_QNX8.md`)**: Targets both `qcc 12.2.0 -Vgcc_ntox86_64` (QNX 8.0 QEMU) and `qcc 12.2.0 -Vgcc_ntoaarch64le` (Raspberry Pi 5 QNX 8.0 BSP), producing verified QNX ELF binaries linked against `/usr/lib/ldqnx-64.so.2`.
- **Live QNX Neutrino 8.0.0 Target Execution (`benchmarks/qnx8_neutrino_target_results.json`, Demo Video `0:00–0:28`)**: Executed inside a live `QNX qnx8-target 8.0.0 2026/10/30-09:10:05EDT x86pc x86_64` QEMU KVM guest (`pidin info`: `CPU:X86_64 Release:8.0.0`), delivering `10,000` verified QNX IPC pulses at `5.877 us` p99 (`0` deadline misses), `39.81x` priority-inheritance speedup (`30.282 us` vs `1205.507 us`), and `14.575 us` 4-axis fault cutoff.
- **QNX Microkernel & Adaptive Partitioning Modeling (`src/rtos_microkernel_sim.py`)**: Models QNX's 256 priority levels, priority-ordered pulse channels, transitive priority inheritance, and Adaptive Partitioning Scheduler (APS) sliding-window CPU floors under 140% telemetry overload.

### Build & Run Instructions (QNX Neutrino 8.0, QEMU x86_64 & Raspberry Pi 5)
- **QNX Version & Toolchain**: BlackBerry QNX Software Development Platform (SDP) 8.0 (`com.qnx.qnx800`, `qcc 12.2.0`, `-Vgcc_ntox86_64` and `-Vgcc_ntoaarch64le`) + host POSIX C11 (`gcc -O2 -Wall -Wextra -Werror -std=c11 -pthread`) & Python 3.10+.
- **Targets Supported**: QNX Neutrino 8.0.0 QEMU x86_64 (`mkqnximage --type=qemu --arch=x86_64`), Raspberry Pi 5 QNX 8.0 BSP (`aarch64le`), and Linux/macOS host verification.
1. **Cross-Compile for QNX 8.0 (`x86_64` QEMU & `aarch64le` Raspberry Pi 5)**:
   `source ~/qnx800/qnxsdp-env.sh && make qnx-x86_64 && make qnx-aarch64`
2. **Deploy & Benchmark on QNX 8.0 Target (QEMU or Raspberry Pi 5 via SCP/SSH)**:
   Copy `bin/pulseguard_rtos_qnx_x86_64` (or `aarch64`) to `/data/home/root/` on the QNX 8.0 target and run `./pulseguard_rtos_qnx_x86_64 --cycles 10000 --contended 2000 --fault-quad` (step-by-step codelab in `TUTORIAL_RPI5_QNX8.md`).
3. **Run Host C11 Verification, 36 Unit Tests & Live Oscilloscope Cockpit**:
   `make test && python3 benchmarks/run_benchmarks.py && python3 -m src.telemetry_server --host 127.0.0.1 --port 8081`

### What Is Next for PulseGuard QNX
Hardware CAN-FD and EtherCAT cyclic synchronous torque frames on Raspberry Pi 5 with QNX System Profiler trace export and redundant dual-MCU hardware voting relays.
