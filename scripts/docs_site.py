# SPDX-License-Identifier: AGPL-3.0-only
"""Build the reference site (www.niisa.io/docs/) from the repository's own Markdown.

The pages stay where they are (README.md, AGENTS.md, docs/, the agent guide in engine/src/guide/);
PAGES below picks the ones the site holds and where each goes. They are copied into OUT/docs with
their relative links rewritten: a link to another page on the site points at that page, and a link
to any other file in the repository points at it on GitHub. A link to a file that does not exist,
or that the public tree leaves out, stops the build. Then `mkdocs build --strict` makes OUT/site.

    pip install -r scripts/docs-requirements.txt
    python3 scripts/docs_site.py [--out DIR] [--serve]

Edit a page where it lives, never in OUT. To put a page on the site, add it to PAGES.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO_URL = "https://github.com/niisa-io/niisa"
SITE_URL = "https://www.niisa.io/docs/"  # published by the website repository, niisa-io/website

# (section, repository path, site path[, heading]). The order is the site's navigation; a page's
# title is its first heading. With a heading, the site holds the page only up to it; links into
# the rest go to GitHub.
PAGES = [
    ("Home", "README.md", "index.md"),
    ("Get started", "docs/integrations.md", "integrations.md"),
    ("Get started", "docs/running.md", "running.md"),
    ("Get started", "docs/ui.md", "ui.md"),
    ("Get started", "docs/control.md", "control.md"),
    ("Agent guide", "engine/src/guide/start.md", "guide/start.md"),
    ("Agent guide", "engine/src/guide/design.md", "guide/design.md"),
    ("Agent guide", "engine/src/guide/rules.md", "guide/rules.md"),
    ("Agent guide", "engine/src/guide/performance.md", "guide/performance.md"),
    ("Agent guide", "engine/src/guide/building.md", "guide/building.md"),
    ("Agent guide", "engine/src/guide/swarm.md", "guide/swarm.md"),
    ("Agent guide", "engine/src/guide/rights.md", "guide/rights.md"),
    ("Reference", "docs/README.md", "features.md"),
    ("Reference", "docs/tools.md", "tools.md"),
    ("Reference", "docs/rest-api.md", "rest-api.md"),
    ("Reference", "docs/model-format.md", "model-format.md"),
    ("Reference", "docs/sandboxes.md", "sandboxes.md"),
    ("Reference", "docs/loading.md", "loading.md"),
    ("Reference", "docs/allocations.md", "allocations.md"),
    ("Reference", "docs/logging.md", "logging.md"),
    ("Reference", "docs/swarms.md", "swarms.md"),
    ("Reference", "docs/limits.md", "limits.md"),
    ("Reference", "docs/reporting-issues.md", "reporting-issues.md"),
    ("Reference", "AGENTS.md", "agents.md", "## Part 2: Contributing to niisa"),
    ("Security", "SECURITY.md", "security.md"),
    ("Security", "docs/access.md", "access.md"),
    ("Security", "docs/security-review-network.md", "security-review-network.md"),
]

try:  # private repository only: the files the public tree leaves out
    sys.path.insert(0, str(ROOT / "scripts"))
    from public_scan import public_files
    PUBLIC = public_files()
except ImportError:
    PUBLIC = None  # the public tree itself: every file is public

CONFIG = """\
# Written by scripts/docs_site.py: edit PAGES there, not this file.
site_name: niisa
site_url: {site_url}
repo_url: {repo_url}
edit_uri: ""
docs_dir: docs
strict: true
theme:
  name: material
  features: [navigation.sections, navigation.top, search.highlight, content.code.copy]
  palette:
    - media: "(prefers-color-scheme: light)"
      scheme: default
      toggle: {{icon: material/weather-night, name: Dark}}
    - media: "(prefers-color-scheme: dark)"
      scheme: slate
      toggle: {{icon: material/weather-sunny, name: Light}}
markdown_extensions:
  - tables
  - admonition
  - attr_list
  - pymdownx.superfences
  - pymdownx.highlight
  - toc:
      permalink: true
      slugify: !!python/object/apply:pymdownx.slugs.slugify {{kwds: {{case: lower}}}}
validation:
  links: {{not_found: warn, anchors: warn, absolute_links: warn, unrecognized_links: warn}}
  nav: {{omitted_files: warn, not_found: warn}}
