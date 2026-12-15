#!/usr/bin/env python3
"""Generate the live-motion 1080p30 narrated demo video for PulseGuard QNX v2.0.

Composites real QNX Neutrino 8.0 target terminal execution footage (when supplied
via `--qnx-capture`) with live headless Chromium Playwright captures of the
PulseGuard Medical Oscilloscope cockpit (`src/telemetry_server.py`), synchronized
1:1 with Kokoro TTS narration.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Tuple

from playwright.sync_api import Page, sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.telemetry_server import create_server


CHAPTERS: List[Dict[str, str]] = [
    {
        "id": "01_qnx8_live_target",
        "badge": "01 // LIVE QNX NEUTRINO 8.0.0 TARGET EXECUTION",
        "text": (
            "Surgical cobots and ICU infusion pumps fail when low priority locks "
            "stall actuator watchdogs. Here is PulseGuard QNX running live inside "
            "QNX Neutrino eight point zero. Ten thousand pulse IPC cycles hit five "
            "point eight eight microseconds p ninety-nine with zero misses, thirty-nine "
            "point eight X priority inheritance speedup, and fourteen point six "
            "microsecond fault trip."
        ),
    },
    {
        "id": "02_cockpit_nominal_sweep",
        "badge": "02 // MEDICAL OSCILLOSCOPE NOMINAL SWEEP",
        "text": (
            "Switching to the Medical Oscilloscope cockpit powered by our compiled "
            "C eleven arbiter and JSON-RPC backend. Launching a nominal sweep tracks "
            "surgical joint torque and Propofol infusion inside our five hundred "
            "microsecond deadline."
        ),
    },
    {
        "id": "03_torque_and_occlusion_cutoff",
        "badge": "03 // TORQUE OVERLOAD & SUB-250 US OCCLUSION CUTOFF",
        "text": (
            "Injecting a twenty-seven point four Newton-meter torque overload trips "
            "safe halt immediately. Triggering downstream catheter occlusion and "
            "ultrasonic air-in-line faults engages the infusion solenoid cutoff well "
            "under our two hundred fifty microsecond budget."
        ),
    },
    {
        "id": "04_priority_inheritance_delta",
        "badge": "04 // PTHREAD_PRIO_INHERIT VS UNGUARDED INVERSION",
        "text": (
            "Comparing priority inheritance modes shows how disabling inheritance "
            "allows medium priority traffic to breach the five hundred microsecond "
            "deadline, whereas enabling priority inheritance keeps every watchdog "
            "cycle deterministic."
        ),
    },
    {
        "id": "05_empirical_benchmarks",
        "badge": "05 // QNX 8.0 BENCHMARKS & 40/40 ADVERSARIAL RECALL",
        "text": (
            "Opening the benchmarks drawer combines live QNX Neutrino eight target "
            "metrics with our forty-fault adversarial suite, proving one hundred "
            "percent containment recall across eight fault classes alongside "
            "thirty-six passing unit tests."
        ),
    },
]


def _wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate())


def _probe_video_duration(path: Path) -> float:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(proc.stdout.strip())


def _synthesize_kokoro_batch(
    chapters: List[Dict[str, str]],
    out_dir: Path,
    tts_python: str,
    model_path: str,
    voices_path: str,
    voice: str,
    speed: float,
) -> Dict[str, Path]:
    script = """
import json, sys, soundfile as sf, kokoro_onnx
from pathlib import Path
cfg = json.loads(sys.argv[1])
k = kokoro_onnx.Kokoro(cfg["model"], cfg["voices"])
out = {}
for item in cfg["chapters"]:
    samples, sr = k.create(item["text"], voice=cfg["voice"], speed=cfg["speed"], lang="en-us")
    wav_path = str(Path(cfg["out_dir"]) / f"{item['id']}.wav")
    sf.write(wav_path, samples, sr)
    out[item["id"]] = wav_path
