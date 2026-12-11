"""Exercise the installed CLI against a deterministic local streaming endpoint."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class CliTest(unittest.TestCase):
    def setUp(self):
        seen = self.seen = []
        requests = self.requests = []

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(req)
                messages = req["messages"]
                calls = []
                answer = ""
                if "sub-agent" in messages[0]["content"]:
                    if messages[-1]["role"] == "user":
                        calls.append(("read_file", {"path": "spec.txt"}))
                    else:
                        answer = "spec.txt requires double(3) == 6"
                elif messages[-1]["content"] == "Remember Fern":
                    answer = "Got it."
                elif messages[-1]["content"] == "Which name?":
                    answer = "Fern." if any(m.get("content") == "Remember Fern" for m in messages) else "Unknown."
                elif messages[-1]["role"] == "user":
                    calls.extend([("spawn_agent", {"role": "explorer", "task": task})
                                  for task in ("Read the spec", "Check the example")])
                else:
                    last = messages[-1]["content"]
                    if "spec.txt requires" in last:
                        calls.append(("write_file", {"path": "solution.py",
                                                      "content": "def double(n):\n    return n * 2\n"}))
                    elif "Wrote" in last:
                        calls.append(("terminal", {"command": f'"{Path(sys.executable).absolute()}" -c "from solution import double; assert double(3) == 6"'}))
                    elif "exit code: 0" in last:
                        answer = "Verified solution."
                    else:
                        answer = "Unexpected tool result."
                seen.extend(n for n, _ in calls)
                delta = {"content": answer, "reasoning": "Fixture reasoning event."} if answer else {"tool_calls": [
                    {"index": i, "id": f"c{len(messages)}_{i}", "type": "function",
                     "function": {"name": n, "arguments": json.dumps(a)}} for i, (n, a) in enumerate(calls)]}
                packet = {"id": "local", "created": 1, "model": "fixture",
                          "object": "chat.completion.chunk", "choices": [
                              {"index": 0, "delta": delta, "finish_reason": "tool_calls" if calls else "stop"}]}
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(("data: " + json.dumps(packet) + "\n\ndata: [DONE]\n\n").encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "spec.txt").write_text("double(3) == 6")
        self.env = {**os.environ, "HARNESS_LLM_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                    "HARNESS_LLM_MODEL": "fixture", "HARNESS_MAX_STEPS": "2",
                    "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1",
                    "PYTHONPATH": str(Path(__file__).resolve().parents[1])}

    def cli(self, *args, lines=""):
        p = subprocess.run([str(Path(sys.executable).absolute()), "-m", "harness", *args], cwd=self.root, env=self.env,
                           input=lines, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_effort_changes_reach_server(self):
        self.cli(lines="Remember Fern\n/effort medium\nWhich name?\n/effort server\nWhich name?\n/exit\n")
        self.assertEqual([r.get("chat_template_kwargs") for r in self.requests],
                         [{"reasoning_effort": "low"}, {"reasoning_effort": "medium"}, None])
        self.assertEqual(self.requests[0]["temperature"], 1.0)
        self.assertEqual([r.get("thinking_budget_tokens") for r in self.requests], [256, 1024, None])

    def test_run_delegate_edit_test_resume(self):
        self.assertIn("Paused after 2", self.cli("run", "Implement the spec", "--thread-id", "demo"))
        self.assertTrue((self.root / "solution.py").is_file())
        self.assertIn("Verified solution", self.cli("resume", "--thread-id", "demo"))
        self.assertIn("Task already done", self.cli("resume", "--thread-id", "demo"))
        self.assertCountEqual(self.seen, ["spawn_agent"] * 2 + ["read_file"] * 2 + ["write_file", "terminal"])

    def test_chat_reopen_follow_up_and_new(self):
        first = self.cli("chat", "--thread-id", "names", lines="Remember Fern\n/exit\n")
        self.assertEqual(first.count("Assistant> Got it."), 1)
        self.assertIn("Fixture reasoning event.", first)
        again = self.cli(lines="Which name?\n/new\nWhich name?\n/exit\n")
        self.assertIn("Conversation restored", again)
        self.assertIn("Assistant> Fern.", again)
        self.assertIn("Assistant> Unknown.", again)
        self.assertEqual(self.seen, [])

    def test_chat_resumes_tool_work(self):
        self.assertIn("Turn limit reached", self.cli(lines="Implement the spec\n/exit\n"))
        output = self.cli(lines="/continue\n/history\n/exit\n")
        self.assertIn("Work is unfinished", output)
        self.assertIn("Assistant> Verified solution.", output)
        self.assertIn("User> Implement the spec", output)
        self.assertEqual(self.seen.count("write_file"), 1)
