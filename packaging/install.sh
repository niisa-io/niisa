#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Install the niisa binary from GitHub Releases on macOS (Apple silicon) or Linux (x86-64, Arm):
#
#   curl -fsSL https://raw.githubusercontent.com/niisa-io/niisa/main/packaging/install.sh | sh
#
# It downloads the archive for this machine, checks it against the release's SHA256SUMS, and puts
# `niisa` in ~/.local/bin. Running it again updates it. (On a Mac, this is the way to install a
# download: macOS refuses an unsigned binary fetched in a browser, not one fetched by curl.)
# Settings (environment variables):
#   NIISA_VERSION      a release such as 0.1.0 (default: the latest)
#   NIISA_INSTALL_DIR  where to put the binary (default: ~/.local/bin)
#   NIISA_REPO         the GitHub repository (default: niisa-io/niisa)
#   NIISA_BASE_URL     where the release files are, in place of GitHub (testing; file:// works)
set -eu

REPO=${NIISA_REPO:-niisa-io/niisa}
DEST=${NIISA_INSTALL_DIR:-$HOME/.local/bin}

fail() { echo "niisa install: $*" >&2; exit 1; }

os=$(uname -s)
arch=$(uname -m)
case "$os/$arch" in
  Darwin/arm64) target=aarch64-apple-darwin ;;
  Linux/x86_64 | Linux/amd64) target=x86_64-unknown-linux-gnu ;;
  Linux/aarch64 | Linux/arm64) target=aarch64-unknown-linux-gnu ;;
  Darwin/x86_64) target=x86_64-apple-darwin ;;
  *) fail "no build for $os on $arch. On Windows use the Docker image or WSL; elsewhere build from source with cargo." ;;
esac

if [ -n "${NIISA_BASE_URL:-}" ]; then
  base=$NIISA_BASE_URL
elif [ -n "${NIISA_VERSION:-}" ]; then
  base="https://github.com/$REPO/releases/download/v$NIISA_VERSION"
else
  base="https://github.com/$REPO/releases/latest/download"
fi

if command -v sha256sum >/dev/null 2>&1; then
  sha() { sha256sum "$1" | cut -d' ' -f1; }
elif command -v shasum >/dev/null 2>&1; then
  sha() { shasum -a 256 "$1" | cut -d' ' -f1; }
else
  fail "found neither sha256sum nor shasum to check the download."
fi
command -v curl >/dev/null 2>&1 || fail "curl is needed."

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT INT TERM
file="niisa-$target.tar.gz"

echo "Downloading $file from $base"
curl -fsSL "$base/$file" -o "$tmp/$file" || fail "could not download $base/$file"
curl -fsSL "$base/SHA256SUMS" -o "$tmp/SHA256SUMS" || fail "could not download $base/SHA256SUMS"

want=$(awk -v f="$file" '$2 == f || $2 == "*"f {print $1}' "$tmp/SHA256SUMS")
[ -n "$want" ] || fail "SHA256SUMS has no line for $file."
got=$(sha "$tmp/$file")
[ "$want" = "$got" ] || fail "checksum mismatch for $file (expected $want, got $got). Nothing was installed."

tar -xzf "$tmp/$file" -C "$tmp"
[ -f "$tmp/niisa" ] || fail "the archive holds no niisa binary."
mkdir -p "$DEST"
# A new file moved into place, never written over the old one: a running server keeps its binary,
# and macOS does not kill the new one for a changed signature.
cp "$tmp/niisa" "$DEST/.niisa.new"
chmod 755 "$DEST/.niisa.new"
mv -f "$DEST/.niisa.new" "$DEST/niisa"

echo "Installed $("$DEST/niisa" --version | head -1) in $DEST/niisa"
case ":$PATH:" in
  *":$DEST:"*) ;;
  *) echo "Add $DEST to your PATH to run it as niisa (for example in ~/.zshrc or ~/.bashrc: export PATH=\"$DEST:\$PATH\")." ;;
esac
echo "Next: niisa --help. The guide for agents is AGENTS.md in https://github.com/$REPO"
