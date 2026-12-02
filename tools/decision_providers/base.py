"""Common contract every decision-model provider adapter implements.

See tools/decision_providers/__init__.py's module docstring for the design
rules this file enforces (reject rather than guess; never fabricate
confidence; join answers by name, not position).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


class DecisionProviderError(Exception):
    """Raised for a structurally invalid request or a provider-level
    failure that the caller must treat as "unresolved", never as a
    default answer. Callers should catch this (and any other exception
    from `decide()`) and fall back to their own safe default -- the same
    convention tools/merger_tools.py's existing `_llm_check_specs` already
    uses (returns `[]` -- i.e. "nothing satisfied" -- on any failure)."""


@dataclass(frozen=True)
class DecisionQuestion:
    """One typed question to ask against shared input/state.

    `name` must be unique within a single `decide()` call -- it's the join
    key used to match each `DecisionAnswer` back to the question that
    produced it (never positional-index matching; see DecisionAnswer).

    `choices` is a list of `(value, description)` pairs. `question_type`
    is one of "choice" (an unordered category -- what this pipeline uses
    for every applicability/exception/specification/match decision, per
    the source plan's explicit "use choice questions for these
    categories, not score questions" instruction), "predicate" (a
    genuinely binary yes/no check), or "score" (an ordered rubric level --
    not used by this pipeline yet).
    """

    name: str
    instructions: str
    question_type: str = "choice"
    choices: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise DecisionProviderError("DecisionQuestion.name must be non-empty")
        if self.question_type not in ("choice", "predicate", "score"):
            raise DecisionProviderError(
                f"DecisionQuestion.question_type must be one of "
                f"'choice'/'predicate'/'score', got {self.question_type!r}"
            )
        if self.question_type == "choice" and len(self.choices) < 2:
            raise DecisionProviderError(
                f"DecisionQuestion {self.name!r}: a 'choice' question needs "
                f"at least 2 choices, got {len(self.choices)}"
            )


@dataclass(frozen=True)
class DecisionAnswer:
    """One normalized answer, always joined back to its question by name.

    `confidence`/`probability` are `None` whenever the provider's raw
    response didn't actually carry one for this answer -- a caller that
    needs a confidence value for threshold logic must treat `None` as
    "unknown", exactly like a missing fact in the source plan's fact
    model, NOT as 0.0 or 1.0.

    `error` is set (and `selected_choice` left `None`) when this specific
    answer could not be trusted: unknown/duplicate name on the provider
    side, an invalid/off-list choice value, a malformed or out-of-[0,1]
    probability, or a provider-reported per-question failure. A caller
    MUST treat an answer with `error` set as "insufficient_information",
    never as any specific choice value.
    """

    name: str
    selected_choice: str | None
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float | None = None
    error: str | None = None
    provider: str = ""
    model: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None and self.selected_choice is not None


def validate_answers(
    questions: list[DecisionQuestion],
    raw_answers: list[dict[str, Any]],
    provider_name: str,
    model: str,
) -> list[DecisionAnswer]:
    """Normalize a provider's raw per-question answer dicts into
    `DecisionAnswer`s, joined to `questions` BY NAME (never by list
    position -- a provider is free to return answers in any order, or to
    omit one on a partial failure).

    Every question in `questions` gets exactly one DecisionAnswer back,
    even if the provider's raw response never mentioned it (that becomes
    an `error`-carrying answer, not a silently-dropped one) -- so a caller
    iterating `questions` can always 1:1-zip them with the returned list
    index-for-index afterward, with reject-not-guess already applied.
    """
    by_name: dict[str, dict[str, Any]] = {}
    for raw in raw_answers:
        name = raw.get("name")
        if not isinstance(name, str) or not name:
            continue
        if name in by_name:
            # Duplicate question name in the provider's own response --
            # cannot trust which one is authoritative. Mark BOTH as
            # errored below by never installing either into by_name.
            by_name[name] = {"__duplicate__": True}
            continue
        by_name[name] = raw

    out: list[DecisionAnswer] = []
    for q in questions:
        raw = by_name.get(q.name)
        if raw is None:
            out.append(DecisionAnswer(
                name=q.name, selected_choice=None,
                error="missing_answer", provider=provider_name, model=model,
            ))
            continue
        if raw.get("__duplicate__"):
            out.append(DecisionAnswer(
                name=q.name, selected_choice=None,
                error="duplicate_answer_name", provider=provider_name, model=model,
            ))
            continue

        choice = raw.get("selected_choice") or raw.get("choice")
        valid_values = {v for v, _desc in q.choices} if q.question_type == "choice" else None
        if q.question_type == "choice" and (choice is None or choice not in valid_values):
            out.append(DecisionAnswer(
                name=q.name, selected_choice=None,
                error=f"invalid_choice: {choice!r}", provider=provider_name,
                model=model, raw=raw,
            ))
            continue

        probabilities_raw = raw.get("probabilities")
        probabilities: dict[str, float] = {}
        bad_probability = False
        if isinstance(probabilities_raw, dict):
            for k, v in probabilities_raw.items():
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    bad_probability = True
                    break
                if not math.isfinite(fv) or not (0.0 <= fv <= 1.0):
                    bad_probability = True
                    break
                probabilities[str(k)] = fv
        if bad_probability:
            out.append(DecisionAnswer(
                name=q.name, selected_choice=None,
                error="malformed_probability", provider=provider_name,
                model=model, raw=raw,
            ))
            continue

        confidence_raw = raw.get("confidence")
        confidence: float | None = None
        if confidence_raw is not None:
            try:
                cv = float(confidence_raw)
            except (TypeError, ValueError):
                out.append(DecisionAnswer(
                    name=q.name, selected_choice=None,
                    error="malformed_confidence", provider=provider_name,
                    model=model, raw=raw,
                ))
                continue
            if not math.isfinite(cv) or not (0.0 <= cv <= 1.0):
                out.append(DecisionAnswer(
                    name=q.name, selected_choice=None,
                    error="malformed_confidence", provider=provider_name,
                    model=model, raw=raw,
                ))
                continue
            confidence = cv
        # confidence_raw is None -> leave confidence=None (unknown, never
        # invented -- see DecisionAnswer's docstring).

        out.append(DecisionAnswer(
            name=q.name, selected_choice=choice, probabilities=probabilities,
            confidence=confidence, provider=provider_name, model=model, raw=raw,
        ))
    return out


class DecisionProvider:
    """Base class every concrete adapter subclasses."""

    name: str = "base"

    def decide(
        self, input_text: str, questions: list[DecisionQuestion],
    ) -> list[DecisionAnswer]:
        raise NotImplementedError
