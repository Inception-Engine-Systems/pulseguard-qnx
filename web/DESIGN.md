# DESIGN.md - PulseGuard QNX v2.0 Cockpit (`web/`)

## 1. Overview & Purpose
- **Plan ID**: `DP-PULSEGUARD-QNX-dc5df70a`
- **Intent**: QNX Neutrino 8.0 dual-domain surgical cobot and ICU infusion medical oscilloscope
- **Bespoke Palette**: `#0D1113` obsidian surface, `#18C99E` biometric emerald accent, `#EDF4F2` ink
- **Typography**: `Space Grotesk` + `JetBrains Mono`

## 2. Interactive Controls & Accessibility
- Single dominant primary CTA (`Run Nominal Sweep`), paired with fault injection triggers (`Torque Overload`, `Infusion / Occlusion`, `Compare PI Inversion`), `Benchmarks` slide-over drawer, `Export JSON`, and `Reset`.
- Dual-mode telemetry engine: connects automatically to `/api/run`, `/api/fault-inject`, `/api/benchmarks`, and `/rpc` when served by `src/telemetry_server.py`, and provides deterministic offline browser execution on static hosting.
- Dual-trace `<canvas>` oscilloscope supports pointer hover scrubbing across cycle frames (`torque_nm`, `infusion_ml_hr`, `latency_us`).
