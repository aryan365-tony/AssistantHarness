"""Real Linux GUI integration test driving Mousepad through desktop-worker AT-SPI IPC."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from harness.desktop_worker import DesktopWorkerClient


def _system_python_has_atspi() -> bool:
    py = "/usr/bin/python3"
    if not Path(py).exists():
        return False
    p = subprocess.run(
        [py, "-c", "import gi; gi.require_version('Atspi', '2.0'); from gi.repository import Atspi"],
        capture_output=True, text=True, timeout=5,
    )
    return p.returncode == 0


@unittest.skipUnless(
    os.environ.get("DISPLAY") and shutil.which("mousepad") and _system_python_has_atspi(),
    "Requires active DISPLAY, mousepad, and system python3-gi Atspi",
)
class RealLinuxGuiTests(unittest.TestCase):
    def test_desktop_worker_mousepad_edit_menu_save_and_verify_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock = Path(tmp) / "desktop.sock"
            cap = Path(tmp) / "cap"
            cap.mkdir()
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            test_file = Path(tmp) / "gui_note.txt"
            test_file.write_text("Initial line\n", encoding="utf-8")

            worker = subprocess.Popen(
                [".venv/bin/python", "-m", "harness", "desktop-worker", "--socket", str(sock), "--capture-dir", str(cap)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "GTK_MODULES": "gail:atk-bridge",
                "NO_AT_BRIDGE": "0",
                "GDK_BACKEND": "x11",
            }
            app = subprocess.Popen(
                ["mousepad", "--disable-server", str(test_file)],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.time() + 10.0
                while time.time() < deadline and not sock.exists():
                    time.sleep(0.1)
                self.assertTrue(sock.exists(), "desktop-worker failed to bind socket")

                client = DesktopWorkerClient(sock)
                caps = client.capabilities()
                self.assertTrue(caps.get("atspi"), f"Atspi unavailable: {caps}")

                w_deadline = time.time() + 8.0
                wins = []
                while time.time() < w_deadline:
                    wins = client.windows().get("windows", [])
                    if any("gui_note.txt" in w for w in wins):
                        break
                    time.sleep(0.25)
                self.assertTrue(any("gui_note.txt" in w for w in wins), f"Mousepad window missing: {wins}")

                fw = client.focus_window("gui_note.txt")
                self.assertEqual(fw.get("status"), "verified")

                obs = client.observe(role_filter="Edit")
                edit_lines = [l for l in obs.splitlines() if "Edit" in l]
                self.assertTrue(edit_lines, f"No Edit element in tree:\n{obs}")
                eid = edit_lines[0].split("]")[0].lstrip("[")

                target_text = "Verified by JARVIS v0.3 desktop-worker AT-SPI!\n"
                type_res = client.act(client.snapshot_id, "type", element=eid, value=target_text)
                self.assertEqual(type_res.get("status"), "verified")

                obs_file = client.observe(query="File")
                file_lines = [l for l in obs_file.splitlines() if '"File"' in l and "Menu" in l]
                self.assertTrue(file_lines, f"No File menu in tree:\n{obs_file}")
                fid = file_lines[0].split("]")[0].lstrip("[")
                client.act(client.snapshot_id, "click", element=fid)
                time.sleep(0.3)

                obs_save = client.observe(query="Save")
                save_lines = [
                    l for l in obs_save.splitlines()
                    if "MenuItem" in l and '"Save' in l and "As" not in l and "All" not in l
                ]
                self.assertTrue(save_lines, f"No Save MenuItem in tree:\n{obs_save}")
                sid = save_lines[0].split("]")[0].lstrip("[")
                save_res = client.act(client.snapshot_id, "click", element=sid)
                self.assertIn(save_res.get("status"), ("verified", "state_changed"))
                time.sleep(0.5)

                self.assertEqual(test_file.read_text(encoding="utf-8"), target_text)
            finally:
                for p in (app, worker):
                    p.terminate()
                    try:
                        p.wait(timeout=3)
                    except Exception:
                        p.kill()


if __name__ == "__main__":
    unittest.main()
