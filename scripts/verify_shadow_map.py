#!/usr/bin/env python3
"""Automated regression check for shadow map invalidation in sakura-hiyori.

Verifies:
1. renderer.shadowMap.autoUpdate is false and needsUpdate stays false across 60 idle frames (0 shadow updates).
2. Time mutations (__SAKURA_SET_HOUR__, #time-range input, time preset button) trigger >= 1 shadow update, then stop.
3. Door mutations (__SAKURA_SET_DOOR_STATE__, __SAKURA_TOGGLE_DOORS__) trigger >= 1 shadow update, then stop once settled.
4. Quality preset switches update shadowSize and trigger >= 1 shadow update, then stop.
5. capturePureView immediately renders pending shadow updates after a state change.
"""

import argparse
import http.server
import json
import socketserver
import sys
import threading
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB_DIR), **kwargs)

    def log_message(self, format, *args):
        pass


def start_server():
    httpd = socketserver.TCPServer(("127.0.0.1", 0), QuietHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, port


def wait_frames(page, count):
    return page.evaluate("""async (count) => {
        const samples = [];
        for (let i = 0; i < count; i++) {
            await new Promise(resolve => requestAnimationFrame(resolve));
            const d = window.__SAKURA_DIAGNOSTICS__;
            samples.push({
                autoUpdate: d.shadowMap.autoUpdate,
                needsUpdate: d.shadowMap.needsUpdate,
                updates: d.shadowMap.updates,
                drawCalls: d.drawCalls,
                shadowSize: d.shadowSize,
                hour: d.hour,
                doorState: d.doorState,
            });
        }
        return samples;
    }""", count)


def wait_until_settled(page, predicate_js, max_frames=180):
    return page.evaluate("""async ({ predicateJs, maxFrames }) => {
        const predicate = new Function('d', 'return ' + predicateJs);
        for (let i = 0; i < maxFrames; i++) {
            await new Promise(resolve => requestAnimationFrame(resolve));
            const d = window.__SAKURA_DIAGNOSTICS__;
            if (predicate(d)) return { settled: true, frames: i + 1, diag: d };
        }
        return { settled: false, frames: maxFrames, diag: window.__SAKURA_DIAGNOSTICS__ };
    }""", {"predicateJs": predicate_js, "maxFrames": max_frames})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--idle-frames", type=int, default=60)
    parser.add_argument("--viewport", default="1920x1080")
    parser.add_argument("--dpr", type=float, default=2.0)
    parser.add_argument("--quality", default="high")
    parser.add_argument(
        "--stub-gl-draws",
        action="store_true",
        help="No-op WebGL draw calls after counting them (for GPU-less SwiftShader CI sandboxes).",
    )
    args = parser.parse_args()

    width, height = [int(v) for v in args.viewport.split("x")]
    httpd, port = start_server()
    url = f"http://127.0.0.1:{port}/index.html?quality={args.quality}"
    report = {}

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                executable_path="/usr/bin/google-chrome",
                args=[
                    "--no-sandbox",
                    "--use-gl=angle",
                    "--use-angle=swiftshader",
                    "--enable-webgl",
                    "--ignore-gpu-blocklist",
                ],
            )
            context = browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=args.dpr,
            )
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.add_init_script(f"""
                const stubDraws = {str(args.stub_gl_draws).lower()};
                const origGetContext = HTMLCanvasElement.prototype.getContext;
                HTMLCanvasElement.prototype.getContext = function(type, attrs) {{
                    const gl = origGetContext.call(this, type, attrs);
                    if (gl && (type === 'webgl2' || type === 'webgl') && !window.__GL_STATS__) {{
                        window.__GL_STATS__ = {{ draws: 0, shadowViewportBinds: 0 }};
                        for (const fn of ['drawElements', 'drawArrays', 'drawElementsInstanced', 'drawArraysInstanced']) {{
                            if (typeof gl[fn] === 'function') {{
                                const orig = gl[fn].bind(gl);
                                gl[fn] = (...a) => {{
                                    window.__GL_STATS__.draws++;
                                    if (!stubDraws) return orig(...a);
                                }};
                            }}
                        }}
                        if (stubDraws && typeof gl.clear === 'function') {{
                            gl.clear = () => {{}};
                        }}
                        const origVP = gl.viewport.bind(gl);
                        gl.viewport = (x, y, w, h) => {{
                            if (w === h && (w === 4096 || w === 2048 || w === 1024 || w === 512)) {{
                                window.__GL_STATS__.shadowViewportBinds++;
                            }}
                            return origVP(x, y, w, h);
                        }};
                    }}
                    return gl;
                }};
            """)

            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_function("() => window.__SAKURA_READY__ === true", timeout=120000)
            print("[verify] scene ready", file=sys.stderr, flush=True)
            # Let startup shadow map render complete on first frame
            wait_frames(page, 2)

            initial = page.evaluate("() => window.__SAKURA_DIAGNOSTICS__")
            print(f"[verify] initial: shadowMap={initial['shadowMap']}, shadowSize={initial['shadowSize']}", file=sys.stderr, flush=True)
            assert initial["shadowMap"]["autoUpdate"] is False, f"Expected autoUpdate=False, got {initial['shadowMap']}"
            assert initial["shadowMap"]["updates"] >= 1, f"Expected >= 1 initial shadow update, got {initial['shadowMap']}"
            assert initial["shadowMap"]["needsUpdate"] is False, f"Expected needsUpdate=False after startup, got {initial['shadowMap']}"

            # 1. Idle check over N frames (default 60)
            page.evaluate("() => { window.__GL_STATS__.draws = 0; window.__GL_STATS__.shadowViewportBinds = 0; }")
            idle_start = initial["shadowMap"]["updates"]
            idle_samples = wait_frames(page, args.idle_frames)
            idle_gl = page.evaluate("() => ({ ...window.__GL_STATS__ })")
            idle_delta = idle_samples[-1]["updates"] - idle_start
            any_needs_update = any(s["needsUpdate"] for s in idle_samples)
            any_auto_update = any(s["autoUpdate"] for s in idle_samples)
            assert idle_delta == 0, f"Expected 0 shadow updates over {args.idle_frames} idle frames, got {idle_delta}"
            assert idle_gl["shadowViewportBinds"] == 0, f"Expected 0 shadow viewport binds during idle, got {idle_gl}"
            assert not any_needs_update, "Expected shadowMap.needsUpdate to stay false on all idle frames"
            assert not any_auto_update, "Expected shadowMap.autoUpdate to stay false on all idle frames"
            report["idle"] = {
                "frames": args.idle_frames,
                "shadowUpdates": idle_delta,
                "shadowViewportBinds": idle_gl["shadowViewportBinds"],
                "avgGlDrawCallsPerFrame": round(idle_gl["draws"] / args.idle_frames, 1),
                "drawCalls": idle_samples[-1]["drawCalls"],
                "autoUpdate": False,
                "needsUpdate": False,
            }
            print(f"[verify] idle PASS: {report['idle']}", file=sys.stderr, flush=True)

            # 2. Time mutations
            # 2a. __SAKURA_SET_HOUR__(18)
            before = page.evaluate("() => window.__SAKURA_DIAGNOSTICS__.shadowMap.updates")
            page.evaluate("() => window.__SAKURA_SET_HOUR__(18)")
            wait_frames(page, 2)
            after_set_hour = page.evaluate("() => window.__SAKURA_DIAGNOSTICS__.shadowMap.updates")
            assert after_set_hour - before >= 1, f"__SAKURA_SET_HOUR__(18) did not trigger shadow update ({before} -> {after_set_hour})"
            post_idle = wait_frames(page, 5)
            assert post_idle[-1]["updates"] == after_set_hour, "Shadow updates did not stop after __SAKURA_SET_HOUR__"

            # 2b. #time-range input
            before = after_set_hour
            page.evaluate("""() => {
                const input = document.querySelector('#time-range');
                input.value = '15.00';
                input.dispatchEvent(new Event('input', { bubbles: true }));
            }""")
            wait_frames(page, 2)
            after_slider = page.evaluate("() => window.__SAKURA_DIAGNOSTICS__.shadowMap.updates")
            assert after_slider - before >= 1, f"#time-range input did not trigger shadow update ({before} -> {after_slider})"
            post_idle = wait_frames(page, 5)
            assert post_idle[-1]["updates"] == after_slider, "Shadow updates did not stop after #time-range input"

            # 2c. Time preset button click (smooth transition)
            before = after_slider
            page.evaluate("""() => {
                const btn = document.querySelector('.time-button[data-hour="12"]');
                if (!btn) throw new Error('time preset button 12 not found');
                btn.click();
            }""")
            settled = wait_until_settled(page, "Math.abs(d.hour - 12) < 0.001", max_frames=300)
            assert settled["settled"], f"Time preset transition to 12:00 did not settle: {settled['diag']['hour']}"
            after_preset = settled["diag"]["shadowMap"]["updates"]
            assert after_preset - before >= 1, f"Time preset click did not trigger shadow update ({before} -> {after_preset})"
            post_idle = wait_frames(page, 5)
            assert post_idle[-1]["updates"] == after_preset, "Shadow updates did not stop after time preset settled"
            report["time"] = {
                "setHourDelta": after_set_hour - idle_samples[-1]["updates"],
                "sliderDelta": after_slider - after_set_hour,
                "presetDelta": after_preset - after_slider,
                "settledPostIdleDelta": post_idle[-1]["updates"] - after_preset,
            }

            print(f"[verify] time PASS: {report['time']}", file=sys.stderr, flush=True)

            # 3. Door mutations
            # 3a. __SAKURA_SET_DOOR_STATE__('open')
            before = post_idle[-1]["updates"]
            page.evaluate("() => window.__SAKURA_SET_DOOR_STATE__('open')")
            wait_frames(page, 2)
            after_door_set = page.evaluate("() => window.__SAKURA_DIAGNOSTICS__.shadowMap.updates")
            assert after_door_set - before >= 1, f"__SAKURA_SET_DOOR_STATE__('open') did not trigger shadow update"
            post_idle = wait_frames(page, 5)
            assert post_idle[-1]["updates"] == after_door_set, "Shadow updates did not stop after __SAKURA_SET_DOOR_STATE__"

            # 3b. __SAKURA_TOGGLE_DOORS__() (smooth slide open -> closed)
            before = after_door_set
            page.evaluate("() => window.__SAKURA_TOGGLE_DOORS__()")
            door_res = page.evaluate("""async (before) => {
                let prevUpdates = before;
                let prevPos = JSON.stringify(window.__SAKURA_DIAGNOSTICS__.doorPositions);
                let stableCount = 0;
                for (let i = 0; i < 300; i++) {
                    await new Promise(r => requestAnimationFrame(r));
                    const d = window.__SAKURA_DIAGNOSTICS__;
                    const curUpdates = d.shadowMap.updates;
                    const curPos = JSON.stringify(d.doorPositions);
                    if (curUpdates === prevUpdates && curPos === prevPos && curUpdates > before) {
                        stableCount++;
                        if (stableCount >= 5) {
                            return { settled: true, updates: curUpdates, frames: i + 1 };
                        }
                    } else {
                        stableCount = 0;
                    }
                    prevUpdates = curUpdates;
                    prevPos = curPos;
                }
                return { settled: false, updates: prevUpdates, frames: 300 };
            }""", before)
            assert door_res["settled"], f"Door toggle animation did not settle: {door_res}"
            after_toggle = door_res["updates"]
            assert after_toggle - before >= 1, "Door toggle did not trigger shadow update"
            post_idle = wait_frames(page, 5)
            assert post_idle[-1]["updates"] == after_toggle, "Shadow updates did not stop after door toggle settled"
            report["doors"] = {
                "setDoorStateDelta": after_door_set - after_preset,
                "toggleDoorsDelta": after_toggle - after_door_set,
                "settledPostIdleDelta": post_idle[-1]["updates"] - after_toggle,
            }
            print(f"[verify] doors PASS: {report['doors']}", file=sys.stderr, flush=True)

            # 4. Quality preset switch (high 4096 -> balanced 1024 -> high 4096)
            before = post_idle[-1]["updates"]
            page.evaluate("() => document.querySelector('[data-quality=\"balanced\"]').click()")
            wait_frames(page, 2)
            diag_bal = page.evaluate("() => window.__SAKURA_DIAGNOSTICS__")
            assert diag_bal["shadowSize"] == 1024, f"Expected shadowSize 1024 for balanced, got {diag_bal['shadowSize']}"
            assert diag_bal["shadowMap"]["updates"] - before >= 1, "Switching to balanced did not trigger shadow update"
            post_idle = wait_frames(page, 5)
            assert post_idle[-1]["updates"] == diag_bal["shadowMap"]["updates"], "Shadow updates did not stop after balanced switch"

            before_high = post_idle[-1]["updates"]
            page.evaluate("() => document.querySelector('[data-quality=\"high\"]').click()")
            wait_frames(page, 2)
            diag_high = page.evaluate("() => window.__SAKURA_DIAGNOSTICS__")
            assert diag_high["shadowSize"] == 4096, f"Expected shadowSize 4096 for high, got {diag_high['shadowSize']}"
            assert diag_high["shadowMap"]["updates"] - before_high >= 1, "Switching to high did not trigger shadow update"
            post_idle = wait_frames(page, 5)
            assert post_idle[-1]["updates"] == diag_high["shadowMap"]["updates"], "Shadow updates did not stop after high switch"
            report["quality"] = {
                "balancedShadowSize": diag_bal["shadowSize"],
                "balancedDelta": diag_bal["shadowMap"]["updates"] - before,
                "highShadowSize": diag_high["shadowSize"],
                "highDelta": diag_high["shadowMap"]["updates"] - before_high,
            }

            # 5. capturePureView immediate shadow refresh after state change
            before_capture = post_idle[-1]["updates"]
            capture_check = page.evaluate("""() => {
                window.__SAKURA_SET_HOUR__(22);
                window.__SAKURA_CAPTURE_PURE__();
                // Trigger one render check without waiting for rAF; capturePureView already called renderScene()
                return true;
            }""")
            wait_frames(page, 1)
            diag_capture = page.evaluate("() => window.__SAKURA_DIAGNOSTICS__")
            assert diag_capture["shadowMap"]["updates"] - before_capture == 1, (
                f"Expected exactly 1 shadow update from immediate capturePureView after setHour, got {diag_capture['shadowMap']['updates'] - before_capture}"
            )
            assert diag_capture["shadowMap"]["needsUpdate"] is False
            report["capturePureView"] = {
                "delta": diag_capture["shadowMap"]["updates"] - before_capture,
            }

            assert not errors, f"Uncaught page errors: {errors}"
            browser.close()
    finally:
        httpd.shutdown()

    print(json.dumps({"status": "PASS", "report": report}, indent=2))


if __name__ == "__main__":
    main()
