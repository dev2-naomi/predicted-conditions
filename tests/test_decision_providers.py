"""Unit tests for tools/decision_providers (precon-v2, first V3 slice).

All tests run fully offline against MockDecisionProvider -- no network
calls, no real OPENAI_API_KEY/OPENROUTER_API_KEY needed. Covers the
contract rules from the source plan's Section 8 ("Provider integration"):
join by name not position, reject missing/duplicate/invalid/malformed
answers, never fabricate confidence, never default to a trusted answer on
error.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from tools.decision_providers import (
    DecisionAnswer,
    DecisionProviderError,
    DecisionQuestion,
    MockDecisionProvider,
    get_provider,
)
from tools.decision_providers.base import validate_answers


def _choice_question(name: str = "q1") -> DecisionQuestion:
    return DecisionQuestion(
        name=name,
        instructions="Is this met?",
        choices=(("met", "Satisfied"), ("not_met", "Not satisfied")),
    )


class TestDecisionQuestionValidation:
    def test_rejects_empty_name(self):
        import pytest
        with pytest.raises(DecisionProviderError):
            DecisionQuestion(name="", instructions="x", choices=(("a", "a"), ("b", "b")))

    def test_rejects_choice_question_with_fewer_than_two_choices(self):
        import pytest
        with pytest.raises(DecisionProviderError):
            DecisionQuestion(name="q1", instructions="x", choices=(("a", "a"),))

    def test_rejects_unknown_question_type(self):
        import pytest
        with pytest.raises(DecisionProviderError):
            DecisionQuestion(name="q1", instructions="x", question_type="banana")


class TestValidateAnswersJoinsByName:
    def test_joins_by_name_not_position(self):
        """Answers in reverse order of questions must still resolve correctly."""
        q1, q2 = _choice_question("q1"), _choice_question("q2")
        raw = [
            {"name": "q2", "selected_choice": "not_met"},
            {"name": "q1", "selected_choice": "met"},
        ]
        answers = validate_answers([q1, q2], raw, provider_name="test", model="m")
        by_name = {a.name: a for a in answers}
        assert by_name["q1"].selected_choice == "met"
        assert by_name["q2"].selected_choice == "not_met"

    def test_missing_answer_becomes_errored_not_dropped(self):
        q1, q2 = _choice_question("q1"), _choice_question("q2")
        raw = [{"name": "q1", "selected_choice": "met"}]
        answers = validate_answers([q1, q2], raw, provider_name="test", model="m")
        assert len(answers) == 2
        by_name = {a.name: a for a in answers}
        assert by_name["q2"].error == "missing_answer"
        assert by_name["q2"].selected_choice is None
        assert by_name["q2"].ok is False

    def test_duplicate_answer_name_becomes_errored(self):
        q1 = _choice_question("q1")
        raw = [
            {"name": "q1", "selected_choice": "met"},
            {"name": "q1", "selected_choice": "not_met"},
        ]
        answers = validate_answers([q1], raw, provider_name="test", model="m")
        assert answers[0].error == "duplicate_answer_name"
        assert answers[0].ok is False

    def test_invalid_choice_value_becomes_errored(self):
        q1 = _choice_question("q1")
        raw = [{"name": "q1", "selected_choice": "banana"}]
        answers = validate_answers([q1], raw, provider_name="test", model="m")
        assert answers[0].error is not None
        assert "invalid_choice" in answers[0].error
        assert answers[0].ok is False

    def test_malformed_probability_becomes_errored(self):
        q1 = _choice_question("q1")
        raw = [{"name": "q1", "selected_choice": "met", "probabilities": {"met": "not-a-number"}}]
        answers = validate_answers([q1], raw, provider_name="test", model="m")
        assert answers[0].error == "malformed_probability"

    def test_out_of_range_probability_becomes_errored(self):
        q1 = _choice_question("q1")
        raw = [{"name": "q1", "selected_choice": "met", "probabilities": {"met": 1.5}}]
        answers = validate_answers([q1], raw, provider_name="test", model="m")
        assert answers[0].error == "malformed_probability"

    def test_missing_confidence_stays_none_not_invented(self):
        """A provider that never sends a confidence must leave it None,
        never a fabricated default like 1.0 or 0.5."""
        q1 = _choice_question("q1")
        raw = [{"name": "q1", "selected_choice": "met"}]
        answers = validate_answers([q1], raw, provider_name="test", model="m")
        assert answers[0].confidence is None
        assert answers[0].ok is True

    def test_malformed_confidence_becomes_errored(self):
        q1 = _choice_question("q1")
        raw = [{"name": "q1", "selected_choice": "met", "confidence": "high"}]
        answers = validate_answers([q1], raw, provider_name="test", model="m")
        assert answers[0].error == "malformed_confidence"

    def test_valid_answer_with_confidence_is_ok(self):
        q1 = _choice_question("q1")
        raw = [{"name": "q1", "selected_choice": "met", "confidence": 0.95}]
        answers = validate_answers([q1], raw, provider_name="test", model="m")
        assert answers[0].ok is True
        assert answers[0].confidence == 0.95


class TestMockDecisionProvider:
    def test_default_answer_fn_is_not_automatically_met(self):
        """Default mock behavior picks the FIRST declared choice -- for
        this pipeline's spec-check questions, "met" is listed first only
        because it's the natural reading order; this test exists so a
        future reordering of the choices tuple in merger_tools.py doesn't
        silently flip what 'default mock behavior' means without anyone
        noticing in a test diff."""
        provider = MockDecisionProvider()
        q = DecisionQuestion(
            name="q1", instructions="x",
            choices=(("not_met", "..."), ("met", "...")),
        )
        answers = provider.decide("some input", [q])
        assert answers[0].selected_choice == "not_met"

    def test_canned_overrides_default(self):
        provider = MockDecisionProvider(canned={"q1": {"selected_choice": "met", "confidence": 0.99}})
        answers = provider.decide("x", [_choice_question("q1")])
        assert answers[0].selected_choice == "met"
        assert answers[0].confidence == 0.99

    def test_records_calls_for_assertions(self):
        provider = MockDecisionProvider()
        provider.decide("my input text", [_choice_question("q1")])
        assert len(provider.calls) == 1
        assert provider.calls[0][0] == "my input text"

    def test_no_network_import_required(self):
        """Constructing and calling the mock must never require httpx or
        any real API key -- confirms this provider is genuinely offline."""
        provider = MockDecisionProvider()
        answers = provider.decide("x", [_choice_question("q1")])
        assert isinstance(answers[0], DecisionAnswer)


class TestGetProviderFactory:
    def test_defaults_to_mock_when_unset(self, monkeypatch):
        monkeypatch.delenv("DECISION_PROVIDER", raising=False)
        provider = get_provider()
        assert provider.name == "mock"

    def test_explicit_mock(self):
        assert get_provider("mock").name == "mock"

    def test_openrouter_by_name(self):
        assert get_provider("openrouter").name == "openrouter"

    def test_openai_native_by_name(self):
        assert get_provider("openai").name == "openai_native"

    def test_unknown_provider_raises(self):
        import pytest
        with pytest.raises(DecisionProviderError):
            get_provider("not-a-real-provider")


class TestOpenRouterPayloadShape:
    """Confirms the request payload this adapter builds matches
    OpenRouter's documented wire format for openai/gpt-6-luna-decisions
    (state/questions-as-dict/criteria/noul) -- NOT native OpenAI's shape
    (input/questions-as-list/choices/predicate). See openrouter.py's
    module docstring for the source of this contract."""

    def test_payload_uses_state_not_input(self):
        from tools.decision_providers.openrouter import OpenRouterDecisionProvider
        provider = OpenRouterDecisionProvider(api_key="dummy")
        payload = provider._build_payload("shared evidence text", [_choice_question("q1")])
        assert payload["state"] == "shared evidence text"
        assert "input" not in payload

    def test_questions_is_a_dict_keyed_by_name(self):
        from tools.decision_providers.openrouter import OpenRouterDecisionProvider
        provider = OpenRouterDecisionProvider(api_key="dummy")
        payload = provider._build_payload("x", [_choice_question("q1"), _choice_question("q2")])
        assert isinstance(payload["questions"], dict)
        assert set(payload["questions"].keys()) == {"q1", "q2"}

    def test_choice_type_uses_criteria_not_choices(self):
        from tools.decision_providers.openrouter import OpenRouterDecisionProvider
        provider = OpenRouterDecisionProvider(api_key="dummy")
        payload = provider._build_payload("x", [_choice_question("q1")])
        q1 = payload["questions"]["q1"]
        assert "criteria" in q1
        assert "choices" not in q1
        assert q1["criteria"] == {"met": "Satisfied", "not_met": "Not satisfied"}

    def test_rejects_over_200_questions(self):
        from tools.decision_providers.openrouter import OpenRouterDecisionProvider
        provider = OpenRouterDecisionProvider(api_key="dummy")
        questions = [_choice_question(f"q{i}") for i in range(201)]
        import pytest
        with pytest.raises(DecisionProviderError):
            provider.decide("x", questions)

    def test_missing_api_key_raises(self, monkeypatch):
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        from tools.decision_providers.openrouter import OpenRouterDecisionProvider
        provider = OpenRouterDecisionProvider(api_key=None)
        import pytest
        with pytest.raises(DecisionProviderError):
            provider.decide("x", [_choice_question("q1")])


class TestOpenAINativePayloadShape:
    """Confirms this adapter's request payload matches native OpenAI's
    documented shape (input/questions-as-list/choices) -- the opposite of
    OpenRouter's, by design (see this module's and openrouter.py's
    docstrings)."""

    def test_payload_uses_input_not_state(self):
        from tools.decision_providers.openai_native import OpenAINativeDecisionProvider
        provider = OpenAINativeDecisionProvider(api_key="dummy")
        payload = provider._build_payload("shared evidence text", [_choice_question("q1")])
        assert payload["input"] == "shared evidence text"
        assert "state" not in payload

    def test_questions_is_a_list(self):
        from tools.decision_providers.openai_native import OpenAINativeDecisionProvider
        provider = OpenAINativeDecisionProvider(api_key="dummy")
        payload = provider._build_payload("x", [_choice_question("q1"), _choice_question("q2")])
        assert isinstance(payload["questions"], list)
        assert len(payload["questions"]) == 2

    def test_choice_type_uses_choices_not_criteria(self):
        from tools.decision_providers.openai_native import OpenAINativeDecisionProvider
        provider = OpenAINativeDecisionProvider(api_key="dummy")
        payload = provider._build_payload("x", [_choice_question("q1")])
        q1 = payload["questions"][0]
        assert "choices" in q1
        assert "criteria" not in q1

    def test_missing_api_key_raises(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        from tools.decision_providers.openai_native import OpenAINativeDecisionProvider
        provider = OpenAINativeDecisionProvider(api_key=None)
        import pytest
        with pytest.raises(DecisionProviderError):
            provider.decide("x", [_choice_question("q1")])
