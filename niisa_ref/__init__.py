# SPDX-License-Identifier: AGPL-3.0-only
"""Reference foundation for the agent-native MOLAP engine.

Model definitions, the rule language, a naive reference evaluator and a synthetic data generator.
See docs/reference-foundation.md.
"""

from .data import load_cube_data, load_evaluator, load_model_dir
from .errors import DataError, ModelError, NiisaError, RuleError
from .evaluator import Evaluator
from .model import Cube, Dimension, Model, NumericType

__all__ = [
    "Cube", "DataError", "Dimension", "Evaluator", "Model", "ModelError", "NiisaError", "NumericType",
    "RuleError", "load_cube_data", "load_evaluator", "load_model_dir",
]
