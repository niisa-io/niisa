#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Write THIRD-PARTY-NOTICES.txt, the licences of the crates in the niisa binary, from
# engine/Cargo.lock (engine/about.toml, engine/about.hbs). Run it after a dependency changes;
# .github/workflows/licences.yml fails while the committed file is out of date.
# Needs cargo-about (brew install cargo-about, or cargo install cargo-about --locked).
set -e
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root/engine"
cargo about generate --fail --locked about.hbs -o "$root/THIRD-PARTY-NOTICES.txt"
