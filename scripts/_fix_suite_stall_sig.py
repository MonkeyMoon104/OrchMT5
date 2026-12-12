from pathlib import Path

p = Path(__file__).resolve().parents[1] / "src/orchestrator/engine.py"
t = p.read_text(encoding="utf-8")
old = (
    "            sig = (\n"
    "                f\"{last.get('status')}|{last.get('index')}|{last.get('current_label')}|\"\n"
    "                f\"{last.get('current_run_id')}|{last.get('error')}\"\n"
    "            )"
)
new = (
    "            sig = (\n"
    "                f\"{last.get('status')}|{last.get('index')}|{last.get('current_label')}|\"\n"
    "                f\"{last.get('current_run_id')}|{last.get('progress_description')}|{last.get('error')}\"\n"
    "            )"
)
if "progress_description')}|{last.get('error')" in t:
    print("already patched")
elif old not in t:
    raise SystemExit("marker not found")
else:
    p.write_text(t.replace(old, new, 1), encoding="utf-8")
    print("patched")
