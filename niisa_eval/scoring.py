# SPDX-License-Identifier: AGPL-3.0-only
"""Scoring: compare a run's submitted answer and final stored inputs with the task oracle."""

from __future__ import annotations

from . import load_pickle

import json
import pickle
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, Optional

from .interfaces import MolapInterface, _api_inputs
from .tasks import BY_ID


def task_base(root: Path, task) -> Path:
    """Where a task's starting state lives: shared per model, or its own when the task has a setup."""
    return root / (f"task-{task.id}" if task.setup else task.model)


def expected_for(root: Path, task_id: str, refresh: bool = False) -> dict:
    """The oracle's answer and final inputs for a task, cached under the base root."""
    path = root / "expected" / f"{task_id}.pkl"
    if path.exists() and not refresh:
        with open(path, "rb") as f:
            return load_pickle(f)
    with open(task_base(root, BY_ID[task_id]) / MolapInterface.state_file, "rb") as f:
        api = load_pickle(f)
    answer = BY_ID[task_id].oracle(api)
    out = {"answer": answer, "inputs": _clean(_api_inputs(api))}
    path.parent.mkdir(exist_ok=True)
    with open(path, "wb") as f:
        pickle.dump(out, f)
    return out


def _clean(inputs: dict) -> dict:
    return {k: v for k, v in inputs.items() if v != 0}


def _number(v) -> Optional[Decimal]:
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    if isinstance(v, str):
        s = re.sub(r"[,$\s]|AUD", "", v)
        pct = s.endswith("%")
        try:
            d = Decimal(s.rstrip("%"))
        except InvalidOperation:
            return None
        return d / 100 if pct else d
    return None


def _norm(s) -> str:
    return " ".join(str(s).lower().split())


def check_answer(task, answer: Optional[dict], expected: dict) -> list:
    problems = []
    if not isinstance(answer, dict):
        return ["no answer submitted"]
    lower = {_norm(k): v for k, v in answer.items()}
    for key, check in task.answer.items():
        if _norm(key) not in lower:
            problems.append(f"answer missing '{key}'")
            continue
        got, want = lower[_norm(key)], expected[key]
        if check.kind == "text":
            if _norm(got) != _norm(want):
                problems.append(f"{key}: got {got!r}, expected {want!r}")
            continue
        n = _number(got)
        if n is None:
            problems.append(f"{key}: {got!r} is not a number")
            continue
        ok = abs(n - want) <= check.tol
        if check.kind == "ratio" and not ok:
            ok = abs(n / 100 - want) <= check.tol
        if not ok:
            problems.append(f"{key}: got {n}, expected {want} (tolerance {check.tol})")
    return problems


def check_state(task, actual: Dict, expected: Dict) -> list:
    actual, problems = _clean(actual), []
    keys = set(actual) | set(expected)
    diffs = {k: actual.get(k, Decimal(0)) - expected.get(k, Decimal(0)) for k in keys}
    diffs = {k: d for k, d in diffs.items() if d != 0}
    big = {k: d for k, d in diffs.items() if abs(d) > task.cell_tol}
    if big:
        sample = "; ".join(f"{'/'.join(k)}: {'+' if d > 0 else ''}{d}" for k, d in list(big.items())[:3])
        what = "changed the plan" if not task.changes_state else "final inputs differ"
        problems.append(f"{what} in {len(big)} cells (e.g. {sample})")
    totals: Dict[str, Decimal] = {}
    for k, d in diffs.items():
        g = task.total_group(k) if task.total_group else "all"
        totals[g] = totals.get(g, Decimal(0)) + d
    for g, total in sorted(totals.items()):
        if abs(total) > task.total_tol:
            where = "" if g == "all" else f" for {g}"
            problems.append(f"stored inputs sum{where} differs from expected by {total}")
    return problems


def score_run(root: Path, run_dir: Path, config: dict, interfaces) -> dict:
    task = BY_ID[config["task"]]
    exp = expected_for(root, task.id)
    answer = json.loads((run_dir / "answer.json").read_text()) if (run_dir / "answer.json").exists() else None
    iface = interfaces[config["interface"]](run_dir)
    actual = iface.export()
    iface.save()
    answer_problems = check_answer(task, answer, exp["answer"])
    state_problems = check_state(task, actual, exp["inputs"])
    calls = [json.loads(l) for l in (run_dir / "calls.jsonl").read_text().splitlines()] if (run_dir / "calls.jsonl").exists() else []
    tool_calls = [c for c in calls if c["tool"] not in ("submit_answer", "(tools)")]
    return {
        "task": task.id, "interface": config["interface"],
        "pass": not answer_problems and not state_problems,
        "answer_ok": not answer_problems, "state_ok": not state_problems,
        "problems": answer_problems + state_problems,
        "answer": answer, "expected": exp["answer"],
        "calls": len(tool_calls), "tool_errors": sum(1 for c in tool_calls if c["error"]),
        "server_ms": round(sum(c["ms"] for c in tool_calls), 1),
        "response_bytes": sum(c["response_bytes"] for c in tool_calls),
        "cli_invocations": len(calls),
    }
