# SPDX-License-Identifier: AGPL-3.0-only
"""Errors written for models: what was wrong, the valid options, and a suggested fix."""

from __future__ import annotations

import difflib
from typing import Iterable, List, Optional


class NiisaError(Exception):
    """Base error. Every error carries a problem, valid options and a suggestion."""

    def __init__(
        self,
        problem: str,
        valid_options: Optional[Iterable[str]] = None,
        suggestion: Optional[str] = None,
    ) -> None:
        self.problem = problem
        self.valid_options: List[str] = list(valid_options or [])
        self.suggestion = suggestion
        super().__init__(self.render())

    def render(self) -> str:
        parts = [self.problem]
        if self.valid_options:
            shown = self.valid_options[:10]
            more = len(self.valid_options) - len(shown)
            text = ", ".join(shown) + (f" (and {more} more)" if more > 0 else "")
            parts.append(f"Valid options: {text}.")
        if self.suggestion:
            parts.append(f"Suggestion: {self.suggestion}")
        return " ".join(parts)

    def to_dict(self) -> dict:
        return {
            "error": type(self).__name__,
            "problem": self.problem,
            "valid_options": self.valid_options,
            "suggestion": self.suggestion,
        }


class ModelError(NiisaError):
    """Problem in a model definition (dimensions, hierarchies, cubes, types)."""


class RuleError(NiisaError):
    """Problem in a rule, found when the rule is defined or evaluated."""


class StructureError(NiisaError):
    """A structure change (8a) that is not allowed yet, or not in a sandbox."""


class DataError(NiisaError):
    """Problem in input data being loaded into a cube."""


def closest(name: str, candidates: Iterable[str], n: int = 5) -> List[str]:
    """Closest matching names, case-insensitive, for 'did you mean' suggestions."""
    candidates = list(candidates)
    lowered = {c.lower(): c for c in candidates}
    matches = difflib.get_close_matches(name.lower(), list(lowered), n=n, cutoff=0.5)
    return [lowered[m] for m in matches]
