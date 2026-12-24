# SPDX-License-Identifier: AGPL-3.0-only
"""Additions through MCP in the reference (stage plan 8a.4): elements, hierarchies, attributes,
dimensions and cubes added in a sandbox, written to, committed, refreshed, undone and reverted.
After every commit the base must equal a full recompute (the Evaluator) of its inputs."""

from __future__ import annotations

import random

import pytest

from niisa_ref.api import ApiError
from niisa_ref.errors import DataError, ModelError, StructureError
from test_rules_8a3 import F, api, check_oracle, value  # noqa: F401  (api is a fixture)


def cell(account, measure="Local Amt", **at):
    return {**F, **at, "Account": account, "Measure": measure}


def write(api, sb, account, v, measure="Local Amt", **at):
    return api.write_cells(sb, "Finance", [{"cell": cell(account, measure, **at), "value": v}])


def outline(api, dim, hierarchy, sandbox=None):
    d = next(x for x in api.describe_model(sandbox)["dimensions"] if x["name"] == dim)
    return d["outline"][hierarchy]


def test_elements_under_a_total_add_to_it(api):
    sb = api.create_sandbox()["sandbox"]
    out = api.add_elements("Account", ["Consulting", "Training", "  Courses", "  -Refunds"], sb, under="Revenue", after="Sales")
    assert out["added"] == ["Consulting", "Training", "Courses", "Refunds"]
    assert out["changes"][0] == {"op": "add_elements", "dimension": "Account", "under": "Revenue", "hierarchy": None,
                                 "elements": ["Consulting", "Training", "  Courses", "  -Refunds"], "metadata": None, "after": "Sales", "was": None}
    assert outline(api, "Account", "P&L", sb)[:8] == ["EBITDA", "  Gross Margin", "    Revenue", "      Sales", "      Consulting",
                                                     "      Training", "        Courses", "        -Refunds"]
    write(api, sb, "Consulting", "250.00")
    write(api, sb, "Courses", "80.00")
    write(api, sb, "Refunds", "30.00")
    assert value(api, "Revenue", "Local Amt", sandbox=sb) == "800.00" and value(api, "Revenue", "Local Amt") == "500.00"
    with pytest.raises(ModelError):
        api.read_cells("Finance", [cell("Consulting")])  # the base does not have it yet
    check_oracle(api, api.sandboxes[sb].engine, api.sandboxes[sb].model)
    api.commit_sandbox(sb)
    assert value(api, "Revenue", "Local Amt") == "800.00" and value(api, "Training", "Local Amt") == "50.00"
    check_oracle(api)
    assert "Consulting" in [outline_line.strip() for outline_line in outline(api, "Account", "P&L")]


def test_a_new_element_in_a_rule_target_grows_the_rule(api):
    sb = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Consulting"], sb, under="Revenue")
    write(api, sb, "Consulting", "100.00")
    assert value(api, "Consulting", sandbox=sb) is None  # not translated: outside fx_reporting's target
    api.add_elements("Account", ["Consulting"], sb, under="FX Translated")  # new in the sandbox, so not a move
    assert value(api, "Consulting", sandbox=sb) == "100.00"  # AUD at rate 1, through the FX Accounts subset
    assert value(api, "Consulting", sandbox=sb, Entity="NZ01", Currency="NZD") is None
    write(api, sb, "Consulting", "40.00", Entity="NZ01", Currency="NZD")
    assert value(api, "Consulting", sandbox=sb, Entity="NZ01", Currency="NZD") == "20.00"
    explained = api.explain_cell("Finance", cell("Consulting", "Reporting Amt"), sb)
    assert explained["rule"] == "fx_reporting"
    api.commit_sandbox(sb)
    check_oracle(api)
    assert value(api, "FX Translated", Entity="Group", Currency="All Currencies") is not None


