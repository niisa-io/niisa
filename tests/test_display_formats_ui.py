# SPDX-License-Identifier: AGPL-3.0-only
"""Display formats, build step 3 (docs/display-formats.md): Niisa Explorer's grid reads each
value's display text in the person's locale (read_grid with locale), the server's default locale
follows the computer until it is chosen (locale.rs, GET /locale), and the Explorer page carries the
locale picker. Values stay exact."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.request

import pytest

from test_rules_4b2c import all_cells, model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_ui_4c import post


def serve(binary, path, env):
    proc = subprocess.Popen([str(binary), "ui", str(path / "engine"), "--port", "0", "--memory-only"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    return proc, json.loads(proc.stdout.readline())["ui"].split("/?token=")


@pytest.fixture
def ui(binary, tmp_path):
    path = model_dir(tmp_path / "m")
    subprocess.run([str(binary), "compile", str(path)], check=True, capture_output=True)
    file = tmp_path / "locale"
    env = {**os.environ, "NIISA_LOCALE_FILE": str(file), "LC_ALL": "", "LC_NUMERIC": "", "LANG": "de_DE.UTF-8"}
    proc, (base, token) = serve(binary, path, env)
    yield base, token, file
    proc.terminate()
    proc.wait(timeout=10)


def get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


def test_the_default_follows_the_computer_until_chosen(ui):
    base, _, file = ui
    assert get(base + "/locale") == {"locale": "de-DE", "chosen": False, "locales": ["en-AU", "en-US", "en-GB", "de-DE", "fr-FR", "de-CH"]}
    file.write_text("fr-FR\n")
    assert get(base + "/locale")["locale"] == "fr-FR" and get(base + "/locale")["chosen"]
    file.write_text("none\n")  # None: values exactly as stored (Dec 26)
    assert get(base + "/locale")["locale"] == "none" and get(base + "/locale")["chosen"]
    file.write_text("tlh-KL\n")  # not one niisa shows: the computer's again
    assert get(base + "/locale")["locale"] == "de-DE"


def test_the_grid_reads_display_text_in_a_locale(ui):
    base, token, _ = ui
    cells = all_cells()
    _, plain = post(base, {"tool": "read_grid", "arguments": {"cube": "C", "cells": cells}}, token)
    assert all("text" not in c for c in plain["result"]["cells"])
    for loc in ("de-DE", "en-US", "fr-FR"):
        _, grid = post(base, {"tool": "read_grid", "arguments": {"cube": "C", "cells": cells, "locale": loc}}, token)
        _, read = post(base, {"tool": "read_cells", "arguments": {"cube": "C", "cells": cells, "formatted": True, "locale": loc}}, token)
        assert [c["value"] for c in grid["result"]["cells"]] == [c["value"] for c in plain["result"]["cells"]]  # values stay exact
        assert [c.get("text") for c in grid["result"]["cells"]] == [c.get("text") for c in read["result"]["cells"]]
    _, none = post(base, {"tool": "read_grid", "arguments": {"cube": "C", "cells": cells, "locale": "none"}}, token)
    assert none["result"] == plain["result"]  # None: the exact values, no display text
    _, bad = post(base, {"tool": "read_grid", "arguments": {"cube": "C", "cells": cells, "locale": "xx"}}, token)
    assert not bad["ok"] and "not a locale" in bad["result"]["problem"] and "de-CH" in bad["result"]["valid_options"]


def test_the_page_has_the_picker(ui):
    base, _, _ = ui
    with urllib.request.urlopen(base + "/", timeout=10) as r:
        page = r.read().decode()
    assert 'id="more"' in page  # the header menu holds the locale (and Docs, the theme)
    with urllib.request.urlopen(base + "/ui.js", timeout=10) as r:
        script = r.read().decode()
    assert 'store.get("locale"' in script and "locale: gridLocale()" in script and "None (exact values)" in script and "localeMenu(x, y)" in script
