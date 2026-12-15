# DESIGN.md - PulseGuard QNX v2.0

## 1. Overview & Purpose
- **Plan ID**: `DP-PULSEGUARD-QNX-d269cca0`
- **Intent**: QNX Neutrino 8.0 dual-domain surgical cobot and ICU infusion medical oscilloscope
- **Scroll & Stage Architecture**: `zero_scroll_paged` on desktop (`>= 1024px`) with adaptive single-column vertical flow on mobile/tablet (`360x640` through `1023px`) and zero horizontal overflow (`overflow_px == 0` across 7 tested viewports).

## 2. Bespoke Medical Oscilloscope Palette
- **Obsidian Surface**: `#0D1113`
- **Elevated Instrument Panels**: `#13191C` / `#182024`
- **Biometric Emerald Accent**: `#18C99E`
- **Secondary Trace Cyan**: `#5EEAD4`
- **Crisp Ink**: `#EDF4F2` (`#8FA6A0` muted metadata)
- **Fault / Cutoff Indicators**: `#F59E0B` / `#FB7185`

## 3. Typography Pairing
- **UI & Display Sans**: `Space Grotesk`
- **Telemetry & Tabular Mono**: `JetBrains Mono` (`font-variant-numeric: tabular-nums`)

## 4. Screen-Space Budgets & Touch Ergonomics
- Tested across 7 viewports (`360x640`, `390x844`, `768x1024`, `1024x768`, `1280x800`, `1920x1080`, `3840x2160`) with `0px` horizontal overflow and `0` console/page errors.
- All interactive controls enforce `min-height: 44px; min-width: 44px` and `touch-action: manipulation`.
- Compositor-only transitions (`<= 220ms`, `prefers-reduced-motion: reduce` compliant).
- Interactive dual-channel `<canvas>` medical oscilloscope with `requestAnimationFrame` phosphor sweep and pointer scrub readout.
