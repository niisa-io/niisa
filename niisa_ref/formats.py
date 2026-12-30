# SPDX-License-Identifier: AGPL-3.0-only
"""Display formats (docs/display-formats.md): the format language, checked when a format is saved.

A format is one part, or a positive part and a negative part after `;`. A part holds one number,
`0` or `#,##0`, with places after it (`.00`), and may hold `%` once, text in double quotes, `$`,
spaces, brackets and signs. Anything else is refused, so a format never fails at display.
"""

from __future__ import annotations

from decimal import Decimal
from typing import List, Optional, Tuple

FORMAT_OPTIONS = ["0", "#,##0", "0.00", "#,##0.00", "0.0%", "$#,##0", '#,##0 "FTE"', "#,##0;(#,##0)"]
FORMAT_SUGGESTION = ("Write a format from these parts: places (0, 0.00), a thousands separator (#,##0), percent (%), text in double "
                     'quotes or a single $, and a negative part after ;. "" clears it.')
MAX_FORMAT = 64
MAX_PLACES = 10
LITERALS = "$ ()-+"


def format_problem(text: str) -> Optional[str]:
    """What is wrong with a format, as a sentence, or None when niisa can show it."""
    if not text:
        return "A format cannot be empty."
    if len(text) > MAX_FORMAT:
        return f"Format '{text[:20]}...' is {len(text)} characters long; a format is at most {MAX_FORMAT}."
    parts, start, quoted = [], 0, False
    for i, ch in enumerate(text):
        if ch == '"':
            quoted = not quoted
        elif ch == ";" and not quoted:
            parts.append(text[start:i])
            start = i + 1
    if quoted:
        return f"Format '{text}' has a quote that is not closed."
    parts.append(text[start:])
    if len(parts) > 2:
        return f"Format '{text}' has more than two parts: a positive part and, after ;, a negative part."
    for part in parts:
        problem = _part_problem(text, part)
        if problem:
            return problem
    return None


def _part_problem(text: str, part: str) -> Optional[str]:
    if not part.strip():
        return f"Format '{text}' has an empty part."
    numbers = percents = 0
    i = 0
    while i < len(part):
        ch = part[i]
        if ch == '"':
            i = part.index('"', i + 1) + 1
            continue
        if ch in "#0":
            if part.startswith("#,##0", i):
                i += 5
            elif ch == "0":
                i += 1
            else:
                return f"Format '{text}' has a number niisa cannot show: write 0 or #,##0, then places such as .00."
            if i < len(part) and part[i] == ".":
                places = 0
                i += 1
                while i < len(part) and part[i] == "0":
                    places += 1
                    i += 1
                if places == 0:
                    return f"Format '{text}' has a '.' with no 0 after it: write the places as .0, .00 and so on."
                if places > MAX_PLACES:
                    return f"Format '{text}' has {places} places; a format shows at most {MAX_PLACES}."
            if i < len(part) and part[i] in "#0.,":
                return f"Format '{text}' has a number niisa cannot show: write 0 or #,##0, then places such as .00."
            numbers += 1
            continue
        if ch == "%":
            percents += 1
        elif ch not in LITERALS:
            return f"Format '{text}' has '{ch}', which a format cannot hold outside double quotes."
        i += 1
    if numbers == 0:
        return f"Format '{text}' has a part with no number: write 0 or #,##0 in it."
    if numbers > 1:
        return f"Format '{text}' has more than one number in a part."
    if percents > 1:
        return f"Format '{text}' has more than one % in a part."
    return None


# ----- display (build step 2) -----------------------------------------------------------------

# Each locale's thousands separator, decimal separator and date form (docs/display-formats.md,
# Locale). French groups with a narrow no-break space (U+202F), as the CLDR does.
LOCALES = {
    "en-AU": (",", ".", "{d}/{m}/{y}"),
    "en-US": (",", ".", "{m}/{d}/{y}"),
    "en-GB": (",", ".", "{d}/{m}/{y}"),
    "de-DE": (".", ",", "{d}.{m}.{y}"),
    "fr-FR": ("\u202f", ",", "{d}/{m}/{y}"),
    "de-CH": ("'", ".", "{d}.{m}.{y}"),
}
DEFAULT_LOCALE = "en-US"
FLOAT_PLACES = 6  # a float with no format shows up to 6 places, trailing zeros dropped


def _digits(value) -> Tuple[bool, str, int]:
    """A number as (negative, digits, exponent): value = digits * 10**exponent, exactly. A float
    is taken at its shortest round-trip form, as repr writes it."""
    d = value if isinstance(value, Decimal) else Decimal(repr(float(value)))
    sign, digits, exp = d.as_tuple()
    return bool(sign), "".join(map(str, digits)) or "0", int(exp)


