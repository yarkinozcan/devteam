#!/usr/bin/env python3
"""devteam: a manager, engineers who each own a module, and a reviewer.

The model forgets everything between sessions, so nothing important lives in a
session. Each module has a permanent log of decisions and failures inside the
repository; every engineer session starts fresh and loads only the slice it needs.

Standard library only. Needs Python 3.10+, git, and a coding agent command line
program (Claude Code by default).
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

VERSION = "0.3.0"
D = ".devteam"
CHARS_PER_TOKEN = 4  # rough, used only to cap how much text we load

DEFAULT_CONFIG = {
    "roles": {
        "manager": {"engine": "claude", "model": "opus"},
        "reviewer": {"engine": "claude", "model": "opus"},
        "engineer": {"engine": "claude", "model": "sonnet", "context_window": 200000},
        "specialist": {"engine": "claude", "model": "opus", "context_window": 200000},
    },
    "engines": {
        "claude": {"type": "claude", "command": "claude"},
    },
    "test_command": "",
    "format_command": "",
    "setup_command": "",
    "hiring": "auto",
    "shared_paths": [
        "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
        "Cargo.toml", "Cargo.lock", "pyproject.toml", "requirements.txt",
        "go.mod", "go.sum",
    ],
    "limits": {
        "handover_at": 0.60,
        "hard_stop_at": 0.85,
        "records_per_file": 5,
        "index_records": 30,
        "failures_before_specialist": 2,
        "attempts_per_task": 5,
        "sessions_per_task": 10,
        "tasks_per_request": 12,
        "max_usd_per_request": 5.0,
        "command_timeout_minutes": 20,
        "session_timeout_minutes": 45,
    },
}

STANDARDS_TEMPLATE = """# Coding standards

The reviewer enforces this file. Keep it short and specific.

- Follow the style of the surrounding code. Do not introduce a second way of doing the same thing.
- Handle errors explicitly. Never swallow one silently.
- New behaviour and every bug fix come with a test.
- No dead code, no commented-out code, no unrelated changes.
- Names say what a thing is. Comments say why, not what.
"""

PRODUCT_TEMPLATE = """# Product

What this project is, who uses it, and what matters most. The manager reads this
and the module summaries; it never reads code.
"""


class TeamError(Exception):
    """A problem the person needs to see. Printed without a traceback."""


class EngineError(TeamError):
    """The model could not be reached or refused to run. Not the engineer's fault."""


# ---------------------------------------------------------------- small helpers

def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def say(msg: str = "") -> None:
    print(msg, flush=True)


def git(cwd, *args, check=True, stdin=None) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, input=stdin, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if check and p.returncode:
        raise TeamError(f"git {' '.join(args)} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.rstrip("\n") if p.returncode == 0 else ""


def git_ok(cwd, *args) -> bool:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True).returncode == 0


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise TeamError(f"{path} is not valid JSON: {e}")


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def append_jsonl(path: Path, item) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> list:
    if not path.exists():
        return []
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                raise TeamError(f"{path} line {n} is damaged. Fix or remove that line.")
    return out


def clip(text: str, tokens: int) -> str:
    limit = tokens * CHARS_PER_TOKEN
    return text if len(text) <= limit else text[:limit] + "\n[... cut to stay within budget ...]"


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "x"


def merge_config(base, extra):
    out = dict(base)
    for k, v in (extra or {}).items():
        out[k] = merge_config(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


# ------------------------------------------------------------------ the project

class Project:
    """Reads and writes the .devteam folder of one checkout."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.dir = self.root / D
        self.local = self.dir / "local"

    @classmethod
    def find(cls, must_be_ready=True) -> "Project":
        top = git(Path.cwd(), "rev-parse", "--show-toplevel", check=False)
        if not top:
            raise TeamError("This folder is not a git repository. Run `git init` and make a first commit.")
        p = cls(Path(top))
        if must_be_ready and not (p.dir / "config.json").exists():
            raise TeamError("No team here yet. Run `devteam init` first.")
        return p

    @property
    def config(self) -> dict:
        return merge_config(DEFAULT_CONFIG, read_json(self.dir / "config.json", {}))

    def text(self, name: str) -> str:
        p = self.dir / name
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def rules(self, role: str) -> str:
        """Extra working rules for a role, from .devteam/rules/. The project's standards win over them."""
        text = self.text(f"rules/{role}.md").strip()
        return ("\n\n# How this team works\nWhere this disagrees with the project's own standards, the standards win.\n\n"
                + clip(text, 3000)) if text else ""

    # modules -----------------------------------------------------------------
    def modules(self) -> dict:
        out = {}
        for f in sorted((self.dir / "modules").glob("*.json")):
            m = read_json(f)
            out[m["name"]] = m
        return out

    def save_module(self, m: dict) -> None:
        write_json(self.dir / "modules" / f"{m['name']}.json", m)

    def owner_of(self, file: str) -> str | None:
        """The most specific path wins, so a module can be split by hiring inside it."""
        best, best_len = None, -1
        for m in self.modules().values():
            for pat in m["paths"]:
                if path_matches(file, pat) and len(pat) > best_len:
                    best, best_len = m["name"], len(pat)
        return best

    def may_edit(self, file: str, module: str) -> bool:
        if file.startswith(D + "/"):
            return False
        if self.owner_of(file) == module:
            return True
        return any(path_matches(file, p) for p in self.config["shared_paths"])

    # memory ------------------------------------------------------------------
    def records(self, module: str) -> list:
        return read_jsonl(self.dir / "memory" / f"{module}.jsonl")

    def active(self, module: str) -> list:
        recs = self.records(module)
        replaced = {i for r in recs for i in (r.get("supersedes") or [])}
        return [r for r in recs if r["id"] not in replaced]

    def add_record(self, module: str, rec: dict, by: str, task: str) -> dict:
        existing = self.records(module)
        known = {r["id"] for r in existing}
        files = [f for f in (norm(x) for x in rec.get("files") or []) if f]
        full = {
            "id": f"{module}-{len(existing) + 1}",
            "time": now(),
            "type": rec.get("type") or "decision",
            "files": files,
            "summary": rec["summary"].strip(),
            "why": rec["why"].strip(),
            "tried_and_failed": (rec.get("tried_and_failed") or "").strip(),
            "supersedes": [i for i in rec.get("supersedes") or [] if i in known],
            "by": by,
            "task": task,
            "blobs": {f: self.blob(f) for f in files if (self.root / f).is_file()},
        }
        append_jsonl(self.dir / "memory" / f"{module}.jsonl", full)
        return full

    def blob(self, file: str) -> str:
        return git(self.root, "hash-object", "--", file, check=False)[:12]

    def recall(self, file: str) -> list:
        """Active records about one file, newest first, capped."""
        file = norm(file)
        cap = self.config["limits"]["records_per_file"]
        hits = [r for m in self.modules() for r in self.active(m) if file in r["files"]]
        return sorted(hits, key=lambda r: r["time"], reverse=True)[:cap]

    def show_record(self, r: dict) -> str:
        notes = []
        for f in r["files"]:
            if not (self.root / f).exists():
                notes.append(f"{f} no longer exists")
            elif r.get("blobs", {}).get(f) and r["blobs"][f] != self.blob(f):
                notes.append(f"{f} changed since this was written")
        line = f"[{r['id']}] ({r['type']}) {r['summary']}\n  why: {r['why']}"
        if r["tried_and_failed"]:
            line += f"\n  tried and failed: {r['tried_and_failed']}"
        if notes:
            line += f"\n  check before relying on it: {'; '.join(notes)}"
        return line


def norm(f: str) -> str:
    f = str(f).replace("\\", "/").strip()
    while f.startswith("./"):
        f = f[2:]
    return f


def path_matches(file: str, pat: str) -> bool:
    pat = norm(pat)
    if any(c in pat for c in "*?["):
        return fnmatch.fnmatchcase(file, pat)
    pat = pat.rstrip("/")
    return pat in ("", ".") or file == pat or file.startswith(pat + "/")


# -------------------------------------------------------------------- engines

class Run:
    """What came back from one session."""

    def __init__(self):
        self.data = None        # the structured answer, or None
        self.text = ""
        self.peak = 0           # largest context seen, in tokens
        self.tokens_in = 0
        self.tokens_out = 0
        self.usd = 0.0
        self.stopped = ""       # why it ended early, if it did


def last_json(text: str):
    """The last JSON object in a plain-text answer."""
    blocks = re.findall(r"```(?:json)?\s*\n(.*?)```", text, re.S)
    for b in reversed(blocks):
        try:
            v = json.loads(b)
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            pass
    dec, found, i = json.JSONDecoder(), None, text.find("{")
    while i != -1:
        try:
            v, end = dec.raw_decode(text, i)
            if isinstance(v, dict):
                found, i = v, text.find("{", end)
                continue
        except json.JSONDecodeError:
            pass
        i = text.find("{", i + 1)
    return found


def kill_tree(p: subprocess.Popen) -> None:
    if p.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        p.kill()


def ask_to_stop(p: subprocess.Popen) -> None:
    if os.name == "nt":
        kill_tree(p)
        return
    try:
        p.send_signal(signal.SIGINT)
    except ProcessLookupError:
        return
    t = threading.Timer(10, kill_tree, [p])
    t.daemon = True
    t.start()


def close_pipes(p: subprocess.Popen) -> None:
    for f in (p.stdout, p.stderr):
        try:
            f.close()
        except (OSError, ValueError):
            pass


def start(cmd, cwd, env, prompt):
    kw = {} if os.name == "nt" else {"start_new_session": True}
    try:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **kw)
    except FileNotFoundError:
        raise EngineError(f"Could not find the program `{cmd[0]}`. Install it or change .devteam/config.json.")
    err: list = []

    def feed():
        try:
            p.stdin.write(prompt)
            p.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    threading.Thread(target=feed, daemon=True).start()
    t = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
    t.start()
    return p, err, t


