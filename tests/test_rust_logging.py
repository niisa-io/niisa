# SPDX-License-Identifier: AGPL-3.0-only
"""The server log (stage plan, Logging part 1; engine/src/log.rs, docs/logging.md): JSON-line
events in DIR/logs/niisa.log by default, with one envelope (v, ts, level, kind, run, pid); a
restart after a kill reports that the previous run ended uncleanly; commits, refusals,
checkpoints and shutdown are recorded; levels filter; files rotate by size; commit records and
state.json carry each commit's time and run for audit."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time

from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import hand_built_model_dir

CELL = {"Entity": "AU01", "Account": "Services", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD",
        "Measure": "Local Amt"}
ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


class Server:
    def __init__(self, binary, engine_dir, *flags, env=None):
        e = {k: v for k, v in os.environ.items() if not k.startswith("NIISA_")}
        e.update(env or {})
        # SIGINT as a terminal gives it: a shell without job control makes what it starts with `&`
        # ignore SIGINT, a child inherits that, and an ignored signal never reaches the server's
        # sigwait (the signal test then hung whenever the suite itself ran in the background, Dec 24)
        self.proc = subprocess.Popen([str(binary), "serve", str(engine_dir), *flags], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, env=e,
                                     preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.i = 0

    def call(self, tool, **args):
        self.i += 1
        msg = {"jsonrpc": "2.0", "id": self.i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        return json.loads(json.loads(self.proc.stdout.readline())["result"]["content"][0]["text"])

    def close(self):
        self.proc.stdin.close()
        assert self.proc.wait(timeout=30) == 0

    def kill(self):
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(timeout=30)


def events(log_dir, name="niisa.log"):
    return [json.loads(line) for line in (log_dir / name).read_text().splitlines()]


def kinds(evs):
    return [e["kind"] for e in evs]


def engine(tmp_path):
    return export_dir(hand_built_model_dir(tmp_path / "m"))


def test_a_run_is_logged_from_start_to_shutdown(binary, tmp_path):
    d = engine(tmp_path)
    s = Server(binary, d)
    s.call("write_cells", cube="Finance", cells=[{"cell": CELL, "value": 5}])
    sb = s.call("create_sandbox")["sandbox"]
    s.call("write_cells", sandbox=sb, cube="Finance", cells=[{"cell": CELL, "value": 7}])
    s.call("commit_sandbox", sandbox=sb)
    s.call("read_cells", cube="Finance", cells=[{**CELL, "Entity": "Nowhere"}])
    s.call("commit_sandbox", sandbox="sb99")
    s.close()
    evs = events(d / "logs")
    assert kinds(evs)[:3] == ["startup", "recovery", "serving"] and kinds(evs)[-1] == "shutdown", kinds(evs)
    run = evs[0]["run"]
    for e in evs:
        assert e["v"] == 1 and ISO.match(e["ts"]) and e["run"] == run and e["pid"] == s.proc.pid, e
        assert e["level"] in ("debug", "info", "warn", "error"), e
    assert evs[0]["durable"] is True and evs[0]["dir"] == str(d)
    commits = [e for e in evs if e["kind"] == "commit"]
    assert [(c["version"], c["cells_changed"]) for c in commits] == [(1, 1), (2, 1)], commits
    assert commits[0]["direct_write"] is True and commits[1]["sandbox"] == sb
    refused = [e for e in evs if e["kind"] == "refused"]
    assert [(r["tool"], r["error"]) for r in refused] == [("read_cells", "ModelError"), ("commit_sandbox", "ApiError")], refused
    assert "Nowhere" in refused[0]["problem"]
    # Audit: each commit record carries its time and this run.
    records = [json.loads(line.split("\t")[0]) if "\t" in line else json.loads(line[: line.rindex("}") + 1])
               for line in (d / "commits.log").read_text().splitlines()]
    stamped = [r for r in records if r["kind"] == "commit"]
    assert len(stamped) == 2 and all(ISO.match(r["ts"]) and r["run"] == run for r in stamped), stamped


def test_a_kill_is_reported_by_the_next_run(binary, tmp_path):
    d = engine(tmp_path)
    s = Server(binary, d)
    s.call("write_cells", cube="Finance", cells=[{"cell": CELL, "value": 5}])
    s.kill()
    first = events(d / "logs")
    assert kinds(first)[-1] == "commit"
    s = Server(binary, d)
    s.call("describe_model")
    s.close()
    evs = events(d / "logs")[len(first):]
    unclean = [e for e in evs if e["kind"] == "previous_run_ended_uncleanly"]
    assert len(unclean) == 1 and unclean[0]["previous_run"] == first[0]["run"] and unclean[0]["last_event"] == "commit", evs
    assert unclean[0]["last_event_ts"] == first[-1]["ts"] and unclean[0]["level"] == "warn"
    assert evs[0]["kind"] == "previous_run_ended_uncleanly" and evs[1]["kind"] == "startup"
    # A clean run is not reported.
    s = Server(binary, d)
    s.close()
    third = events(d / "logs")[len(first) + len(evs):]
    assert "previous_run_ended_uncleanly" not in kinds(third), kinds(third)


def test_checkpoints_and_commit_times_in_state(binary, tmp_path):
    d = engine(tmp_path)
    s = Server(binary, d, env={"NIISA_CHECKPOINT_BYTES": "1", "NIISA_CHECKPOINT_QUIET_MS": "0"})  # one checkpoint a commit
    s.call("write_cells", cube="Finance", cells=[{"cell": CELL, "value": 5}])
    s.call("write_cells", cube="Finance", cells=[{"cell": CELL, "value": 6}])
    s.close()
    evs = events(d / "logs")
    checkpoints = [e for e in evs if e["kind"] == "checkpoint"]
    assert len(checkpoints) == 2 and checkpoints[-1]["version"] == 2, kinds(evs)
    state = json.loads((d / "state.json").read_text())
    assert sorted(state["commits"]) == ["1", "2"] and all(ISO.match(c["ts"]) for c in state["commits"].values()), state["commits"]
    assert state["commits"]["2"]["run"] == evs[0]["run"]


def test_levels_and_log_dir(binary, tmp_path):
    d = engine(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    s = Server(binary, d, "--log-level", "warn", "--log-dir", str(elsewhere))
    s.call("write_cells", cube="Finance", cells=[{"cell": CELL, "value": 5}])
    s.call("read_cells", cube="Finance", cells=[{**CELL, "Entity": "Nowhere"}])
    s.kill()
    # Nothing reached warn, so no file was started, here or in the default place.
    assert not (d / "logs").exists() and not (elsewhere / "niisa.log").exists()
    s = Server(binary, d, "--log-dir", str(elsewhere))
    s.close()
    assert kinds(events(elsewhere))[:3] == ["startup", "recovery", "serving"]
    s = Server(binary, d, "--log-level", "off")
    s.close()
    assert not (d / "logs").exists()
    bad = subprocess.run([str(binary), "serve", str(d), "--log-level", "loud"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert bad.returncode == 1 and "--log-level must be" in bad.stderr


def test_files_rotate_by_size(binary, tmp_path):
    d = engine(tmp_path)
    s = Server(binary, d, "--memory-only", env={"NIISA_LOG_MAX_BYTES": "2000"})
    for _ in range(60):
        s.call("read_cells", cube="Finance", cells=[{**CELL, "Entity": "Nowhere"}])
    s.close()
    logs = d / "logs"
    names = sorted(p.name for p in logs.iterdir())
    assert names == ["niisa.log", "niisa.log.1", "niisa.log.2", "niisa.log.3", "niisa.log.4", "niisa.log.5"], names
    assert all(p.stat().st_size <= 2000 for p in logs.iterdir())
    assert kinds(events(logs))[-1] == "shutdown"
    assert all(json.loads(line) for p in logs.iterdir() for line in p.read_text().splitlines())


def test_memory_events(binary, tmp_path):
    d = engine(tmp_path)
    s = Server(binary, d, "--memory-only", env={"NIISA_LOG_MEMORY_SECONDS": "1"})
    s.call("describe_model")
    import time
    time.sleep(2.5)
    s.close()
    mem = [e for e in events(d / "logs") if e["kind"] == "memory"]
    assert mem and all(e["max_rss_mb"] > 0 for e in mem), mem


def test_a_signal_stops_the_server_cleanly(binary, tmp_path):
    d = engine(tmp_path)
    for sig, name in [(signal.SIGTERM, "SIGTERM"), (signal.SIGINT, "SIGINT")]:
        s = Server(binary, d)
        s.call("write_cells", cube="Finance", cells=[{"cell": CELL, "value": 5 if sig == signal.SIGTERM else 6}])
        s.proc.send_signal(sig)
        assert s.proc.wait(timeout=30) == 0
        last = events(d / "logs")[-1]
        assert (last["kind"], last["reason"], last["signal"]) == ("shutdown", "signal", name), last
    s = Server(binary, d)
    assert s.call("read_cells", cube="Finance", cells=[CELL])["cells"][0]["value"] == "6.00"  # the commit before the signal kept
    s.close()
    assert "previous_run_ended_uncleanly" not in kinds(events(d / "logs"))


def test_slow_calls_are_logged(binary, tmp_path):
    d = engine(tmp_path)
    s = Server(binary, d, "--memory-only", env={"NIISA_LOG_SLOW_MS": "0"})
    s.call("describe_model")
    s.call("read_cells", cube="Finance", cells=[{**CELL, "Entity": "Nowhere"}])
    s.close()
    slow = [e for e in events(d / "logs") if e["kind"] == "slow_call"]
    assert [(e["tool"], e["error"], e["level"]) for e in slow] == [("describe_model", False, "warn"), ("read_cells", True, "warn")], slow
    assert all(e["ms"] >= 0 and e["response_chars"] > 0 for e in slow)
    s = Server(binary, d, "--memory-only")  # the default threshold (1 s) is not reached by these
    s.call("describe_model")
    s.close()
    assert len([e for e in events(d / "logs") if e["kind"] == "slow_call"]) == 2


def run_cmd(binary, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("NIISA_")}
    r = subprocess.run([str(binary), *map(str, args)], capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)
    return r


def test_commands_share_the_log(binary, tmp_path):
    mdir = hand_built_model_dir(tmp_path / "m")
    assert run_cmd(binary, "compile", mdir).returncode == 0
    d = mdir / "engine"
    csv = tmp_path / "in.csv"
    csv.write_text("Entity,Account,Department,Time,Scenario,Currency,Measure,value\n"
                   "AU01,Services,Ops,Jan,Actual,AUD,Local Amt,42\nNowhere,Services,Ops,Jan,Actual,AUD,Local Amt,1\n")
    assert run_cmd(binary, "load", d, "Finance", csv).returncode == 0
    s = Server(binary, d)
    s.call("write_cells", cube="Finance", cells=[{"cell": CELL, "value": 5}])
    s.close()
    assert run_cmd(binary, "checkpoint", d).returncode == 0
    assert run_cmd(binary, "compile", mdir).returncode == 0  # unchanged: the commits are kept
    doc = json.loads((mdir / "model.json").read_text())
    next(x for x in doc["dimensions"] if x["name"] == "Account")["hierarchies"]["Statistics"].remove("  Visits")
    (mdir / "model.json").write_text(json.dumps(doc))
    refused = run_cmd(binary, "compile", mdir)  # not additive: refused
    assert refused.returncode == 1
    assert run_cmd(binary, "compile", mdir, "--discard-commits").returncode == 0
    evs = events(d / "logs")
    runs = {}
    for e in evs:
        runs.setdefault(e["run"], []).append(e)
    commands = [(r[0]["command"], r[-1]["kind"]) for r in runs.values()]
    assert commands == [("compile", "shutdown"), ("load", "shutdown"), ("serve", "shutdown"), ("checkpoint", "shutdown"),
                        ("compile", "shutdown"), ("compile", "fatal"), ("compile", "shutdown")], commands
    loaded = next(e for e in evs if e["kind"] == "loaded")
    assert loaded["cube"] == "Finance" and loaded["refused"] == 1, loaded
    fatal = next(e for e in evs if e["kind"] == "fatal")
    assert "only additions keep commits" in fatal["problem"]
    kept = [e for e in evs if e["kind"] == "commits_kept"]
    assert len(kept) == 1 and kept[0]["version"] == 1, kept
    discarded = [e for e in evs if e["kind"] == "commits_discarded"]
    assert len(discarded) == 1 and discarded[0]["level"] == "warn" and discarded[0]["version"] == 1, discarded
    # Every command's run ended in shutdown or fatal, so no run is reported as unclean.
    assert "previous_run_ended_uncleanly" not in kinds(evs)


def test_a_signal_waits_for_the_call_in_flight(binary, tmp_path):
    """SIGTERM sent right after a commit is sent: the commit finishes and is answered, then the
    server stops; the commit is there after a restart."""
    d = engine(tmp_path)
    s = Server(binary, d)
    s.call("describe_model")  # serving (a signal before start-up blocks it takes the default action)
    cells = [{"cell": {**CELL, "Time": t}, "value": 9} for t in ["Jan", "Feb"]]
    # what the cells hold before the write (Jan has a value): a signal that wins the race leaves them so
    before = [c["value"] for c in s.call("read_cells", cube="Finance", cells=[c["cell"] for c in cells])["cells"]]
    msg = {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "write_cells", "arguments": {"cube": "Finance", "cells": cells}}}
    s.proc.stdin.write(json.dumps(msg) + "\n")
    s.proc.stdin.flush()
    s.proc.send_signal(signal.SIGTERM)
    line = s.proc.stdout.readline()
    assert s.proc.wait(timeout=30) == 0
    log = events(d / "logs")
    if line:  # the call reached the server before the signal: answered, committed, then stopped
        assert json.loads(json.loads(line)["result"]["content"][0]["text"])["committed_version"] == 1
        assert kinds(log)[-2:] == ["commit", "shutdown"], kinds(log)
    s = Server(binary, d)
    got = s.call("read_cells", cube="Finance", cells=[c["cell"] for c in cells])
    s.close()
    assert [c["value"] for c in got["cells"]] == (["9.00"] * 2 if line else before), got


def test_a_signal_stops_a_call_that_never_ends(binary, tmp_path):
    """A call still running after NIISA_STOP_GRACE_SECS does not keep the server from stopping on
    SIGTERM (a runaway rule left only SIGKILL); the shutdown says the call was abandoned, and the
    data committed before it is there after a restart."""
    d = engine(tmp_path)
    s = Server(binary, d, env={"NIISA_TEST_HANG": "read_cells", "NIISA_STOP_GRACE_SECS": "1"})
    s.call("write_cells", cube="Finance", cells=[{"cell": CELL, "value": 7}])
    msg = {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "read_cells", "arguments": {"cube": "Finance", "cells": [CELL]}}}
    s.proc.stdin.write(json.dumps(msg) + "\n")
    s.proc.stdin.flush()
    time.sleep(0.5)  # the call is in flight
    started = time.monotonic()
    s.proc.send_signal(signal.SIGTERM)
    assert s.proc.wait(timeout=30) == 0
    assert time.monotonic() - started < 10
    last = events(d / "logs")[-1]
    assert last["kind"] == "shutdown" and last["signal"] == "SIGTERM" and last["abandoned_call"] is True, last
    s = Server(binary, d)
    got = s.call("read_cells", cube="Finance", cells=[CELL])
    s.close()
    assert got["cells"][0]["value"] == "7.00", got


def test_debug_level_logs_every_call_and_sandbox(binary, tmp_path):
    d = engine(tmp_path)
    for how in ("flag", "env"):
        flags, env = (("--memory-only", "--log-level", "debug"), None) if how == "flag" else (("--memory-only",), {"NIISA_LOG_LEVEL": "debug"})
        s = Server(binary, d, *flags, env=env)
        sb = s.call("create_sandbox", name="what if")["sandbox"]
        s.call("write_cells", sandbox=sb, cube="Finance", cells=[{"cell": CELL, "value": 3}])
        s.call("refresh_sandbox", sandbox=sb)
        s.call("discard_sandbox", sandbox=sb)
        s.close()
        evs = events(d / "logs")
        run = [e for e in evs if e["run"] == evs[-1]["run"]]
        calls = [e for e in run if e["kind"] == "call"]
        assert [c["tool"] for c in calls] == ["create_sandbox", "write_cells", "refresh_sandbox", "discard_sandbox"], how
        assert calls[1]["arguments"]["cells"][0]["value"] == 3 and all(c["level"] == "debug" for c in calls)
        sandbox = [(e["kind"], e["sandbox"]) for e in run if e["kind"].startswith("sandbox_")]
        assert sandbox == [("sandbox_created", sb), ("sandbox_refreshed", sb), ("sandbox_discarded", sb)], sandbox
        assert next(e for e in run if e["kind"] == "sandbox_created")["name"] == "what if"
        assert next(e for e in run if e["kind"] == "sandbox_discarded")["writes_dropped"] == 1
    # The flag wins over the environment; info (the default) has none of these.
    s = Server(binary, d, "--memory-only", "--log-level", "info", env={"NIISA_LOG_LEVEL": "debug"})
    s.call("create_sandbox")
    s.close()
    evs = events(d / "logs")
    assert not [e for e in evs if e["run"] == evs[-1]["run"] and e["level"] == "debug"]


def test_large_arguments_are_cut(binary, tmp_path):
    d = engine(tmp_path)
    s = Server(binary, d, "--memory-only", env={"NIISA_LOG_LEVEL": "debug"})
    s.call("search_elements", query="x" * 5000)
    s.close()
    call = [e for e in events(d / "logs") if e["kind"] == "call"][-1]
    assert call["arguments"]["truncated"] is True and call["arguments"]["chars"] > 5000 and len(call["arguments"]["start"]) == 2000


def test_call_log_arguments(binary, tmp_path):
    d = engine(tmp_path)
    calls = tmp_path / "calls.jsonl"
    for args_on in ("", "1"):
        env = {"NIISA_CALL_LOG": str(calls)} | ({"NIISA_CALL_LOG_ARGS": args_on} if args_on else {})
        s = Server(binary, d, "--memory-only", env=env)
        s.call("read_cells", cube="Finance", cells=[{**CELL, "Entity": "Nowhere"}])
        s.close()
    without, with_args = [json.loads(line) for line in calls.read_text().splitlines()]
    assert "arguments" not in without and with_args["arguments"]["cells"][0]["Entity"] == "Nowhere"
    assert with_args["error"] is True and with_args["error_kind"] == "ModelError" and "Nowhere" in with_args["problem"]


def test_a_start_logs_where_its_time_went(binary, tmp_path):
    d = engine(tmp_path)
    s = Server(binary, d)
    s.call("describe_model")
    s.close()
    (e,) = [e for e in events(d / "logs") if e["kind"] == "start_phases"]
    names = [p["phase"] for p in e["phases"]]
    for phase in ("structure", "commit log", "cells", "text cells", "rules", "history"):
        assert names.count(phase) == 1, names
    assert all(p["seconds"] >= 0 and p["cores"] >= 0 and p["rss_mb"] > 0 for p in e["phases"]), e
    # the phases follow each other, so they never add up to more than the whole (rounding aside)
    assert sum(p["seconds"] for p in e["phases"]) <= e["seconds"] + 0.001 * len(names), e
    slow = [r["seconds"] for r in e["slowest_rules"]]
    assert 0 < len(slow) <= min(15, e["rules"]) and slow == sorted(slow, reverse=True), e
