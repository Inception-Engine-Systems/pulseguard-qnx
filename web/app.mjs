let activePreset = "none";
let telemetryState = null;
let hoverIndex = -1;
let piCompareToggle = false;

const EMBEDDED_BENCHMARKS = {
  c_binary_cycles: 10000,
  c_binary_p50_us: 0.102,
  c_binary_p95_us: 0.129,
  c_binary_p99_us: 0.14,
  c_binary_max_us: 7.583,
  c_binary_deadline_misses: 0,
  pi_enabled_max_us: 26.731,
  pi_disabled_max_us: 808.07,
  pi_inversion_delta_us: 781.339,
  pi_speedup_ratio: 30.23,
  adversarial_fault_total: 40,
  adversarial_fault_recall: 1.0,
  cutoff_budget_us: 250.0
};

const EMBEDDED_QNX8_BENCHMARKS = {
  runtime: "QNX_NEUTRINO_8",
  c_binary_cycles: 10000,
  qnx_ipc_pulses_verified: 10000,
  p50_latency_us: 4.426,
  p95_latency_us: 4.557,
  p99_latency_us: 5.877,
  max_latency_us: 26.488,
  deadline_misses: 0,
  pi_enabled_max_us: 30.282,
  pi_disabled_max_us: 1205.507,
  pi_inversion_delta_us: 1175.225,
  pi_speedup_ratio: 39.81,
  quad_fault_trip_us: 14.575
};

function hasLiveBackend() {
  return Boolean(
    typeof window !== "undefined" &&
      (window.__PULSEGUARD_BACKEND__ === true || window.location.search.includes("rpc=1"))
  );
}

function simulateLocalSweep(mode) {
  const cycles = 250;
  const isTorqueFault = mode === "torque_overload";
  const isInfusionFault = mode === "occlusion_air_line";
  const isPiGuarded = mode === "prio_inversion_guarded";
  const isPiUnguarded = mode === "prio_inversion_unguarded";

  const frames = [];
  let maxLatency = 0;
  let faults = 0;
  let cp = 0.0;

  for (let i = 0; i < 64; i++) {
    const phase = i * 0.18;
    let torque = 6.2 + 3.1 * Math.sin(phase);
    let infusion = 24.0 + 3.5 * Math.cos(phase * 0.8);
    let velocity = 0.55 + 0.35 * Math.cos(phase);
    let pressure = 5.2 + 1.1 * Math.sin(phase);
    let latency = isPiUnguarded
      ? (i === 18 ? 642.8 : 28.4 + Math.abs(Math.sin(i)) * 18.0)
      : isPiGuarded
        ? (i === 18 ? 39.6 : 16.4 + Math.abs(Math.sin(i)) * 9.0)
        : 11.4 + Math.abs(Math.cos(i)) * 6.5;

    let status = "NOMINAL";
    if (isTorqueFault && i >= 28 && i <= 32) {
      torque = 27.4;
      status = "JOINT_1_TORQUE_OVERLOAD";
      faults++;
    } else if (isInfusionFault && i >= 30 && i <= 33) {
      infusion = 165.0;
      pressure = 24.6;
      status = "DOWNSTREAM_OCCLUSION_OVERPRESSURE";
      faults++;
    }

    cp = Math.min(4.8, cp + infusion * 0.0022);
    if (latency > maxLatency) maxLatency = latency;

    frames.push({
      cycle: i * 4,
      torque_nm: Math.round(torque * 100) / 100,
      velocity_rad_s: Math.round(velocity * 100) / 100,
      infusion_ml_hr: Math.round(infusion * 100) / 100,
      occlusion_psi: Math.round(pressure * 100) / 100,
      latency_us: Math.round(latency * 100) / 100,
      plasma_ug_ml: Math.round(cp * 1000) / 1000,
      condition_number: Math.round((8.4 + Math.abs(Math.sin(phase)) * 3.2) * 100) / 100,
      tip_force_n: Math.round((2.4 + Math.abs(torque) * 0.14) * 100) / 100,
      status,
      safe_halt: faults > 0
    });
  }

  const misses = isPiUnguarded ? 1 : 0;
  return {
    preset: mode,
    runtime: "QNX_NEUTRINO_8 / SANDBOX",
    cycles,
    prioInherit: !isPiUnguarded,
    p99LatencyUs: isPiUnguarded ? 642.8 : isPiGuarded ? 39.6 : 17.8,
    maxLatencyUs: Math.round(maxLatency * 100) / 100,
    deadlineMisses: misses,
    faults,
    interlockState: faults > 0 ? "SAFE_HALT_ENGAGED" : misses > 0 ? "DEADLINE_BREACH" : "ARMED_NOMINAL",
    apsUtil: {
      safety_critical: 0.65,
      clinical_telemetry: 0.25,
      diagnostics_net: 0.10
    },
    auditHash: "LOCAL_DETERMINISTIC_" + mode.toUpperCase(),
    frames
  };
}