def session(project: Project, role: str, system: str, prompt: str, schema: dict, cwd: Path,
            tools: str, usd_left: float, hook_ctx: dict | None = None, allow: list | None = None) -> Run:
    cfg = project.config
    r = cfg["roles"][role]
    eng = cfg["engines"].get(r["engine"])
    if not eng:
        raise TeamError(f"Role `{role}` uses engine `{r['engine']}`, which is not in config.json.")
    if usd_left <= 0:
        raise TeamError("This request reached its spending limit (limits.max_usd_per_request). "
                        "Raise it in .devteam/config.json, then run `devteam resume`.")
    timeout = cfg["limits"]["session_timeout_minutes"] * 60
    with tempfile.TemporaryDirectory(prefix="devteam-") as tmp:
        fn = claude_session if eng["type"] == "claude" else command_session
        return fn(cfg, eng, r, system, prompt, schema, cwd, tools, usd_left, hook_ctx, allow or [], Path(tmp), timeout)


def claude_session(cfg, eng, r, system, prompt, schema, cwd, tools, usd_left, hook_ctx, allow, tmp, timeout) -> Run:
    exe = shutil.which(eng["command"]) or eng["command"]
    sysfile = tmp / "system.md"
    sysfile.write_text(system, encoding="utf-8")
    settings: dict = {"autoCompactEnabled": False}
    if hook_ctx:
        ctxfile = tmp / "hook.json"
        write_json(ctxfile, hook_ctx)
        h = {"type": "command", "command": sys.executable,
             "args": [str(Path(__file__).resolve()), "_hook", str(ctxfile)], "timeout": 30}
        settings["hooks"] = {
            "PreToolUse": [{"matcher": "Read|Edit|Write", "hooks": [h]}],
            "PostToolUse": [{"matcher": "*", "hooks": [h]}],
        }
    write_json(tmp / "settings.json", settings)
    cmd = [exe, "-p", "--output-format", "stream-json", "--verbose",
           "--model", r["model"],
           # Engineers keep the coding agent's own instructions; the others don't need them.
           "--append-system-prompt-file" if hook_ctx else "--system-prompt-file", str(sysfile),
           "--json-schema", json.dumps(schema),
           "--settings", str(tmp / "settings.json"),
           "--strict-mcp-config",
           "--max-budget-usd", f"{usd_left:.2f}",
           "--permission-mode", "acceptEdits" if hook_ctx else "dontAsk",
           "--tools", tools]
    if allow:
        cmd += ["--allowedTools", *allow]
    # When devteam is started from inside Claude Code, its sessions must not look like part of that one.
    inherited = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
                 "CLAUDE_CODE_SSE_PORT")
    env = {**{k: v for k, v in os.environ.items() if k not in inherited}, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    p, err, et = start(cmd, cwd, env, prompt)
    out = Run()
    timed_out = threading.Event()

    def on_timeout():
        timed_out.set()
        kill_tree(p)

    timer = threading.Timer(timeout, on_timeout)
    timer.start()
    hard = r.get("context_window", 200000) * cfg["limits"]["hard_stop_at"]
    final = None
    try:
        for line in p.stdout:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "assistant" and not ev.get("parent_tool_use_id"):
                msg = ev.get("message", {})
                out.peak = max(out.peak, usage_total(msg.get("usage")))
                for c in msg.get("content", []):
                    if c.get("type") == "text":
                        out.text = c["text"]
                if out.peak > hard and not out.stopped:
                    out.stopped = "context almost full"
                    ask_to_stop(p)  # politely, so that it still reports what it cost
            elif ev.get("type") == "result":
                final = ev
        p.wait()
        et.join(5)
    finally:
        timer.cancel()
        kill_tree(p)
        p.wait()
        et.join(5)
        close_pipes(p)
    if timed_out.is_set():
        out.stopped = "session time limit"
    if final and out.stopped:
        out.usd = final.get("total_cost_usd") or 0.0
        out.tokens_in = usage_total({**(final.get("usage") or {}), "output_tokens": 0})
        out.tokens_out = (final.get("usage") or {}).get("output_tokens", 0)
    elif final:
        u = final.get("usage") or {}
        out.tokens_in = usage_total({**u, "output_tokens": 0})
        out.tokens_out = u.get("output_tokens", 0)
        out.usd = final.get("total_cost_usd") or 0.0
        out.text = final.get("result") or out.text
        out.data = final.get("structured_output") or last_json(out.text)
        sub = final.get("subtype", "")
        if out.data is None and sub in ("error_max_turns", "error_max_budget_usd"):
            out.stopped = sub.replace("error_", "").replace("_", " ")
        elif out.data is None and final.get("is_error"):
            raise EngineError(f"The model session failed: {clip(out.text or sub, 300)}")
    elif not out.stopped:
        raise EngineError(f"`{eng['command']}` stopped without an answer: "
                          f"{clip(''.join(err).strip() or out.text or 'no message', 300)}")
    return out


def usage_total(u) -> int:
    u = u or {}
    return sum(u.get(k) or 0 for k in
               ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))


def command_session(cfg, eng, r, system, prompt, schema, cwd, tools, usd_left, hook_ctx, allow, tmp, timeout) -> Run:
    """Any other coding agent: prompt on stdin, JSON somewhere at the end of stdout."""
    full = (f"{system}\n\n{prompt}\n\nFinish with one JSON object in a ```json block, matching this "
            f"JSON Schema:\n{json.dumps(schema)}\n")
    cmd = [str(a).replace("{model}", r["model"]) for a in eng["command"]]
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    p, err, et = start(cmd, cwd, dict(os.environ), full)
    out = Run()
    done = threading.Event()

    def on_timeout():
        done.set()
        kill_tree(p)

    timer = threading.Timer(timeout, on_timeout)
    timer.start()
    try:
        out.text = p.stdout.read()
        p.wait()
        et.join(5)
    finally:
        timer.cancel()
        kill_tree(p)
        p.wait()
        et.join(5)
        close_pipes(p)
    out.data = last_json(out.text)
    if done.is_set():
        out.stopped = "session time limit"
    elif p.returncode and out.data is None:
        raise EngineError(f"`{cmd[0]}` failed: {clip(''.join(err).strip() or out.text, 300)}")
    return out


