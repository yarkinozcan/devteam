"""Runs the real `claude` program against a fake model server on this computer.
No account is used and nothing is sent out. Skipped when `claude` isn't installed."""
import json, os, shutil, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
import devteam as dt
import test_devteam
from test_devteam import rec, plan


class Fake(BaseHTTPRequestHandler):
    steps, seen = {}, []
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_HEAD(self): self.reply(b"", "text/plain")
    def do_GET(self): self.reply(b"{}", "application/json")
    def reply(self, body, kind):
        self.send_response(200); self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["content-length"])) or b"{}")
        if "count_tokens" in self.path:
            return self.reply(b'{"input_tokens": 10}', "application/json")
        if "/messages" not in self.path:
            return self.reply(b"{}", "application/json")
        system = json.dumps(req.get("system"))
        role = next((r for r, k in (("manager", "You are the manager"), ("reviewer", "You are the technical reviewer"),
                                    ("engineer", "the engineer who owns"),
                                    ("survey", "You are setting up a software team")) if k in system), None)
        if not role and "The team is a separate program" in json.dumps(req["messages"]):
            role = "person"
        Fake.seen.append((role, req))
        step = Fake.steps[role].pop(0) if role and Fake.steps.get(role) else {"text": "ok"}
        size = step.get("size", 1000)
        block = ({"type": "text", "text": ""} if "text" in step else
                 {"type": "tool_use", "id": f"toolu_{len(Fake.seen)}", "name": step["tool"], "input": {}})
        delta = ({"type": "text_delta", "text": step["text"]} if "text" in step else
                 {"type": "input_json_delta", "partial_json": json.dumps(step["input"])})
        ev = [{"type": "message_start", "message": {"id": f"msg_{len(Fake.seen)}", "type": "message", "role": "assistant",
               "model": req["model"], "content": [], "stop_reason": None, "stop_sequence": None,
               "usage": {"input_tokens": size, "output_tokens": 1}}},
              {"type": "content_block_start", "index": 0, "content_block": block},
              {"type": "content_block_delta", "index": 0, "delta": delta},
              {"type": "content_block_stop", "index": 0},
              {"type": "message_delta", "delta": {"stop_reason": "end_turn" if "text" in step else "tool_use", "stop_sequence": None},
               "usage": {"output_tokens": 20}}, {"type": "message_stop"}]
        self.reply("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in ev).encode(), "text/event-stream")


def final(say, **k):
    return {"tool": "StructuredOutput", "input": say, **k}


@unittest.skipUnless(shutil.which("claude"), "claude is not installed")
class Real(unittest.TestCase):
    def setUp(self):
        self.b = test_devteam.T("test_question_only"); self.b.setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        home = Path(self.b.tmp.name).resolve() / "claude-home"; home.mkdir()
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC", "CLAUDE")) and "PROXY" not in k.upper()}
        self.env = mock.patch.dict(os.environ, {**keep, "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home),
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{self.srv.server_port}", "ANTHROPIC_API_KEY": "sk-ant-fake",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "NO_PROXY": "*"}, clear=True)
        self.env.start()
        self.b.cfg["engines"] = {}; self.b.cfg["roles"] = {}
        self.b.save_cfg(commit=True)
        Fake.seen = []

    def tearDown(self):
        self.env.stop(); self.srv.shutdown(); self.srv.server_close(); self.b.tearDown()

    def test_guard_recall_and_flow(self):
        p = dt.Project(self.b.repo)
        p.add_record("orders", rec(["orders/send.py"]), "a", ""); self.b.git("add", "-A"); self.b.git("commit", "-qm", "m")
        done = {"status": "done", "report": "did it", "records": [rec(["orders/send.py"])]}
        wt = dt.Path(os.environ["DEVTEAM_HOME"]) / "worktrees" / f"repo-{abs(dt.hash_text(str(p.root))):x}-r1"
        f = lambda x: str(wt / x)
        Fake.steps = {"manager": [final(plan(("orders", "Add retries"))["say"])],
                      "engineer": [{"tool": "Read", "input": {"file_path": f("orders/send.py")}},
                                   {"tool": "Read", "input": {"file_path": f("ui/page.py")}},
                                   {"tool": "Edit", "input": {"file_path": f("ui/page.py"), "old_string": "x = 1", "new_string": "x = 2"}},
                                   {"tool": "Bash", "input": {"command": "touch /tmp/should-not-exist-devteam", "description": "x"}},
                                   {"tool": "Bash", "input": {"command": self.b.cfg["test_command"], "description": "tests"}},
                                   {"tool": "Write", "input": {"file_path": f(".devteam/local/notes.md"), "content": "note"}},
                                   {"tool": "Edit", "input": {"file_path": f("orders/send.py"), "old_string": "return o", "new_string": "return o  # sent"}},
                                   final(done, size=5000)],
                      "reviewer": [final({"verdict": "approve", "comments": []})]}
        self.assertEqual(self.b.run_("do", "x"), 0)
        self.assertEqual(self.b.req()["status"], "ready")
        self.assertEqual(self.b.req()["tasks"][0]["changed"], ["orders/send.py"])
        eng = [json.dumps(r["messages"]) for role, r in Fake.seen if role == "engineer"]
        self.assertIn("Team memory about orders/send.py", eng[1])     # recall arrives with the read
        self.assertEqual(eng[-1].count("Team memory about orders/send.py"), 1)
        self.assertIn("the ui engineer owns it", eng[3])               # edit blocked, owner named
        self.assertFalse(os.path.exists("/tmp/should-not-exist-devteam"))
        m = [r for role, r in Fake.seen if role == "manager"][0]
        self.assertFalse({"Read", "Edit", "Write", "Bash", "Grep", "Glob"} & {t["name"] for t in m["tools"]})
        rv = [r for role, r in Fake.seen if role == "reviewer"][0]
        self.assertFalse({"Edit", "Write", "Bash"} & {t["name"] for t in rv["tools"]})
        u = dt.read_jsonl(p.local / "usage.jsonl")
        self.assertGreaterEqual(max(x["peak_context"] for x in u if x["role"] == "engineer"), 5000)

    def test_handover_request_and_hard_stop(self):
        read = {"tool": "Read", "input": {"file_path": "check.py"}}
        Fake.steps = {"manager": [final(plan(("orders", "t"))["say"])],
                      "engineer": [{**read, "size": 130000},
                                   final({"status": "handoff", "report": "half", "records": [], "handoff": "do the rest"}),
                                   {**read, "size": 180000}, {"text": "never reached in this session"}]}
        # Session 1 is asked to hand over; session 2 blows past the hard stop; session 3 has no script left.
        self.b.cfg["limits"] = {"sessions_per_task": 2}; self.b.save_cfg(commit=True)
        self.b.run_("do", "x")
        eng = [json.dumps(r["messages"]) for role, r in Fake.seen if role == "engineer"]
        self.assertIn("Your context is filling up", eng[1])
        self.assertIn("do the rest", eng[2])
        self.assertEqual([x["stopped"] for x in dt.read_jsonl(self.b.repo / ".devteam/local/usage.jsonl") if x["role"] == "engineer"],
                         ["", "context almost full"])
        print("costs:", [(x["role"], x["usd"], x["stopped"]) for x in dt.read_jsonl(self.b.repo / ".devteam/local/usage.jsonl")])

    def test_plugin_runs_the_team_from_inside_claude_code(self):
        import subprocess
        root = HERE.parent
        cli = lambda *a, **k: subprocess.run(["claude", *a], cwd=self.b.repo, capture_output=True, text=True, timeout=120, **k)
        self.assertEqual(cli("plugin", "validate", "--strict", str(root)).returncode, 0)
        q = cli("plugin", "marketplace", "add", str(root)); self.assertEqual(q.returncode, 0, q.stderr)
        q = cli("plugin", "install", "devteam@devteam-local"); self.assertEqual(q.returncode, 0, q.stderr)
        cmd = f"""python3 "{root}/devteam.py" do - <<'DEVTEAM_REQUEST'\nretry "failed" orders; it's $HOME\nDEVTEAM_REQUEST"""
        wt = dt.Path(os.environ["DEVTEAM_HOME"]) / "worktrees" / f"repo-{abs(dt.hash_text(str(self.b.repo))):x}-r1"
        Fake.steps = {"person": [{"tool": "Bash", "input": {"command": cmd, "description": "Run the team", "timeout": 110000}},
                                 {"text": "The team finished."}],
                      "manager": [final(plan(("orders", "Add retries"))["say"])],
                      "engineer": [{"tool": "Write", "input": {"file_path": str(wt / "orders/new.py"), "content": "R = 3\n"}},
                                   final({"status": "done", "report": "did it", "records": [rec(["orders/new.py"])]})],
                      "reviewer": [final({"verdict": "approve", "comments": []})]}
        q = cli("-p", "/devteam:do retry orders", "--permission-mode", "default")
        self.assertIn("The team finished.", q.stdout, q.stderr)
        seen = [json.dumps(r["messages"]) for role, r in Fake.seen if role == "person"]
        self.assertIn(f"{root}/devteam.py", seen[0])  # the plugin's own folder was filled in
        self.assertIn("1 of 1 task(s) done", seen[1])
        self.assertEqual((self.b.req()["status"], self.b.req()["message"]), ("ready", """retry "failed" orders; it's $HOME"""))

    def test_survey_sets_up_the_team(self):
        for f in (self.b.repo / ".devteam/modules").glob("*.json"): f.unlink()
        self.b.git("add", "-A"); self.b.git("commit", "-qm", "empty team")
        mods = [{"module": "orders", "engineer": "Omar", "paths": ["orders/"], "summary": "Sends orders."},
                {"module": "ui", "engineer": "Uma", "paths": ["ui"], "summary": "Pages."}]
        Fake.steps = {"survey": [final({"product": "An order tool", "modules": mods, "standards": "- be nice",
                                        "test_command": "true", "format_command": ""})]}
        self.assertEqual(self.b.run_("survey"), 0)
        self.assertEqual(set(dt.Project(self.b.repo).modules()), {"orders", "ui"})
        self.assertIn("An order tool", (self.b.repo / ".devteam/product.md").read_text())

    def test_unreachable_model_is_reported_plainly(self):
        os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:9"
        os.environ["CLAUDE_CODE_MAX_RETRIES"] = "0"
        self.assertEqual(self.b.run_("do", "x"), 1)
        self.assertIsNone(dt.Team(dt.Project(self.b.repo)).open_request())

if __name__ == "__main__":
    unittest.main()
