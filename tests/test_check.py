# SPDX-License-Identifier: AGPL-3.0-only
"""niisa check: what is wrong with a model, changing nothing."""

from __future__ import annotations

import hashlib
import json
import subprocess

from test_links_4b5 import gearshop_doc, hr_doc
from test_server_modes import folder, snapshot  # noqa: F401 (folder is a fixture)
from test_rust_engine import binary  # noqa: F401 (a fixture)
from niisa_ref.export import export_dir


def check(binary, path):  # noqa: F811
    out = subprocess.run([str(binary), "check", str(path)], capture_output=True, text=True, timeout=120)
    return out.returncode, json.loads(out.stdout)


def findings(report, model, level=None):
    m = next(x for x in report["models"] if x["model"] == model)
    return [f for f in m["findings"] if level is None or f["level"] == level]


def test_a_healthy_folder(binary, folder):  # noqa: F811
    before = snapshot(folder)
    code, r = check(binary, folder)
    assert code == 0 and r["ok"] and r["errors"] == 0 and r["links"] == {"filled": True}
    assert [m["model"] for m in r["models"]] == ["Gearshop", "HR"] and all(m["opens"] for m in r["models"])
    assert snapshot(folder) == before  # nothing written, not even a lock file


def test_one_model_by_its_folder_or_engine_directory(binary, folder):  # noqa: F811
    for path in (folder / "hr", folder / "hr" / "engine"):
        code, r = check(binary, path)
        assert code == 0 and [m["model"] for m in r["models"]] == ["HR"] and "links" not in r


def test_a_damaged_model_file_is_one_error_and_the_others_are_checked(binary, folder):  # noqa: F811
    (folder / "gearshop" / "engine" / "model.json").write_text('{"broken')
    code, r = check(binary, folder)
    errors = findings(r, "gearshop", "error") if any(m["model"] == "gearshop" for m in r["models"]) else findings(r, "Gearshop", "error")
    assert code == 1 and not r["ok"]
    assert len(errors) == 2 and "model.json is damaged" in errors[0]["what"] and "does not open" in errors[1]["what"]
    assert findings(r, "HR") == [] and next(m for m in r["models"] if m["model"] == "HR")["opens"]


def test_a_commit_log_cut_short_is_a_warning(binary, folder):  # noqa: F811
    subprocess.run([str(binary), "verify", str(folder / "hr" / "engine"), "/dev/null"], capture_output=True)
    log = folder / "hr" / "engine" / "commits.log"
    with log.open("a") as f:
        f.write('{"kind":"commit","v":9,"entr')
    code, r = check(binary, folder)
    w = findings(r, "HR", "warning")
    assert code == 0 and len(w) == 1 and "not a whole record" in w[0]["what"]


def test_names_the_naming_rules_will_refuse_are_warned_about(binary, tmp_path):  # noqa: F811
    doc = hr_doc()
    doc["dimensions"][0] = {"name": "Version", "elements": {"Actual": {}, "Budget": {}, "": {}, "#_mine": {}, "L" * 300: {}}}
    root = tmp_path / "m"
    root.mkdir()
    (root / "model.json").write_text(json.dumps(doc))
    export_dir(root, root / "engine")
    code, r = check(binary, root)
    whats = " ".join(f["what"] for f in findings(r, "HR", "warning"))
    assert code == 0 and "An element of dimension 'Version' has an empty name." in whats
    assert "Element '#_mine' of dimension 'Version' starts with '#_'" in whats and "300 characters long" in whats


def test_a_link_that_cannot_be_filled_is_an_error(binary, tmp_path):  # noqa: F811
    root = tmp_path / "models"
    bad = gearshop_doc(links=[{"name": "L", "model": "HR", "cube": "Payroll", "pins": {"Payroll Measure": "Salary"}, "map": {"Versions": "Version"}}], rules=[])
    for name, doc in [("gearshop", bad), ("hr", hr_doc())]:
        (root / name).mkdir(parents=True)
        (root / name / "model.json").write_text(json.dumps(doc))
        export_dir(root / name, root / name / "engine")
    code, r = check(binary, root)
    assert code == 1 and r["links"]["filled"] is False and "'Salary'" in r["links"]["problem"]


def test_not_a_model(binary, tmp_path):  # noqa: F811
    out = subprocess.run([str(binary), "check", str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 2 and "holds no model" in out.stderr