# ------------------------------------------------------- hook run by Claude Code

def hook(ctxfile: str) -> int:
    """Blocks edits outside the engineer's module, shows a file's history before it is
    touched, and asks for a handover when the context is filling up."""
    ctx = read_json(Path(ctxfile))
    if ctx is None:
        return 0
    ev = json.load(sys.stdin)
    name = ev.get("hook_event_name")
    seen_file = Path(ctxfile).with_name("seen.json")
    seen = read_json(seen_file, [])
    out: dict = {}
    if name == "PreToolUse":
        project = Project(Path(ctx["root"]))
        raw = (ev.get("tool_input") or {}).get("file_path") or ""
        p = Path(raw)
        full = Path(os.path.realpath(p if p.is_absolute() else Path(ev.get("cwd") or ctx["root"]) / p))
        try:
            rel = full.relative_to(project.root).as_posix()
        except ValueError:
            rel = None
        if ev.get("tool_name") in ("Edit", "Write") and rel != ctx["notes"]:
            if rel is None or not project.may_edit(rel, ctx["module"]):
                owner = project.owner_of(rel) if rel else None
                out = {"permissionDecision": "deny", "permissionDecisionReason":
                       f"{raw} is not part of your module"
                       + (f"; the {owner} engineer owns it" if owner else "")
                       + ". Do not work around this. If it must change, ask for it in `requests` in your final answer."}
        if not out and rel and rel not in seen:
            recs = project.recall(rel)
            if recs:
                out = {"additionalContext": f"Team memory about {rel}:\n"
                       + "\n".join(project.show_record(r) for r in recs)}
                write_json(seen_file, seen + [rel])
    elif name == "PostToolUse" and "#handover" not in seen:
        used = transcript_usage(ev.get("transcript_path"))
        if used > ctx["handover_tokens"]:
            write_json(seen_file, seen + ["#handover"])
            out = {"additionalContext":
                   "Your context is filling up. Stop at the next safe point and give your final answer now with "
                   "status \"handoff\": what is done, what is left, what you learned, what failed. "
                   "A fresh session will continue from it."}
    if out:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": name, **out}}))
    return 0


