# SPDX-License-Identifier: AGPL-3.0-only
"""Colour themes (the user, Dec 23: six themes in 0.1, chosen in Niisa Control or the Explorer)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import themes as T  # noqa: E402

from test_engine_view import start  # noqa: E402,F401 (a fixture)
from test_rust_engine import binary  # noqa: E402,F401 (a fixture)

SIX = ["green", "blue", "purple", "orange", "monochrome", "dark"]


def sets(name: str) -> dict[str, dict[str, str]]:
    """Each theme's variables in a page's themes block (for Control, its light-mode sets)."""
    text = (ROOT / "engine" / "src" / name).read_text()
    a, b = T.block_span(text, name)
    light = text[a:b].split("@media (prefers-color-scheme: dark)")[0]
    out = {}
    for sel, body in re.findall(r'^(:root, \[data-theme="green"\]|\[data-theme="\w+"\]) \{([^}]*)\}', light, re.M):
        out[re.search(r'"(\w+)"', sel).group(1)] = dict(re.findall(r"(--[\w-]+):\s*([^;]+);", body))
    dark = re.search(r'^\[data-theme="dark"\] \{([^}]*)\}', text[a:b], re.M)  # after any dark-mode block
    out["dark"] = dict(re.findall(r"(--[\w-]+):\s*([^;]+);", dark.group(1)))
    return out


def test_blocks_are_current_and_no_theme_colour_is_hard_coded():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "themes.py"), "--check"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def shared(name: str) -> dict[str, str]:
    text = (ROOT / "engine" / "src" / name).read_text()
    a, b = T.block_span(text, name)
    return T.read_block(text[a:b])[0]


def test_every_page_has_the_six_themes_with_the_same_variables():
    assert list(T.THEMES) == SIX
    for page in T.PAGES:
        s = sets(page)
        assert list(s) == SIX, page
        assert all(set(s[t]) == set(s["green"]) for t in T.LIGHT), page
        assert set(s["dark"]) >= set(s["green"]) | set(shared(page)), page


def test_every_light_theme_reads_as_well_as_green():
    """Each colour keeps green's luminance, so contrast with white (and with text) is unchanged."""
    white = (1.0, 1.0, 1.0)
    for page in T.PAGES:
        s = sets(page)
        for theme in T.LIGHT:
            for k, v in s[theme].items():
                green = T.contrast(T.parse(s["green"][k])[0], white)
                assert abs(T.contrast(T.parse(v)[0], white) / green - 1) < 0.01, (page, theme, k, v)  # within 8-bit rounding


# Text on its background, as the pages use them: dark must read at least as well as green does,
# up to the WCAG levels (7:1 for body text, 4.5:1 for the rest).
PAIRS = {
    "ui.css": [("--ink", "--card", 7), ("--ink", "--ground", 7), ("--muted", "--card", 4.5), ("--muted", "--ground", 4.5),
               ("--deep", "--card", 4.5), ("--deep", "--pale", 4.5), ("--deep", "--g-f0f7f2", 4.5), ("--on-accent", "--accent", 4.5),
               ("--on-bar", "--bar", 7), ("--on-bar", "--bar-2", 4.5), ("--on-bar-soft", "--bar", 4.5), ("--on-bar-warn", "--bar", 4.5),
               ("--error", "--card", 4.5), ("--error", "--x-fef2f2", 4.5), ("--x-713f12", "--warn", 4.5), ("--ink", "--rule", 7),
               ("--x-075985", "--x-e0f2fe", 4.5), ("--x-075985", "--card", 4.5), ("--x-92400e", "--x-fef3c7", 4.5),
               ("--x-7c2d12", "--g-f6fbf7", 4.5), ("--x-9a3412", "--g-f6fbf7", 4.5), ("--x-6b21a8", "--g-f6fbf7", 4.5)],
    "control.html": [("--ink", "--card", 7), ("--ink", "--ground", 7), ("--muted", "--card", 4.5), ("--brand", "--card", 3),
                     ("--on-brand", "--brand", 4.5), ("--red", "--card", 4.5), ("--amber", "--card", 4.5)],
}


