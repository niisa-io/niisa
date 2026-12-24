# SPDX-License-Identifier: AGPL-3.0-only
"""Stage 1 agent evaluation: python -m niisa_eval <command> ...

  setup [TASK ...]                        build each interface's base state and the expected results
  new-run INTERFACE TASK [--rep N]        make a run directory from the base state; prints the run id
  tools RUN                               list the run's tools (JSON schemas)
  call RUN TOOL [JSON|-]                  call a tool; arguments as a JSON object (or - to read stdin)
  record-usage RUN --tokens N --tool-uses N --ms N [--model M]
  score [RUN ...]                         score runs (default: every run)
  report                                  summary table by interface and task

Runs live under generated/eval/ (EVAL_ROOT overrides). Agents use only `tools` and `call`.
"""

from __future__ import annotations

import argparse
import json
import os
import pickle
import shutil
import sys
import time
from pathlib import Path

from niisa_ref.api import Api
from niisa_ref.data import load_model_dir

from .interfaces import INTERFACES, SUBMIT, ToolError, _jsonable, build_bases
from .scoring import expected_for, score_run, task_base
from .tasks import BY_ID

ROOT = Path(os.environ.get("EVAL_ROOT", Path(__file__).resolve().parent.parent / "generated" / "eval"))
BASE = ROOT / "base"
RUNS = ROOT / "runs"


def _run_dir(run: str) -> Path:
    d = RUNS / run
    if not (d / "config.json").exists():
        raise SystemExit(f"No run {run!r} under {RUNS}.")
    return d


def _config(d: Path) -> dict:
    return json.loads((d / "config.json").read_text())


def cmd_setup(args) -> None:
    """Build each model's Api once, every interface's base state from it, and the oracle results."""
    tasks = [BY_ID[t] for t in (args.tasks or BY_ID)]
    for model in sorted({t.model for t in tasks}):
        start = time.time()
        m, data = load_model_dir(Path("generated") / model)
        api = Api(m, data)
        print(f"{model}: engine built in {time.time() - start:.0f} s")
        build_bases(api, BASE / model)
        for task in (t for t in tasks if t.model == model and t.setup):
            copy = pickle.loads(pickle.dumps(api))
            notes = task.setup(copy)
            out = task_base(BASE, task)
            build_bases(copy, out, notes)
            (out / "notes.json").write_text(json.dumps(notes))
    for task in tasks:
        expected_for(BASE, task.id, refresh=True)
    print(f"Base states and expected results in {BASE}")


def cmd_new_run(args) -> None:
    if args.interface not in INTERFACES:
        raise SystemExit(f"Interface must be one of {', '.join(INTERFACES)}.")
    if args.task not in BY_ID:
        raise SystemExit(f"Task must be one of {', '.join(BY_ID)}.")
    run = f"{args.task.split('_')[0]}-{args.interface}-{args.rep}"
    d = RUNS / run
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    cls = INTERFACES[args.interface]
    base = task_base(BASE, BY_ID[args.task])
    shutil.copy(base / cls.state_file, d / cls.state_file)
    if args.interface == "sql":
        shutil.copy(base / cls.catalog_file, d / cls.catalog_file)
    (d / "config.json").write_text(json.dumps({"interface": args.interface, "task": args.task, "rep": args.rep,
                                               "created": time.time()}))
    print(run)


def cmd_tools(args) -> None:
    d = _run_dir(args.run)
    iface = INTERFACES[_config(d)["interface"]](d)
    text = json.dumps(iface.tools() + [SUBMIT])
    iface.save()
    with open(d / "calls.jsonl", "a") as f:
        f.write(json.dumps({"t": time.time(), "tool": "(tools)", "ms": 0, "error": None, "request_bytes": 0,
                            "response_bytes": len(text)}) + "\n")
    print(text)