nav:
{nav}"""

# The site says only what is built (the user, Dec 14): no plans, and no stage, milestone or step
# references. A page holding one of these stops the build.
PLAN_WORDS = re.compile(
    r"\bplanned\b|\bcom(?:e|es|ing) later\b|\bfor now\b|\buntil then\b|\bnot yet\b|\bmilestone\b|\bstage plan\b"
    r"|\bstage [0-9]|\bstep [0-9]+[a-z]?\b|\b(?:Nov|Dec) [0-9]{1,2}\)|^#+ Coming\b|\broadmap\b|\(PR #",
    re.I | re.M)

LINK = re.compile(r"(\]\()([^)\s]+)(\))")
FENCED = re.compile(r"(^```.*?^```[^\n]*$|^~~~.*?^~~~[^\n]*$)", re.M | re.S)


def excluded(path: str) -> bool:
    return PUBLIC is not None and not any(f == path or f.startswith(path.rstrip("/") + "/") for f in PUBLIC)


def slug(heading: str) -> str:
    """A heading's anchor, as GitHub and the site's toc slugify make it."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def cut(text: str, heading: str | None) -> tuple[str, set[str]]:
    """The page up to heading (and the rule above it), and the anchors of what is left out."""
    if not heading:
        return text, set()
    at = text.index("\n" + heading + "\n") + 1
    rest = text[at:]
    kept = re.sub(r"\n-{3,}\s*$", "\n", text[:at].rstrip() + "\n")
    return kept, {slug(h) for h in re.findall(r"^#+ (.+)$", rest, re.M)}


LEFT_OUT: dict[str, set[str]] = {}  # repository path -> anchors the site leaves out


def rewrite_link(target: str, src: str, site: str, where: dict[str, str], errors: list[str]) -> str:
    if re.match(r"[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("#"):
        return target  # a URL, mailto or an anchor on the same page
    path, _, anchor = target.partition("#")
    anchor = "#" + anchor if anchor else ""
    repo_path = os.path.normpath(os.path.join(os.path.dirname(src), path))
    if repo_path in where and anchor[1:] not in LEFT_OUT.get(repo_path, ()):
        rel = os.path.relpath(where[repo_path], os.path.dirname(site) or ".")
        return rel + anchor
    full = ROOT / repo_path
    if repo_path.startswith("..") or not full.exists() or excluded(repo_path):
        errors.append(f"{src}: link to {target}: not in the public tree")
        return target
    kind = "tree" if full.is_dir() else "blob"
    return f"{REPO_URL}/{kind}/main/{repo_path}{anchor}"


def rewrite(text: str, src: str, site: str, where: dict[str, str], errors: list[str]) -> str:
    """Rewrite links outside fenced code blocks and inline code."""
    out = []
    pieces = FENCED.split(text)
    for n, piece in enumerate(pieces):
        if n % 2:  # a fenced block
            out.append(piece)
            continue
        spans = re.split(r"(`+[^`]*?`+)", piece)
        out.append("".join(
            s if k % 2 else LINK.sub(lambda m: m[1] + rewrite_link(m[2], src, site, where, errors) + m[3], s)
            for k, s in enumerate(spans)))
    return "".join(out)


def build(out: Path) -> int:
    where = {src: site for _, src, site, *_ in PAGES}
    texts = {}
    for _, src, _, *until in PAGES:
        texts[src], LEFT_OUT[src] = cut((ROOT / src).read_text(), until[0] if until else None)
    if out.exists():
        shutil.rmtree(out)
    errors: list[str] = []
    for _, src, site, *_ in PAGES:
        if excluded(src):
            errors.append(f"{src}: on the site but left out of the public tree")
            continue
        dest = out / "docs" / site
        dest.parent.mkdir(parents=True, exist_ok=True)
        text = rewrite(texts[src], src, site, where, errors)
        for m in PLAN_WORDS.finditer(re.sub(r"\]\(https?://[^)]*\)", "]()", text)):
            line = text.count("\n", 0, m.start()) + 1
            errors.append(f"{src}: line {line}: '{m.group(0)}': the site says only what is built")
        dest.write_text(text)
    nav, section = [], None
    for sec, _, site, *_ in PAGES:
        if sec == "Home":
            nav.append(f"  - Home: {site}")
            continue
        if sec != section:
            nav.append(f"  - {sec}:")
            section = sec
        nav.append(f"      - {site}")
    (out / "mkdocs.yml").write_text(CONFIG.format(site_url=SITE_URL, repo_url=REPO_URL, nav="\n".join(nav) + "\n"))
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "docs-site"), help="where to write the site (default docs-site/)")
    ap.add_argument("--serve", action="store_true", help="serve it on 127.0.0.1:8000 instead of building it")
    args = ap.parse_args()
    out = Path(args.out).resolve()
    if build(out):
        return 1
    cmd = ["mkdocs", "serve"] if args.serve else ["mkdocs", "build", "--site-dir", "site"]
    return subprocess.run([sys.executable, "-m", *cmd], cwd=out).returncode


if __name__ == "__main__":
    sys.exit(main())