def _rounded(digits: str, exp: int, places: int) -> str:
    """digits * 10**exp rounded half away from zero to `places`, as the digits of a whole number
    of 10**-places (no sign)."""
    shift = exp + places
    if shift >= 0:
        return (digits + "0" * shift).lstrip("0") or "0"
    keep, cut = digits[:len(digits) + shift], digits[len(digits) + shift:]
    if len(digits) + shift < 0:
        return "0"
    whole = int(keep or "0") + (1 if cut and cut[0] >= "5" else 0)
    return str(whole)


def _number_text(whole: str, places: int, group: bool, sep: str, point: str) -> str:
    """A rounded whole number of 10**-places, written with `places` places and grouped by three."""
    whole = whole.rjust(places + 1, "0")
    head, tail = whole[:len(whole) - places], whole[len(whole) - places:]
    if group:
        head = sep.join(reversed([head[max(0, i - 3):i] for i in range(len(head), 0, -3)]))
    return head + (point + tail if places else "")


def _split(fmt: str) -> List[str]:
    """A format's parts, split at the ; outside quotes."""
    parts, cur, quoted = [], "", False
    for ch in fmt:
        if ch == '"':
            quoted = not quoted
        if ch == ";" and not quoted:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    return parts + [cur]


def _part_number(part: str) -> Tuple[bool, int, bool]:
    """A part's number: (grouped, places, percent)."""
    group, places, percent, i, seen = False, 0, False, 0, False
    while i < len(part):
        ch = part[i]
        if ch == '"':
            i = part.index('"', i + 1) + 1
            continue
        if ch == "%":
            percent = True
        elif not seen and (part.startswith("#,##0", i) or ch == "0"):
            group, seen = part.startswith("#,##0", i), True
            i += 5 if group else 1
            if i + 1 < len(part) and part[i] == "." and part[i + 1] == "0":
                i += 1
                while i < len(part) and part[i] == "0":
                    places, i = places + 1, i + 1
            continue
        i += 1
    return group, places, percent


def _render_part(part: str, whole: str, places: int, group: bool, sep: str, point: str) -> str:
    """A part with its number written out: quoted text without its quotes, everything else as written."""
    out, i, done = [], 0, False
    while i < len(part):
        ch = part[i]
        if ch == '"':
            j = part.index('"', i + 1)
            out.append(part[i + 1:j])
            i = j + 1
            continue
        if not done and (part.startswith("#,##0", i) or ch == "0"):
            n = 5 if part.startswith("#,##0", i) else 1
            i += n
            if i < len(part) and part[i] == "." and i + 1 < len(part) and part[i + 1] == "0":
                i += 1
                while i < len(part) and part[i] == "0":
                    i += 1
            out.append(_number_text(whole, places, group, sep, point))
            done = True
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def display(value, fmt: Optional[str], scale: Optional[int], locale: str = DEFAULT_LOCALE) -> str:
    """A number as a format shows it in a locale. fmt None: the default, a thousands separator and
    the type's places (`scale`, None for float: up to 6 places, trailing zeros dropped). Rounding is
    half away from zero. With a negative part, a negative number shows through it without its sign;
    with one part, with a leading -. A number that rounds to zero shows as zero, unsigned."""
    sep, point, _ = LOCALES[locale]
    negative, digits, exp = _digits(value)
    if fmt is None:
        places = FLOAT_PLACES if scale is None else scale
        whole = _rounded(digits, exp, places)
        text = _number_text(whole, places, True, sep, point)
        if scale is None and places:
            text = text.rstrip("0").rstrip(point) if point in text else text
        return ("-" + text) if negative and whole.strip("0") else text
    parts = _split(fmt)
    use = parts[1] if negative and len(parts) == 2 else parts[0]
    group, places, percent = _part_number(use)
    whole = _rounded(digits, exp + (2 if percent else 0), places)
    if negative and not whole.strip("0"):
        use, negative = parts[0], False
        group, places, percent = _part_number(use)
        whole = _rounded(digits, exp + (2 if percent else 0), places)
    text = _render_part(use, whole, places, group, sep, point)
    return "-" + text if negative and len(parts) == 1 else text


def display_date(iso: str, locale: str = DEFAULT_LOCALE) -> str:
    """An ISO date (YYYY-MM-DD) in a locale's form; anything else as it is."""
    if len(iso) != 10 or iso[4] != "-" or iso[7] != "-" or not (iso[:4] + iso[5:7] + iso[8:]).isdigit():
        return iso
    return LOCALES[locale][2].format(y=iso[:4], m=iso[5:7], d=iso[8:])