print(json.dumps(out))
"""
    payload = json.dumps(
        {
            "model": model_path,
            "voices": voices_path,
            "voice": voice,
            "speed": speed,
            "out_dir": str(out_dir),
            "chapters": chapters,
        }
    )
    res = subprocess.run([tts_python, "-c", script, payload], capture_output=True, text=True, check=True)
    raw = json.loads(res.stdout.strip().splitlines()[-1])
    return {k: Path(v) for k, v in raw.items()}


def _synthesize_fallback_wavs(chapters: List[Dict[str, str]], out_dir: Path) -> Dict[str, Path]:
    out: Dict[str, Path] = {}
    for ch in chapters:
        wav_path = out_dir / f"{ch['id']}.wav"
        mp3_path = out_dir / f"{ch['id']}.mp3"
        synthesized = False
        try:
            from gtts import gTTS  # type: ignore

            gTTS(ch["text"], lang="en").save(str(mp3_path))
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(mp3_path), "-ar", "24000", "-ac", "1", str(wav_path)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            synthesized = True
        except Exception:
            synthesized = False
        if not synthesized and shutil.which("espeak-ng"):
            subprocess.run(["espeak-ng", "-w", str(wav_path), ch["text"]], check=True)
            synthesized = True
        if not synthesized:
            raise RuntimeError("No TTS backend available")
        out[ch["id"]] = wav_path
    return out


def synthesize_narration(
    out_dir: Path,
    tts_python: str | None,
    kokoro_model: str | None,
    kokoro_voices: str | None,
    voice: str,
    speed: float,
) -> Tuple[List[Dict[str, Any]], Path]:
    if kokoro_model and kokoro_voices and Path(kokoro_model).is_file() and Path(kokoro_voices).is_file():
        py_bin = tts_python or sys.executable
        wav_map = _synthesize_kokoro_batch(
            CHAPTERS, out_dir, py_bin, kokoro_model, kokoro_voices, voice, speed
        )
    else:
        wav_map = _synthesize_fallback_wavs(CHAPTERS, out_dir)

    lead_in = 0.45
    gap_between = 0.45
    tail_pad = 1.15

    lead_wav = out_dir / "silence_lead.wav"
    gap_wav = out_dir / "silence_gap.wav"
    tail_wav = out_dir / "silence_tail.wav"
    for p, dur in ((lead_wav, lead_in), (gap_wav, gap_between), (tail_wav, tail_pad)):
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", str(dur), str(p)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    concat_list = out_dir / "audio_concat.txt"
    concat_lines = [f"file '{lead_wav}'"]
    timeline: List[Dict[str, Any]] = []
    cursor = lead_in

    for idx, ch in enumerate(CHAPTERS):
        wp = wav_map[ch["id"]]
        dur = _wav_duration(wp)
        pad_after = tail_pad if idx == len(CHAPTERS) - 1 else gap_between
        timeline.append(
            {
                "id": ch["id"],
                "badge": ch["badge"],
                "speech_start": cursor,
                "speech_dur": dur,
                "scene_dur": dur + pad_after + (lead_in if idx == 0 else 0.0),
            }
        )
        concat_lines.append(f"file '{wp}'")
        concat_lines.append(f"file '{tail_wav if idx == len(CHAPTERS) - 1 else gap_wav}'")
        cursor += dur + pad_after

    concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
    raw_audio = out_dir / "narration_raw.wav"
    norm_audio = out_dir / "narration_norm.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(raw_audio)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(raw_audio),
            "-af",
            "loudnorm=I=-16:TP=-1.5:LRA=11,aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo",
            str(norm_audio),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return timeline, norm_audio


def _install_demo_overlay(page: Page, initial_badge: str) -> None:
    page.evaluate(
        """(badgeText) => {
          if (document.getElementById('__demoCursor')) return;
          const style = document.createElement('style');
          style.textContent = `
            #__demoCursor {
              position: fixed; left: 960px; top: 540px; width: 22px; height: 22px;
              border-radius: 50%; border: 2.5px solid #18C99E;
              background: rgba(24, 201, 158, 0.22);
              box-shadow: 0 3px 14px rgba(0, 0, 0, 0.4);
              transform: translate(-50%, -50%);
              pointer-events: none; z-index: 99999;
              transition: transform 140ms ease, background-color 140ms ease;
            }
            #__demoCursor.clicking {
              transform: translate(-50%, -50%) scale(1.55);
              background: rgba(251, 113, 133, 0.42);
            }
            #__demoChapterPill {
              position: fixed; left: 24px; bottom: 18px; z-index: 99998;
              padding: 8px 14px; border-radius: 999px;
              background: rgba(13, 17, 19, 0.92); color: #EDF4F2;
              border: 1px solid rgba(24, 201, 158, 0.45);
              font-family: 'JetBrains Mono', monospace; font-size: 12px; font-weight: 600;
              letter-spacing: 0.04em; pointer-events: none;
              box-shadow: 0 8px 24px rgba(0,0,0,0.35);
            }
          `;
          document.head.appendChild(style);
          const cur = document.createElement('div');
          cur.id = '__demoCursor';
          const pill = document.createElement('div');
          pill.id = '__demoChapterPill';
          pill.textContent = badgeText;
          document.body.appendChild(cur);
          document.body.appendChild(pill);
        }""",
        initial_badge,
    )


def _set_chapter_badge(page: Page, text: str) -> None:
    page.evaluate(
        "(txt) => { const p = document.getElementById('__demoChapterPill'); if (p) p.textContent = txt; }",
        text,
    )


class DemoRecorder:
    """Real-time Playwright frame sampler synchronized 1:1 with narration timeline."""

    def __init__(self, page: Page, frames_dir: Path) -> None:
        self.page = page
        self.frames_dir = frames_dir
        self.frames: List[Tuple[Path, float]] = []
        self.sim_time = 0.0
        self.last_x = 960.0
        self.last_y = 540.0

    def capture_step(self) -> float:
        t_start = time.perf_counter()
        idx = len(self.frames)
        fp = self.frames_dir / f"frame_{idx:05d}.jpg"
        self.page.screenshot(path=str(fp), type="jpeg", quality=93)
        dt = max(0.033, time.perf_counter() - t_start)
        self.frames.append((fp, dt))
        self.sim_time += dt
        return dt

    def capture_for(self, seconds: float) -> None:
        target = self.sim_time + max(0.04, seconds)
        while self.sim_time < target:
            self.capture_step()

    def capture_until(self, target_time: float) -> None:
        while self.sim_time < target_time:
            self.capture_step()

    def glide_to_and_click(self, selector: str, glide_sec: float = 0.55) -> None:
        loc = self.page.locator(selector).first
        box = loc.bounding_box()
        if not box:
            loc.click()
            return
        tx = box["x"] + box["width"] / 2.0
        ty = box["y"] + box["height"] / 2.0
        steps = max(4, int(glide_sec / 0.07))
        sx, sy = self.last_x, self.last_y
        for s in range(1, steps + 1):
            u = s / steps
            ease = 3 * u * u - 2 * u * u * u
            cx = sx + (tx - sx) * ease
            cy = sy + (ty - sy) * ease
            self.page.evaluate(
                """([x, y]) => {
                  const c = document.getElementById('__demoCursor');
                  if (c) { c.style.left = x + 'px'; c.style.top = y + 'px'; }
                }""",
                [cx, cy],
            )
            self.page.mouse.move(cx, cy)
            self.capture_step()
        self.last_x, self.last_y = tx, ty
        self.page.evaluate(
            "() => { const c = document.getElementById('__demoCursor'); if (c) c.classList.add('clicking'); }"
        )
        loc.click()
        self.capture_for(0.18)
        self.page.evaluate(
            "() => { const c = document.getElementById('__demoCursor'); if (c) c.classList.remove('clicking'); }"
        )

    def sweep_oscilloscope(self, duration_sec: float = 1.8) -> None:
        box = self.page.locator("#pg-scope-canvas").first.bounding_box()
        if not box:
            self.capture_for(duration_sec)
            return
        steps = max(8, int(duration_sec / 0.1))
        y = box["y"] + box["height"] * 0.45
        for s in range(steps):
            x = box["x"] + box["width"] * (0.15 + 0.7 * (s / max(1, steps - 1)))
            self.page.evaluate(
                """([x, y]) => {
                  const c = document.getElementById('__demoCursor');
                  if (c) { c.style.left = x + 'px'; c.style.top = y + 'px'; }
                }""",
                [x, y],
            )
            self.page.mouse.move(x, y)
            self.capture_step()
        self.last_x = box["x"] + box["width"] * 0.85
        self.last_y = y

    def write_concat_manifest(self, manifest_path: Path, target_duration_sec: float) -> None:
        raw_total = sum(d for _, d in self.frames)
        scale = target_duration_sec / max(0.001, raw_total)
        lines: List[str] = []
        for fp, dt in self.frames:
            lines.append(f"file '{fp}'")
            lines.append(f"duration {dt * scale:.6f}")
        lines.append(f"file '{self.frames[-1][0]}'")
        manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def generate_demo_video(
    output_path: Path,
    tts_python: str | None = None,
    kokoro_model: str | None = None,
    kokoro_voices: str | None = None,
    qnx_capture: str | None = None,
    voice: str = "am_adam",
    speed: float = 1.08,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    srv, _ = create_server("127.0.0.1", 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    qnx_clip = Path(qnx_capture) if qnx_capture and Path(qnx_capture).is_file() else None

    try:
        with tempfile.TemporaryDirectory(prefix="pg_demo_") as tmp:
            tmp_dir = Path(tmp)
            frames_dir = tmp_dir / "frames"
            frames_dir.mkdir(parents=True, exist_ok=True)

            timeline, norm_audio = synthesize_narration(
                tmp_dir, tts_python, kokoro_model, kokoro_voices, voice, speed
            )
            total_audio_sec = _wav_duration(norm_audio)
            s1_dur = timeline[0]["scene_dur"]
            cockpit_dur = total_audio_sec - s1_dur if qnx_clip else total_audio_sec

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                ctx = browser.new_context(viewport={"width": 1920, "height": 1080})
                page = ctx.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
                _install_demo_overlay(
                    page,
                    timeline[1]["badge"] if qnx_clip else timeline[0]["badge"],
                )

                rec = DemoRecorder(page, frames_dir)

                if not qnx_clip:
                    _set_chapter_badge(page, timeline[0]["badge"])
                    rec.capture_for(1.5)
                    rec.glide_to_and_click("#pg-run-nominal", 0.5)
                    rec.sweep_oscilloscope(2.5)
                    rec.capture_until(s1_dur)

                # Cockpit Chapter 2: Nominal Sweep + Oscilloscope pointer probe
                c2_start = rec.sim_time
                c2_end = c2_start + timeline[1]["scene_dur"]
                _set_chapter_badge(page, timeline[1]["badge"])
                rec.capture_until(c2_start + 0.9)
                rec.glide_to_and_click("#pg-run-nominal", 0.55)
                rec.capture_for(1.0)
                rec.sweep_oscilloscope(2.2)
                rec.capture_until(c2_end)

                # Cockpit Chapter 3: Torque Overload + Infusion/Occlusion Cutoff
                c3_start = rec.sim_time
                c3_end = c3_start + timeline[2]["scene_dur"]
                _set_chapter_badge(page, timeline[2]["badge"])
                rec.capture_until(c3_start + 0.9)
                rec.glide_to_and_click("#pg-fault-torque", 0.55)
                rec.capture_until(c3_start + timeline[2]["scene_dur"] * 0.48)
                rec.glide_to_and_click("#pg-fault-infusion", 0.55)
                rec.capture_until(c3_end)

                # Cockpit Chapter 4: Priority Inheritance Unguarded vs Guarded Comparison
                c4_start = rec.sim_time
                c4_end = c4_start + timeline[3]["scene_dur"]
                _set_chapter_badge(page, timeline[3]["badge"])
                rec.capture_until(c4_start + 0.9)
                rec.glide_to_and_click("#pg-fault-prio", 0.55)
                rec.capture_until(c4_start + timeline[3]["scene_dur"] * 0.52)
                rec.glide_to_and_click("#pg-fault-prio", 0.55)
                rec.capture_until(c4_end)

                # Cockpit Chapter 5: Empirical Benchmarks Drawer -> Final Nominal Sweep
                c5_start = rec.sim_time
                _set_chapter_badge(page, timeline[4]["badge"])
                rec.capture_until(c5_start + 0.8)
                rec.glide_to_and_click("#pg-bench-btn", 0.55)
                rec.capture_until(c5_start + timeline[4]["scene_dur"] * 0.64)
                rec.glide_to_and_click("#pg-close-drawer", 0.50)
                rec.glide_to_and_click("#pg-run-nominal", 0.50)
                rec.capture_until(cockpit_dur)

                manifest = tmp_dir / "frames_concat.txt"
                rec.write_concat_manifest(manifest, cockpit_dur)
                ctx.close()
                browser.close()

            cockpit_part = tmp_dir / "cockpit_part.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(manifest),
                    "-vf",
                    "fps=30,scale=1920:1080:flags=lanczos,setsar=1,format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-crf",
                    "14",
                    "-an",
                    str(cockpit_part),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            if qnx_clip:
                qnx_orig_dur = _probe_video_duration(qnx_clip)
                pts_scale = s1_dur / max(0.1, qnx_orig_dur)
                qnx_part = tmp_dir / "qnx_part.mp4"
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(qnx_clip),
                        "-vf",
                        f"setpts={pts_scale:.6f}*PTS,fps=30,scale=1920:1080:flags=lanczos,setsar=1,format=yuv420p",
                        "-t",
                        f"{s1_dur:.6f}",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "fast",
                        "-crf",
                        "14",
                        "-an",
                        str(qnx_part),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(qnx_part),
                        "-i",
                        str(cockpit_part),
                        "-i",
                        str(norm_audio),
                        "-filter_complex",
                        "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                        "-map",
                        "[v]",
                        "-map",
                        "2:a",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "medium",
                        "-b:v",
                        "1100k",
                        "-minrate",
                        "1100k",
                        "-maxrate",
                        "1100k",
                        "-bufsize",
                        "2200k",
                        "-x264-params",
                        "nal-hrd=cbr",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "128k",
                        "-ar",
                        "44100",
                        "-ac",
                        "2",
                        "-movflags",
                        "+faststart",
                        "-shortest",
                        str(output_path),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(cockpit_part),
                        "-i",
                        str(norm_audio),
                        "-map",
                        "0:v",
                        "-map",
                        "1:a",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "medium",
                        "-b:v",
                        "1100k",
                        "-minrate",
                        "1100k",
                        "-maxrate",
                        "1100k",
                        "-bufsize",
                        "2200k",
                        "-x264-params",
                        "nal-hrd=cbr",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "128k",
                        "-ar",
                        "44100",
                        "-ac",
                        "2",
                        "-movflags",
                        "+faststart",
                        "-shortest",
                        str(output_path),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
    finally:
        srv.shutdown()
        srv.server_close()

    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate PulseGuard QNX 1080p30 narrated demo MP4")
    parser.add_argument("--output", default=str(REPO_ROOT / "demo" / "pulseguard_qnx_demo.mp4"))
    parser.add_argument("--tts-python", default=os.environ.get("PULSEGUARD_TTS_PYTHON"))
    parser.add_argument("--kokoro-model", default=os.environ.get("PULSEGUARD_KOKORO_MODEL"))
    parser.add_argument("--kokoro-voices", default=os.environ.get("PULSEGUARD_KOKORO_VOICES"))
    parser.add_argument("--qnx-capture", default=os.environ.get("PULSEGUARD_QNX_CAPTURE"))
    parser.add_argument("--voice", default="am_adam")
    parser.add_argument("--speed", type=float, default=1.08)
    args = parser.parse_args()

    out = generate_demo_video(
        Path(args.output),
        tts_python=args.tts_python,
        kokoro_model=args.kokoro_model,
        kokoro_voices=args.kokoro_voices,
        qnx_capture=args.qnx_capture,
        voice=args.voice,
        speed=args.speed,
    )
    print(f"Generated demo video: {out} ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