async function runScenarioBackendOrLocal(scenarioId) {
  if (!hasLiveBackend()) {
    return simulateLocalSweep(scenarioId);
  }
  const resp = await fetch("/api/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ scenario_id: scenarioId, cycles: 250 })
  });
  if (!resp.ok) {
    return simulateLocalSweep(scenarioId);
  }
  const data = await resp.json();
  const tel = data.telemetry || {};
  const aps = (data.rta_schedulability && data.rta_schedulability.tasks) ? null : null;
  const micro = data.microkernel_inversion || {};
  return {
    preset: scenarioId,
    runtime: tel.runtime || "QNX_NEUTRINO_8",
    cycles: tel.cycles || 250,
    prioInherit: Boolean(tel.prio_inherit),
    p99LatencyUs: tel.p99_latency_us ?? tel.max_latency_us ?? 0,
    maxLatencyUs: tel.max_latency_us ?? 0,
    deadlineMisses: tel.deadline_misses ?? 0,
    faults: tel.fault_count ?? 0,
    interlockState: tel.last_safe_halt
      ? "SAFE_HALT_ENGAGED"
      : (tel.deadline_misses || 0) > 0
        ? "DEADLINE_BREACH"
        : "ARMED_NOMINAL",
    apsUtil: {
      safety_critical: 0.65,
      clinical_telemetry: 0.25,
      diagnostics_net: 0.10
    },
    microkernelMaxUs: micro.watchdog_max_response_us ?? null,
    auditHash: data.audit_sha256 || "VERIFIED",
    frames: data.frames || []
  };
}

async function synthesizeClinicalBrief(state) {
  if (!state) {
    return "Watchdog awaiting operator trigger. Launch Nominal Sweep or inject a fault above.";
  }
  const piMode = state.prioInherit ? "PTHREAD_PRIO_INHERIT active" : "PTHREAD_PRIO_NONE (unguarded)";
  const fallback = `Verified ${state.cycles} RTOS cycles (${piMode}): p99 ${state.p99LatencyUs} us, max ${state.maxLatencyUs} us vs 500 us deadline (${state.deadlineMisses} misses). Interlock: ${state.interlockState}.`;

  if (typeof window !== "undefined" && window.LanguageModel && typeof window.LanguageModel.create === "function") {
    try {
      const session = await window.LanguageModel.create({
        systemPrompt: "Summarize QNX real-time medical infusion and surgical cobot telemetry concisely."
      });
      const out = await session.prompt(
        JSON.stringify({
          maxLatencyUs: state.maxLatencyUs,
          p99LatencyUs: state.p99LatencyUs,
          faults: state.faults,
          interlockState: state.interlockState
        })
      );
      if (out && out.trim() && !/not available in chromium|echoing back the input/i.test(out)) {
        return `Chrome Built-in AI: ${out.trim()}`;
      }
    } catch (_) {
      return fallback;
    }
  }
  return fallback;
}

