"""Native OpenAI Decisions API adapter (`POST /v1/decisions`, model
`gpt-6-luna`).

Request shape (confirmed against OpenAI's published Decisions API guide
and changelog as of this writing): `model`, `input` (string or message
array), `questions` (list, each with `type`/`name`/`instructions`/
`choices`). Up to 400 questions per request.

IMPORTANT -- response-shape caveat: this adapter's request construction is
well-confirmed, but the exact field names in a real `answers[]` response
item have NOT been validated against a live call from this repo (no smoke
test has been run yet -- see the package __init__ docstring for why: no
compliance/contractual sign-off exists yet for sending borrower data to
this endpoint). `_parse_answer` below tries several plausible field-name
spellings and raises DecisionProviderError (never silently guesses wrong)
if none match, specifically so a real, documented smoke test is what
confirms/corrects this parsing -- not an assumption baked in now.
"""

from __future__ import annotations

import os
from typing import Any

from .base import DecisionAnswer, DecisionProvider, DecisionProviderError, DecisionQuestion, validate_answers

_DEFAULT_URL = "https://api.openai.com/v1/decisions"
_DEFAULT_MODEL = "gpt-6-luna"


class OpenAINativeDecisionProvider(DecisionProvider):
    name = "openai_native"

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        api_url: str | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self._api_key = api_key or os.environ.get("OPENAI_API_KEY")
        self._model = model or os.environ.get("DECISION_MODEL", _DEFAULT_MODEL)
        self._api_url = api_url or os.environ.get("DECISION_API_URL", _DEFAULT_URL)
        self._timeout_s = timeout_s or float(os.environ.get("DECISION_TIMEOUT_SECONDS", "60"))

    def _build_payload(self, input_text: str, questions: list[DecisionQuestion]) -> dict:
        return {
            "model": self._model,
            "input": input_text,
            "questions": [
                {
                    "type": q.question_type,
                    "name": q.name,
                    "instructions": q.instructions,
                    **(
                        {"choices": [
                            {"value": v, "description": desc} for v, desc in q.choices
                        ]}
                        if q.question_type == "choice" else {}
                    ),
                }
                for q in questions
            ],
        }

    def decide(self, input_text: str, questions: list[DecisionQuestion]) -> list[DecisionAnswer]:
        if not questions:
            return []
        if not self._api_key:
            raise DecisionProviderError("OPENAI_API_KEY is not set")

        import httpx

        payload = self._build_payload(input_text, questions)
        try:
            with httpx.Client(timeout=self._timeout_s) as client:
                response = client.post(
                    self._api_url,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=payload,
                )
                response.raise_for_status()
                body = response.json()
        except httpx.HTTPError as e:
            raise DecisionProviderError(f"OpenAI Decisions API request failed: {e}") from e

        raw_answers_list = body.get("answers")
        if not isinstance(raw_answers_list, list):
            raise DecisionProviderError(
                f"Unrecognized OpenAI Decisions API response shape: no "
                f"'answers' list in response body (keys={list(body.keys())}). "
                "This adapter's response parsing has not been confirmed against "
                "a live call -- see this module's docstring."
            )
        raw_answers = [self._parse_answer(a) for a in raw_answers_list if isinstance(a, dict)]
        return validate_answers(questions, raw_answers, provider_name=self.name, model=self._model)

    @staticmethod
    def _parse_answer(raw: dict[str, Any]) -> dict[str, Any]:
        """Normalize one provider answer item into the
        {name, selected_choice, probabilities, confidence} shape
        validate_answers() expects. Tries several plausible field-name
        spellings for the chosen value since the exact shape is
        unconfirmed (see module docstring)."""
        name = raw.get("name") or raw.get("question") or raw.get("question_name")
        choice = raw.get("choice") or raw.get("selected_choice") or raw.get("value")
        return {
            "name": name,
            "selected_choice": choice,
            "probabilities": raw.get("probabilities"),
            "confidence": raw.get("confidence"),
        }
