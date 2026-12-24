#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-only
# The test suite side by side: everything not marked serial across N workers (default 8; pytest-xdist),
# then the serial tests (timings, deadlines, restarts) one at a time. Extra arguments go to both
# passes (for example a test path, or -x). Set NIISA_BIN to test a binary already built, as for pytest.
# Exit status: nonzero if either pass failed.
set -u
N=${NIISA_TEST_WORKERS:-8}
PY=${PYTHON:-python3}
if [ -z "${NIISA_BIN:-}" ]; then  # build once here, not once per worker
    (cd "$(dirname "$0")/../engine" && cargo build --release -q) || exit 1
fi
"$PY" -m pytest -q -n "$N" --dist loadfile -m "not serial" "$@"; a=$?
"$PY" -m pytest -q -m serial "$@"; b=$?
[ $a -eq 5 ] && a=0; [ $b -eq 5 ] && b=0  # 5: nothing collected in that pass
echo "parallel pass exit $a, serial pass exit $b"
[ $a -eq 0 ] && [ $b -eq 0 ]