def test_dark_reads_as_well_as_green():
    for page, pairs in PAIRS.items():
        s, base = sets(page), shared(page)
        green = {**base, **s["green"], "--red": "#b3261e", "--amber": "#8a5a00", "--on-brand": "#ffffff"}
        dark = s["dark"]
        for fg, bg, level in pairs:
            g = T.contrast(T.parse(green[fg])[0], T.parse(green[bg])[0])
            d = T.contrast(T.parse(dark[fg])[0], T.parse(dark[bg])[0])
            assert d >= min(level, g) - 0.05, (page, fg, bg, f"dark {d:.2f}:1, green {g:.2f}:1")


def test_errors_and_warnings_keep_their_colours():
    import colorsys
    for page, keys in {"ui.css": ("--error", "--warn"), "control.html": ()}.items():
        base = shared(page)
        assert all(k in base for k in keys), page
        for theme in T.LIGHT:  # the light themes all use the shared reds and ambers
            assert not any(k in sets(page)[theme] for k in keys), (page, theme)
    hue = lambda c: colorsys.rgb_to_hls(*T.parse(c)[0])[0] * 360  # noqa: E731
    dark = sets("ui.css")["dark"]
    assert hue(dark["--error"]) < 15 or hue(dark["--error"]) > 345  # still red
    assert 35 < hue(dark["--warn"]) < 60 and 35 < hue(dark["--x-713f12"]) < 60  # still amber
    control = (ROOT / "engine" / "src" / "control.html").read_text()
    assert "--red: #b3261e" in control and "--amber: #8a5a00" in control


def test_explorer_reads_and_sets_the_theme(start, tmp_path):  # noqa: F811
    theme_file = tmp_path / "theme"
    srv = start({"NIISA_THEME_FILE": str(theme_file)})

    def get(path):
        with urllib.request.urlopen(srv.base + path, timeout=10) as r:
            return r.read().decode()

    def choose(theme, token=srv.token):
        req = urllib.request.Request(srv.base + "/theme", data=json.dumps({"theme": theme}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Niisa-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    assert json.loads(get("/theme")) == {"theme": "green", "themes": SIX}
    assert '<html lang="en" data-theme="green">' in get("/")
    assert choose("blue", token="wrong")[0] == 403
    assert not theme_file.exists()
    status, answer = choose("pink")
    assert status == 400 and "green, blue, purple" in answer["error"]
    assert choose("Purple") == (200, {"theme": "purple"})
    assert theme_file.read_text() == "purple\n"
    assert '<html lang="en" data-theme="purple">' in get("/")
    theme_file.write_text("nonsense\n")  # a hand-edited file that names no theme: green
    assert json.loads(get("/theme"))["theme"] == "green"
    page = get("/")
    # the theme is chosen from the header's ⋮ menu (#338)
    assert 'id="more"' in page and "about" not in re.findall(r"<!--(\w+)-->", page)


def test_control_shares_the_theme_with_the_explorer(binary, tmp_path):  # noqa: F811
    short = Path(tempfile.mkdtemp(prefix="nt"))
    home = short / "home"
    (home / ".local" / "niisa").mkdir(parents=True)
    from test_control_page import free_port
    cport = free_port()
    cfg = {"models_folder": str(short / "models"), "control_port": cport, "explorer_port": 0, "auto_restart": False}
    (home / ".local" / "niisa" / "control.json").write_text(json.dumps(cfg))
    env = {**os.environ, "HOME": str(home)}
    for k in ("NIISA_CONTROL_CONFIG", "NIISA_THEME_FILE"):
        env.pop(k, None)
    page = subprocess.Popen([str(binary), "control", "serve"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        line = page.stderr.readline()
        assert line.startswith("niisa control: http://127.0.0.1:"), line
        token = line.strip().split("token=")[1]
        base = f"http://127.0.0.1:{cport}"

        def api(body):
            req = urllib.request.Request(base + "/api", data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "X-Niisa-Token": token})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())

        assert api({"action": "status"})["theme"] == "green"
        assert api({"action": "theme", "theme": "dark"}) == {"ok": True, "theme": "dark"}
        # The file in niisa's folder, which the Explorer's server reads too.
        assert (home / ".local" / "niisa" / "theme").read_text() == "dark\n"
        assert api({"action": "status"})["theme"] == "dark"
        bad = api({"action": "theme", "theme": "teal"})
        assert bad["ok"] is False and "not a theme" in bad["error"]
        with urllib.request.urlopen(base + "/", timeout=10) as r:
            html = r.read().decode()
        assert '<html lang="en" data-theme="dark">' in html and 'id="theme"' in html
    finally:
        page.kill()
        page.wait()
