"""Tests for tools/merger_tools.py's decision-model specification check
(_decision_check_specs) and the chat/decision dispatcher
(_check_specs_satisfied) -- precon-v2 first V3 slice.

All tests run offline: no real network calls, no OPENAI_API_KEY/
OPENROUTER_API_KEY. The decision path is exercised by monkeypatching
tools.decision_providers.get_provider to return a MockDecisionProvider
configured per-test, exactly the way a real call site would see it
(SATISFACTION_CHECK_ENGINE=decision + DECISION_PROVIDER=mock).
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from dotenv import load_dotenv
load_dotenv(REPO_DIR / ".env")

import tools.merger_tools as merger_tools
from tools.decision_providers import MockDecisionProvider


def _patch_provider(monkeypatch, canned: dict | None = None, answer_fn=None):
    provider = MockDecisionProvider(canned=canned, answer_fn=answer_fn)
    monkeypatch.setattr(
        "tools.decision_providers.get_provider", lambda *a, **k: provider,
    )
    return provider


class TestCheckSpecsSatisfiedDispatcher:
    """Confirms SATISFACTION_CHECK_ENGINE correctly selects between the
    two engines and that leaving it unset is a complete no-op (zero
    behavior change for every existing caller)."""

    def test_default_unset_uses_chat_path_not_decision_path(self, monkeypatch):
        monkeypatch.delenv("SATISFACTION_CHECK_ENGINE", raising=False)
        called = {"chat": False, "decision": False}

        def _fake_chat(*a, **k):
            called["chat"] = True
            return []

        def _fake_decision(*a, **k):
            called["decision"] = True
            return []

        monkeypatch.setattr(merger_tools, "_llm_check_specs", _fake_chat)
        monkeypatch.setattr(merger_tools, "_decision_check_specs", _fake_decision)
        merger_tools._check_specs_satisfied("Credit Report", ["spec one"], {})
        assert called["chat"] is True
        assert called["decision"] is False

    def test_explicit_chat_uses_chat_path(self, monkeypatch):
        monkeypatch.setenv("SATISFACTION_CHECK_ENGINE", "chat")
        called = {"chat": False}
        monkeypatch.setattr(merger_tools, "_llm_check_specs", lambda *a, **k: called.__setitem__("chat", True) or [])
        merger_tools._check_specs_satisfied("Credit Report", ["spec one"], {})
        assert called["chat"] is True

    def test_decision_engine_selects_decision_path(self, monkeypatch):
        monkeypatch.setenv("SATISFACTION_CHECK_ENGINE", "decision")
        called = {"decision": False}
        monkeypatch.setattr(
            merger_tools, "_decision_check_specs",
            lambda *a, **k: called.__setitem__("decision", True) or [],
        )
        merger_tools._check_specs_satisfied("Credit Report", ["spec one"], {})
        assert called["decision"] is True


class TestDecisionCheckSpecsOutputShape:
    """Confirms _decision_check_specs returns the EXACT SAME output shape
    as _llm_check_specs (list of {specification, reason,
    satisfied_by_indices}), so run_satisfaction_pass needs no changes
    regardless of which engine produced the list."""

    def test_met_spec_is_returned_as_satisfied(self, monkeypatch):
        _patch_provider(monkeypatch, canned={
            "spec_0": {"selected_choice": "met", "confidence": 0.9},
        })
        result = merger_tools._decision_check_specs(
            "Credit Report", ["Report is dated within 90 days"], {"reportIssued": "2026-11-01"},
        )
        assert len(result) == 1
        assert result[0]["specification"] == "Report is dated within 90 days"
        assert "reason" in result[0]
        assert result[0]["satisfied_by_indices"] == []

    def test_not_met_spec_is_excluded(self, monkeypatch):
        _patch_provider(monkeypatch, canned={"spec_0": {"selected_choice": "not_met"}})
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert result == []

    def test_insufficient_information_is_excluded_not_met(self, monkeypatch):
        """The whole point of a 4-way answer: 'insufficient_information'
        must NOT be treated as satisfied just because it's not literally
        'not_met'."""
        _patch_provider(monkeypatch, canned={"spec_0": {"selected_choice": "insufficient_information"}})
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert result == []

    def test_conflicting_evidence_is_excluded_not_met(self, monkeypatch):
        _patch_provider(monkeypatch, canned={"spec_0": {"selected_choice": "conflicting_evidence"}})
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert result == []

    def test_multiple_specs_evaluated_independently(self, monkeypatch):
        _patch_provider(monkeypatch, canned={
            "spec_0": {"selected_choice": "met"},
            "spec_1": {"selected_choice": "not_met"},
        })
        result = merger_tools._decision_check_specs(
            "Credit Report", ["spec A is met", "spec B is not met"], {},
        )
        assert len(result) == 1
        assert result[0]["specification"] == "spec A is met"

    def test_empty_specifications_returns_empty_without_calling_provider(self, monkeypatch):
        provider = _patch_provider(monkeypatch)
        result = merger_tools._decision_check_specs("Credit Report", [], {})
        assert result == []
        assert provider.calls == []


class TestDecisionCheckSpecsSafety:
    """Mirrors _llm_check_specs' own safe-default convention: ANY failure
    (provider error, malformed answer) must result in "nothing satisfied"
    -- never a crash, never a false "met"."""

    def test_provider_exception_returns_empty_not_raises(self, monkeypatch):
        def _raising_provider():
            class _P:
                def decide(self, *a, **k):
                    raise RuntimeError("simulated provider failure")
            return _P()
        monkeypatch.setattr("tools.decision_providers.get_provider", lambda *a, **k: _raising_provider())
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert result == []

    def test_missing_answer_for_a_spec_is_not_met(self, monkeypatch):
        """A provider that silently drops one question's answer must not
        be treated as satisfied for that spec."""
        _patch_provider(monkeypatch, canned={})  # no canned answers at all
        provider = MockDecisionProvider(answer_fn=lambda q: None)  # never answers
        monkeypatch.setattr("tools.decision_providers.get_provider", lambda *a, **k: provider)
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert result == []

    def test_invalid_choice_value_is_not_met(self, monkeypatch):
        _patch_provider(monkeypatch, canned={"spec_0": {"selected_choice": "definitely_not_a_real_choice"}})
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert result == []


class TestDecisionCheckSpecsThresholds:
    """DECISION_MIN_CONFIDENCE / DECISION_MIN_MARGIN -- experimental,
    opt-in gates per the source plan's explicit caution that these are
    uncalibrated defaults, not validated policy. Unset (0) must mean
    "don't gate" so existing mock-driven tests above aren't silently
    broken by a threshold neither configured nor expected."""

    def test_unset_thresholds_do_not_gate_a_met_answer_with_no_confidence(self, monkeypatch):
        monkeypatch.delenv("DECISION_MIN_CONFIDENCE", raising=False)
        monkeypatch.delenv("DECISION_MIN_MARGIN", raising=False)
        _patch_provider(monkeypatch, canned={"spec_0": {"selected_choice": "met"}})  # no confidence at all
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert len(result) == 1

    def test_met_answer_below_confidence_threshold_is_not_satisfied(self, monkeypatch):
        monkeypatch.setenv("DECISION_MIN_CONFIDENCE", "0.9")
        _patch_provider(monkeypatch, canned={"spec_0": {"selected_choice": "met", "confidence": 0.5}})
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert result == []

    def test_met_answer_with_no_confidence_fails_a_configured_threshold(self, monkeypatch):
        """A configured threshold with no confidence returned at all must
        fail closed (treated as below threshold), never pass open."""
        monkeypatch.setenv("DECISION_MIN_CONFIDENCE", "0.9")
        _patch_provider(monkeypatch, canned={"spec_0": {"selected_choice": "met"}})
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert result == []

    def test_met_answer_above_confidence_threshold_is_satisfied(self, monkeypatch):
        monkeypatch.setenv("DECISION_MIN_CONFIDENCE", "0.9")
        _patch_provider(monkeypatch, canned={"spec_0": {"selected_choice": "met", "confidence": 0.95}})
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert len(result) == 1

    def test_met_answer_below_margin_threshold_is_not_satisfied(self, monkeypatch):
        monkeypatch.setenv("DECISION_MIN_MARGIN", "0.3")
        _patch_provider(monkeypatch, canned={
            "spec_0": {"selected_choice": "met", "probabilities": {"met": 0.55, "not_met": 0.45}},
        })
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert result == []  # margin 0.10 < 0.3

    def test_met_answer_above_margin_threshold_is_satisfied(self, monkeypatch):
        monkeypatch.setenv("DECISION_MIN_MARGIN", "0.3")
        _patch_provider(monkeypatch, canned={
            "spec_0": {"selected_choice": "met", "probabilities": {
                "met": 0.9, "not_met": 0.05, "insufficient_information": 0.03, "conflicting_evidence": 0.02,
            }},
        })
        result = merger_tools._decision_check_specs("Credit Report", ["some spec"], {})
        assert len(result) == 1


class TestDecisionCheckSpecsMultiDocument:
    """Confirms the known scope limit (no satisfied_by_indices
    attribution) is handled the same safe way _llm_check_specs' own
    'no usable attribution' fallback already is -- an empty list, not a
    crash or a made-up index."""

    def test_multi_document_array_input_does_not_crash(self, monkeypatch):
        _patch_provider(monkeypatch, canned={"spec_0": {"selected_choice": "met"}})
        result = merger_tools._decision_check_specs(
            "W-2", ["two years of W-2s present"],
            [{"taxYear": "2024"}, {"taxYear": "2025"}],
        )
        assert len(result) == 1
        assert result[0]["satisfied_by_indices"] == []

    def test_empty_multi_document_array_returns_empty(self, monkeypatch):
        provider = _patch_provider(monkeypatch)
        result = merger_tools._decision_check_specs("W-2", ["some spec"], [])
        assert result == []
        assert provider.calls == []
