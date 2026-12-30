# Release builds

For maintainers: how a release of niisa is built. To install niisa, see the [README](../README.md#quick-start).

`.github/workflows/release.yml` (run from the Actions tab, or on a tag `v*`) builds Niisa for macOS on Apple silicon and Intel, and Linux on x86-64 and Arm, smoke-tests each over MCP, and puts the files on a draft release, which only people who can write to the repository see:

- `niisa-TARGET.tar.gz`: the binary with the README, LICENSE, NOTICE and THIRD-PARTY-NOTICES.txt. Linux builds need glibc 2.28 or later (manylinux_2_28).
- a wheel per platform for PyPI (`packaging/pypi`, maturin's bin bindings), so `uvx niisa` runs the binary without a compiler; it carries LICENSE, NOTICE and THIRD-PARTY-NOTICES.txt as its licence files, and the workflow checks they are there;
- `install.sh` (`packaging/install.sh`): downloads the archive for the machine from GitHub Releases, checks it against `SHA256SUMS`, and installs `niisa` in `~/.local/bin` (`NIISA_VERSION`, `NIISA_INSTALL_DIR`, `NIISA_REPO`, `NIISA_BASE_URL` change that);
- `SHA256SUMS`, and `niisa.rb`, the Homebrew formula for the tap (`packaging/homebrew/formula.sh`).

Nothing is published by it: a person checks the draft and publishes it, and a release already published is never changed. A run from the Actions tab names its draft `build-COMMIT`; delete it when done with. The macOS binary is not signed or notarised (not in 0.1): install it with `install.sh`, `uvx` or Homebrew, as macOS refuses a binary downloaded in a browser. The Docker image is `Dockerfile`, built and smoke-tested by the release workflow for amd64 and arm64.

## After publishing

Publishing the draft starts `.github/workflows/publish.yml`, which sends the release everywhere it is listed. It checks the release's wheels and `niisa.rb` against its `SHA256SUMS`, then:

1. PyPI: uploads the four wheels by [trusted publishing](https://docs.pypi.org/trusted-publishers/): PyPI accepts uploads from this workflow in niisa-io/niisa (environment `pypi`), so no token is stored anywhere.
2. Homebrew: commits the release's `niisa.rb` as `Formula/niisa.rb` in [niisa-io/homebrew-niisa](https://github.com/niisa-io/homebrew-niisa), with the secret `HOMEBREW_TAP_TOKEN`: a fine-grained token for that repository only, Contents read and write. Check with `brew update && brew upgrade niisa`, or `brew install niisa-io/niisa/niisa`.
3. MCP Registry: once PyPI serves the version, publishes `server.json` as `io.github.niisa-io/niisa` with GitHub's OIDC token ([listings.md](listings.md)). Directories that read the registry follow it.

Each step skips what is already there. If one fails, fix the cause and run the workflow again from the Actions tab (publish, Run workflow) with the release's tag.

Set up once, by a maintainer:

- on pypi.org, the `niisa` project's Publishing settings: a trusted publisher with owner `niisa-io`, repository `niisa`, workflow `publish.yml` and environment `pypi`;
- in niisa-io/niisa's Actions secrets: `HOMEBREW_TAP_TOKEN`, as above.