def test_new_hierarchy_standalone_and_metadata(api):
    sb = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Cash View", "  Sales", "  ~Materials", "  Bank Fees"], sb, hierarchy="Cash")
    api.add_elements("Account", ["Seats", "Licences"], sb, metadata={"Seats": {"type": "fixed(0)", "unit": "seats", "description": "Licensed seats"}})
    found = api.search_elements("Seats", sandbox=sb)["matches"][0]
    assert found["unit"] == "seats" and found["type"] == "fixed(0)" and found["description"] == "Licensed seats"
    assert api.search_elements("Seats")["matches"][0]["match"] == "close"  # the base does not have it
    write(api, sb, "Bank Fees", "7.00", Department="Sales Dept")
    assert value(api, "Cash View", "Local Amt", sandbox=sb, Department="Sales Dept") == "1007.00"  # Sales 1000 + fees
    assert value(api, "Cash View", "Local Amt", sandbox=sb) is None  # Materials (300 at Ops) has weight 0
    with pytest.raises(DataError):
        write(api, sb, "Seats", "2.5")  # fixed(0)
    write(api, sb, "Seats", "12")
    api.commit_sandbox(sb)
    check_oracle(api)
    assert outline(api, "Account", "Cash") == ["Cash View", "  Sales", "  ~Materials", "  Bank Fees"]


@pytest.mark.parametrize("kwargs,error,words", [
    ({"elements": ["Materials"], "under": "Revenue"}, StructureError, "Existing element 'Materials' was placed under existing total 'Revenue'"),
    ({"elements": ["Sales Detail", "  Materials"], "under": "Revenue"}, StructureError, "(through new element 'Sales Detail')"),
    ({"elements": ["Sales North"], "under": "Sales"}, StructureError, "The leaf becoming a total holds 3 inputs"),
    ({"elements": ["X"], "hierarchy": "p&l"}, ApiError, "already has hierarchy"),
    ({"elements": ["X"], "under": "Revenue", "hierarchy": "New"}, ApiError, "not both"),
    ({"elements": ["X"], "after": "Sales"}, ApiError, "needs under"),
    ({"elements": ["X"], "under": "Revenue", "after": "Salaries"}, ApiError, "is not a child of 'Revenue'"),
    ({"elements": ["  X"], "under": "Revenue"}, ApiError, "is indented"),
    ({"elements": ["X", "  Y"]}, ApiError, "standalone leaves"),
    ({"elements": ["-X"]}, ApiError, "standalone leaves"),
    ({"elements": ["Sales"]}, ApiError, "already exists"),
    ({"elements": []}, ApiError, "list of outline lines"),
    ({"elements": "X"}, ApiError, "list of outline lines"),
    ({"elements": ["X"], "metadata": {"Y": {}}}, ApiError, "do not list"),
    ({"elements": ["X"], "under": "Nope"}, ModelError, "Nope"),
    ({"elements": ["X", "X"], "under": "Revenue"}, ModelError, "listed twice"),
    ({"elements": ["X"], "metadata": {"X": {"type": "money"}}}, ModelError, "money"),
])
def test_add_elements_refusals(api, kwargs, error, words):
    sb = api.create_sandbox()["sandbox"]
    before = api.describe_model(sb)
    with pytest.raises(error) as exc:
        api.add_elements(sandbox=sb, dimension="Account", **kwargs)
    assert words in str(exc.value)
    assert api.describe_model(sb) == before and not api.sandboxes[sb].structure


def test_additions_need_a_sandbox(api):
    with pytest.raises(StructureError, match="go in a sandbox"):
        api.add_elements("Account", ["X"], None, under="Revenue")
    with pytest.raises(StructureError, match="go in a sandbox"):
        api.add_cube(sandbox=None, cube={"name": "C", "dimensions": ["Entity"]})


def test_new_dimension_and_cube_read_by_rules(api):
    sb = api.create_sandbox()["sandbox"]
    api.add_dimension(sandbox=sb, dimension={"name": "Driver", "elements": ["Uplift"], "description": "Planning drivers"})
    out = api.add_cube(sandbox=sb, cube={"name": "Drivers", "dimensions": ["Entity", "Time", "Driver"], "type_dimensions": ["Driver"],
                            "description": "Inputs for rules"})
    assert out["changes"][0]["op"] == "add_cube"
    api.write_cells(sb, "Drivers", [{"cell": {"Entity": "AU01", "Time": "Jan", "Driver": "Uplift"}, "value": "1.10"}])
    api.save_rule("Finance", sb, "rule uplift for leaves: [Reporting Amt, Account:Salaries] = [Local Amt] * Drivers![Driver:Uplift]",
                  before="fx_reporting")
    assert value(api, "Salaries", sandbox=sb) == "110.00"  # Ops 100 * 1.10
    assert value(api, "Salaries", sandbox=sb, Department="Sales Dept") == "220.00"
    api.write_cells(sb, "Drivers", [{"cell": {"Entity": "AU01", "Time": "Jan", "Driver": "Uplift"}, "value": "1.20"}])
    assert value(api, "Salaries", sandbox=sb) == "120.00"
    assert [d["name"] for d in api.describe_model(sb)["dimensions"]][-1] == "Driver"
    assert "Drivers" not in [c["name"] for c in api.describe_model()["cubes"]]
    check_oracle(api, api.sandboxes[sb].engine, api.sandboxes[sb].model)
    api.commit_sandbox(sb)
    check_oracle(api)
    assert value(api, "Salaries") == "120.00"
    assert api.describe_model()["dimensions"][-1]["description"] == "Planning drivers"
    # The new cube takes writes like any other, and the rule follows.
    api.write_cells(None, "Drivers", [{"cell": {"Entity": "AU01", "Time": "Jan", "Driver": "Uplift"}, "value": "2"}])
    assert value(api, "Salaries") == "200.00"
    check_oracle(api)


