# SPDX-License-Identifier: AGPL-3.0-only
"""Niisa Control (the user, Nov 30: "I have no visibility into the server status"): a page that is
there even when the server is not. It starts the server, shows its status, options and logs,
stops it, and starts it again when it stops without being asked to. Run with HOME in a
temporary folder, so it never touches the real ~/.local/niisa."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path
import urllib.error
import urllib.request

from test_rust_engine import binary  # noqa: F401 (a fixture)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(check, seconds=120, what="it"):
    t = time.monotonic()
    while time.monotonic() - t < seconds:
        v = check()
        if v:
            return v
        time.sleep(0.3)
    raise AssertionError(f"{what} did not happen within {seconds} s")


def test_control_page_starts_stops_and_watches_the_server(binary, tmp_path):  # noqa: F811
    from test_rust_links_4b5 import folder
    short = Path(tempfile.mkdtemp(prefix="nc"))  # a Unix socket's path is short (104 bytes on macOS)
    home = short / "home"
    (home / ".local" / "niisa").mkdir(parents=True)
    root, _ = folder(short)
    cport, eport = free_port(), free_port()
    cfg = {"models_folder": str(root), "control_port": cport, "explorer_port": eport, "log_level": "debug", "auto_restart": True}
    (home / ".local" / "niisa" / "control.json").write_text(json.dumps(cfg))
    env = {**os.environ, "HOME": str(home), "NIISA_TEST_HANG": "create_sandbox"}  # the busy server, below
    env.pop("NIISA_CONTROL_CONFIG", None)
    page = subprocess.Popen([str(binary), "control", "serve"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        line = page.stderr.readline()
        assert line.startswith("niisa control: http://127.0.0.1:"), line
        token = line.strip().split("token=")[1]
        base = f"http://127.0.0.1:{cport}"

        def api(body, tok=token):
            req = urllib.request.Request(base + "/api", data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "X-Niisa-Token": tok})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                return {"http": e.code, **json.loads(e.read())}

        status = lambda: api({"action": "status"})["status"]
        assert urllib.request.urlopen(base + "/", timeout=10).read().startswith(b"<!doctype html>")
        assert api({"action": "status"}, tok="wrong" * 8)["http"] == 403
        # it starts the server by itself, and shows it
        def started():
            s = status()
            assert not s["control"]["last_error"], s["control"]["last_error"]
            return s if s["running"] and s.get("models") and not s["control"]["busy"] else None
        s = until(started, what="the first start")
        # the default locale of Niisa Explorer (display formats; locale.rs): chosen here, kept in niisa's folder
        r = api({"action": "locale", "locale": "de-DE"})
        assert r["ok"] and r["locale"]["locale"] == "de-DE" and r["locale"]["chosen"], r
        assert (home / ".local" / "niisa" / "locale").read_text().strip() == "de-DE"
        assert api({"action": "status"})["locale"]["locale"] == "de-DE"
        assert not api({"action": "locale", "locale": "xx-YY"})["ok"]
        r = api({"action": "locale", "locale": ""})  # back to following the computer
        assert r["ok"] and not r["locale"]["chosen"] and not (home / ".local" / "niisa" / "locale").exists(), r
        assert sorted(s["models"], key=lambda m: m if isinstance(m, str) else m["name"]) and s["control"]["auto_restart"]
        assert s["control"]["explorer"].startswith(f"http://127.0.0.1:{eport}/?token=")
        until(lambda: "now" in status(), 20, "the Explorer's engine_info")
        # Dec 8: the start, step by step (startup.json), and the progress bar's figures from it
        st = json.loads((root / "logs" / "startup.json").read_text())
        assert st["done"] is True and st["pid"] == s["pid"], st
        assert [x["kind"] for x in st["steps"]] == ["model"] * (len(st["steps"]) - 1) + ["links"], st
        assert all(isinstance(x["seconds"], (int, float)) and x["bytes"] >= 0 for x in st["steps"]), st
        assert "startup" not in status()
        loading = {**st, "done": False, "current": 1, "current_started": time.time() - 1,
                   "steps": [{**x, "last_seconds": 2.0, "seconds": 2.0 if i == 0 else None} for i, x in enumerate(st["steps"])]}
        (root / "logs" / "startup.json").write_text(json.dumps(loading))
        p = status()["startup"]
        n = len(st["steps"])
        assert p["number"] == 2 and p["of"] == n and p["basis"] == "the last start" and 0 < p["percent"] < 100, p
        assert p["left_seconds"] == 1 + 2 * (n - 2), p  # a second of step 2's two, then two for each after
        (root / "logs" / "startup.json").write_text(json.dumps(st))
        # options
        c = api({"action": "config"})
        assert c["config"]["models_folder"] == str(root) and "--models" in c["serve"] and str(eport) in c["serve"]
        bad = api({"action": "save_config", "config": {**c["config"], "log_level": "loud"}})
        assert bad["ok"] is False and "log_level" in bad["error"]
        assert api({"action": "save_config", "config": {**c["config"], "log_level": "info"}})["ok"]
        assert json.loads((home / ".local" / "niisa" / "control.json").read_text())["log_level"] == "info"
        # logs
        lg = api({"action": "logs", "source": "server", "level": "info"})["logs"]
        assert any(e.get("kind") == "ready" for e in lg["events"]), lg["events"][:5]
        assert api({"action": "logs", "source": "control"})["logs"]["lines"]
        # stop: it stays stopped
        assert api({"action": "stop"})["ok"]
        until(lambda: not status()["running"] and not status()["control"]["busy"], 60, "the stop")
        time.sleep(4)
        assert not status()["running"], "the server came back after Stop"
        # start, then a stop from elsewhere: it is started again
        assert api({"action": "start"})["ok"]
        pid = until(lambda: (lambda s: s.get("pid") if s["running"] and not s["control"]["busy"] else None)(status()), what="Start")
        os.kill(pid, signal.SIGTERM)
        until(lambda: (lambda s: s["running"] and s.get("pid") != pid and not s["control"]["busy"])(status()), 120, "the automatic restart")
        assert status()["control"]["restarts_last_10_min"] == 1
        # busy: a call holding the server (Dec 1: the page waited 5 s on each look, called it "not
        # answering" and took the Explorer link away while a save_rule ran)
        name = s["models"][0] if isinstance(s["models"][0], str) else s["models"][0]["name"]
        hold = subprocess.Popen([str(binary), "connect", str(root / "niisa.sock")], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, text=True)
        hold.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": "create_sandbox", "arguments": {"model": name}}}) + "\n")
        hold.stdin.flush()
        until(lambda: (status().get("now") or {}).get("running"), 20, "the held call")
        t = time.time()
        b = status()
        assert time.time() - t < 4, "the page waited for the busy server"
        assert b["running"] and b.get("busy_server") and b.get("answering") is not False, b
        assert b.get("models") and b["control"]["explorer"]
        hold.kill()
        # force stop
        assert api({"action": "force_stop"})["ok"]
        until(lambda: not status()["running"] and not status()["control"]["busy"], 30, "the force stop")
        # it wrote only under the temporary HOME
        assert (home / ".local" / "niisa" / "control.log").exists() and (home / ".local" / "niisa" / "control.url").exists()
    finally:
        page.terminate()
        page.wait(timeout=10)
        subprocess.run([str(binary), "stop", str(root)], capture_output=True, timeout=60)
        shutil.rmtree(short, ignore_errors=True)


def test_the_page_asks_for_its_token_and_remembers_it():
    """Opened without a token (a plain address, a bookmark), the page asks for one, takes the token
    or the whole link, and remembers it on this computer (the user, Nov 30)."""
    from pathlib import Path as P
    html = (P(__file__).parent.parent / "engine/src/control.html").read_text()
    assert "function askToken(" in html and 'r.status === 403' in html
    assert 'localStorage.setItem(KEY, token)' in html and "[?&]token=" in html


def test_both_pages_show_the_leaf_in_the_browser_tab():
    from pathlib import Path as P
    src = P(__file__).parent.parent / "engine/src"
    for page in ("ui.html", "control.html"):
        head = (src / page).read_text().split("</head>")[0]
        assert '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,' in head, page
