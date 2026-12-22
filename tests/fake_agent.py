"""Stands in for a coding agent: replays scripted answers and logs every prompt it gets."""
import json, os, sys
from pathlib import Path
box = Path(os.environ["FAKE_BOX"])
prompt = sys.stdin.read()
role = sys.argv[1]
script = json.loads((box / "script.json").read_text())
if not script:
    sys.exit("script is empty, but " + role + " was called")
step = script.pop(0)
(box / "script.json").write_text(json.dumps(script))
with (box / "log.jsonl").open("a") as f:
    f.write(json.dumps({"role": role, "prompt": prompt, "cwd": os.getcwd()}) + "\n")
assert step["role"] == role, f"expected {step['role']}, got {role}"
for name, text in step.get("write", {}).items():
    p = Path(name); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)
if step.get("crash"):
    sys.exit("model unavailable")
print("Some chatter {not json}\n```json\n" + json.dumps(step["say"]) + "\n```" if "say" in step else "I forgot the format")
