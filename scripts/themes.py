# SPDX-License-Identifier: AGPL-3.0-only
"""Colour themes for Niisa Explorer and Niisa Control (the user, Dec 23: six themes in 0.1).

Each page holds one generated block of theme variables:

- a shared set (`:root`): the colours that are the same in every light theme (white cards, the
  blue of rule cells, the reds and ambers of errors and warnings, ...);
- green, today's look and the source, then blue, purple, orange and monochrome, which this script
  writes from the green values. A colour in the green family (hue 70 to 175) moves to the theme's
  hue, keeping its offset from the base green, with its saturation scaled for the quiet themes;
  greys tinted green keep their faint tint (none in monochrome). Its lightness is then set so its
  relative luminance is the green colour's, so every light theme reads as well as green;
- dark (the user: green accents): written by hand below, since dark flips lightness rather than
  keeping it. It must give a value for every variable of the shared and green sets.

Reds, ambers and blues are not theme colours in the light themes: errors and warnings look the
same in each of them, and keep their red and amber in dark.

    python3 scripts/themes.py           write the blocks (after changing a green or dark value)
    python3 scripts/themes.py --check   exit 1 if a block is out of date or a colour is hard-coded
    python3 scripts/themes.py --convert turn colours hard-coded outside the blocks into variables
"""

from __future__ import annotations

import colorsys
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "engine" / "src"

# The light themes: name: (hue in degrees, saturation scale for strong colours); green is the source.
LIGHT = {
    "green": (142, 1.0),
    "blue": (221, 1.0),
    "purple": (268, 0.9),
    "orange": (24, 1.0),
    "monochrome": (0, 0.0),
}
THEMES = [*LIGHT, "dark"]
BASE_HUE = 142  # the Explorer's accent, #16a34a
BEGIN, END = "/* themes: begin (written by scripts/themes.py from the green values) */", "/* themes: end */"
COLOUR = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b|rgba?\([^)]*\)")

# Dark, by hand: near-black greens for the ground, light green-greys for text, the leaf green for
# accents. Keys are the variables of the page's shared and green sets (more may be added).
DARK = {
    "ui.css": {
        # the header and other bars
        "--bar": "#0b120e", "--bar-2": "#16241c", "--bar-line": "#2f6b47", "--bar-line-2": "#2a4a37", "--on-bar": "#e6f4ea",
        "--on-bar-soft": "#9fd4b2", "--on-bar-pale": "#c7ead3", "--on-bar-strong": "#ffffff", "--logo": "#4ade80",
        # surfaces, text and lines
        "--card": "#151d18", "--ink": "#e3ece6", "--muted": "#9db0a4", "--line": "#2a3830", "--soft": "#1c2821",
        "--ground": "#0f1612", "--deep": "#86efac", "--mid": "#6fd697", "--accent": "#22c55e", "--on-accent": "#06140b",
        "--pale": "#173a26", "--edge": "#2f6b47",
        # rule cells, warnings and errors: their blue, amber and red, for a dark ground
        "--rule": "#14253a", "--warn": "#3a2f0b", "--error": "#f87171",
        # the rest of the green family
        "--g-eef4f0": "#24322a", "--g-f6fbf7": "#18221c", "--g-e8f4ec": "#1d2d23", "--g-14241b-2": "rgba(0, 0, 0, .55)",
        "--g-f0fdf4": "#14261b", "--g-4ade80": "#4ade80", "--g-2f8a5c": "#3f9e6c", "--g-bbf7d0": "#1f4d32",
        "--g-cfe3d6": "#33453a", "--g-a3b8aa": "#5d7466", "--g-22c55e": "#22c55e", "--g-f0f7f2": "#1a2620",
        "--g-15803d": "#4ade80", "--g-166534": "#6fd697", "--g-fbfdfb": "#161f1a", "--g-14532d-28": "rgba(0, 0, 0, .5)",
        "--g-14241b-35": "rgba(0, 0, 0, .6)", "--g-14532d-2": "rgba(0, 0, 0, .45)", "--g-14532d-25": "rgba(0, 0, 0, .5)",
        "--g-14532d-18": "rgba(0, 0, 0, .4)", "--g-a7d7b8": "#2f6b47", "--g-fbfefc": "#161f1a", "--g-f3faf5": "#1a2620",
        "--g-b9d9c4": "#2f5a40", "--g-9aa8a0": "#7d8f84", "--g-f1f8f3": "#1a2620", "--g-14532d-3": "rgba(0, 0, 0, .55)",
        "--g-a7c4b2": "#4a6656", "--g-f7fdf9": "#17201b", "--g-6b7c72": "#9aaba0", "--on-bar-warn": "#fde68a",
        # warnings (amber), errors (red), links to other models (blue), code colours, the rest
        "--x-713f12": "#fde68a", "--x-fde68a": "#6b5414", "--x-fef3c7": "#3a2f0b", "--x-92400e": "#fcd34d",
        "--x-a16207": "#facc15", "--x-ca8a04": "#facc15", "--x-fef08a": "#5c4d0a", "--x-f59e0b": "#f59e0b",
        "--x-fecaca": "#7f1d1d", "--x-fef2f2": "#2a1414", "--x-fca5a5": "#7f1d1d", "--x-dc2626": "#ef4444",
        "--x-e0f2fe": "#0c2a3d", "--x-075985": "#7dd3fc", "--x-bae6fd": "#155e75", "--x-38bdf8": "#38bdf8", "--x-60a5fa": "#60a5fa",
        "--x-7c2d12": "#fdba74", "--x-9a3412": "#fb923c", "--x-6b21a8": "#d8b4fe",
        "--x-94a3b8": "#64748b", "--x-cbd5e1": "#475569", "--x-ffffff": "#e3ece6",
        "--x-000000-25": "rgba(0, 0, 0, .6)", "--x-000000-12": "rgba(0, 0, 0, .5)", "--x-000000-2": "rgba(0, 0, 0, .5)",
    },
    "control.html": {
        "--ink": "#e6efe9", "--muted": "#9db3a5", "--line": "#2c3a31", "--soft": "#1c2721", "--ground": "#121915",
        "--card": "#18211c", "--brand": "#4ade80", "--on-brand": "#06140b", "--red": "#ff8a80", "--amber": "#f0b35a",
    },
}