def test_add_dimension_and_cube_refusals(api):
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(ApiError, match="already a dimension 'Entity'"):
        api.add_dimension(sandbox=sb, dimension={"name": "entity", "elements": ["X"]})
    with pytest.raises(ApiError, match="with a name"):
        api.add_dimension(sandbox=sb, dimension={"elements": ["X"]})
    with pytest.raises(ApiError, match="already a cube 'Finance'"):
        api.add_cube(sandbox=sb, cube={"name": "Finance", "dimensions": ["Entity"]})
    with pytest.raises(ModelError):
        api.add_cube(sandbox=sb, cube={"name": "C", "dimensions": ["Nope"]})
    with pytest.raises(ModelError):
        api.add_dimension(sandbox=sb, dimension={"name": "D", "colour": "red"})
    assert not api.sandboxes[sb].structure


def test_attributes(api):
    sb = api.create_sandbox()["sandbox"]
    api.add_attribute("Entity", "Region", "text", sb)
    api.add_attribute("Entity", "Code", "alias", sb)
    api.add_attribute("Entity", "Size", "numeric", sb, "fixed(0)")
    with pytest.raises(ApiError, match="already has attribute"):
        api.add_attribute("Entity", "region", "text", sb)
    with pytest.raises(ModelError):
        api.add_attribute("Entity", "Bad", "colour", sb)
    api.write_cells(sb, "#_Entity", [{"cell": {"Entity": "AU01", "#_Entity_": "Region"}, "value": "APAC"},
                                     {"cell": {"Entity": "NZ01", "#_Entity_": "Region"}, "value": "APAC"},
                                     {"cell": {"Entity": "AU01", "#_Entity_": "Code"}, "value": "E01"},
                                     {"cell": {"Entity": "AU01", "#_Entity_": "Size"}, "value": "40"}])
    grid = api.read_slice("Finance", {"dimension": "Entity", "parent": "Group", "where": {"Region": "APAC"}},
                          filter={"Account": "Sales", "Measure": "Local Amt", "Currency": "All Currencies"}, sandbox=sb)
    assert [r["row"] for r in grid["rows"]] == ["AU01", "NZ01"]
    api.commit_sandbox(sb)
    check_oracle(api)
    assert api.read_cells("Finance", [{**cell("Sales"), "Entity": "E01", "Department": "Sales Dept"}])["cells"][0]["value"] == "1000.00"  # the alias resolves
    attrs = next(d for d in api.describe_model()["dimensions"] if d["name"] == "Entity")["attributes"]
    assert [a["name"] for a in attrs] == ["Region", "Code", "Size"]


