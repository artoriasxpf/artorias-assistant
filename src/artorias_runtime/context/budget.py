"""Order context reductions independently of the provider's request limits."""
from dataclasses import dataclass
from enum import IntEnum
from typing import Callable


class ReductionPriority(IntEnum):
    REQUIRED = 0
    DEPENDENCY = 1
    SUMMARY = 2
    RECENT = 3
    PREVIEW = 4
    OPTIONAL_GUIDANCE = 5


@dataclass(frozen=True)
class Reduction:
    section: str
    priority: ReductionPriority
    apply: Callable
    refs: tuple[str, ...] = ()
    phase: int = 1


def budget_options(value, reductions):
    """Yield progressively smaller requests along with their actual reductions."""
    changes = []
    yield value, changes
    for item in sorted(reductions, key=lambda item: (-item.priority, item.phase)):
        if item.priority == ReductionPriority.REQUIRED:
            continue
        reduced = item.apply(value)
        if reduced == value:
            continue
        value = reduced
        changes = [*changes, {
            'section': item.section, 'reason': 'request_budget',
            'retained_refs': list(item.refs),
        }]
        yield value, changes


def fit_context(value, reductions, fits):
    for candidate, changes in budget_options(value, reductions):
        if fits(candidate):
            break
    return candidate, changes
