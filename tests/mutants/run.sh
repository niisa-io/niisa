#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Checks that the invalidation tests catch known classes of bug. Each mutant injects one bug
# into IncrementalEngine; the run passes only if every mutant makes at least one test fail.
set -u
cd "$(dirname "$0")/../.."
status=0
for m in stale_cache no_delta exact_match_only no_cross_cube drop_empty_rule_cells no_nested_footprint; do
  if MUTANT=$m PYTHONPATH=tests/mutants .venv/bin/python -m pytest -q -x -p mutant_plugin \
       tests/test_incremental.py tests/test_incremental_random.py >/dev/null 2>&1; then
    echo "SURVIVED  $m  (no test caught this bug)"; status=1
  else
    echo "caught    $m"
  fi
done
exit $status
