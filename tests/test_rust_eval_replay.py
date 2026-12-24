# SPDX-License-Identifier: AGPL-3.0-only
"""Replay the Stage 1 eval agents' tool calls against the Rust and Python servers.

tests/data/eval_calls.json holds the calls the eval agents actually made, per run, in order
(extracted from their transcripts by scripts/extract_eval_calls.py and aligned with each run's
calls.jsonl). Each run starts both servers from the task's starting state and every response must
match. These are real agent calls: typos, retries, defaulted dimensions, sandboxes and commits.
"""

import inspect
import json
import pickle
from pathlib import Path

import pytest

from niisa_eval.tasks import BY_ID
from niisa_ref import mcp_server
from niisa_ref.api import OPERATIONS, Api
from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from test_rust_engine import SLOW, binary  # noqa: F401 (binary is a fixture)
from test_rust_server import RustServer, py_handle, same
from test_rust_server_writes import body_of

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).with_name("data") / "eval_calls.json"
RUNS = json.loads(FIXTURE.read_text()) if FIXTURE.exists() else []


class Recorder:
    """Stands in for the Api during a task's setup and records each operation as a tool call."""

    def __init__(self, api):
        self._api, self.calls = api, []

    def __getattr__(self, name):
        target = getattr(self._api, name)
        if name not in OPERATIONS:
            return target

        def call(*args, **kwargs):
            bound = inspect.signature(target).bind(*args, **kwargs)
            self.calls.append((name, dict(bound.arguments)))
            return target(*args, **kwargs)

        return call


_models = {}


def model_state(name):
    """(Python Api, engine dir) for a generated model, built once per session; copies are handed out."""
    if name not in _models:
        model_dir = ROOT / "generated" / name
        if not model_dir.exists():
            pytest.skip(f"generated/{name} is not available")
        model, data = load_model_dir(model_dir)
        _models[name] = (pickle.dumps(Api(model, data)), export_dir(model_dir))
    blob, engine_dir = _models[name]
    return pickle.loads(blob), engine_dir


def message(i, tool, args):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}


@pytest.mark.parametrize("run", RUNS, ids=[r["run"] for r in RUNS])
@SLOW
def test_eval_calls_match_reference(binary, run):
    task = BY_ID[run["task"]]
    api, engine_dir = model_state(task.model)
    py = mcp_server.Server(api)
    rust = RustServer(binary, engine_dir)
    try:
        setup = []
        if task.setup:
            recorder = Recorder(api)
            task.setup(recorder)
            setup = recorder.calls
        for i, (tool, args) in enumerate(setup):
            got = rust.handle(message(i, tool, json.loads(json.dumps(args, default=str))))
            assert not got["result"]["isError"], (tool, args, got)
        replayed = 0
        for i, call in enumerate(run["calls"], start=len(setup)):
            if "__raw__" in call["args"]:
                continue  # the agent sent text that is not a JSON object: rejected before any tool runs
            m = message(i, call["tool"], call["args"])
            expected, got = py_handle(py, m), rust.handle(m)
            try:
                if "result" in expected and "result" in got:
                    assert expected["result"]["isError"] == got["result"]["isError"], (expected, got)
                    same(body_of(expected), body_of(got))
                else:
                    same(expected, got)
            except AssertionError as exc:
                raise AssertionError(f"{run['run']} call {i}: {call['tool']} {json.dumps(call['args'])[:500]}\n{exc}") from None
            replayed += 1
        assert replayed >= len(run["calls"]) - 1, run["run"]
    finally:
        rust.close()


def test_fixture_is_complete():
    """Every recorded call has its arguments (hand-filled ones are marked)."""
    if not RUNS:
        pytest.skip("no eval fixture")
    assert all(c["args"] is not None for r in RUNS for c in r["calls"])
    assert {r["task"] for r in RUNS} <= set(BY_ID)