def test_dimensions_crossing_powers_of_two(api):
    """Time has 3 elements (2 bits); adding grows it past 4, 8 and 16."""
    sb = api.create_sandbox()["sandbox"]
    months = ["Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    api.add_elements("Time", months[:2], sb, under="FY")
    write(api, sb, "Sales", "10.00", Time="Apr", Department="Sales Dept")
    api.add_elements("Time", months[2:], sb, under="FY", after="Apr")
    api.add_elements("Time", ["FY2", "  Q1", "    M1", "    M2", "  Q2", "    M3", "    M4", "    M5", "    M6"], sb, hierarchy="Next")
    write(api, sb, "Sales", "5.00", Time="M6", Department="Sales Dept")
    api.write_cells(sb, "FX", [{"cell": {"Currency": "AUD", "Time": "Apr", "FX Measure": "Rate"}, "value": "1"}])
    assert value(api, "Sales", "Local Amt", sandbox=sb, Time="FY", Department="Sales Dept") == "3010.00"
    assert value(api, "Sales", sandbox=sb, Time="Apr", Department="Sales Dept") == "10.00"
    api.commit_sandbox(sb)
    check_oracle(api)
    assert value(api, "Sales", "Local Amt", Time="FY2", Department="Sales Dept") == "5.00"


def test_undo_moves_and_drops_writes(api):
    """Names a sandbox adds get ids in document order: Opex's child Bonus lists after Revenue's
    child Consulting in the document, so adding Consulting second gives it the lower id."""
    sb = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Bonus"], sb, under="Opex")
    write(api, sb, "Bonus", "40.00")
    api.add_elements("Account", ["Consulting"], sb, under="Revenue")
    write(api, sb, "Consulting", "60.00")
    assert value(api, "Bonus", "Local Amt", sandbox=sb) == "40.00"  # moved by name when Consulting took its id
    api.add_elements("Account", ["Travel"], sb, under="Opex")
    out = api.undo_structure(sb, 2)
    assert [op["op"] for op in out["undone"]] == ["add_elements", "add_elements"] and out["structure_changes"] == 1
    assert out["writes_dropped"] == [{"cube": "Finance", "cell": cell("Consulting")}]
    assert value(api, "Bonus", "Local Amt", sandbox=sb) == "40.00"
    assert value(api, "Opex", "Local Amt", sandbox=sb, Department="Ops") == "140.00"
    assert len(api.sandboxes[sb].writes) == 1
    check_oracle(api, api.sandboxes[sb].engine, api.sandboxes[sb].model)
    api.undo_structure(sb)
    assert api.sandboxes[sb].model is not None and not api.sandboxes[sb].writes
    assert api.describe_model(sb)["dimensions"] == api.describe_model()["dimensions"]
    with pytest.raises(ApiError, match="no structure changes"):
        api.undo_structure(sb)
    write(api, sb, "Sales", "1.00")
    api.commit_sandbox(sb)
    check_oracle(api)
    with pytest.raises(ApiError, match="steps must be 1 to 1"):
        sb2 = api.create_sandbox()["sandbox"]
        api.add_elements("Account", ["X"], sb2, under="Opex")
        api.undo_structure(sb2, 2)


def test_refresh_moves_writes_when_the_base_took_their_ids(api):
    a = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Bonus"], a, under="Opex")
    write(api, a, "Bonus", "40.00")
    write(api, a, "Sales", "999.00", Time="Feb", Department="Sales Dept")
    b = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Consulting"], b, under="Revenue")  # takes the id Bonus has in sandbox a
    write(api, b, "Consulting", "60.00")
    api.commit_sandbox(b)
    out = api.refresh_sandbox(a)
    assert out["conflicts"] == []
    assert value(api, "Bonus", "Local Amt", sandbox=a) == "40.00" and value(api, "Consulting", "Local Amt", sandbox=a) == "60.00"
    diff = api.diff_sandbox(a)
    assert {(c["cell"]["Account"], c["against"]) for c in diff["changes"]} == {("Bonus", None), ("Sales", "2000.00")}
    api.commit_sandbox(a)
    check_oracle(api)
    assert value(api, "Opex", "Local Amt", Department="Ops") == "140.00" and value(api, "Revenue", "Local Amt") == "560.00"


def test_commit_refreshes_when_the_base_took_the_ids_of_its_writes(api):
    a = api.create_sandbox()["sandbox"]
    branched = api.version
    api.add_elements("Account", ["Bonus"], a, under="Opex")
    write(api, a, "Bonus", "40.00")
    b = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Consulting"], b, under="Revenue")  # takes the id Bonus has in sandbox a
    write(api, b, "Consulting", "60.00")
    api.commit_sandbox(b)
    assert api.commit_sandbox(a)["refreshed_from_version"] == branched  # 8a.5c: commit refreshes by itself
    check_oracle(api)
    assert value(api, "Bonus", "Local Amt") == "40.00" and value(api, "Consulting", "Local Amt") == "60.00"


def test_the_same_addition_twice_blocks_refresh_until_undone(api):
    a, b = api.create_sandbox()["sandbox"], api.create_sandbox()["sandbox"]
    for sb in (a, b):
        api.add_elements("Account", ["Consulting"], sb, under="Revenue")
        write(api, sb, "Consulting", "10.00")
    api.commit_sandbox(a)
    with pytest.raises(StructureError, match="no longer apply over the base at version") as exc:
        api.refresh_sandbox(b)
    assert "undo_structure" in exc.value.suggestion
    api.undo_structure(b)
    api.refresh_sandbox(b)
    write(api, b, "Consulting", "15.00")
    api.commit_sandbox(b, keep_mine=True)
    check_oracle(api)
    assert value(api, "Consulting", "Local Amt") == "15.00"


def test_a_stale_sandbox_keeps_its_model_until_refreshed(api):
    stale = api.create_sandbox()["sandbox"]
    write(api, stale, "Services", "550.00")
    sb = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Consulting"], sb, under="Revenue")
    write(api, sb, "Consulting", "60.00")
    api.commit_sandbox(sb)
    with pytest.raises(ModelError):
        api.read_cells("Finance", [cell("Consulting")], sandbox=stale)
    assert value(api, "Revenue", "Local Amt", sandbox=stale) == "550.00"
    api.refresh_sandbox(stale)
    assert value(api, "Revenue", "Local Amt", sandbox=stale) == "610.00"
    api.commit_sandbox(stale)
    check_oracle(api)


def commit_additions(api):
    sb = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Consulting"], sb, under="Revenue")
    api.add_dimension(sandbox=sb, dimension={"name": "Driver", "elements": ["Uplift"]})
    api.save_rule("Finance", sb, "rule double for leaves: [Reporting Amt, Account:Consulting] = [Local Amt] * 2", before="fx_reporting")
    write(api, sb, "Consulting", "60.00")
    return api.commit_sandbox(sb)["version"]


def test_revert_deletes_additions(api):
    """Dec 5: an undo deletes what the version added (its rule first, as it came after)."""
    revenue = value(api, "Revenue", "Local Amt")
    version = commit_additions(api)
    assert value(api, "Revenue", "Local Amt") != revenue
    out = api.create_sandbox(revert_version=version)
    assert out["structure_deleted"] == [{"dimension": "Account", "element": "Consulting"}, {"dimension": "Driver"}]
    assert "structure_kept" not in out and "Deletes the 2 additions" in out["note"]
    api.commit_sandbox(out["sandbox"])
    check_oracle(api)
    assert value(api, "Revenue", "Local Amt") == revenue
    model = api.describe_model()
    assert "Driver" not in [d["name"] for d in model["dimensions"]]
    assert all("double" not in r for r in model["cubes"][0]["rules"])
    with pytest.raises(ModelError):
        api.read_cells("Finance", [cell("Consulting")])


def test_revert_keeps_additions_changed_later(api):
    """The user, Dec 5: an addition a later version wrote to (or changed) stays, listed, as
    cells changed again are left; what else the version added goes."""
    version = commit_additions(api)
    sb = api.create_sandbox()["sandbox"]
    write(api, sb, "Consulting", "70.00")
    later = api.commit_sandbox(sb)["version"]
    out = api.create_sandbox(revert_version=version)
    assert out["structure_kept"] == [{"dimension": "Account", "element": "Consulting", "changed_again_in": later}]
    assert out["structure_deleted"] == [{"dimension": "Driver"}]
    assert "Keeps 1 addition of that version that later versions changed or wrote to" in out["note"]
    api.commit_sandbox(out["sandbox"])
    check_oracle(api)
    assert value(api, "Consulting", "Local Amt") == "70.00"


def test_revert_refused_while_something_later_names_an_addition(api):
    """A later rule naming an addition refuses the undo, as delete_element does, and lists it."""
    version = commit_additions(api)
    sb = api.create_sandbox()["sandbox"]
    api.save_rule("Finance", sb, "rule triple for leaves: [Reporting Amt, Account:Consulting] = [Local Amt] * 3", before="double")
    api.commit_sandbox(sb)
    before = set(api.sandboxes)
    with pytest.raises(StructureError, match=f"Undoing version {version} deletes the element 'Consulting' of 'Account' it added, but 1 thing names") as exc:
        api.create_sandbox(revert_version=version)
    assert exc.value.valid_options == ["rule 'triple' of cube 'Finance'"]
    assert set(api.sandboxes) == before  # no half-made sandbox left


def test_describe_model_document_and_from_sandbox(api):
    sb = api.create_sandbox()["sandbox"]
    api.add_elements("Account", ["Consulting"], sb, under="Revenue")
    write(api, sb, "Consulting", "60.00")
    doc = api.describe_model(sb, document=True)["document"]
    assert "      Consulting" in doc["dimensions"][1]["hierarchies"]["P&L"]
    assert "      Consulting" not in api.describe_model(document=True)["document"]["dimensions"][1]["hierarchies"]["P&L"]
    assert "document" not in api.describe_model()
    child = api.create_sandbox(from_sandbox=sb)["sandbox"]
    assert value(api, "Consulting", "Local Amt", sandbox=child) == "60.00"
    api.add_elements("Account", ["Bonus"], child, under="Opex")
    assert api.diff_sandbox(child, against=sb)["changed_inputs"] == 0
    assert api.diff_sandbox(child, cube="Finance", cells=[cell("Bonus")])["cells"][0]["against"] is None


def test_op_ids_replay(api):
    sb = api.create_sandbox()["sandbox"]
    first = api.add_elements("Account", ["Consulting"], sb, under="Revenue", op_id="k1")
    again = api.add_elements("Account", ["Consulting"], sb, under="Revenue", op_id="k1")
    assert again == {**first, "replayed": True} and len(api.sandboxes[sb].structure) == 1


# ----- random: additions, writes, commits, refreshes, undos and reverts against the oracle -------

def random_session(api, seed, steps=60):
    rng = random.Random(seed)
    totals = {"Account": ["Revenue", "COGS", "Opex", "Statistics"], "Department": ["All Departments", "Front Office"],
              "Time": ["FY"], "Entity": ["Group"]}
    counter = [0]
    open_sbs = []
    versions = []
    reverting = set()

    def fresh():
        counter[0] += 1
        return f"N{seed}x{counter[0]}"

    for _ in range(steps):
        r = rng.random()
        if not open_sbs or r < 0.1:
            open_sbs.append(api.create_sandbox()["sandbox"])
            continue
        sb = rng.choice(open_sbs)
        try:
            if r < 0.4:
                dim = rng.choice(list(totals))
                under = rng.choice(totals[dim])
                names = [fresh() for _ in range(rng.randint(1, 3))]
                lines = [names[0]] + [("  " if rng.random() < 0.5 else "") + n for n in names[1:]]
                if dim == "Account" and rng.random() < 0.3:
                    lines = ["-" + lines[0]] + lines[1:]
                api.add_elements(dim, lines, sb, under=under)
                leaves = [e["element"] for e in api.search_elements(names[-1], dimension=dim, sandbox=sb)["matches"] if e["leaf"]]
                if leaves:
                    at = {"Account": "Sales", "Department": "Sales Dept", "Time": "Jan", "Entity": "AU01"}
                    at[dim] = leaves[0]
                    api.write_cells(sb, "Finance", [{"cell": {**F, **at, "Measure": "Local Amt"}, "value": str(rng.randint(1, 900))}])
            elif r < 0.55:
                account = rng.choice(["Sales", "Services", "Materials", "Salaries"])
                api.write_cells(sb, "Finance", [{"cell": cell(account), "value": str(rng.randint(1, 900))}])
            elif r < 0.65 and api.sandboxes[sb].structure:
                api.undo_structure(sb, rng.randint(1, len(api.sandboxes[sb].structure)))
            elif r < 0.75:
                api.refresh_sandbox(sb)
            elif r < 0.9:
                if api.sandboxes[sb].base_version != api.version:
                    api.refresh_sandbox(sb)
                committed = api.commit_sandbox(sb, keep_mine=True)["version"]
                if sb not in reverting:  # an undo cannot itself be undone (Dec 5)
                    versions.append(committed)
                open_sbs.remove(sb)
                check_oracle(api, seed=seed)
            elif versions:
                out = api.create_sandbox(revert_version=rng.choice(versions))
                open_sbs.append(out["sandbox"])
                reverting.add(out["sandbox"])
        except StructureError as exc:
            # the same name added twice; or the same addition deleted twice (two undos of one version, Dec 5)
            assert "no longer apply" in exc.problem or "clash with changes committed since it opened" in exc.problem, exc
            api.discard_sandbox(sb)
            open_sbs.remove(sb)
        if sb in api.sandboxes and api.sandboxes[sb].model is not None:
            check_oracle(api, api.sandboxes[sb].engine, api.sandboxes[sb].model, seed=seed)
    return versions


@pytest.mark.parametrize("seed", range(4))
def test_random_additions_match_a_full_recompute(api, seed):
    assert random_session(api, seed)
