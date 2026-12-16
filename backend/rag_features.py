"""Explicit feature states; experiment processes override every compared flag."""
import os

DEFAULT_PARAGRAPH_OPTIONS = True
DEFAULT_DYNAMIC_BUDGET = True
# Qualified together under the committed decision-v2 paired criterion.
DEFAULT_CONFIDENCE_V2 = True
DEFAULT_TEMPORAL_GUARD = True
# Human authorization: docs/field-applicability-rollout-v2.md.
# Historical request checkpoints retain Settings.field_binding_enabled=False.
DEFAULT_FIELD_BINDING = True


def boolean(name, default):
    value = os.getenv(name, str(default)).strip().lower()
    if value not in {'true', 'false', '1', '0'}:
        raise ValueError(name + ' 须为 true 或 false')
    return value in {'true', '1'}


def paragraph_options():
    return boolean('KB_EVIDENCE_PARAGRAPH_OPTIONS', DEFAULT_PARAGRAPH_OPTIONS)


def dynamic_budget():
    return boolean('KB_EVIDENCE_DYNAMIC_BUDGET', DEFAULT_DYNAMIC_BUDGET)


def evidence_flags():
    return dict(KB_EVIDENCE_PARAGRAPH_OPTIONS=paragraph_options(), KB_EVIDENCE_DYNAMIC_BUDGET=dynamic_budget())
