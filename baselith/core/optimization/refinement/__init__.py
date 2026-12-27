"""Contrastive refinement: improve an agent's configuration from run contrasts.

Edits are written through two lenses, each is run on the same task, what the
runs support is merged, the delivered result is chosen blind, and one
evidence-backed lesson is kept — with no reference answer anywhere in the loop.
"""

from baselith.core.optimization.refinement.engine import MAX_K, ContrastiveRefiner
from baselith.core.optimization.refinement.executors import agent_executor
from baselith.core.optimization.refinement.surface import ExtraCheck
from baselith.core.optimization.refinement.types import (
    Bundle,
    Confidence,
    EditVerdict,
    Execution,
    Executor,
    Lens,
    Lesson,
    Mode,
    Probe,
    RefinementReport,
    Stage,
    Surface,
    Verdict,
)

__all__ = [
    "MAX_K",
    "Bundle",
    "Confidence",
    "ContrastiveRefiner",
    "EditVerdict",
    "Execution",
    "Executor",
    "ExtraCheck",
    "Lens",
    "Lesson",
    "Mode",
    "Probe",
    "RefinementReport",
    "Stage",
    "Surface",
    "Verdict",
    "agent_executor",
]
