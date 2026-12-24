# SPDX-License-Identifier: AGPL-3.0-only
"""niisa start, stop, restart and status: the server as a background service. Paths are kept
relative to the test folder, as a Unix socket's path must be short."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from test_server_modes import folder  # noqa: F401 (a fixture)
from test_rust_engine import binary  # noqa: F401 (a fixture)


@pytest.fixture
def niisa(binary, folder):  # noqa: F811
    def run(*args, check=True, env=None):
        out = subprocess.run([str(binary), *args], cwd=folder.parent, capture_output=True, text=True, timeout=120,
                             env={**os.environ, **(env or {})})
        if check and out.returncode not in (0, 3):
            raise AssertionError(out.stderr)
        return out.returncode, (json.loads(out.stdout) if out.stdout.strip() else None), out.stderr
    yield run
    run("stop", "models", check=False)


def test_start_status_and_stop(niisa, folder):  # noqa: F811
    code, st, _ = niisa("status", "models")
    assert code == 3 and st["running"] is False
    code, s, _ = niisa("start", "models", "--memory-only")
    assert code == 0 and s["started"] and s["models"] == ["Gearshop", "HR"] and s["seconds"] >= 0
    assert (folder / "niisa.pid").exists() and (folder / "niisa.sock").exists()
    code, st, _ = niisa("status", "models")
    assert code == 0 and st["running"] and st["pid"] == s["pid"] and [m["name"] for m in st["models"]] == ["Gearshop", "HR"]
    _, again, _ = niisa("start", "models")
    assert again["started"] is False and "already running" in again["note"]
    _, stopped, _ = niisa("stop", "models")
    assert stopped["stopped"] and stopped["pids"] == [s["pid"]]
    assert not (folder / "niisa.pid").exists()
    assert niisa("status", "models")[0] == 3
    _, none, _ = niisa("stop", "models")
    assert none == {"stopped": False, "running": False}


def test_status_needs_no_ps_and_unknown_is_not_stopped(niisa, folder, tmp_path):  # noqa: F811
    """Many Linux containers have no `ps` (found by the fresh-agent run, Dec 24: status said a
    running server was not running). On Linux the facts come from /proc. Where the processes
    cannot be listed at all, status, start and stop say so: "not known" is never "not running",
    or a start would start a second server."""
    _, s, _ = niisa("start", "models", "--memory-only")
    empty = tmp_path / "bin"
    empty.mkdir()
    no_ps = {"PATH": str(empty)}
    if os.path.exists("/proc/self/stat"):
        code, st, err = niisa("status", "models", env=no_ps)
        assert code == 0 and st["running"] is True and st["pid"] == s["pid"], err
        assert st["uptime_seconds"] >= 0
        no_ps["NIISA_NO_PROC"] = "1"  # as on a system with neither
    for command in ("status", "start", "stop"):
        code, out, err = niisa(command, "models", check=False, env=no_ps)
        assert code == 1 and out is None and "could not be listed" in err, (command, code, out, err)
    code, st, _ = niisa("status", "models")
    assert code == 0 and st["pid"] == s["pid"] and "other_pids" not in st


def test_restart_into_safe_mode_and_back(niisa):  # noqa: F811
    niisa("start", "models", "--memory-only")
    _, safe, _ = niisa("restart", "models", "--memory-only", "--safe")
    assert safe["started"] and safe["safe"] is True and safe["stopped"]["stopped"]
    _, kept, _ = niisa("restart", "models")
    assert kept["safe"] is True  # as it was started
    _, st, _ = niisa("status", "models")
    assert st["server_mode"].startswith("safe")
    _, back, _ = niisa("restart", "models", "--normal")
    assert back["safe"] is False
    assert "--memory-only" in niisa("status", "models")[1]["arguments"]


def test_a_broken_model_is_reported_by_start(niisa, folder):  # noqa: F811
    (folder / "hr" / "engine" / "model.json").write_text("{")
    _, s, _ = niisa("start", "models", "--memory-only")
    assert s["started"] and s["models"] == ["Gearshop"] and s["unavailable"][0]["name"] == "HR"


def test_a_server_that_cannot_start_says_why(niisa, folder):  # noqa: F811
    code, _, err = niisa("start", "models", "--only", "x", "--safe", "--log-level", "nonsense", check=False)
    assert code == 1 and "stopped while starting" in err and "--log-level must be" in err
    assert not (folder / "niisa.pid").exists()


def test_a_server_started_another_way_is_found(binary, niisa, folder):  # noqa: F811
    proc = subprocess.Popen([str(binary), "serve", "models", "--models", "--memory-only", "--socket", "models/niisa.sock"],
                            cwd=folder.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if (folder / "niisa.sock").exists():
                break
            os.sched_yield() if hasattr(os, "sched_yield") else None
            subprocess.run(["sleep", "0.1"])
        _, st, _ = niisa("status", "models")
        assert st["running"] and st["pid"] == proc.pid
        _, stopped, _ = niisa("stop", "models")
        assert stopped["pids"] == [proc.pid]
        assert proc.wait(timeout=10) == 0  # a clean stop
    finally:
        proc.kill()


def test_a_socket_path_too_long_is_refused_before_starting(niisa):  # noqa: F811
    code, _, err = niisa("start", "models", "--socket", "x" * 120, check=False)
    assert code == 1 and "too long for a Unix socket" in err


def test_restart_keeps_the_explorer_token_from_its_file(niisa, folder):  # noqa: F811
    # niisa restart runs the command line again but not the environment: the token must come
    # from a file the command line names, or the Explorer's link stops working.
    base = folder.parent
    url, tok = base / "ui.url", base / "ui.token"

    def token_in_url():
        for _ in range(100):
            text = url.read_text() if url.exists() else ""
            if "token=" in text:
                return text.strip().split("token=")[1]
            subprocess.run(["sleep", "0.1"])
        raise AssertionError("no Explorer link written")

    args = ("models", "--memory-only", "--ui", "0", "--ui-url-file", "ui.url", "--ui-token-file", "ui.token")
    niisa("start", *args)
    first = token_in_url()
    assert tok.read_text().strip() == first and len(first) >= 16
    assert tok.stat().st_mode & 0o777 == 0o600
    url.unlink()
    niisa("restart", "models")
    again = token_in_url()
    assert again == first
    niisa("stop", "models")
    tok.write_text("0123456789abcdef0123456789abcdef\n")  # a token kept from before is used
    url.unlink()
    niisa("start", *args)
    assert token_in_url() == "0123456789abcdef0123456789abcdef"


def test_a_server_of_another_folder_with_the_same_relative_name_is_not_ours(binary, niisa, folder):  # noqa: F811
    # Both servers run `niisa serve models ...` (Dec 5: two test runs side by side stopped each
    # other's servers): the relative name is from each server's own folder.
    import shutil
    other = folder.parent / "b"
    shutil.copytree(folder, other / "models")
    def run_b(*args):
        out = subprocess.run([str(binary), *args], cwd=other, capture_output=True, text=True, timeout=120)
        return json.loads(out.stdout) if out.stdout.strip() else None
    try:
        b = run_b("start", "models", "--memory-only")
        assert b["started"]
        _, st, _ = niisa("status", "models")
        assert st["running"] is False
        _, a, _ = niisa("start", "models", "--memory-only")
        assert a["started"] and a["pid"] != b["pid"]
        _, st, _ = niisa("status", "models")
        assert st["pid"] == a["pid"] and "other_pids" not in st and [m["name"] for m in st["models"]] == ["Gearshop", "HR"]
        _, stopped, _ = niisa("stop", "models")
        assert stopped["pids"] == [a["pid"]]
        assert run_b("status", "models")["pid"] == b["pid"]
    finally:
        run_b("stop", "models")