def parse(c: str) -> tuple[tuple[float, float, float], str | None]:
    """A colour as RGB in 0..1, and its alpha text (None when opaque)."""
    if c.startswith("#"):
        h = c[1:]
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)), None
    p = [x.strip() for x in c[c.index("(") + 1:-1].split(",")]
    return tuple(float(x) / 255 for x in p[:3]), (p[3] if len(p) > 3 else None)


def fmt(rgb: tuple[float, float, float], alpha: str | None) -> str:
    v = [round(max(0.0, min(1.0, x)) * 255) for x in rgb]
    return f"rgba({v[0]}, {v[1]}, {v[2]}, {alpha})" if alpha is not None else "#" + "".join(f"{x:02x}" for x in v)


def themed(rgb) -> bool:
    """A colour in the green family: one the light themes change."""
    h, l, s = colorsys.rgb_to_hls(*rgb)
    return s >= 0.02 and 70 <= h * 360 <= 175


def luminance(rgb) -> float:
    lin = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a, b) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def convert(rgb, theme: str):
    """The green colour rgb in a light theme."""
    if theme == "green" or not themed(rgb):
        return rgb
    hue, scale = LIGHT[theme]
    h, l, s = colorsys.rgb_to_hls(*rgb)
    nh = ((hue + (h * 360 - BASE_HUE)) % 360) / 360
    ns = s * scale if s > 0.15 else (0.0 if scale == 0 else s)
    target = luminance(rgb)
    lo, hi = 0.0, 1.0  # the lightness whose luminance is the green colour's
    for _ in range(40):
        mid = (lo + hi) / 2
        if luminance(colorsys.hls_to_rgb(nh, mid, ns)) < target:
            lo = mid
        else:
            hi = mid
    return colorsys.hls_to_rgb(nh, (lo + hi) / 2, ns)


def var_name(c: str, prefix: str) -> str:
    rgb, alpha = parse(c)
    base = prefix + fmt(rgb, None)[1:]
    return base if alpha is None else f"{base}-{alpha.lstrip('.').replace('.', '')}"


# ----- the pages --------------------------------------------------------------------------------
# Each page: whether every colour in it must be a variable (the Explorer's stylesheet), or only
# the green family's (Control, whose reds and ambers are its own, with its dark-mode set).

PAGES = {"ui.css": {"all": True}, "control.html": {"all": False}}
GREEN_SEL = ':root, [data-theme="green"]'
DARK_MEDIA = "@media (prefers-color-scheme: dark)"


def block_span(text: str, name: str) -> tuple[int, int]:
    a, b = text.find(BEGIN), text.find(END)
    if a < 0 or b < a:
        raise SystemExit(f"{name}: no themes block ({BEGIN!r} ... {END!r})")
    return a, b + len(END)


def values_of(body: str) -> dict[str, str]:
    return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", body))


