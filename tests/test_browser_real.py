"""Real Playwright Chromium integration test against a local test HTTP server."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from harness.config import Config
from harness.llm import ProviderCapabilities
from harness.tools.browser import BrowserManager, make_browser_tools


class BrowserRealTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.submitted = []

        submitted = self.submitted

        class Site(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/download.txt":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Disposition", "attachment; filename=jarvis_report.txt")
                    self.end_headers()
                    self.wfile.write(b"JARVIS_DOWNLOAD_VERIFIED_42")
                    return
                if self.path == "/second":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<html><title>Second Tab</title><body><h1>Second Page</h1></body></html>")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"""<html><head><title>JARVIS Test App</title></head>
                <body>
                  <h1>Welcome</h1>
                  <form method="POST" action="/submit" enctype="multipart/form-data">
                    <input id="username" name="username" type="text" placeholder="Name"/>
                    <input id="upfile" name="upfile" type="file"/>
                    <button id="go" type="submit">Submit Form</button>
                  </form>
                  <a id="dl" href="/download.txt">Download Report</a>
                </body></html>""")

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                submitted.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html><title>Submitted</title><body><p id='status'>Form Received</p></body></html>")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    async def test_real_chromium_navigation_form_upload_download_tabs_and_screenshot(self):
        cfg = Config(CHECKPOINT_DB=self.root / "cp.sqlite", desktop_vision=False, browser_idle_close_seconds=60)
        ctx = SimpleNamespace(config=cfg, llm=SimpleNamespace(capabilities=ProviderCapabilities(vision=False)))
        mgr, tools = make_browser_tools(ctx)
        self.addCleanup(mgr.close)
        by_name = {t.name: t for t in tools}

        nav = json.loads(await by_name["browser_navigate"].ainvoke({"url": self.base_url}))
        self.assertEqual(nav["title"], "JARVIS Test App")

        insp = json.loads(await by_name["browser_inspect"].ainvoke({}))
        self.assertIn("Welcome", insp["text_preview"])
        self.assertTrue(any(el["selector"] == "#username" for el in insp["elements"]))

        # Tabs
        tab2 = json.loads(await by_name["browser_tabs"].ainvoke({"action": "new", "url": f"{self.base_url}/second"}))
        self.assertEqual(tab2["tab_index"], 1)
        tabs = json.loads(await by_name["browser_tabs"].ainvoke({"action": "list"}))
        self.assertEqual(len(tabs["tabs"]), 2)
        await by_name["browser_tabs"].ainvoke({"action": "close", "index": 1})

        # Download & verify contents
        dl_dest = self.root / "downloaded.txt"
        dl = json.loads(await by_name["browser_upload_download"].ainvoke({
            "action": "download", "selector": "#dl", "file_path": str(dl_dest),
        }))
        self.assertTrue(dl["ok"])
        self.assertEqual(dl_dest.read_text(encoding="utf-8"), "JARVIS_DOWNLOAD_VERIFIED_42")

        # Upload & form submit
        up_file = self.root / "upload.txt"
        up_file.write_text("UPLOAD_PAYLOAD_XYZ", encoding="utf-8")
        await by_name["browser_upload_download"].ainvoke({
            "action": "upload", "selector": "#upfile", "file_path": str(up_file),
        })
        await by_name["browser_act"].ainvoke({"action": "fill", "selector": "#username", "value": "Aryan"})
        await by_name["browser_act"].ainvoke({"action": "click", "selector": "#go"})
        await by_name["browser_act"].ainvoke({"action": "wait_selector", "selector": "#status"})

        eval_res = json.loads(await by_name["browser_eval"].ainvoke({"script": "document.querySelector('#status').textContent"}))
        self.assertEqual(eval_res["result"], "Form Received")
        self.assertTrue(any("Aryan" in s and "UPLOAD_PAYLOAD_XYZ" in s for s in self.submitted))

        shot = json.loads(await by_name["browser_screenshot"].ainvoke({}))
        self.assertTrue(Path(shot["saved"]).exists())
        self.assertGreater(Path(shot["saved"]).stat().st_size, 100)


if __name__ == "__main__":
    unittest.main()
