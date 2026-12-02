"""Offline, no-network decision provider for tests and local development.

Never makes an HTTP call. Deterministic: given the same questions, returns
the same canned/injected answers every time (no model variance to chase
down in a test failure).
"""

from __future__ import annotations

from typing import Any, Callable

from .base import DecisionAnswer, DecisionProvider, validate_answers


class MockDecisionProvider(DecisionProvider):
    """Returns pre-programmed or rule-derived answers, no network calls.

    Two ways to drive it:

    1. `answer_fn(question) -> dict`: a callable returning a raw answer
       dict (same shape a real provider would produce) per question --
       the default picks each question's FIRST choice value with no
       confidence, so by default MockDecisionProvider never silently
       looks "all met"/"all applicable" just because it's the mock.
    2. `canned`: an explicit `{question_name: raw_answer_dict}` map,
       checked before `answer_fn` -- set this directly in a test to
       control exactly one question's answer (including to simulate a
       missing answer, by leaving its name out of `canned` AND making
       `answer_fn` return `None` for it).
    """

    name = "mock"

    def __init__(
        self,
        answer_fn: Callable[[Any], dict | None] | None = None,
        canned: dict[str, dict] | None = None,
    ) -> None:
        self._answer_fn = answer_fn or self._default_answer_fn
        self._canned = canned or {}
        self.calls: list[tuple[str, list]] = []

    @staticmethod
    def _default_answer_fn(question) -> dict | None:
        if question.question_type != "choice" or not question.choices:
            return None
        first_value = question.choices[0][0]
        return {"name": question.name, "selected_choice": first_value}

    def decide(self, input_text: str, questions: list) -> list[DecisionAnswer]:
        self.calls.append((input_text, list(questions)))
        raw_answers = []
        for q in questions:
            raw = self._canned.get(q.name)
            if raw is None:
                raw = self._answer_fn(q)
            if raw is not None:
                raw.setdefault("name", q.name)
                raw_answers.append(raw)
        return validate_answers(questions, raw_answers, provider_name=self.name, model="mock")
