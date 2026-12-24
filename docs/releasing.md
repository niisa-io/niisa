# Release builds

For maintainers: how a release of niisa is built. To install niisa, see the [README](../README.md#quick-start).

`.github/workflows/release.yml` (run from the Actions tab, or on a tag `v*`) builds Niisa for macOS on Apple silicon and Intel, and Linux on x86-64 and Arm, smoke-tests each over MCP, and puts the files on a draft release, which only people who can write to the repository see:

- `niisa-TARGET.tar.gz`: the binary with the README, LICENSE, NOTICE and THIRD-PARTY-NOTICES.txt. Linux builds need glibc 2.28 or later (manylinux_2_28).
- a wheel per platform for PyPI (`packaging/pypi`, maturin's bin bindings), so `uvx niisa` runs the binary without a compiler; it carries LICENSE, NOTICE and THIRD-PARTY-NOTICES.txt as its licence files, and the workflow checks they are there;
- `install.sh` (`packaging/install.sh`): downloads the archive for the machine from GitHub Releases, checks it against `SHA256SUMS`, and installs `niisa` in `~/.local/bin` (`NIISA_VERSION`, `NIISA_INSTALL_DIR`, `NIISA_REPO`, `NIISA_BASE_URL` change that);
- `SHA256SUMS`, and `niisa.rb`, the Homebrew formula for the tap (`packaging/homebrew/formula.sh`).

Nothing is published by it: a person checks the draft and publishes it, and a release already published is never changed. A run from the Actions tab names its draft `build-COMMIT`; delete it when done with. The macOS binary is not signed or notarised (not in 0.1): install it with `install.sh`, `uvx` or Homebrew, as macOS refuses a binary downloaded in a browser. The Docker image is `Dockerfile`, built and smoke-tested by the release workflow for amd64 and arm64.
