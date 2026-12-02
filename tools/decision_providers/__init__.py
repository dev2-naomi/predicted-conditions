"""tools/decision_providers — typed-decision model adapters (precon-v2).

First V3 slice: an adapter layer for OpenAI's Decisions API (model
`gpt-6-luna` natively, `openai/gpt-6-luna-decisions` via OpenRouter's alpha
`/api/alpha/decisions` endpoint), used as an OPT-IN alternate engine for the
one existing LLM-based decision point in this pipeline — the per-document
"does the submitted evidence satisfy this specification" check in
tools/merger_tools.py's `_llm_check_specs`.

Design intent (see plans/decision-based-plan.md's Section 8 and this
session's "what needs to change in this repo" writeup):

- `decide(input_text, questions) -> list[DecisionAnswer]` is the common
  contract every provider implements, so tools/merger_tools.py's call site
  never needs to know which concrete provider/wire-format is in use.
- Reject, don't guess: a provider must raise or return an explicit
  `error`-carrying DecisionAnswer for missing/duplicate/unknown question
  names, invalid choice values, or malformed/nonfinite probabilities. A
  caller must NEVER treat a missing answer as a default "met"/"applicable"
  result.
- Never fabricate confidence: if the provider's response has no
  probability/confidence for a question, `DecisionAnswer.confidence` and
  `.probability` are left `None` -- not invented.
- No live network calls from unit tests. `MockDecisionProvider` exists
  specifically so the rest of this package (and its call sites) can be
  fully tested offline; the real OpenRouter/OpenAI adapters are exercised
  only by a separate, explicitly-opt-in integration check (not part of the
  default `pytest tests/` run), per the source plan's own instruction to
  validate the live contract in a non-PII smoke test before enabling —
  that smoke test has NOT been run yet as of this commit; compliance/
  contractual sign-off for sending any real borrower data to a third-party
  decision model is a prerequisite this repo has not cleared yet either.
"""

from __future__ import annotations

from .base import (
    DecisionAnswer,
    DecisionProvider,
    DecisionProviderError,
    DecisionQuestion,
)
from .mock import MockDecisionProvider
from .openai_native import OpenAINativeDecisionProvider
from .openrouter import OpenRouterDecisionProvider

__all__ = [
    "DecisionAnswer",
    "DecisionProvider",
    "DecisionProviderError",
    "DecisionQuestion",
    "MockDecisionProvider",
    "OpenAINativeDecisionProvider",
    "OpenRouterDecisionProvider",
    "get_provider",
]


def get_provider(name: str | None = None) -> DecisionProvider:
    """Factory: resolve a DecisionProvider by name (case-insensitive).

    `name` defaults to the `DECISION_PROVIDER` env var, then "mock" — NOT
    a live provider — so forgetting to set the env var fails safe (an
    explicit mock/offline provider) rather than silently reaching out to a
    real endpoint with real data.
    """
    import os

    resolved = (name or os.environ.get("DECISION_PROVIDER") or "mock").strip().lower()
    if resolved == "mock":
        return MockDecisionProvider()
    if resolved == "openrouter":
        return OpenRouterDecisionProvider()
    if resolved in ("openai", "native", "openai_native"):
        return OpenAINativeDecisionProvider()
    raise DecisionProviderError(f"Unknown DECISION_PROVIDER: {resolved!r}")