def transcript_usage(path) -> int:
    if not path or not os.path.exists(path):
        return 0
    with open(path, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 400_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") == "assistant" and not e.get("isSidechain"):
            return usage_total((e.get("message") or {}).get("usage"))
    return 0


# --------------------------------------------------------------- what roles say

def obj(props: dict, required: list | None = None) -> dict:
    return {"type": "object", "properties": props, "additionalProperties": False,
            "required": required if required is not None else list(props)}


STR = {"type": "string"}
STRS = {"type": "array", "items": STR}
HIRES = {"type": "array", "items": obj({"module": STR, "engineer": STR, "paths": STRS, "summary": STR})}

MANAGER_SCHEMA = obj({
    "answer": STR,
    "hires": HIRES,
    "tasks": {"type": "array", "items": obj({"module": STR, "title": STR, "brief": STR})},
})
SURVEY_SCHEMA = obj({"product": STR, "modules": HIRES, "standards": STR,
                     "test_command": STR, "format_command": STR})
RECORD = obj({
    "type": {"type": "string", "enum": ["decision", "fix", "failed", "fact"]},
    "files": STRS, "summary": STR, "why": STR, "tried_and_failed": STR, "supersedes": STRS,
}, ["type", "files", "summary", "why"])
ENGINEER_SCHEMA = obj({
    "status": {"type": "string", "enum": ["done", "handoff", "blocked"]},
    "report": STR,
    "records": {"type": "array", "items": RECORD},
    "handoff": STR,
    "requests": {"type": "array", "items": obj({"module": STR, "title": STR, "brief": STR})},
    "interface": STR,
    "summary": STR,
}, ["status", "report", "records"])
REVIEW_SCHEMA = obj({"verdict": {"type": "string", "enum": ["approve", "changes"]}, "comments": STRS})

MANAGER_SYSTEM = """You are the manager of a software team. You know the whole product: what every part does for \
its users, how it is used, and which engineer owns it. You do not read or write code.

For each message from the person you work for:
- If it is a question you can answer from what you know, put the answer in `answer` and leave `tasks` empty.
- If work is needed, split it into the smallest useful set of tasks, one module per task, in the order they must \
happen. Give each to the module that owns that part. Work in one module should be one task.
- Write each `brief` for an engineer who has not seen this conversation: the goal, how a user notices it, and how \
to tell it is finished. State requirements, not implementation. You have not seen the code, so do not guess at it.
- Hire only when no existing module covers the work, or when a module is marked OVERLOADED and the work falls in a \
clearly separate part of it. A hire needs a short module name, the folders it will own, and a one-paragraph summary \
of what that part does for users. A path inside an existing module moves that part to the new engineer.
- If the request is too unclear to act on, ask one question in `answer` and leave `tasks` empty."""

SURVEY_SYSTEM = """You are setting up a software team for an existing repository. Explore it economically: file \
names, the README, manifests and entry points. Do not read everything.

Divide it into modules that one engineer each can own. Prefer a few cohesive modules (usually 2 to 8) over many \
small ones. Aim for modules under roughly 10,000 lines. Give each a short lowercase name, an engineer title, the \
folders or files it owns (including its tests), and a summary of what it does for users.
Every source file should belong to exactly one module.
`product` describes the project for a product manager: what it is, who uses it, the main flows. No code details.
`standards` lists the coding conventions this code already follows, as short bullet points a reviewer can enforce.
`test_command` and `format_command` are the shell commands this project uses, or empty strings."""

ENGINEER_SYSTEM = """You are {engineer}, the engineer who owns the `{module}` module of this project. You built it \
over many sessions. You do not remember them, but your records do: decisions, reasons and failed attempts are \
written down, and they are shown to you below and when you open a file.

How you work:
- Trust your records over a guess, and the code over an old record. Never retry something marked as failed unless \
you can say what is different now.
- Search first, then read only the parts you need. Do not read the whole module.
- You may edit only: {paths}. For anything else, add an entry to `requests` and the manager will pass it to its \
owner. Use status "blocked" if you cannot finish without it, "done" if you can.
- Do not commit; that is done for you after review.
- As you learn something a future session needs, add a line to {notes}. It survives if your session is cut off.

Your final answer:
- `status`: "done", "handoff" (you must stop before finishing) or "blocked".
- `report`: under 150 words for the manager, about behaviour, not code.
- `records`: one per thing a future engineer could not learn from the code itself. Why it was done this way, exact \
limits and values, what you tried that failed. At least one is required if you changed code. Name the files it is \
about. If it replaces an older record, put that id in `supersedes`. Do not describe what the code does.
- `handoff`: for "handoff" or "blocked": what is done, what is left, what to do next.
- `interface`: only if how other modules call yours changed: the complete, short, updated description.
- `summary`: only if what this module does for users changed: the complete updated paragraph."""

REVIEWER_SYSTEM = """You are the technical reviewer. You keep one standard across the whole project, whoever wrote \
the code. You see a change with fresh eyes and were not told how it was made.

Ask for changes only for: a bug, a security problem, a break with the standards below, a missing test for changed \
behaviour, a style that differs from the surrounding code, a memory record that does not explain why, or something \
the team's working rules (if given below) tell you to send back. Read \
nearby code when you need it. Do not ask for optional improvements.
Each comment says where, what is wrong, and what would fix it. Approve when nothing on that list remains.

# Standards
{standards}"""


# ------------------------------------------------------------------- the team

class Team:
    def __init__(self, main: Project):
        self.main = main
        self.usage_file = main.local / "usage.jsonl"

    # bookkeeping -------------------------------------------------------------
    def log_usage(self, req: dict, role: str, run: Run, module="", task="", **extra):
        req["usd"] = round(req.get("usd", 0) + run.usd, 4)
        append_jsonl(self.usage_file, {
            "time": now(), "request": req["id"], "task": task, "role": role, "module": module,
            "peak_context": run.peak, "tokens_in": run.tokens_in, "tokens_out": run.tokens_out,
            "usd": round(run.usd, 4), "stopped": run.stopped, **extra})

    def usd_left(self, req) -> float:
        return self.main.config["limits"]["max_usd_per_request"] - req.get("usd", 0)

    def save(self, req):
        write_json(self.main.local / "requests" / f"{req['id']}.json", req)

    def requests(self) -> list:
        return [read_json(f) for f in sorted((self.main.local / "requests").glob("*.json"))]

    def open_request(self):
        return next((r for r in self.requests() if r["status"] in ("working", "stopped", "ready")), None)

    def overloaded(self) -> set:
        """A module is too big when most of its recent tasks needed a handover-sized context."""
        cfg = self.main.config
        limit = cfg["roles"]["engineer"].get("context_window", 200000) * cfg["limits"]["handover_at"]
        by: dict = {}
        for u in read_jsonl(self.usage_file):
            if u["role"] in ("engineer", "specialist") and u["module"]:
                tasks = by.setdefault(u["module"], {})
                tasks[u["task"]] = max(tasks.get(u["task"], 0), u["peak_context"])
        return {m for m, t in by.items()
                if len(t) >= 3 and sum(p >= limit for p in list(t.values())[-5:]) >= 3}

    def team_brief(self, project: Project) -> str:
        over = self.overloaded()
        lines = [clip(project.text("product.md"), 3000), "\n# Modules and their engineers"]
        for m in project.modules().values():
            lines.append(f"\n## {m['name']} ({m['engineer']}){' OVERLOADED' if m['name'] in over else ''}\n"
                         f"Owns: {', '.join(m['paths'])}\n{clip(m['summary'], 300)}")
        if len(lines) == 2:
            lines.append("\nNobody has been hired yet.")
        return "\n".join(lines)

    # manager -----------------------------------------------------------------
    def plan(self, req: dict, message: str) -> dict:
        with tempfile.TemporaryDirectory(prefix="devteam-manager-") as empty:
            run = session(self.main, "manager", MANAGER_SYSTEM,
                          f"{self.team_brief(self.main)}\n\n# Message\n{message}",
                          MANAGER_SCHEMA, Path(empty), "", self.usd_left(req))
        self.log_usage(req, "manager", run)
        if not run.data:
            raise EngineError(f"The manager gave no usable plan. {run.stopped}".strip())
        return run.data

    def hire(self, project: Project, hires: list, req_id: str, first_time=False) -> list:
        done = []
        for h in hires:
            name = slug(h.get("module", ""))
            paths = [norm(p).rstrip("/") for p in h.get("paths") or [] if norm(p)]
            mods = project.modules()
            if name in mods:
                continue
            bad = [p for p in paths if p.startswith("/") or ".." in p.split("/") or p.split("/")[0] in (D, ".git")]
            taken = [p for p in paths for m in mods.values() if p in [x.rstrip("/") for x in m["paths"]]]
            if not paths or bad or taken:
                say(f"  Skipped hiring for `{name}`: "
                    + ("no folders given" if not paths else f"cannot own {', '.join(bad or taken)}"))
                continue
            project.save_module({
                "name": name, "engineer": h.get("engineer") or f"{name} engineer", "paths": paths,
                "summary": h.get("summary", ""), "interface": "", "hired": now(), "hired_for": req_id,
                "seen": git(project.root, "rev-parse", "HEAD", check=False)})
            if not first_time:
                say(f"  Hired {h.get('engineer') or name} for `{name}` ({', '.join(paths)})")
            done.append(name)
        return done

    # one request ---------------------------------------------------------------
    def do(self, message: str, approved: bool = False) -> dict:
        root = self.main.root
        if not git_ok(root, "rev-parse", "HEAD"):
            raise TeamError("Make a first commit before asking the team to work.")
        if git(root, "status", "--porcelain", "--", D):
            raise TeamError(f"The {D} folder has uncommitted changes. Commit it first: "
                            f"git add {D} && git commit -m \"Update team\"")
        busy = self.open_request()
        if busy:
            raise TeamError(f"Request {busy['id']} is still open ({busy['status']}). One change at a time keeps the "
                            f"code consistent. Use `devteam merge`, `devteam resume` or `devteam discard`.")
        if git(root, "status", "--porcelain"):
            say("Note: you have uncommitted changes. The team works from your last commit and won't see them.")
        n = 1 + max([int(r["id"][1:]) for r in self.requests()], default=0)
        req = {"id": f"r{n}", "message": message, "created": now(), "status": "planning", "usd": 0, "tasks": []}
        waiting = self.main.local / "waiting_for_approval.json"
        if approved:
            held = read_json(waiting)
            if not held:
                raise TeamError("No hire is waiting for approval.")
            message, plan = held["message"], held["plan"]
            req.update(message=message, usd=held["usd"])
        else:
            say("Manager is planning...")
            plan = self.plan(req, message)
        known = set(self.main.modules()) | {slug(h["module"]) for h in plan.get("hires") or []}
        tasks = plan.get("tasks") or []
        if plan.get("answer"):
            say("\n" + plan["answer"])
        if not tasks:
            req["status"] = "answered"
            self.save(req)
            return req
        unknown = [t["module"] for t in tasks if slug(t["module"]) not in known]
        if unknown:
            raise TeamError(f"The manager gave work to a module nobody owns: {', '.join(unknown)}. Try again, or "
                            f"say which part of the project this is about.")
        if plan.get("hires") and self.main.config["hiring"] != "auto" and not approved:
            who = ", ".join(f"{h['engineer']} for {', '.join(h['paths'])}" for h in plan["hires"])
            if not sys.stdin.isatty():
                write_json(waiting, {"message": message, "plan": plan, "usd": req["usd"]})
                raise TeamError(f"Nothing has started yet. The manager wants to hire {who}. "
                                f"To agree, run `devteam do --approve`. Otherwise, just ask for something else.")
            if not confirm(f"Hire {who}?"):
                raise TeamError("Nothing was started.")
        waiting.unlink(missing_ok=True)
        for i, t in enumerate(tasks, 1):
            req["tasks"].append(new_task(f"{req['id']}.{i}", t))
        home = Path(os.environ.get("DEVTEAM_HOME") or Path.home() / ".devteam")
        req.update(status="working", branch=f"devteam/{req['id']}-{slug(message)[:30].strip('-')}",
                   base=git(root, "rev-parse", "HEAD"),
                   worktree=str(home / "worktrees" / f"{root.name}-{abs(hash_text(str(root))):x}-{req['id']}"))
        Path(req["worktree"]).parent.mkdir(parents=True, exist_ok=True)
        git(root, "worktree", "add", "-q", "-b", req["branch"], req["worktree"], "HEAD")
        self.save(req)
        wt = Project(Path(req["worktree"]))
        if self.hire(wt, plan.get("hires") or [], req["id"]):
            commit(wt.root, f"Team: new hires for {req['id']}")
        setup = self.main.config["setup_command"]
        if setup:
            say("Preparing a separate copy of the project...")
            ok, out = self.shell(setup, wt.root, req["id"] + "-setup")
            if not ok:
                req["status"] = "stopped"
                self.save(req)
                raise TeamError(f"The setup command failed:\n{out}")
        ok, out = self.checks(wt.root, req["id"] + "-before")
        req["failing_before"] = "" if ok else out
        if not ok:
            say("Note: the tests already fail before any change. The engineers will be told.")
        self.save(req)
        return self.work(req)

    def work(self, req: dict) -> dict:
        wt = Project(Path(req["worktree"]))
        if not wt.root.exists():
            raise TeamError(f"The working copy for {req['id']} is gone. Use `devteam discard`.")
        req["status"] = "working"
        try:
            while True:
                task = next((t for t in req["tasks"] if t["status"] != "done"), None)
                if not task:
                    break
                if not self.do_task(req, task, wt):
                    req["status"] = "stopped"
                    self.save(req)
                    return req
        except (TeamError, KeyboardInterrupt):
            req["status"] = "stopped"
            self.save(req)
            raise
        req["status"] = "ready"
        self.save(req)
        return req

    # one task --------------------------------------------------------------------
    def do_task(self, req: dict, task: dict, wt: Project) -> bool:
        lim = self.main.config["limits"]
        mod = slug(task["module"])
        m = wt.modules().get(mod)
        if not m:
            raise TeamError(f"No engineer owns `{mod}`.")
        say(f"\n[{task['id']}] {m['engineer']}: {task['title']}")
        task["status"] = "working"
        base = git(wt.root, "rev-parse", "HEAD")
        while True:
            if task["failures"] >= lim["attempts_per_task"] or task["sessions"] >= lim["sessions_per_task"]:
                self.give_up(req, task, wt, m, base)
                return False
            role = "specialist" if task["failures"] >= lim["failures_before_specialist"] else "engineer"
            if role == "specialist" and not task.get("escalated"):
                task["escalated"] = True
                say("  Two failed attempts: handing it to the stronger model")
            task["sessions"] += 1
            self.save(req)
            run = self.engineer_session(req, task, wt, m, role)
            if git(wt.root, "rev-parse", "HEAD") != base:  # it committed; keep the work, undo the commit
                git(wt.root, "reset", "-q", "--soft", base)
            strayed = self.undo_strays(wt, mod)
            data = run.data if valid_answer(run.data) else None
            notes = read_notes(wt)
            if not data:
                why = run.stopped or "no usable final answer"
                say(f"  Session ended early ({why}); a fresh one continues")
                task["handoff"] = (f"The previous session ended early ({why}). Files it changed are still in place; "
                                   f"check `git diff HEAD`.\nIts notes:\n{notes or '(none)'}\nIts last words:\n"
                                   f"{clip(run.text, 400)}")
                if not run.stopped:
                    task["failures"] += 1
                continue
            task["records"] += [r for r in data["records"] if good_record(r)]
            if data.get("interface"):
                task["interface"] = data["interface"]
            if data.get("summary"):
                task["summary"] = data["summary"]
            if data["status"] == "handoff":
                say("  Context filling up: handing over to a fresh session")
                task["handoff"] = (data.get("handoff") or data["report"]) + (f"\nNotes:\n{notes}" if notes else "")
                continue
            asked = self.queue_requests(req, task, wt, data, blocked=data["status"] == "blocked")
            if data["status"] == "blocked":
                task["report"] = data["report"]
                if asked:
                    task["handoff"] = (data.get("handoff") or data["report"]) + \
                        "\nThe changes you asked other engineers for are now in place."
                    task["status"] = "waiting"
                    self.park(wt, task, base)
                    self.save(req)
                    return True
                say(f"  Blocked: {data['report']}")
                self.give_up(req, task, wt, m, base)
                return False

            changed = changed_files(wt.root)
            problem = ""
            if strayed:
                problem = ("These files belong to other engineers, so your changes to them were undone: "
                           + ", ".join(strayed) + ". Use `requests` instead.")
            elif changed and not task["records"]:
                problem = ("You changed code but left no record. Your work is still in place. Add at least one record "
                           "that explains why, with the files it is about.")
            if not problem and changed:
                ok, out = self.checks(wt.root, f"{task['id']}-{task['sessions']}")
                if not ok:
                    problem = f"The checks failed:\n{out}"
            if not problem and changed:
                say("  Checks passed, reviewer is reading the change")
                comments = self.review(req, task, wt, m)
                if comments:
                    problem = "The reviewer asked for changes:\n" + "\n".join(f"- {c}" for c in comments)
            if not problem:
                error = self.finish(req, task, wt, m, base, data, changed)
                if not error:
                    return True
                problem = f"The commit was rejected:\n{error}"
            task["failures"] += 1
            say(f"  Not accepted ({task['failures']}): {clip(' '.join(problem.split()), 40).splitlines()[0]}")
            task["tried"].append(clip(f"{data['report']} -> {problem}", 250))
            task["handoff"] = (f"{problem}\n\nYour previous attempt is still in the files (see `git diff HEAD`). "
                               f"What it said: {data['report']}")

    def engineer_session(self, req, task, wt: Project, m: dict, role: str) -> Run:
        cfg = self.main.config
        lim = cfg["limits"]
        notes = f"{D}/local/notes.md"
        (wt.local).mkdir(parents=True, exist_ok=True)
        shared = [p for p in cfg["shared_paths"] if (wt.root / p).exists()]
        paths = ", ".join(m["paths"]) + (f" (and, when a task needs it, the shared {', '.join(shared)})" if shared else "")
        git(wt.root, "add", "-A")  # so `git diff HEAD` also shows files an earlier session created
        system = ENGINEER_SYSTEM.format(engineer=m["engineer"], module=m["name"], paths=paths, notes=notes) + wt.rules("engineer")
        window = cfg["roles"][role].get("context_window", 200000)
        commands = [c for c in (cfg["test_command"], cfg["format_command"]) if c]
        allow = ["Read", "Grep", "Glob", "Edit", "Write", "Bash(git diff *)", "Bash(git log *)", "Bash(git status *)",
                 "Bash(git diff)", "Bash(git status)"]
        for c in commands:
            allow += [f"Bash({c})", f"Bash({c} *)"]
        ctx = {"root": str(wt.root), "module": m["name"], "notes": notes,
               "handover_tokens": int(window * lim["handover_at"])}
        run = session(self.main, role, system, self.engineer_prompt(req, task, wt, m), ENGINEER_SCHEMA, wt.root,
                      "Read,Grep,Glob,Edit,Write,Bash", self.usd_left(req), ctx, allow)
        self.log_usage(req, role, run, m["name"], task["id"], failures=task["failures"])
        return run

    def engineer_prompt(self, req, task, wt: Project, m: dict) -> str:
        cfg, lim = self.main.config, self.main.config["limits"]
        parts = [f"# Your task\n{task['title']}\n\n{task['brief']}"]
        if task["handoff"]:
            parts.append(f"# Where this task stands\n{clip(task['handoff'], 2500)}")
        if len(task["tried"]) > 1:
            parts.append("# Earlier attempts that were not accepted\n" + "\n".join(f"- {t}" for t in task["tried"][:-1]))
        if req.get("failing_before"):
            parts.append(f"# Tests that failed before anyone started\n{clip(req['failing_before'], 800)}")
        act = wt.active(m["name"])
        if act:
            shown = act[-lim["index_records"]:]
            files = git(wt.root, "ls-files").splitlines()
            named = [f for f in files if f in task["title"] + task["brief"] + task["handoff"]]
            full = {r["id"]: r for f in named for r in wt.recall(f)}
            idx = "\n".join(f"- [{r['id']}] {', '.join(r['files']) or 'whole module'}: {clip(r['summary'], 40)}"
                            for r in reversed(shown))
            more = f"\n({len(act) - len(shown)} older ones are in {D}/memory/{m['name']}.jsonl)" if len(act) > len(shown) else ""
            parts.append("# Your records (newest first)\nThe full record appears when you open a file it is about. "
                         f"You can also look one up by id in {D}/memory/{m['name']}.jsonl.\n{idx}{more}")
            if cfg["engines"][cfg["roles"]["engineer"]["engine"]]["type"] != "claude":
                # No hook in other agents, so the newest records come in full up front.
                full.update({r["id"]: r for r in act[-lim["records_per_file"] * 3:]})
            if full:
                parts.append("# Records for the files involved\n" + clip("\n".join(wt.show_record(r) for r in full.values()), 4000))
        news = changes_since(wt, m)
        if news:
            parts.append(f"# Changed in your module by others since you last worked on it\n{clip(news, 1000)}")
        others = [f"## {o['name']} (owns {', '.join(o['paths'])})\n{clip(o['summary'], 60)}"
                  + (f"\nHow to use it: {clip(o['interface'], 400)}" if o.get("interface") else "")
                  for o in wt.modules().values() if o["name"] != m["name"]]
        if others:
            parts.append("# The other modules\nIf the cause of a problem is in one of these, say so and put the work in "
                         "`requests` under that module name.\n" + clip("\n".join(others), 3000))
        parts.append(f"# Standards the reviewer enforces\n{clip(wt.text('standards.md'), 1500)}")
        if cfg["test_command"]:
            parts.append(f"Run the tests with `{cfg['test_command']}`. They must pass.")
        return "\n\n".join(parts)

    def review(self, req, task, wt: Project, m: dict) -> list:
        """A fresh pair of eyes: gets the standards and the change, not the engineer's story."""
        git(wt.root, "add", "-A")
        tree = git(wt.root, "write-tree")
        diff = git(wt.root, "diff", "--cached", "HEAD", "--", ".", f":(exclude){D}")
        recs = "\n".join(f"- {', '.join(r['files'])}: {r['summary']} | why: {r['why']}"
                         + (f" | failed: {r['tried_and_failed']}" if r.get("tried_and_failed") else "")
                         for r in task["records"])
        run = session(self.main, "reviewer", REVIEWER_SYSTEM.format(standards=clip(wt.text("standards.md"), 3000)) + wt.rules("reviewer"),
                      f"# What was asked\n{task['title']}\n\n# The change (module `{m['name']}`)\n{clip(diff, 40000)}"
                      f"\n\n# Memory records left behind\n{recs}",
                      REVIEW_SCHEMA, wt.root, "Read,Grep,Glob", self.usd_left(req), None, ["Read", "Grep", "Glob"])
        self.log_usage(req, "reviewer", run, m["name"], task["id"])
        git(wt.root, "add", "-A")
        if git(wt.root, "write-tree") != tree:  # a reviewer never changes code
            git(wt.root, "read-tree", tree)
            git(wt.root, "checkout-index", "-a", "-f")
            git(wt.root, "clean", "-fdq")
        if not run.data or run.data.get("verdict") not in ("approve", "changes"):
            raise EngineError(f"The reviewer gave no verdict. {run.stopped}".strip() + " Run `devteam resume` to retry.")
        if run.data["verdict"] == "approve":
            return []
        return run.data.get("comments") or ["Changes requested, but no reason was given."]

    def finish(self, req, task, wt: Project, m: dict, base: str, data: dict, changed: list) -> str:
        memory = wt.dir / "memory" / f"{m['name']}.jsonl"
        before = memory.read_bytes() if memory.exists() else None
        module_before = dict(m)
        for r in task["records"]:
            wt.add_record(m["name"], r, m["engineer"], task["id"])
        for k in ("interface", "summary"):
            if task.get(k):
                m[k] = task[k]
        m["seen"] = base
        wt.save_module(m)
        error = commit(wt.root, f"{task['title']}\n\nDevteam-Task: {task['id']}\nDevteam-Module: {m['name']}")
        if error:
            memory.write_bytes(before) if before is not None else memory.unlink(missing_ok=True)
            m.clear()
            m.update(module_before)
            wt.save_module(m)
            return error
        task.update(status="done", report=data["report"], changed=changed, handoff="")
        clear_notes(wt)
        self.save(req)
        say(f"  Done: {data['report']}" + ("" if changed else " (no code changed)"))
        return ""

    def give_up(self, req, task, wt: Project, m: dict, base: str):
        """Keep the lessons, set the code aside. The branch stays safe to merge."""
        git(wt.root, "add", "-A")
        patch = git(wt.root, "diff", "--cached", "--binary", "HEAD", "--", ".", f":(exclude){D}")
        where = ""
        if patch:
            f = self.main.local / "failed" / f"{task['id']}.patch"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(patch + "\n", encoding="utf-8")
            where = f" The unfinished code is in {f.relative_to(self.main.root)}."
        files = changed_files(wt.root)
        git(wt.root, "reset", "-q", "--hard", base)
        git(wt.root, "clean", "-fdq")
        for r in task["records"]:
            if r["type"] in ("failed", "fact"):
                wt.add_record(m["name"], r, m["engineer"], task["id"])
        lessons = task["tried"] or [task.get("report") or "The engineer could not continue."]
        wt.add_record(m["name"], {
            "type": "failed", "files": files, "summary": f"Not solved: {task['title']}",
            "why": f"Stopped after {task['sessions']} session(s). Last problem: {clip(lessons[-1], 200)}",
            "tried_and_failed": clip("; ".join(lessons), 500)}, m["engineer"], task["id"])
        commit(wt.root, f"Lessons from an unsolved task: {task['title']}\n\nDevteam-Task: {task['id']}\nDevteam-Module: {m['name']}")
        clear_notes(wt)
        task.update(status="failed", failures=0, sessions=0, escalated=False, handoff="", records=[], tried=[])
        self.save(req)
        say(f"  Gave up on this task and saved what was learned.{where}")

    def queue_requests(self, req, task, wt: Project, data: dict, blocked: bool) -> bool:
        """An engineer needs something from another module: the manager's desk routes it."""
        wanted = [r for r in data.get("requests") or [] if slug(r["module"]) in wt.modules()
                  and slug(r["module"]) != slug(task["module"])]
        room = self.main.config["limits"]["tasks_per_request"] - len(req["tasks"])
        wanted = wanted[:max(0, room)]
        at = req["tasks"].index(task)
        for r in wanted:
            n = 1 + max(int(t["id"].split(".")[1]) for t in req["tasks"])
            t = new_task(f"{req['id']}.{n}", r)
            t["brief"] += f"\n\n(Requested by the {task['module']} engineer.)"
            req["tasks"].insert(at if blocked else len(req["tasks"]), t)
            at += 1
            say(f"  Asked the {slug(r['module'])} engineer: {r['title']}")
        return bool(wanted)

    def park(self, wt: Project, task: dict, base: str):
        """Set unfinished work aside while another engineer goes first."""
        git(wt.root, "add", "-A")
        patch = git(wt.root, "diff", "--cached", "--binary", "HEAD", "--", ".", f":(exclude){D}")
        git(wt.root, "reset", "-q", "--hard", base)
        git(wt.root, "clean", "-fdq")
        if patch:
            f = self.main.local / "parked" / f"{task['id']}.patch"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(patch + "\n", encoding="utf-8")
            task["handoff"] += (f"\nYour unfinished changes were set aside so the others could work on clean code. "
                                f"They are here for reference:\n{clip(patch, 2000)}")

    def undo_strays(self, wt: Project, mod: str) -> list:
        bad = [f for f in changed_files(wt.root, everything=True) if not wt.may_edit(f, mod)]
        for f in bad:
            if git_ok(wt.root, "cat-file", "-e", f"HEAD:{f}"):
                git(wt.root, "checkout", "-q", "HEAD", "--", f)
            else:
                git(wt.root, "rm", "-q", "--cached", "--ignore-unmatch", "--", f, check=False)
                (wt.root / f).unlink(missing_ok=True)
        return bad

    # commands the project itself defines -------------------------------------------
    def shell(self, command: str, cwd: Path, name: str):
        log = self.main.local / "logs" / f"{name}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        kw = {} if os.name == "nt" else {"start_new_session": True}
        with log.open("w", encoding="utf-8") as f:
            p = subprocess.Popen(command, cwd=cwd, shell=True, stdin=subprocess.DEVNULL, stdout=f,
                                 stderr=subprocess.STDOUT, **kw)
            try:
                code = p.wait(self.main.config["limits"]["command_timeout_minutes"] * 60)
            except subprocess.TimeoutExpired:
                kill_tree(p)
                p.wait()
                return False, f"`{command}` did not finish in time."
            except BaseException:
                kill_tree(p)
                raise
        text = log.read_text(encoding="utf-8", errors="replace")
        return code == 0, "" if code == 0 else f"`{command}` failed:\n{only_failures(text)}"

    def checks(self, cwd: Path, name: str):
        cfg = self.main.config
        for kind in ("format_command", "test_command"):
            if cfg[kind]:
                ok, out = self.shell(cfg[kind], cwd, f"{name}-{kind.split('_')[0]}")
                if not ok:
                    return False, out
        return True, ""


def new_task(tid: str, t: dict) -> dict:
    return {"id": tid, "module": slug(t["module"]), "title": t["title"].strip(), "brief": t["brief"].strip(),
            "status": "todo", "failures": 0, "sessions": 0, "handoff": "", "records": [], "tried": [],
            "interface": "", "summary": "", "report": ""}


def valid_answer(d) -> bool:
    return (isinstance(d, dict) and d.get("status") in ("done", "handoff", "blocked")
            and isinstance(d.get("report"), str) and isinstance(d.get("records"), list))


def good_record(r) -> bool:
    return isinstance(r, dict) and bool(str(r.get("summary") or "").strip()) and len(str(r.get("why") or "").strip()) >= 10


def hash_text(s: str) -> int:
    import zlib
    return zlib.crc32(s.encode())


def changed_files(root: Path, everything=False) -> list:
    out = git(root, "status", "--porcelain", "-z", "-uall", "--no-renames")
    files = [e[3:] for e in out.split("\0") if e]
    return [f for f in files if everything or not f.startswith(D + "/")]


def commit(root: Path, message: str) -> str:
    """Returns an error message, or an empty string."""
    git(root, "add", "-A")
    if git_ok(root, "diff", "--cached", "--quiet"):
        return ""
    who = []
    if not git(root, "config", "user.email", check=False):
        who = ["-c", "user.name=devteam", "-c", "user.email=devteam@localhost"]
    p = subprocess.run(["git", *who, "commit", "-q", "-F", "-"], cwd=root, input=message, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    return "" if p.returncode == 0 else clip(only_failures(p.stdout + p.stderr) or "git commit failed", 1000)


def changes_since(wt: Project, m: dict) -> str:
    """Commits to this module that its own engineer did not make."""
    seen = m.get("seen")
    if not seen:
        return ""
    if not git_ok(wt.root, "cat-file", "-e", seen):
        return "Unknown: the last commit you saw is no longer in the history. Treat older records with care."
    sep = "\x1e"
    out = git(wt.root, "log", f"--format={sep}%h %s%n%(trailers:key=Devteam-Module,valueonly)%x1f", "--name-status",
              f"{seen}..HEAD", "--", *m["paths"], check=False)
    rows = []
    for entry in out.split(sep):
        if "\x1f" not in entry:
            continue
        head, files = entry.split("\x1f", 1)
        lines = [x for x in head.splitlines() if x.strip()]
        if m["name"] in [x.strip() for x in lines[1:]]:
            continue
        names = " ".join(x.replace("\t", " ") for x in files.split("\n") if x.strip())
        rows.append(f"- {lines[0]} ({names})")
    return "\n".join(rows)


def only_failures(text: str, cap=6000) -> str:
    """Failing lines with a little context, plus the end. The full log stays on disk."""
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
    if len(text) <= cap:
        return text.strip()
    lines = text.splitlines()
    keep = set(range(max(0, len(lines) - 25), len(lines)))
    for i, l in enumerate(lines):
        if re.search(r"\b(fail(ed|ure)?|error|panicked|exception|assert\w*|traceback)\b", l, re.I):
            keep.update(range(max(0, i - 1), min(len(lines), i + 4)))
    out, last = [], -1
    for i in sorted(keep):
        if i != last + 1:
            out.append("...")
        out.append(lines[i][:300])
        last = i
    s = "\n".join(out)
    return s if len(s) <= cap else s[:cap // 2] + "\n...\n" + s[-cap // 2:]


def read_notes(wt: Project) -> str:
    p = wt.local / "notes.md"
    return clip(p.read_text(encoding="utf-8", errors="replace").strip(), 800) if p.exists() else ""


def clear_notes(wt: Project) -> None:
    (wt.local / "notes.md").unlink(missing_ok=True)


def confirm(q: str) -> bool:
    try:
        return input(f"{q} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


# --------------------------------------------------------------------- commands

def cmd_init(a):
    p = Project.find(must_be_ready=False)
    if (p.dir / "config.json").exists():
        raise TeamError("There is already a team here.")
    for sub in ("modules", "memory"):
        (p.dir / sub).mkdir(parents=True, exist_ok=True)
        (p.dir / sub / ".gitkeep").touch()
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    write_json(p.dir / "config.json", cfg)
    (p.dir / "product.md").write_text(PRODUCT_TEMPLATE, encoding="utf-8")
    (p.dir / "standards.md").write_text(STANDARDS_TEMPLATE, encoding="utf-8")
    (p.dir / ".gitignore").write_text("local/\n", encoding="utf-8")
    say(f"Created {D}/. Next:\n"
        f"  - existing project: devteam survey   (reads the project once and proposes the team)\n"
        f"  - new project:      describe it in {D}/product.md; the manager hires as work comes in\n"
        f"Then set `test_command` in {D}/config.json and commit the {D} folder.")


def cmd_survey(a):
    p = Project.find()
    if p.modules():
        raise TeamError("The team already has engineers. Edit .devteam/modules/ to change who owns what.")
    team = Team(p)
    files = git(p.root, "ls-files")
    files = "\n".join(f for f in files.splitlines() if not f.startswith(D + "/"))
    if not files:
        raise TeamError("There are no committed files to survey yet.")
    say("Surveying the project (this happens once)...")
    req = {"id": "survey", "usd": 0}
    run = session(p, "manager", SURVEY_SYSTEM, f"# Files\n{clip(files, 15000)}", SURVEY_SCHEMA, p.root,
                  "Read,Grep,Glob", team.usd_left(req), None, ["Read", "Grep", "Glob"])
    team.log_usage(req, "manager", run)
    if not run.data or not run.data.get("modules"):
        raise EngineError(f"The survey gave no usable result. {run.stopped}".strip())
    d = run.data
    team.hire(p, d["modules"], "survey", first_time=True)
    (p.dir / "product.md").write_text("# Product\n\n" + d["product"].strip() + "\n", encoding="utf-8")
    if d.get("standards"):
        (p.dir / "standards.md").write_text("# Coding standards\n\n" + d["standards"].strip() + "\n", encoding="utf-8")
    cfg = read_json(p.dir / "config.json")
    for k in ("test_command", "format_command"):
        if d.get(k) and not cfg.get(k):
            cfg[k] = d[k]
    write_json(p.dir / "config.json", cfg)
    cmd_team(a)
    homeless = [f for f in files.splitlines() if not p.owner_of(f)]
    if homeless:
        say(f"\n{len(homeless)} file(s) have no owner, for example: {', '.join(homeless[:5])}")
    say(f"\nTests: {cfg.get('test_command') or 'none set'}\nFormat: {cfg.get('format_command') or 'none set'}")
    say(f"These two commands will run on your computer after every change. Check them and the files in {D}/, then:\n"
        f"  git add {D} && git commit -m \"Add dev team\"")


def cmd_do(a):
    p = Project.find()
    message = " ".join(a.message).strip()
    if message == "-":
        message = sys.stdin.read().strip()
    if not message and not a.approve:
        raise TeamError("Say what you want done.")
    if not p.config["test_command"]:
        say("Note: no test_command is set, so only the reviewer checks the work.")
    report(Team(p).do(message, a.approve))


def cmd_resume(a):
    t = Team(Project.find())
    r = t.open_request()
    if not r:
        raise TeamError("There is nothing to resume.")
    report(r if r["status"] == "ready" else t.work(r))


def report(r: dict):
    if r["status"] == "answered":
        return
    done = [t for t in r["tasks"] if t["status"] == "done"]
    say(f"\nRequest {r['id']}: {len(done)} of {len(r['tasks'])} task(s) done"
        + (f", about ${r['usd']:.2f}" if r["usd"] else ""))
    if r["status"] == "ready":
        say(f"Look at it:  git diff HEAD...{r['branch']}\nAccept it:   devteam merge\nThrow away:  devteam discard")
    else:
        say(f"Try again:   devteam resume\nKeep what was done and learned:  devteam merge\nThrow away:  devteam discard")


def cmd_merge(a):
    p = Project.find()
    t = Team(p)
    r = t.open_request()
    if not r:
        raise TeamError("There is nothing to merge.")
    if changed_files(Path(r["worktree"])) and r["status"] != "ready":
        raise TeamError("The team stopped in the middle of a task. Run `devteam resume` first, or `devteam discard`.")
    q = subprocess.run(["git", "merge", "--no-ff", "-m", f"Merge {r['id']}: {r['message'][:60]}", r["branch"]],
                       cwd=p.root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if q.returncode:
        raise TeamError("git could not merge this:\n" + (q.stdout + q.stderr).strip()
                        + "\nSolve it as usual, or undo with `git merge --abort`.")
    remove_worktree(p, r, delete_branch=True)
    r["status"] = "merged"
    t.save(r)
    say(f"Merged {r['id']}. The code and the memory are now in your branch.")


def cmd_discard(a):
    p = Project.find()
    t = Team(p)
    r = t.open_request()
    if not r:
        raise TeamError("There is nothing to discard.")
    if not a.yes and not confirm(f"Delete the work and lessons of {r['id']} ({r['message'][:60]})? This cannot be undone."):
        say("Kept.")
        return
    remove_worktree(p, r, delete_branch=True, force=True)
    r["status"] = "discarded"
    t.save(r)
    say(f"Discarded {r['id']}.")


def remove_worktree(p: Project, r: dict, delete_branch=False, force=False):
    git(p.root, "worktree", "remove", "--force", r["worktree"], check=False)
    git(p.root, "worktree", "prune", check=False)
    if delete_branch:
        git(p.root, "branch", "-D" if force else "-d", r["branch"], check=False)


def cmd_team(a):
    p = Project.find()
    over = Team(p).overloaded()
    for m in p.modules().values():
        say(f"\n{m['name']}: {m['engineer']}{'  [needs splitting]' if m['name'] in over else ''}\n"
            f"  owns {', '.join(m['paths'])}\n  {len(p.active(m['name']))} active record(s)\n  {m['summary']}")
    if not p.modules():
        say("Nobody has been hired yet.")


def cmd_rules(a):
    p = Project.find()
    folder = p.dir / "rules"
    have = [r for r in ("engineer", "reviewer") if (folder / f"{r}.md").exists()]
    if not a.name:
        say(f"Extra rules in use for: {', '.join(have)}. They are in {D}/rules/." if have else
            "No extra rules, only standards.md. Available: ponytail")
        return
    if a.name == "off":
        for r in have:
            (folder / f"{r}.md").unlink()
        say(f"Extra rules removed. Commit {D}/ to make it count." if have else "There were no extra rules.")
        return
    homes = (Path(__file__).resolve().parent / "rules", Path(sys.prefix) / "share" / "devteam" / "rules")
    source = next((h / slug(a.name) for h in homes if (h / slug(a.name)).is_dir()), None)
    if not source:
        raise TeamError(f"There are no built-in rules called `{a.name}`. To use your own, write them in "
                        f"{D}/rules/engineer.md and {D}/rules/reviewer.md.")
    if have:
        raise TeamError(f"Extra rules are already in use. Run `devteam rules off` first; that deletes {D}/rules/*.md.")
    folder.mkdir(parents=True, exist_ok=True)
    for f in ("engineer.md", "reviewer.md", "LICENSE"):
        shutil.copyfile(source / f, folder / f)
    say(f"Engineers and the reviewer now follow the {slug(a.name)} rules, saved in {D}/rules/.\n"
        f"They start with the next request, once you commit {D}/.")


def cmd_recall(a):
    p = Project.find()
    f = norm(a.file)
    recs = p.recall(f)
    say("\n".join(p.show_record(r) for r in recs) if recs else f"Nothing is recorded about {f}.")


def cmd_remember(a):
    p = Project.find()
    f = norm(a.file)
    mod = p.owner_of(f)
    if not mod:
        raise TeamError(f"No engineer owns {f}.")
    rec = {"type": "decision", "files": [f], "summary": a.what, "why": a.why, "tried_and_failed": a.failed or "",
           "supersedes": a.replaces or []}
    if not good_record(rec):
        raise TeamError("Say why in a few more words. The reason is the part the code can't show.")
    r = p.add_record(mod, rec, "you", "")
    say(f"Saved as {r['id']}. Commit {D}/ to keep it.")


def cmd_stats(a):
    p = Project.find()
    rows: dict = {}
    for u in read_jsonl(p.local / "usage.jsonl"):
        key = (u["role"], u["module"])
        r = rows.setdefault(key, {"n": 0, "peak": 0, "sum": 0, "in": 0, "out": 0, "usd": 0.0, "early": 0})
        r["n"] += 1
        r["peak"] = max(r["peak"], u["peak_context"])
        r["sum"] += u["peak_context"]
        r["in"] += u["tokens_in"]
        r["out"] += u["tokens_out"]
        r["usd"] += u["usd"]
        r["early"] += bool(u["stopped"])
    if not rows:
        say("No sessions yet.")
        return
    say(f"{'role':<11}{'module':<16}{'sessions':>9}{'avg context':>13}{'max context':>13}{'tokens in':>12}{'tokens out':>12}{'cost $':>9}")
    for (role, mod), r in sorted(rows.items()):
        say(f"{role:<11}{mod:<16}{r['n']:>9}{r['sum'] // r['n']:>13,}{r['peak']:>13,}{r['in']:>12,}{r['out']:>12,}{r['usd']:>9.2f}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="devteam", description="A manager, engineers who own modules, and a reviewer.")
    ap.add_argument("--version", action="version", version=VERSION)
    s = ap.add_subparsers(dest="cmd", required=True, metavar="command")

    def add(name, fn, text):
        q = s.add_parser(name, help=text)
        q.set_defaults(fn=fn)
        return q

    add("init", cmd_init, "create the team folder in this project")
    add("survey", cmd_survey, "read an existing project once and propose modules and engineers")
    q = add("do", cmd_do, "ask the manager for something: a feature, a fix or a question")
    q.add_argument("message", nargs="*", help="what you want, or - to read it from standard input")
    q.add_argument("--approve", action="store_true", help="agree to the hire the manager proposed")
    add("resume", cmd_resume, "continue a request that stopped")
    add("merge", cmd_merge, "accept the finished work into your branch")
    add("discard", cmd_discard, "throw the open request away").add_argument("--yes", action="store_true")
    add("team", cmd_team, "who owns what")
    add("rules", cmd_rules, "extra working rules: `rules ponytail` to use them, `rules off` to stop"
        ).add_argument("name", nargs="?")
    add("recall", cmd_recall, "what the team remembers about a file").add_argument("file")
    q = add("remember", cmd_remember, "add a record yourself")
    q.add_argument("file")
    q.add_argument("--what", required=True)
    q.add_argument("--why", required=True)
    q.add_argument("--failed", help="what was tried and did not work")
    q.add_argument("--replaces", nargs="*", help="ids of records this one replaces")
    add("stats", cmd_stats, "context size, tokens and cost per role and module")
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["_hook"]:
        return hook(argv[1])
    a = ap.parse_args(argv)
    try:
        a.fn(a)
        return 0
    except TeamError as e:
        print(f"devteam: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. `devteam resume` continues from here.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