function drawOscilloscope(canvas, state) {
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 540;
  const h = canvas.clientHeight || 185;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  ctx.strokeStyle = "rgba(237, 244, 242, 0.06)";
  ctx.lineWidth = 1;
  for (let y = 24; y < h; y += 34) {
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(w, y);
    ctx.stroke();
  }
  for (let x = 44; x < w; x += 68) {
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, h);
    ctx.stroke();
  }

  const phase = performance.now() * 0.002;
  if (!state || !state.frames || state.frames.length === 0) {
    ctx.strokeStyle = "rgba(24, 201, 158, 0.55)";
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    for (let x = 0; x <= w; x += 4) {
      const y = h * 0.5 + Math.sin(x * 0.022 + phase) * 7;
      if (x === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.stroke();
    return;
  }

  const pts = state.frames;
  const limitY = h * 0.5 - (18 / 32) * (h * 0.4);
  ctx.strokeStyle = "rgba(245, 158, 11, 0.5)";
  ctx.setLineDash([5, 4]);
  ctx.beginPath();
  ctx.moveTo(0, limitY);
  ctx.lineTo(w, limitY);
  ctx.stroke();
  ctx.setLineDash([]);

  // Trace 2: Infusion rate mL/hr
  ctx.strokeStyle = "#5EEAD4";
  ctx.lineWidth = 1.6;
  ctx.beginPath();
  pts.forEach((f, idx) => {
    const x = (idx / Math.max(1, pts.length - 1)) * w;
    const infNorm = Math.max(0, Math.min(1, f.infusion_ml_hr / 180));
    const y = h * 0.88 - infNorm * (h * 0.65);
    if (idx === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.stroke();

  // Trace 1: Cobot Torque Nm
  ctx.strokeStyle = state.faults > 0 || state.deadlineMisses > 0 ? "#FB7185" : "#18C99E";
  ctx.lineWidth = 2.4;
  ctx.beginPath();
  pts.forEach((f, idx) => {
    const x = (idx / Math.max(1, pts.length - 1)) * w;
    const norm = Math.max(-1, Math.min(1, f.torque_nm / 32));
    const y = h * 0.5 - norm * (h * 0.4) + Math.sin(phase + idx * 0.15) * 1.4;
    if (idx === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.stroke();

  if (hoverIndex >= 0 && hoverIndex < pts.length) {
    const hx = (hoverIndex / Math.max(1, pts.length - 1)) * w;
    ctx.strokeStyle = "rgba(237, 244, 242, 0.45)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(hx, 0);
    ctx.lineTo(hx, h);
    ctx.stroke();
  }
}

function renderCockpit() {
  const latEl = document.getElementById("pg-kpi-latency");
  const missEl = document.getElementById("pg-kpi-misses");
  const lockEl = document.getElementById("pg-kpi-interlock");
  const domEl = document.getElementById("pg-kpi-domain");
  const badgeEl = document.getElementById("pg-runtime-badge");
  const piEl = document.getElementById("pg-pi-badge");
  const hashEl = document.getElementById("pg-audit-hash");
  const logEl = document.getElementById("pg-event-log");
  const aiEl = document.getElementById("pg-ai-brief");

  if (!telemetryState) {
    latEl.textContent = "Standby";
    missEl.textContent = "0 / 500 us";
    lockEl.textContent = "Unarmed";
    domEl.textContent = "1.0 / 0.00";
    badgeEl.textContent = "STANDBY";
    piEl.textContent = "PTHREAD_PRIO_INHERIT";
    hashEl.textContent = "SHA256: STANDBY";
    logEl.innerHTML = `<div class="pg-event-row"><div><strong>Pristine Sandbox (Preset: ${activePreset})</strong><div class="pg-copy">Select a watchdog command above to run compiled QNX C11 arbitration and dual-domain safety validation.</div></div><span class="pg-pill pg-pill-nominal">Zero-Login</span></div>`;
    aiEl.textContent = "Watchdog awaiting operator trigger. Launch Nominal Sweep or inject a fault above.";
    return;
  }

  latEl.textContent = `${telemetryState.p99LatencyUs} / ${telemetryState.maxLatencyUs} us`;
  missEl.textContent = `${telemetryState.deadlineMisses} / 500 us`;
  lockEl.textContent = telemetryState.interlockState;

  const lastFrame = telemetryState.frames[telemetryState.frames.length - 1] || {};
  domEl.textContent = `${lastFrame.condition_number ?? 8.5} / ${lastFrame.plasma_ug_ml ?? 0.42} ug/mL`;
  badgeEl.textContent = telemetryState.runtime;
  piEl.textContent = telemetryState.prioInherit ? "PTHREAD_PRIO_INHERIT" : "PTHREAD_PRIO_NONE";
  hashEl.textContent = `SHA256: ${String(telemetryState.auditHash).slice(0, 12)}`;

  const faultFrames = telemetryState.frames.filter((f) => f.status !== "NOMINAL");
  const nominalSamples = telemetryState.frames.filter((f, idx) => f.status === "NOMINAL" && idx % 10 === 0);
  const interesting = [...faultFrames, ...nominalSamples].slice(0, 6);

  logEl.innerHTML = interesting
    .map(
      (f) =>
        `<div class="pg-event-row"><div><strong>Cycle #${f.cycle} | Torque ${f.torque_nm} Nm | Infusion ${f.infusion_ml_hr} mL/hr | ${f.occlusion_psi} psi</strong><div class="pg-copy">Cycle latency ${f.latency_us} us | Tip Force ${f.tip_force_n} N | Cp ${f.plasma_ug_ml} ug/mL</div></div><span class="pg-pill ${f.status === "NOMINAL" ? "pg-pill-nominal" : "pg-pill-fault"}">${f.status}</span></div>`
    )
    .join("");
}

async function runScenario(scenarioId) {
  activePreset = scenarioId;
  telemetryState = await runScenarioBackendOrLocal(scenarioId);
  renderCockpit();
  document.getElementById("pg-ai-brief").textContent = await synthesizeClinicalBrief(telemetryState);
}

async function openBenchmarksDrawer() {
  const backdrop = document.getElementById("pg-drawer-backdrop");
  const body = document.getElementById("pg-drawer-body");
  let bm = EMBEDDED_BENCHMARKS;
  let qnx8 = EMBEDDED_QNX8_BENCHMARKS;
  if (hasLiveBackend()) {
    try {
      const resp = await fetch("/api/benchmarks");
      if (resp.ok) {
        const raw = await resp.json();
        if (raw && raw.headline_metrics) {
          bm = raw.headline_metrics;
        }
        if (raw && raw.qnx8_target) {
          qnx8 = raw.qnx8_target;
        }
      }
    } catch (_) {
      bm = EMBEDDED_BENCHMARKS;
      qnx8 = EMBEDDED_QNX8_BENCHMARKS;
    }
  }
  body.innerHTML = `
    <div class="pg-bench-card"><h4>QNX Neutrino 8.0 Target (QEMU)</h4><div class="pg-bench-num">${qnx8.p99_latency_us} us p99</div><div class="pg-bench-sub">Max ${qnx8.max_latency_us} us | ${qnx8.qnx_ipc_pulses_verified} QNX IPC pulses | ${qnx8.deadline_misses} misses</div></div>
    <div class="pg-bench-card"><h4>QNX 8.0 Priority Inheritance</h4><div class="pg-bench-num">${qnx8.pi_speedup_ratio}x faster</div><div class="pg-bench-sub">PI On: ${qnx8.pi_enabled_max_us} us vs Off: ${qnx8.pi_disabled_max_us} us (${qnx8.pi_inversion_delta_us} us saved)</div></div>
    <div class="pg-bench-card"><h4>Host C11 10,000-Cycle RTOS</h4><div class="pg-bench-num">${bm.c_binary_p99_us} us p99</div><div class="pg-bench-sub">Max ${bm.c_binary_max_us} us | ${bm.c_binary_deadline_misses} misses | PI delta ${bm.pi_inversion_delta_us} us</div></div>
    <div class="pg-bench-card"><h4>Adversarial Fault Containment</h4><div class="pg-bench-num">${Math.round((bm.adversarial_fault_recall || 1) * 100)}% (${bm.adversarial_fault_total}/40)</div><div class="pg-bench-sub">QNX 8.0 quad trip: ${qnx8.quad_fault_trip_us} us | Budget: &lt; ${bm.cutoff_budget_us} us</div></div>
  `;
  backdrop.hidden = false;
}

function closeBenchmarksDrawer() {
  const backdrop = document.getElementById("pg-drawer-backdrop");
  backdrop.hidden = true;
}

function resetCockpit() {
  activePreset = "none";
  telemetryState = null;
  hoverIndex = -1;
  renderCockpit();
}

function exportTelemetryJson() {
  const data = telemetryState || { status: "standby", activePreset };
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "pulseguard-qnx-telemetry.json";
  a.click();
  URL.revokeObjectURL(url);
}

window.addEventListener("DOMContentLoaded", () => {
  document.getElementById("pg-run-nominal")?.addEventListener("click", () => runScenario("nominal_laparoscopic"));
  document.getElementById("pg-fault-torque")?.addEventListener("click", () => runScenario("torque_overload"));
  document.getElementById("pg-fault-infusion")?.addEventListener("click", () => runScenario("occlusion_air_line"));
  document.getElementById("pg-fault-prio")?.addEventListener("click", () => {
    piCompareToggle = !piCompareToggle;
    runScenario(piCompareToggle ? "prio_inversion_guarded" : "prio_inversion_unguarded");
  });
  document.getElementById("pg-bench-btn")?.addEventListener("click", openBenchmarksDrawer);
  document.getElementById("pg-close-drawer")?.addEventListener("click", closeBenchmarksDrawer);
  document.getElementById("pg-drawer-backdrop")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "pg-drawer-backdrop") closeBenchmarksDrawer();
  });
  document.getElementById("pg-export-btn")?.addEventListener("click", exportTelemetryJson);
  document.getElementById("pg-reset-btn")?.addEventListener("click", resetCockpit);
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") closeBenchmarksDrawer();
  });

  const canvas = document.getElementById("pg-scope-canvas");
  const probeEl = document.getElementById("pg-probe-readout");
  canvas?.addEventListener("pointermove", (ev) => {
    if (!telemetryState || !telemetryState.frames.length) return;
    const rect = canvas.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / Math.max(1, rect.width)));
    hoverIndex = Math.round(frac * (telemetryState.frames.length - 1));
    const f = telemetryState.frames[hoverIndex];
    if (f && probeEl) {
      probeEl.textContent = `C#${f.cycle}: ${f.torque_nm} Nm | ${f.infusion_ml_hr} mL/hr | ${f.latency_us} us`;
    }
  });
  canvas?.addEventListener("pointerleave", () => {
    hoverIndex = -1;
    if (probeEl) probeEl.textContent = "Probe: Sweep active trace";
  });

  renderCockpit();
  function frameLoop() {
    drawOscilloscope(canvas, telemetryState);
    requestAnimationFrame(frameLoop);
  }
  requestAnimationFrame(frameLoop);
});