def cmd_call(args) -> None:
    d = _run_dir(args.run)
    raw = sys.stdin.read() if args.json == "-" else (args.json or "{}")
    start = time.time()
    error = None
    try:
        call_args = json.loads(raw)
        if not isinstance(call_args, dict):
            raise ValueError("arguments must be a JSON object")
    except ValueError as e:
        result, error = {"error": f"Arguments are not a JSON object: {e}"}, "bad_json"
        call_args = None
    if call_args is not None:
        if args.tool == "submit_answer":
            answer = call_args.get("answer", call_args)
            (d / "answer.json").write_text(json.dumps(answer, indent=1, default=str))
            result = {"ok": True, "recorded": answer}
        else:
            iface = INTERFACES[_config(d)["interface"]](d)
            try:
                result = iface.call(args.tool, call_args)
            except ToolError as e:
                result, error = {"error": str(e)}, "tool_error"
            finally:
                iface.save()
    text = json.dumps(_jsonable(result), default=str) if not isinstance(result, str) else result
    with open(d / "calls.jsonl", "a") as f:
        # The arguments too, so a run can be replayed against another server (tests/test_rust_eval_replay.py).
        f.write(json.dumps({"t": start, "tool": args.tool, "ms": round((time.time() - start) * 1000, 1),
                            "error": error, "request_bytes": len(raw), "response_bytes": len(text),
                            **({"args": call_args} if call_args is not None else {"raw": raw})}, default=str) + "\n")
    print(text)


def cmd_record_usage(args) -> None:
    d = _run_dir(args.run)
    (d / "usage.json").write_text(json.dumps({"tokens": args.tokens, "tool_uses": args.tool_uses, "ms": args.ms,
                                              "model": args.model}))


def _all_runs():
    return sorted(p.name for p in RUNS.iterdir() if (p / "config.json").exists()) if RUNS.exists() else []


def cmd_score(args) -> None:
    for run in args.runs or _all_runs():
        d = _run_dir(run)
        s = score_run(BASE, d, _config(d), INTERFACES)
        (d / "score.json").write_text(json.dumps(_jsonable(s), indent=1, default=str))
        print(f"{run:24} {'PASS' if s['pass'] else 'FAIL'}  {'; '.join(s['problems'])[:160]}")


def cmd_report(args) -> None:
    rows = []
    for run in _all_runs():
        d = RUNS / run
        if not (d / "score.json").exists():
            continue
        cfg, score = _config(d), json.loads((d / "score.json").read_text())
        usage = json.loads((d / "usage.json").read_text()) if (d / "usage.json").exists() else {}
        rows.append({"run": run, **cfg, **{k: score[k] for k in ("pass", "calls", "tool_errors", "problems")}, **usage})
    by_iface = {}
    for r in rows:
        by_iface.setdefault(r["interface"], []).append(r)
    print("| Interface | Runs | Passed | Mean tool calls | Tool errors | Mean tokens | Mean minutes |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    for name in INTERFACES:
        rs = by_iface.get(name, [])
        if not rs:
            continue
        mean = lambda k: sum(r.get(k) or 0 for r in rs) / len(rs)
        print(f"| {name} | {len(rs)} | {sum(r['pass'] for r in rs)} | {mean('calls'):.1f} | {sum(r['tool_errors'] for r in rs)} | "
              f"{mean('tokens'):,.0f} | {mean('ms') / 60000:.1f} |")
    print()
    print("| Task | " + " | ".join(n for n in INTERFACES if n in by_iface) + " |")
    print("| --- |" + " --- |" * len(by_iface))
    for task in BY_ID:
        cells = []
        for name in INTERFACES:
            if name not in by_iface:
                continue
            rs = [r for r in by_iface[name] if r["task"] == task]
            cells.append(", ".join(f"{'pass' if r['pass'] else 'FAIL'} ({r['calls']} calls, {(r.get('tokens') or 0) / 1000:.0f}k tok)"
                                   for r in rs) or "-")
        print(f"| {task} | " + " | ".join(cells) + " |")
    (ROOT / "results.json").write_text(json.dumps(rows, indent=1, default=str))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="niisa_eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("setup")
    s.add_argument("tasks", nargs="*", help="Only these tasks (default: all).")
    s = sub.add_parser("new-run")
    s.add_argument("interface")
    s.add_argument("task")
    s.add_argument("--rep", type=int, default=1)
    s = sub.add_parser("tools")
    s.add_argument("run")
    s = sub.add_parser("call")
    s.add_argument("run")
    s.add_argument("tool")
    s.add_argument("json", nargs="?")
    s = sub.add_parser("record-usage")
    s.add_argument("run")
    s.add_argument("--tokens", type=int, required=True)
    s.add_argument("--tool-uses", type=int, required=True)
    s.add_argument("--ms", type=int, required=True)
    s.add_argument("--model")
    s = sub.add_parser("score")
    s.add_argument("runs", nargs="*")
    sub.add_parser("report")
    a = p.parse_args(argv)
    {"setup": cmd_setup, "new-run": cmd_new_run, "tools": cmd_tools, "call": cmd_call, "record-usage": cmd_record_usage,
     "score": cmd_score, "report": cmd_report}[a.command](a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