def read_block(block: str) -> tuple[dict, dict, dict | None]:
    """The shared set, the green set and the green dark-mode set (or None) of a block."""
    light = block.split(DARK_MEDIA)[0]
    m = re.search(r"^:root \{([^}]*)\}", light, re.M)
    shared = values_of(m.group(1)) if m else {}
    g = re.search(re.escape(GREEN_SEL) + r" \{([^}]*)\}", light)
    if not g:
        raise SystemExit("the themes block has no green set")
    media = None
    if DARK_MEDIA in block:
        gd = re.search(re.escape(GREEN_SEL) + r" \{([^}]*)\}", block.split(DARK_MEDIA)[1])
        media = values_of(gd.group(1)) if gd else None
    return shared, values_of(g.group(1)), media


def render_set(selector: str, values: dict[str, str], indent: str = "") -> str:
    return f"{indent}{selector} {{ " + "; ".join(f"{k}: {v}" for k, v in values.items()) + "; }"


def light_values(green: dict[str, str], theme: str) -> dict[str, str]:
    out = {}
    for k, v in green.items():
        rgb, alpha = parse(v.strip())
        out[k] = fmt(convert(rgb, theme), alpha)
    return out


def render_block(name: str, shared: dict, green: dict, media: dict | None) -> str:
    lines = [BEGIN]
    if shared:
        lines.append(render_set(":root", shared))
    for t in LIGHT:
        lines.append(render_set(GREEN_SEL if t == "green" else f'[data-theme="{t}"]', green if t == "green" else light_values(green, t)))
    if media is not None:
        lines.append(DARK_MEDIA + " {")
        for t in LIGHT:
            lines.append(render_set(GREEN_SEL if t == "green" else f'[data-theme="{t}"]', media if t == "green" else light_values(media, t), "  "))
        lines.append("}")
    dark = DARK[name]
    missing = [k for k in [*shared, *green] if k not in dark]
    if missing:
        raise SystemExit(f"{name}: the dark theme has no value for {', '.join(missing)} (scripts/themes.py, DARK)")
    # Last, so it wins over the computer's dark-mode sets above.
    lines.append(render_set('[data-theme="dark"]', dark))
    lines.append(':root[data-theme="dark"] { color-scheme: dark; }')
    # Orange sits near the amber of warnings: errors carry a sign there as well as their colour.
    lines.append('[data-theme="orange"] .error::before, [data-theme="orange"] .err::before { content: "\\26A0\\FE0E  "; }')
    lines.append(END)
    return "\n".join(lines)


def regenerate(text: str, name: str) -> str:
    a, b = block_span(text, name)
    shared, green, media = read_block(text[a:b])
    return text[:a] + render_block(name, shared, green, media) + text[b:]


def convert_page(text: str, name: str) -> str:
    """Colours hard-coded outside the block become variables: green-family ones in the green set,
    the others (on a page where every colour must be a variable) in the shared set."""
    a, b = block_span(text, name)
    shared, green, media = read_block(text[a:b])
    every = PAGES[name]["all"]
    by_value = {v.strip().lower(): k for k, v in [*shared.items(), *green.items()]}

    def sub(m):
        c = m.group(0)
        rgb, alpha = parse(c)
        is_theme = themed(rgb)
        if not is_theme and not every:
            return c
        key = fmt(rgb, alpha).lower()
        if key not in by_value:
            n = var_name(c, "--g-" if is_theme else "--x-")
            (green if is_theme else shared)[n] = fmt(rgb, alpha)
            if is_theme and media is not None:
                media[n] = fmt(rgb, alpha)
            by_value[key] = n
        return f"var({by_value[key]})"

    head, tail = COLOUR.sub(sub, text[:a]), COLOUR.sub(sub, text[b:])
    return head + render_block(name, shared, green, media) + tail


def leftovers(text: str, name: str, every: bool = False) -> list[str]:
    """Colours hard-coded outside the block that should be variables."""
    a, b = block_span(text, name) if BEGIN in text else (len(text), len(text))
    found = []
    for part in (text[:a], text[b:]):
        for line in part.splitlines():
            found += [f"{name}: {m.group(0)} in: {line.strip()[:90]}" for m in COLOUR.finditer(line) if every or themed(parse(m.group(0))[0])]
    return found


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    stale = []
    for name, opts in PAGES.items():
        p = SRC / name
        text = p.read_text()
        new = convert_page(text, name) if mode == "--convert" else regenerate(text, name)
        if mode == "--check":
            if new != text:
                stale.append(f"{name}: its themes block is out of date")
            stale += leftovers(text, name, opts["all"])
        elif new != text:
            p.write_text(new)
            print(f"wrote {name}")
    # The Explorer's script and page use the stylesheet's variables for theme colours (its
    # charts' blue, amber and red lines read on light and dark alike).
    for name in ("ui.js", "ui.html"):
        stale += leftovers((SRC / name).read_text(), name)
    if stale:
        print("\n".join(["out of date or hard-coded colours (run python3 scripts/themes.py):", *stale]))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
