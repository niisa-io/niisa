# SPDX-License-Identifier: AGPL-3.0-only
"""Big batches of rule results are stored in a sandbox in bulk (overlay_set_bulk, Dec 4), and the
base records old values and takes deltas into the newest pinned step in bulk (apply_base, a commit
folding them): the same changes as one by one. NIISA_BULK_STORE_MIN=1 sends every batch, however small,
down the bulk path, and the random parity scripts must still match the reference engine."""

import pytest

import test_rust_sandboxes as sandboxes  # modules, not their tests: pytest would collect those again here
import test_rust_server_writes as writes
from test_rust_engine import binary  # noqa: F401 (a fixture)

VIEWS = sandboxes.VIEWS


@pytest.fixture(autouse=True)
def bulk_every_batch(monkeypatch):
    monkeypatch.setenv("NIISA_BULK_STORE_MIN", "1")


@pytest.mark.parametrize("seed,default_type,graph", [(11, None, False), (14, "fixed(3)", True), (15, None, True)])
def test_bulk_writes_on_hand_built_model(binary, tmp_path, seed, default_type, graph):  # noqa: F811
    writes.test_writes_match_reference_on_hand_built_model(binary, tmp_path, seed, default_type, graph)


@pytest.mark.parametrize("seed,graph", [(26, False), (27, True)])
def test_bulk_attribute_writes(binary, tmp_path, seed, graph):  # noqa: F811
    writes.test_attribute_writes_match_reference(binary, tmp_path, seed, graph)


@pytest.mark.parametrize("seed,graph", [(16, False), (17, True)])
def test_bulk_text_writes(binary, tmp_path, seed, graph):  # noqa: F811
    writes.test_text_writes_match_reference(binary, tmp_path, seed, graph)


@pytest.mark.parametrize("seed", [21, 22])
def test_bulk_writes_generated(binary, tmp_path, seed):  # noqa: F811
    writes.test_writes_match_reference(binary, tmp_path, "tiny", None, seed)


@pytest.mark.parametrize("seed", [4, 5])
@VIEWS
def test_bulk_sandboxes(binary, tmp_path, seed, adapt_every, prefer_views, enum_limit):  # noqa: F811
    sandboxes.test_sandboxes_match_reference(binary, tmp_path, "tiny", None, 500, seed, adapt_every, prefer_views, enum_limit)
