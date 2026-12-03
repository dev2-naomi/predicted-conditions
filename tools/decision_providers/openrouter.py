"""OpenRouter Decisions (alpha) adapter for `openai/gpt-6-luna-decisions`.

OpenRouter's wire format is NOT the same as native OpenAI's -- this is the
exact gotcha the source plan flags ("a native example is not proof of
OpenRouter wire compatibility"), confirmed by inspecting OpenRouter's own
published request example for this model:

  POST https://openrouter.ai/api/alpha/decisions
  {
    "model": "openai/gpt-6-luna-decisions",
    "state": <string | object | array>,       # NOT "input"
    "questions": {                              # a dict keyed by question id, NOT a list
      "<question_id>": {
        "type": "noul" | "choice" | "score",    # NOT "predicate" -- OpenRouter's
                                                 # binary type is spelled "noul"
        "instructions": "...",
        "criteria": {"<value>": "<description>", ...}   # NOT "choices"
      }
    }
  }

This adapter translates this package's common DecisionQuestion list into
that shape, and translates the response back. Caps at 200 questions per
request (half of native's 400) per OpenRouter's own published limit --
raises rather than silently truncating if a caller exceeds it.

Response shape: CONFIRMED against a real live call from this repo (3 Dec
2026, via DECISION_PROVIDER=openrouter against
https://openrouter.ai/api/alpha/decisions, model
"openai/gpt-6-luna-decisions"). Actual response:

  {
    "model": "openai/gpt-6-luna-decisions-20261006",
    "answers": {
      "<question_id>": {
        "type": "choice",
        "choice": "<selected value>",          # confirmed key is "choice",
                                                 # not "selected_choice"
        "probabilities": {"<value>": <float 0..1>, ...},
        "confidence": <float 0..1>
      },
      ...
    },
    "usage": {"input_tokens": ..., "output_tokens": ..., "cost": ...,
              "is_byok": false, "cost_details": {...}},
    "id": "gen-dec-...",
    "provider": "OpenAI"
  }

`answers` is confirmed to be a dict keyed by question id (matching this
module's `_extract_answers` first branch), `choice` is the right field name
(already handled by the `raw.get("choice") or raw.get("selected_choice")`
fallback below), and both `probabilities` and `confidence` come through as
plain floats in [0, 1] exactly as `validate_answers` expects. The
`_extract_answers` parsing below needed no changes once tested live.
`_parse_answer` still fails loud (DecisionProviderError), not
silently-wrong, for any shape that doesn't match this.
"""

from __future__ import annotations

import os
from typing import Any

from .base import DecisionAnswer, DecisionProvider, DecisionProviderError, DecisionQuestion, validate_answers

_DEFAULT_URL = "https://openrouter.ai/api/alpha/decisions"
_DEFAULT_MODEL = "openai/gpt-6-luna-decisions"
_MAX_QUESTIONS = 200

_TYPE_TO_OPENROUTER = {"predicate": "noul", "choice": "choice", "score": "score"}


class OpenRouterDecisionProvider(DecisionProvider):
    name = "openrouter"

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        api_url: str | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self._api_key = api_key or os.environ.get("OPENROUTER_API_KEY")
        self._model = model or os.environ.get("DECISION_MODEL", _DEFAULT_MODEL)
        self._api_url = api_url or os.environ.get("DECISION_API_URL", _DEFAULT_URL)
        self._timeout_s = timeout_s or float(os.environ.get("DECISION_TIMEOUT_SECONDS", "60"))

    def _build_payload(self, input_text: str, questions: list[DecisionQuestion]) -> dict:
        questions_obj: dict[str, dict] = {}
        for q in questions:
            entry: dict[str, Any] = {
                "type": _TYPE_TO_OPENROUTER[q.question_type],
                "instructions": q.instructions,
            }
            if q.question_type == "choice":
                entry["criteria"] = {v: desc for v, desc in q.choices}
            questions_obj[q.name] = entry
        return {"model": self._model, "state": input_text, "questions": questions_obj}

    def decide(self, input_text: str, questions: list[DecisionQuestion]) -> list[DecisionAnswer]:
        if not questions:
            return []
        if len(questions) > _MAX_QUESTIONS:
            raise DecisionProviderError(
                f"OpenRouter Decisions caps requests at {_MAX_QUESTIONS} questions "
                f"(got {len(questions)}); batch into multiple calls instead."
            )
        if not self._api_key:
            raise DecisionProviderError("OPENROUTER_API_KEY is not set")

        import httpx

        payload = self._build_payload(input_text, questions)
        try:
            with httpx.Client(timeout=self._timeout_s) as client:
                response = client.post(
                    self._api_url,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                response.raise_for_status()
                body = response.json()
        except httpx.HTTPError as e:
            raise DecisionProviderError(f"OpenRouter Decisions API request failed: {e}") from e

        raw_answers = self._extract_answers(body)
        return validate_answers(questions, raw_answers, provider_name=self.name, model=self._model)

    @staticmethod
    def _extract_answers(body: dict[str, Any]) -> list[dict[str, Any]]:
        # Unconfirmed exact response shape (see module docstring) -- accept
        # either a top-level {"answers": {...}} dict keyed by question id
        # (mirroring the request's own "questions" dict shape) or a plain
        # {"result": {"answers": {...}}} wrapper, since OpenRouter's other
        # endpoints vary on wrapping. Raise, don't guess, if neither matches.
        answers = body.get("answers")
        if answers is None:
            result = body.get("result")
            if isinstance(result, dict):
                answers = result.get("answers")
        if isinstance(answers, dict):
            out = []
            for qname, raw in answers.items():
                if isinstance(raw, dict):
                    out.append({
                        "name": qname,
                        "selected_choice": raw.get("choice") or raw.get("selected_choice"),
                        "probabilities": raw.get("probabilities"),
                        "confidence": raw.get("confidence"),
                    })
            return out
        if isinstance(answers, list):
            return [
                {
                    "name": a.get("name"),
                    "selected_choice": a.get("choice") or a.get("selected_choice"),
                    "probabilities": a.get("probabilities"),
                    "confidence": a.get("confidence"),
                }
                for a in answers if isinstance(a, dict)
            ]
        raise DecisionProviderError(
            f"Unrecognized OpenRouter Decisions API response shape "
            f"(keys={list(body.keys())}). This adapter's response parsing has "
            "not been confirmed against a live call -- see this module's docstring."
        )
