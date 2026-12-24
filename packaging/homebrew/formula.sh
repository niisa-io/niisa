#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Write the Homebrew formula for a release to stdout, from its SHA256SUMS:
#   sh packaging/homebrew/formula.sh VERSION SHA256SUMS [REPO] > niisa.rb
# The formula goes in the tap repository (REPO's owner/homebrew-niisa, Formula/niisa.rb), so
# `brew install niisa-io/niisa/niisa` installs the release binary. The release workflow writes it.
set -eu
version=$1
sums=$2
repo=${3:-niisa-io/niisa}
sum() {
  s=$(awk -v f="niisa-$1.tar.gz" '$2 == f || $2 == "*"f {print $1}' "$sums")
  [ -n "$s" ] || { echo "formula.sh: no checksum for niisa-$1.tar.gz in $sums" >&2; exit 1; }
  echo "$s"
}
mac=$(sum aarch64-apple-darwin)
mac_x86=$(sum x86_64-apple-darwin)
linux_x86=$(sum x86_64-unknown-linux-gnu)
linux_arm=$(sum aarch64-unknown-linux-gnu)
url="https://github.com/$repo/releases/download/v$version"
cat <<EOF
# Written by packaging/homebrew/formula.sh for niisa $version.
class Niisa < Formula
  desc "In-memory planning engine for AI agents, served over MCP"
  homepage "https://github.com/$repo"
  license "AGPL-3.0-only"
  version "$version"

  on_macos do
    on_arm do
      url "$url/niisa-aarch64-apple-darwin.tar.gz"
      sha256 "$mac"
    end
    on_intel do
      url "$url/niisa-x86_64-apple-darwin.tar.gz"
      sha256 "$mac_x86"
    end
  end

  on_linux do
    on_intel do
      url "$url/niisa-x86_64-unknown-linux-gnu.tar.gz"
      sha256 "$linux_x86"
    end
    on_arm do
      url "$url/niisa-aarch64-unknown-linux-gnu.tar.gz"
      sha256 "$linux_arm"
    end
  end

  def install
    bin.install "niisa"
    prefix.install "LICENSE", "NOTICE", "THIRD-PARTY-NOTICES.txt", "README.md"
  end

  test do
    assert_match "niisa $version", shell_output("#{bin}/niisa --version")
  end
end
EOF
