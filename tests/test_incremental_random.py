# SPDX-License-Identifier: AGPL-3.0-only
"""Random write sequences: the incremental engine against a full recompute after every step.

Hypothesis generates sequences of writes to Finance inputs and FX rates, interleaved with reads of
arbitrary cells (which warm stored totals and cached ratios). After every step, every leaf cell and
a fixed set of watched totals must match the reference evaluator. A failure is shrunk to the
shortest sequence that reproduces it.

Run a longer soak with:  HYPOTHESIS_PROFILE=soak .venv/bin/python -m pytest tests/test_incremental_random.py
"""

import itertools
import os
import random
from decimal import Decimal

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from conftest import build
from test_constant_terms import constant_doc
from niisa_ref.errors import DataError
from niisa_ref.generator import generate
from niisa_ref.data import load_model_dir
from niisa_ref.evaluator import Evaluator
from niisa_ref.incremental import IncrementalEngine

settings.register_profile("default", max_examples=40, stateful_step_count=25, deadline=None,
                          suppress_health_check=[HealthCheck.too_slow])
settings.register_profile("soak", max_examples=1000, stateful_step_count=60, deadline=None,
                          suppress_health_check=[HealthCheck.too_slow])
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))

MODEL, _ = build()
FINANCE, FX = MODEL.cube("Finance"), MODEL.cube("FX")


def _writable(cube):
    cells = []
    for coord in itertools.product(*(d.leaf_ids for d in cube.dims)):
        try:
            cube.check_input(coord, None)
            cells.append(coord)
        except DataError:
            pass
    return cells


FIN_CELLS = _writable(FINANCE)
FX_CELLS = _writable(FX)
ALL_FIN = list(itertools.product(*(range(len(d.elements)) for d in FINANCE.dims)))
WATCHED = random.Random(0).sample([c for c in ALL_FIN if not FINANCE.is_leaf_coord(c)], 60)


def amount(cube, coord, units):
    """A value with exactly the cell's scale; 0 deletes the cell."""
    numeric_type = cube.cell_type(coord)
    scale = numeric_type.scale if numeric_type.kind == "fixed" else 4
    return Decimal(units).scaleb(-scale)


UNITS = st.one_of(st.just(0), st.integers(-500_000, 500_000), st.sampled_from([1, 5, 15, 25, 99, 100_005]))
RATE_UNITS = st.one_of(st.just(0), st.integers(1, 2_000_000))


def machine(driver_choice, chunk_dims, doc=None):
    """doc: a model document other than the hand-built model (the same dimensions)."""
    model = build(doc)[0] if doc else MODEL
    fin_cells = _writable(model.cube("Finance")) if doc else FIN_CELLS

    class WriteSequence(RuleBasedStateMachine):
        @initialize()
        def start(self):
            _, self.oracle = build(doc)
            data = {name: dict(state.inputs) for name, state in self.oracle.states.items()}
            self.engine = IncrementalEngine(model, data, chunk_dims=chunk_dims, driver_choice=driver_choice)

        @rule(coord=st.sampled_from(fin_cells), units=UNITS)
        def write_finance(self, coord, units):
            value = amount(FINANCE, coord, units)
            self.oracle.write("Finance", coord, value)
            self.engine.write("Finance", coord, value)

        @rule(coord=st.sampled_from(FX_CELLS), units=RATE_UNITS)
        def write_fx(self, coord, units):
            value = amount(FX, coord, units)
            self.oracle.write("FX", coord, value)
            self.engine.write("FX", coord, value)

        @rule(coord=st.sampled_from(ALL_FIN))
        def read_any(self, coord):
            assert self.engine.value("Finance", coord) == self.oracle.value("Finance", coord), FINANCE.names(coord)

        @invariant()
        def agrees_with_full_recompute(self):
            if not hasattr(self, "engine"):
                return
            for cube in ("Finance", "FX"):
                assert self.engine.leaf_cells(cube) == dict(self.oracle.leaf_cells(cube))
            for coord in WATCHED:
                assert self.engine.value("Finance", coord) == self.oracle.value("Finance", coord), FINANCE.names(coord)

    return WriteSequence


TestCheapestDefaultChunks = machine("cheapest", None).TestCase
TestFirstDriverNoChunks = machine("first", {"Finance": [], "FX": []}).TestCase
TestLastDriverFineChunks = machine("last", {"Finance": [d.name for d in FINANCE.dims], "FX": [d.name for d in FX.dims]}).TestCase
TestCheapestTimeChunks = machine("cheapest", {"Finance": ["Time", "Department"], "FX": ["Time"]}).TestCase
# Rules with constant terms (and ones with no same-cube reference) ahead of the usual rules.
TestConstantTermsCheapest = machine("cheapest", None, constant_doc()).TestCase
TestConstantTermsLastDriver = machine("last", {"Finance": ["Time", "Department"], "FX": ["Time"]}, constant_doc()).TestCase


def test_generated_model_random_writes(tmp_path):
    """A fixed random sequence on the generated tiny model, which has deeper hierarchies and more cells."""
    generate("tiny", tmp_path, seed=21)
    model, data = load_model_dir(tmp_path)
    oracle = Evaluator(model, data)
    engine = IncrementalEngine(model, data)
    finance, fx = model.cube("Finance"), model.cube("FX")
    rng = random.Random(5)
    existing = sorted(data["Finance"])
    every = list(itertools.product(*(range(len(d.elements)) for d in finance.dims)))
    watched = rng.sample([c for c in every if not finance.is_leaf_coord(c)], 40)
    for entity in ("Group", "Entity 1", "Entity 2.1"):
        for month in ("All Years", "FY2025 Q1", "FY2025 M01"):
            watched.append(finance.coord({"Entity": entity, "Account": "Margin %", "Department": "All Departments",
                                          "Time": month, "Scenario": "Actual", "Currency": "All Currencies",
                                          "Measure": "Reporting Amt"}))
    for coord in watched:
        engine.value("Finance", coord)
    for step in range(25):
        choice = rng.random()
        if choice < 0.15:
            cube, coord = fx, rng.choice(sorted(data["FX"]))
            value = Decimal(rng.randint(0, 2_000_000)).scaleb(-6)
        else:
            cube = finance
            coord = rng.choice(existing) if choice < 0.7 else tuple(rng.choice(d.leaf_ids) for d in finance.dims)
            try:
                cube.check_input(coord, None)
            except DataError:
                continue
            scale = cube.cell_type(coord).scale
            value = Decimal(rng.choice([0, rng.randint(-10**7, 10**7)])).scaleb(-scale)
        oracle.write(cube.name, coord, value)
        engine.write(cube.name, coord, value)
        assert engine.leaf_cells("Finance") == dict(oracle.leaf_cells("Finance")), step
        for c in watched:
            assert engine.value("Finance", c) == oracle.value("Finance", c), (step, finance.names(c))
