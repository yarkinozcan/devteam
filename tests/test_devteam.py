import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import devteam as dt

ORDERS = "def send(o):\n    return o\n"


def rec(files, why="the exchange blocks us after five fast calls", **k):
    return {"type": "decision", "files": files, "summary": "max 3 retries", "why": why, **k}


def eng(write=None, status="done", records=None, **k):
    return {"role": "engineer", "write": write or {}, "say": {"status": status, "report": "did it",
            "records": [rec(["orders/send.py"])] if records is None else records, **k}}


OK = {"role": "reviewer", "say": {"verdict": "approve", "comments": []}}


def plan(*tasks, hires=(), answer=""):
    return {"role": "manager", "say": {"answer": answer, "hires": list(hires), "tasks": [
        {"module": m, "title": t, "brief": t + " please"} for m, t in tasks]}}


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.repo, self.box = base / "repo", base / "box"
        self.repo.mkdir(); self.box.mkdir()
        os.environ.update(FAKE_BOX=str(self.box), DEVTEAM_HOME=str(base / "home"))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "a@b.c"); self.git("config", "user.name", "Me")
        for f, t in {"orders/send.py": ORDERS, "ui/page.py": "x = 1\n",
                     "check.py": "import sys\nsys.exit('FAILED: broken' if 'BUG' in open('orders/send.py').read() else 0)\n"}.items():
            (self.repo / f).parent.mkdir(exist_ok=True); (self.repo / f).write_text(t)
        self.git("add", "-A"); self.git("commit", "-qm", "first")
        self.run_("init")
        cfg = {"test_command": f"{sys.executable} check.py", "engines": {}, "roles": {}}
        for r in ("manager", "reviewer", "engineer", "specialist"):
            cfg["engines"][r] = {"type": "command", "command": [sys.executable, str(HERE / "fake_agent.py"), r]}
            cfg["roles"][r] = {"engine": r, "model": "x"}
        self.cfg = cfg
        self.save_cfg()
        p = dt.Project(self.repo)
        for n, path in (("orders", "orders"), ("ui", "ui")):
            p.save_module({"name": n, "engineer": n.title(), "paths": [path], "summary": n + " part", "interface": "",
                           "seen": self.git("rev-parse", "HEAD")})
        self.git("add", "-A"); self.git("commit", "-qm", "team")

    def tearDown(self):
        os.chdir("/"); self.tmp.cleanup()

    def save_cfg(self, commit=False):
        (self.repo / ".devteam/config.json").write_text(json.dumps(self.cfg))
        if commit:
            self.git("add", "-A"); self.git("commit", "-qm", "cfg")

    def git(self, *a):
        return subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def run_(self, *a):
        os.chdir(self.repo)
        return dt.main(list(a))

    def script(self, *steps):
        (self.box / "script.json").write_text(json.dumps(steps)); (self.box / "log.jsonl").write_text("")

    def log(self):
        return [json.loads(l) for l in (self.box / "log.jsonl").read_text().splitlines()]

    def left(self):
        return json.loads((self.box / "script.json").read_text())

    def req(self):
        return dt.Team(dt.Project(self.repo)).requests()[-1]

    # ---
    def test_full_flow_then_memory_reaches_next_session(self):
        self.script(plan(("orders", "Add retries")), eng({"orders/send.py": "R = 3\n"}), OK)
        self.assertEqual(self.run_("do", "retry orders"), 0)
        self.assertEqual((self.repo / "orders/send.py").read_text(), ORDERS)  # nothing lands before merge
        self.assertEqual(self.run_("merge"), 0)
        self.assertEqual((self.repo / "orders/send.py").read_text(), "R = 3\n")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("branch", "--list", "devteam/*"), "")
        self.script(plan(("orders", "Fix duplicates")), eng({"orders/send.py": "R = 4\n"}), OK)
        self.assertEqual(self.run_("do", "orders sent twice"), 0)
        manager, engineer, reviewer = self.log()
        self.assertIn("the exchange blocks us after five fast calls", engineer["prompt"])
        self.assertNotIn("Changed in your module by others", engineer["prompt"])  # its own commit isn't news
        self.assertNotIn("def send", manager["prompt"])  # manager never sees code
        self.assertNotIn(str(self.repo), manager["cwd"])
        self.assertIn("+R = 4", reviewer["prompt"])
        self.assertNotIn("did it", reviewer["prompt"])  # reviewer gets no backstory

    def test_question_only(self):
        self.script(plan(answer="Orders sends orders."))
        self.assertEqual(self.run_("do", "what does orders do?"), 0)
        self.assertEqual(self.req()["status"], "answered")

    def test_edit_outside_module_is_undone(self):
        self.script(plan(("orders", "t")), eng({"ui/page.py": "hacked", "ui/new.py": "y", "orders/send.py": "a\n",
                    ".devteam/standards.md": "anything goes"}), eng(), OK)
        self.assertEqual(self.run_("do", "x"), 0)
        self.assertIn("belong to other engineers", self.log()[2]["prompt"])
        self.assertEqual(self.req()["tasks"][0]["changed"], ["orders/send.py"])
        self.run_("merge")
        self.assertEqual((self.repo / "ui/page.py").read_text(), "x = 1\n")
        self.assertFalse((self.repo / "ui/new.py").exists())
        self.assertNotIn("anything goes", (self.repo / ".devteam/standards.md").read_text())

    def test_record_is_mandatory(self):
        self.script(plan(("orders", "t")), eng({"orders/send.py": "a\n"}, records=[rec(["orders/send.py"], why="")]), eng(), OK)
        self.assertEqual(self.run_("do", "x"), 0)
        self.assertIn("left no record", self.log()[2]["prompt"])

    def test_two_failures_go_to_specialist(self):
        bad = eng({"orders/send.py": "BUG\n"})
        good = {**eng({"orders/send.py": "ok\n"}), "role": "specialist"}
        self.script(plan(("orders", "t")), bad, bad, good, OK)
        self.assertEqual(self.run_("do", "x"), 0)
        last = self.log()[3]
        self.assertEqual(last["role"], "specialist")
        self.assertIn("FAILED: broken", last["prompt"])
        self.assertIn("Earlier attempts", last["prompt"])

    def test_reviewer_sends_it_back(self):
        no = {"role": "reviewer", "say": {"verdict": "changes", "comments": ["swallowed error in send"]}}
        self.script(plan(("orders", "t")), eng({"orders/send.py": "a\n"}), no, eng({"orders/send.py": "b\n"}), OK)
        self.assertEqual(self.run_("do", "x"), 0)
        self.assertIn("swallowed error in send", self.log()[3]["prompt"])

    def test_reviewer_cannot_change_code(self):
        sneaky = {**OK, "write": {"orders/send.py": "reviewer was here\n", "extra.py": "x"}}
        self.script(plan(("orders", "t")), eng({"orders/send.py": "a\n"}), sneaky)
        self.assertEqual(self.run_("do", "x"), 0)
        self.run_("merge")
        self.assertEqual((self.repo / "orders/send.py").read_text(), "a\n")
        self.assertFalse((self.repo / "extra.py").exists())

    def test_handoff_continues_in_fresh_session(self):
        self.script(plan(("orders", "t")),
                    eng({"orders/send.py": "half\n", ".devteam/local/notes.md": "limit is 5 calls"}, status="handoff",
                        handoff="wrote half, still need the test"), eng({"orders/send.py": "whole\n"}, records=[]), OK)
        self.assertEqual(self.run_("do", "x"), 0)
        p = self.log()[2]["prompt"]
        self.assertIn("still need the test", p); self.assertIn("limit is 5 calls", p)
        self.assertEqual(self.req()["tasks"][0]["failures"], 0)
        self.run_("merge")
        self.assertEqual(len(dt.Project(self.repo).records("orders")), 1)  # first session's record survived

    def test_no_answer_keeps_work_and_retries(self):
        self.script(plan(("orders", "t")), {"role": "engineer", "write": {"orders/send.py": "half\n"}}, eng(), OK)
        self.assertEqual(self.run_("do", "x"), 0)
        self.assertEqual(self.req()["tasks"][0]["changed"], ["orders/send.py"])

    def test_giving_up_keeps_lessons_but_not_code(self):
        bad = eng({"orders/send.py": "BUG\n"}); sp = {**bad, "role": "specialist"}
        self.script(plan(("orders", "Speed up")), bad, bad, sp, sp, sp)
        self.assertEqual(self.run_("do", "x"), 0)
        self.assertEqual(self.req()["status"], "stopped")
        self.assertIn("+BUG", (self.repo / ".devteam/local/failed/r1.1.patch").read_text())
        self.assertEqual(self.run_("merge"), 0)
        self.assertEqual((self.repo / "orders/send.py").read_text(), ORDERS)
        r = dt.Project(self.repo).records("orders")[-1]
        self.assertEqual(r["type"], "failed"); self.assertIn("Speed up", r["summary"])
        self.assertIn("FAILED: broken", r["tried_and_failed"])

    def test_model_outage_is_not_a_failed_attempt(self):
        self.script(plan(("orders", "t")), {"role": "engineer", "crash": 1})
        self.assertEqual(self.run_("do", "x"), 1)
        self.assertEqual(self.req()["tasks"][0]["failures"], 0)
        self.script(eng({"orders/send.py": "a\n"}), OK)
        self.assertEqual(self.run_("resume"), 0)
        self.assertEqual(self.req()["status"], "ready")

    def test_hiring_splits_a_module(self):
        self.script(plan(("retry", "t"), hires=[{"module": "Retry", "engineer": "Rae", "paths": ["orders/retry"], "summary": "s"}]),
                    eng({"orders/retry/a.py": "1\n"}, records=[rec(["orders/retry/a.py"])]), OK)
        self.assertEqual(self.run_("do", "x"), 0)
        self.run_("merge")
        p = dt.Project(self.repo)
        self.assertEqual(p.owner_of("orders/retry/a.py"), "retry"); self.assertEqual(p.owner_of("orders/send.py"), "orders")
        self.assertFalse(p.may_edit("orders/retry/a.py", "orders"))

    def test_hire_waits_for_approval(self):
        self.cfg["hiring"] = "ask"; self.save_cfg(commit=True)
        self.script(plan(("retry", "t"), hires=[{"module": "retry", "engineer": "Rae", "paths": ["orders/retry"], "summary": "s"}]))
        import io
        from unittest import mock
        with mock.patch.object(sys, "stdin", io.StringIO("retry orders")):
            self.assertEqual(self.run_("do", "-"), 1)
        self.assertIsNone(dt.Team(dt.Project(self.repo)).open_request())
        self.script(eng({"orders/retry/a.py": "1\n"}, records=[rec(["orders/retry/a.py"])]), OK)
        self.assertEqual(self.run_("do", "--approve"), 0)  # the plan is reused, the manager isn't paid twice
        self.assertEqual((self.req()["status"], self.req()["message"]), ("ready", "retry orders"))
        self.assertEqual(self.run_("do", "--approve"), 1)

    def test_bad_hires_are_refused(self):
        t = dt.Team(dt.Project(self.repo))
        got = t.hire(t.main, [{"module": "a", "paths": ["../x"]}, {"module": "b", "paths": [".git"]},
                              {"module": "c", "paths": ["ui/"]}, {"module": "d", "paths": []}], "r")
        self.assertEqual(got, [])

    def test_blocked_engineer_gets_help_from_the_owner(self):
        ask = eng({"orders/send.py": "half\n"}, status="blocked", handoff="need a button",
                  requests=[{"module": "ui", "title": "Add button", "brief": "b"}])
        ui = eng({"ui/page.py": "button\n"}, records=[rec(["ui/page.py"])], interface="button() draws it")
        self.script(plan(("orders", "t")), ask, ui, OK, eng({"orders/send.py": "whole\n"}), OK)
        self.assertEqual(self.run_("do", "x"), 0)
        self.assertEqual([t["status"] for t in self.req()["tasks"]], ["done", "done"])
        self.assertNotIn("+half", self.log()[3]["prompt"])  # unfinished work isn't reviewed with the other's
        self.assertIn("button() draws it", self.log()[4]["prompt"])
        self.assertIn("+half", self.log()[4]["prompt"])

    def test_wrongly_assigned_task_reaches_the_right_engineer(self):
        wrong = eng(status="blocked", records=[], handoff="cause is in the page", requests=[{"module": "ui", "title": "Fix page", "brief": "b"}])
        ui = eng({"ui/page.py": "fixed\n"}, records=[rec(["ui/page.py"])])
        self.script(plan(("orders", "t")), wrong, ui, OK, eng(records=[]))
        self.assertEqual(self.run_("do", "x"), 0)
        self.assertIn("## ui (owns ui)\nui part", self.log()[1]["prompt"])  # it was told who else there is
        self.assertEqual(self.req()["status"], "ready")
        self.assertEqual([t["module"] for t in self.req()["tasks"]], ["ui", "orders"])

    def test_outside_changes_and_stale_records_are_flagged(self):
        self.script(plan(("orders", "t")), eng({"orders/send.py": "a\n"}), OK)
        self.run_("do", "x"); self.run_("merge")
        (self.repo / "orders/send.py").write_text("human edit\n")
        self.git("commit", "-qam", "human tweak")
        self.script(plan(("orders", "t")), eng({"orders/send.py": "b\n"}), OK)
        self.run_("do", "x")
        p = self.log()[1]["prompt"]
        self.assertIn("human tweak", p); self.assertIn("changed since this was written", p)

    def test_replaced_records_drop_out_but_stay_in_the_log(self):
        p = dt.Project(self.repo)
        p.add_record("orders", rec(["orders/send.py"]), "a", "")
        p.add_record("orders", rec(["orders/send.py"], supersedes=["orders-1"], summary="max 5 now"), "a", "")
        self.assertEqual([r["id"] for r in p.recall("./orders/send.py")], ["orders-2"])
        self.assertEqual(len(p.records("orders")), 2)
        for _ in range(9):
            p.add_record("orders", rec(["orders/send.py"]), "a", "")
        self.assertEqual(len(p.recall("orders/send.py")), 5)

    def test_one_request_at_a_time_and_discard(self):
        self.script(plan(("orders", "t")), eng({"orders/send.py": "a\n"}), OK)
        self.run_("do", "x")
        self.assertEqual(self.run_("do", "y"), 1)
        self.assertEqual(self.run_("discard", "--yes"), 0)
        self.assertEqual(self.git("branch", "--list", "devteam/*"), "")
        self.script(plan(answer="hi"))
        self.assertEqual(self.run_("do", "y"), 0)

    def test_rejected_commit_goes_back_to_the_engineer(self):
        h = self.repo / ".git/hooks/pre-commit"
        h.parent.mkdir(exist_ok=True)
        h.write_text("#!/bin/sh\ngrep -q nope orders/send.py && echo no nope && exit 1\nexit 0\n"); h.chmod(0o755)
        self.script(plan(("orders", "t")), eng({"orders/send.py": "nope\n"}), OK, eng({"orders/send.py": "yes\n"}, records=[]), OK)
        self.assertEqual(self.run_("do", "x"), 0)
        self.assertIn("no nope", self.log()[3]["prompt"])
        self.run_("merge")
        self.assertEqual(len(dt.Project(self.repo).records("orders")), 1)

    def test_overloaded_module_is_reported_to_manager(self):
        t = dt.Team(dt.Project(self.repo))
        for i in range(3):
            dt.append_jsonl(t.usage_file, {"role": "engineer", "module": "orders", "task": f"r{i}", "peak_context": 130000})
        self.assertEqual(t.overloaded(), {"orders"})
        self.assertIn("## orders (Orders) OVERLOADED", t.team_brief(t.main))

    def test_ponytail_rules_reach_engineer_and_reviewer_only(self):
        self.assertEqual(self.run_("rules", "nonsense"), 1)
        self.assertEqual(self.run_("rules", "ponytail"), 0)
        self.assertEqual(self.run_("rules", "ponytail"), 1)  # never overwrites rules someone edited
        self.git("add", "-A"); self.git("commit", "-qm", "rules")
        self.script(plan(("orders", "t")), eng({"orders/send.py": "a\n"}), OK)
        self.assertEqual(self.run_("do", "x"), 0)
        m, e, r = [x["prompt"] for x in self.log()]
        self.assertNotIn("How this team works", m)
        self.assertIn("The smallest complete change", e); self.assertIn("Never cut: validation", e)
        self.assertIn("Every finding needs a concrete case", r); self.assertIn("Do not mention: small speed-ups", r)
        self.assertNotIn("Verdict: Ship", r); self.assertNotIn("cut to stay within budget", e + r)
        self.assertNotIn("normal mode", e)
        self.run_("merge"); self.assertEqual(self.run_("rules", "off"), 0)
        self.assertEqual(dt.Project(self.repo).rules("engineer"), "")

    def test_log_trimming(self):
        s = dt.only_failures("ok line\n" * 5000 + "test_a FAILED\nreason here\n" + "ok line\n" * 5000)
        self.assertIn("test_a FAILED\nreason here", s); self.assertLess(len(s), 6100)


if __name__ == "__main__":
    unittest.main()
