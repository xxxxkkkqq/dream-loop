"""Real headless Chromium E2E test for the Dream Loop Workbench frontend + backend.

Starts a real authenticated ``dreamloop.workbench.server`` subprocess and a
local static HTTP server for ``web/`` on ``http://127.0.0.1:4173``, then drives
the full user workflow in real Chromium via Playwright:
- URL token stripping & memory-only auth (never persisted in URL/localStorage)
- Connection settings drawer login
- Bilingual ZH/EN toggle
- Demo task creation (mock harness, CPU-only, real dlbox sandbox)
- Human Review Gate inspection of problem / baseline / evaluator artifacts
- Approval -> live SSE timeline + Web Worker topology metrics + virtualized nodes
- Node inspection -> Probe -> Promote -> Generate Patch -> View Diff -> Escape
- Context drawer & Library search
- Clean SIGTERM server shutdown with zero JS page errors
"""
from __future__ import annotations

from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


class _WebStaticHandler(SimpleHTTPRequestHandler):
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".mjs": "application/javascript; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / "web"), **kwargs)

    def log_message(self, format, *args):
        return


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _start_backend(runtime_root: str, token: str) -> tuple[subprocess.Popen, int]:
    env = {
        **os.environ,
        "DREAMLOOP_CPU_ONLY": "1",
        "CUDA_VISIBLE_DEVICES": "",
        "WORKBENCH_ADMIN_TOKEN": token,
        "PYTHONUNBUFFERED": "1",
    }
    proc = subprocess.Popen(
        [
            sys.executable, "-B", "-m", "dreamloop.workbench.server",
            "--config", str(ROOT / "config.yaml"),
            "--repo-root", str(ROOT),
            "--runtime-root", runtime_root,
            "--host", "127.0.0.1",
            "--port", "0",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 20.0
    assert proc.stdout is not None
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                err = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"workbench server exited early ({proc.returncode}): {err}")
            time.sleep(0.05)
            continue
        if line.startswith("DREAMLOOP_BACKEND_READY "):
            payload = json.loads(line.split(" ", 1)[1])
            return proc, int(payload["port"])
    proc.terminate()
    raise TimeoutError("workbench server did not emit DREAMLOOP_BACKEND_READY in time")


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class RealBrowserWorkbenchE2E(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix="dreamloop-browser-e2e-")
        self.token = "e2e-" + secrets.token_hex(16)
        self.static_server = _ReusableHTTPServer(("127.0.0.1", 4173), _WebStaticHandler)
        self.static_thread = threading.Thread(target=self.static_server.serve_forever, daemon=True)
        self.static_thread.start()
        self.backend_proc, self.backend_port = _start_backend(self.tempdir.name, self.token)
        self.backend_url = f"http://127.0.0.1:{self.backend_port}"

    def tearDown(self):
        if self.backend_proc.poll() is None:
            self.backend_proc.send_signal(signal.SIGTERM)
            try:
                self.backend_proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.backend_proc.kill()
                self.backend_proc.wait(timeout=5)
        if self.backend_proc.stdout:
            self.backend_proc.stdout.close()
        if self.backend_proc.stderr:
            self.backend_proc.stderr.close()
        self.static_server.shutdown()
        self.static_server.server_close()
        self.tempdir.cleanup()

    def test_full_workbench_browser_flow(self):
        page_errors: list[str] = []
        console_errors: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.set_default_timeout(20_000)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

            # 1. Open with a leaked ?token= in URL and verify the frontend strips it immediately.
            leaked = "leaked-url-token-xyz"
            page.goto(f"http://127.0.0.1:4173/?backend={self.backend_url}&token={leaked}", wait_until="domcontentloaded")
            page.wait_for_selector(".hero h1")
            self.assertNotIn(leaked, page.url)
            self.assertIn("让下一次尝试", page.locator(".hero h1").inner_text())

            # 2. Authenticate via Connection settings drawer (memory-only token).
            page.locator('header.top button[data-action="settings"]').click()
            page.wait_for_selector("#settings-form")
            page.fill("#backend-url", self.backend_url)
            page.fill("#backend-token", self.token)
            page.locator('#settings-form button[type="submit"]').click()
            page.wait_for_selector("#settings-form", state="detached")
            page.wait_for_selector(".sidebar-footer .dot.online")

            # Clear intentional pre-auth 401 console noise; zero errors allowed from here on.
            console_errors.clear()

            # Verify token is never persisted in URL, localStorage, or sessionStorage.
            stored = page.evaluate(
                "() => JSON.stringify({href: location.href, ls: {...localStorage}, ss: {...sessionStorage}})"
            )
            self.assertNotIn(self.token, stored)
            self.assertNotIn(leaked, stored)

            # 3. Toggle language ZH -> EN and verify UI updates.
            page.locator('button[data-action="toggle-lang"]').click()
            self.assertIn("Let the next attempt stand on this one.", page.locator(".hero h1").inner_text())

            # 4. Select mock harness (deterministic offline demo) and submit demo:python-sum.
            page.select_option("#harness", "mock")
            page.locator('button[data-demo="demo:python-sum"]').click()
            self.assertEqual(page.input_value("#request"), "demo:python-sum")
            self.assertEqual(page.input_value("#human-gate"), "true")
            page.locator("#bootstrap-form button.send-circle").click()

            # 5. Human Review Gate: inspect problem, baseline, evaluator artifacts.
            page.wait_for_selector("section.review #review-heading")
            self.assertIn("Confirm these 3 artifacts", page.locator("#review-heading").inner_text())

            for artifact_kind, expected_snippet in (("problem", "sum"), ("baseline", "def "), ("evaluator", '"hidden": true')):
                page.locator(f'button[data-artifact="{artifact_kind}"]').click()
                page.wait_for_selector(".drawer pre")
                text = page.locator(".drawer .drawer-body").inner_text()
                self.assertIn(expected_snippet, text.lower(), f"missing {expected_snippet!r} in {artifact_kind}: {text[:200]}")
                if artifact_kind == "evaluator":
                    # Hidden test fixture inputs/answers must stay redacted from public summary.
                    self.assertNotIn('"fixtures"', text.lower())
                    self.assertNotIn("[1, 2, 3]", text)
                page.locator('.drawer button[data-action="close-drawer"]').click()
                page.wait_for_selector(".drawer", state="detached")

            # 6. Approve & Explore -> real dlbox execution + SSE timeline + Web Worker metrics.
            page.locator('button[data-action="confirm"]').click()
            page.wait_for_function(
                """() => {
                    const statusEl = document.querySelector('header.top .status');
                    const countEl = document.querySelector('#node-count');
                    const rows = document.querySelectorAll('#node-space button.node-row');
                    const logs = document.querySelectorAll('#event-journal .journal-entry');
                    return statusEl && statusEl.textContent.includes('Review Ready')
                        && countEl && countEl.textContent.includes('best 1.000')
                        && rows.length >= 1 && logs.length >= 1;
                }""",
                timeout=30_000,
            )

            # 7. Open a passing node (score 1.000) and run full Review & Delivery pipeline.
            passing_row = page.locator('#node-space button.node-row:has(.node-score:text("1.000"))').first
            passing_row.click()
            page.wait_for_selector('.drawer button[data-action="probe"]')
            self.assertIn("def ", page.locator(".drawer .drawer-body").inner_text())

            page.locator('.drawer button[data-action="probe"]').click()
            page.wait_for_selector('.drawer button[data-action="promote"]', timeout=20_000)

            page.locator('.drawer button[data-action="promote"]').click()
            page.wait_for_selector('.drawer button[data-action="merge"]', timeout=15_000)

            page.locator('.drawer button[data-action="merge"]').click()
            page.wait_for_selector('.drawer button[data-action="download"]', timeout=15_000)
            page.locator('.drawer button[data-action="show-diff"]').click()
            page.wait_for_selector(".drawer pre")
            diff_text = page.locator(".drawer pre").inner_text()
            self.assertTrue("---" in diff_text or "+++" in diff_text or "def " in diff_text, diff_text[:300])

            # Escape closes the drawer cleanly.
            page.keyboard.press("Escape")
            page.wait_for_selector(".drawer", state="detached")

            # 8. Open Context drawer and verify isolation boundary description.
            page.locator('header.top button[data-action="context"]').click()
            page.wait_for_selector(".drawer")
            self.assertIn("dlbox", page.locator(".drawer .drawer-body").inner_text())
            page.keyboard.press("Escape")
            page.wait_for_selector(".drawer", state="detached")

            # 9. Visit Library page and execute search.
            page.locator('button[data-action="library"]').click()
            page.wait_for_selector("#library-form")
            page.fill("#library-query", "sum")
            page.locator('#library-form button[type="submit"]').click()
            page.wait_for_selector(".lib-container")

            # 10. Switch back to ZH and assert zero errors across the entire flow.
            page.locator('button[data-action="toggle-lang"]').click()
            self.assertIn("可复用资产库", page.locator(".lib-container h1").inner_text())
            self.assertEqual(page.locator("#error").inner_text().strip(), "")
            self.assertEqual(page_errors, [], f"unexpected JS page errors: {page_errors}")
            self.assertEqual(console_errors, [], f"unexpected browser console errors: {console_errors}")

            browser.close()

        # Verify clean SIGTERM shutdown of the real workbench server.
        self.backend_proc.send_signal(signal.SIGTERM)
        exit_code = self.backend_proc.wait(timeout=15)
        self.assertEqual(exit_code, 0, f"server did not exit cleanly on SIGTERM (code={exit_code})")


def main():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("real browser E2E self-test OK")


if __name__ == "__main__":
    main()
