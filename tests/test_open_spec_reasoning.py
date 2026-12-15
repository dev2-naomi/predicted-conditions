"""Tests for the 14 Dec 2026 document-requirements reasoning feature: every
document_request that still has OPEN (unsatisfied) specifications gets a
single document-level `reasoning` field -- one very short (2 sentences, 3
at the absolute most, tightened 15 Dec 2026), direct paragraph covering
the document's FULL requirements
picture (what's already confirmed AND what's still open/why), covering
both genuine partial evidence (a document was submitted but some specs
aren't satisfied by it) and zero evidence at all (nothing of this document
type was submitted).

Evolution of this feature, same day:
  1. Original request: "under each condition that isn't fully satisfied so
     with document evidence or none at all ... can you generate a short
     summary of those open inner requirements into like a few sentences"
     -- first built as a separate reasoning PER open spec.
  2. Correction: "why is there a reasoning for every open spec it should
     be one reasoning object summarizing the details for every spec so
     one paragraph explaining it for all" -- collapsed into ONE paragraph
     per document.
  3. Correction: "only apply the reasoning on the open specs the ones
     that werent satisfied" -- (briefly) scoped the paragraph's content to
     only the open specs.
  4. Final correction: "make it actually summary of all inner
     requirements unsatisfied or not" -- the paragraph now covers BOTH
     confirmed and open specs together, not just the gaps. (Generation is
     still only triggered when the document has at least one open spec --
     a fully satisfied document has nothing left to explain.)

These tests mock the LLM call (never invoke a real model), matching the
existing convention in tests/test_pc_accuracy_round4_fixes.py's Group 5
comment: exercise the deterministic plumbing directly rather than paying
for/depending on a real LLM round-trip.
"""
import json

import pytest

from tools.merger_tools import (
    _fallback_document_requirements_summary,
    _llm_summarize_document_requirements,
    attach_per_spec_guideline_references,
)
from tools.presentation_tools import style_document_requests
from tools.shared.normalize import normalize_document_structure
import tools.merger_tools as merger_tools


class _FakeResponse:
    def __init__(self, content: str):
        self.content = content


class _FakeLLM:
    """Records the prompt it was invoked with and returns a canned
    response -- stands in for the real ChatAnthropic/ChatOpenAI client
    _build_satisfaction_llm_client would normally construct."""

    def __init__(self, response_obj: dict):
        self.response_obj = response_obj
        self.last_prompt = None
        self.call_count = 0

    def invoke(self, prompt):
        self.call_count += 1
        self.last_prompt = prompt
        return _FakeResponse(json.dumps(self.response_obj))


class TestLLMSummarizeDocumentRequirements:
    def test_empty_open_specs_short_circuits_without_calling_llm(self, monkeypatch):
        called = {"count": 0}

        def _boom(timeout_s):
            called["count"] += 1
            raise AssertionError("should not build an LLM client for zero open specs")

        monkeypatch.setattr(merger_tools, "_build_satisfaction_llm_client", _boom)
        result = _llm_summarize_document_requirements("Credit Report", [], [], None, [])
        assert result == ""
        assert called["count"] == 0

    def test_zero_evidence_case_still_calls_the_llm(self, monkeypatch):
        """Per explicit user direction: documents with NO submitted
        evidence at all still get a real LLM-generated summary, not a
        skipped/deterministic shortcut."""
        fake = _FakeLLM({"reasoning": "No document of this type has been submitted yet."})
        monkeypatch.setattr(merger_tools, "_build_satisfaction_llm_client", lambda timeout_s: fake)

        result = _llm_summarize_document_requirements(
            "Title Fee Sheet", [], ["Must show X", "Must show Y"], None, ["Required for all transactions"],
        )
        assert result == "No document of this type has been submitted yet."
        # The prompt must reflect that no evidence exists (not a real
        # extracted-fields dump) -- the HumanMessage is the 2nd message.
        human_content = fake.last_prompt[1].content
        assert "No documents of this type" in human_content
        # Both open specs should be listed for grounding, in one combined
        # request -- not one call per spec.
        assert "Must show X" in human_content
        assert "Must show Y" in human_content
        assert fake.call_count == 1

    def test_partial_evidence_case_passes_real_extracted_fields_into_prompt(self, monkeypatch):
        fake = _FakeLLM({"reasoning": "Only 8 months are present in the submitted statement, and the account isn't clearly in the borrower's name."})
        monkeypatch.setattr(merger_tools, "_build_satisfaction_llm_client", lambda timeout_s: fake)

        result = _llm_summarize_document_requirements(
            "Bank Statement",
            [],
            ["Must cover 12 months", "Must show borrower ownership"],
            {"statement_months": ["Jan", "Feb"]},
            ["Required to document reserves"],
        )
        assert result == "Only 8 months are present in the submitted statement, and the account isn't clearly in the borrower's name."
        human_content = fake.last_prompt[1].content
        assert "statement_months" in human_content

    def test_satisfied_specs_are_included_in_the_prompt(self, monkeypatch):
        """Per the final correction ("make it actually summary of all
        inner requirements unsatisfied or not"), the already-confirmed
        specs must be surfaced to the LLM too, not just the open ones."""
        fake = _FakeLLM({"reasoning": "The lender name has already been confirmed, but the protected-party name is still missing."})
        monkeypatch.setattr(merger_tools, "_build_satisfaction_llm_client", lambda timeout_s: fake)

        _llm_summarize_document_requirements(
            "Closing Protection Letter",
            satisfied_specs=["Issued by the title insurance underwriter"],
            open_specs=["Names the lender as the party protected"],
            extracted_fields={"issuer": "Beaudette and Swain, LLC"},
            reasons_needed=[],
        )
        human_content = fake.last_prompt[1].content
        assert "Issued by the title insurance underwriter" in human_content
        assert "Names the lender as the party protected" in human_content

    def test_no_satisfied_specs_shows_none_yet_placeholder(self, monkeypatch):
        fake = _FakeLLM({"reasoning": "Nothing confirmed yet."})
        monkeypatch.setattr(merger_tools, "_build_satisfaction_llm_client", lambda timeout_s: fake)

        _llm_summarize_document_requirements("Credit Report", [], ["Must show X"], None, [])
        human_content = fake.last_prompt[1].content
        assert "None yet." in human_content

    def test_llm_failure_falls_back_to_deterministic_summary(self, monkeypatch):
        """A total LLM failure (even after the retry) must never leave a
        document with open specs without SOME reasoning -- it gets the
        short, plain-language deterministic fallback instead of an empty
        string."""
        def _raise(timeout_s):
            raise RuntimeError("provider unavailable")

        monkeypatch.setattr(merger_tools, "_build_satisfaction_llm_client", _raise)
        result = _llm_summarize_document_requirements(
            "Credit Report", [], ["Must show X", "Must show Y"], None, [],
        )
        assert "None of this item's requirements have been confirmed yet" in result
        assert "no Credit Report has been submitted yet" in result
        assert "2 open requirements" in result

    def test_llm_failure_with_some_satisfied_specs_mentions_them(self, monkeypatch):
        def _raise(timeout_s):
            raise RuntimeError("provider unavailable")

        monkeypatch.setattr(merger_tools, "_build_satisfaction_llm_client", _raise)
        result = _llm_summarize_document_requirements(
            "Bank Statement", ["Must show account number"], ["Must cover 12 months"],
            {"statement_months": ["Jan"]}, [],
        )
        assert "1 requirement on this item has already been confirmed" in result
        assert "doesn't fully cover what's still needed" in result
        assert "1 requirement remains open" in result

    def test_retries_once_before_falling_back(self, monkeypatch):
        calls = {"count": 0}

        class _FailOnceLLM:
            def invoke(self, prompt):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise RuntimeError("transient error")
                return _FakeResponse(json.dumps({"reasoning": "Recovered on retry."}))

        monkeypatch.setattr(merger_tools, "_build_satisfaction_llm_client", lambda timeout_s: _FailOnceLLM())
        result = _llm_summarize_document_requirements("Credit Report", [], ["Must show X"], None, [])
        assert result == "Recovered on retry."
        assert calls["count"] == 2

    def test_blank_reasoning_from_llm_is_treated_as_failure(self, monkeypatch):
        """If the model returns well-formed JSON but an empty string, that
        still counts as not-usable and should fall back after the retry."""
        fake = _FakeLLM({"reasoning": "   "})
        monkeypatch.setattr(merger_tools, "_build_satisfaction_llm_client", lambda timeout_s: fake)

        result = _llm_summarize_document_requirements("Credit Report", [], ["Must show X"], None, [])
        assert "no Credit Report has been submitted yet" in result
        assert fake.call_count == 2


class TestFallbackDocumentRequirementsSummary:
    def test_no_evidence_no_satisfied_wording(self):
        text = _fallback_document_requirements_summary("Credit Report", 0, 3, evidence_exists=False)
        assert "None of this item's requirements have been confirmed yet" in text
        assert "no Credit Report has been submitted yet" in text
        assert "3 open requirements" in text

    def test_with_evidence_and_satisfied_wording(self):
        text = _fallback_document_requirements_summary("Bank Statement", 2, 1, evidence_exists=True)
        assert "2 requirements on this item have already been confirmed" in text
        assert "doesn't fully cover what's still needed" in text
        assert "1 requirement remains open" in text


class TestAttachPerSpecGuidelineReferencesPreservesOtherFields:
    def test_specs_untouched_by_reasoning_field(self):
        """The document-level `reasoning` lives on the document_request
        itself (dr["reasoning"]), not on individual specs, so
        attach_per_spec_guideline_references (which only rebuilds
        {text, guideline_reference} per spec) has nothing extra to
        preserve here -- confirm it still works normally."""
        docs = [{
            "document_type": "Some Document",
            "reasoning": "Nothing has been confirmed yet for either requirement.",
            "specifications": [
                {"text": "Must show X"},
            ],
            "satisfied_specifications": [],
        }]
        touched = attach_per_spec_guideline_references(docs)
        assert touched == 1
        spec = docs[0]["specifications"][0]
        assert spec["text"] == "Must show X"
        assert "guideline_reference" in spec
        # The document-level reasoning field itself is untouched by this pass.
        assert docs[0]["reasoning"] == "Nothing has been confirmed yet for either requirement."


class TestNormalizeDocumentStructurePreservesReasoning:
    def test_reasoning_survives_the_canonical_field_projection(self):
        """Regression guard: normalize_document_structure() projects every
        document_request dict down to a fixed allow-list of canonical
        fields (_CANONICAL_FIELDS in tools/shared/normalize.py), silently
        dropping anything not listed there. run_satisfaction_pass sets
        dr["reasoning"] BEFORE generate_final_output calls this
        projection (see tools.merger_tools.generate_final_output), so if
        "reasoning" is ever missing from _CANONICAL_FIELDS, this field
        silently vanishes before STEP_09/the frontend ever sees it -- a
        real bug this exact test caught on 14 Dec 2026 (0/29 open
        documents kept their reasoning in a real E2E run until
        _CANONICAL_FIELDS was fixed)."""
        dr = {
            "document_type": "Some Document",
            "reasoning": "None of this item's requirements have been confirmed yet.",
            "specifications": [{"text": "Must show X"}],
        }
        out = normalize_document_structure(dr)
        assert out["reasoning"] == "None of this item's requirements have been confirmed yet."

    def test_missing_reasoning_defaults_to_empty_string(self):
        out = normalize_document_structure({"document_type": "Some Document"})
        assert out["reasoning"] == ""


class TestStyleDocumentRequestsCarriesReasoningThrough:
    def test_display_reasoning_is_one_combined_string_not_per_spec(self):
        """The final display block the frontend receives gets a single
        top-level `reasoning` string (carried straight from
        dr["reasoning"]) alongside documentation_requirements, which stays
        a plain list of strings -- NOT an object per requirement."""
        state = {
            "final_output": {
                "document_requests": [{
                    "document_type": "Title Fee Sheet",
                    "reasoning": "No Title Fee Sheet has been submitted; both of these requirements are fully outstanding until one is received.",
                    "specifications": [
                        {"text": "Must show itemized fees"},
                        {"text": "Must be dated within 90 days"},
                    ],
                    "satisfied_specifications": [],
                }],
            },
        }
        cmd = style_document_requests.func(
            styled_displays=[{
                "document_type": "Title Fee Sheet",
                "display": {
                    "document_heading": "Title Fee Sheet",
                    "documentation_requirements": ["some LLM paraphrase"],
                    "reason_for_requirement": ["Required for all transactions"],
                    "review_notes": [],
                    "satisfied_requirements": [],
                },
            }],
            tool_call_id="t1",
            state=state,
        )
        doc_requests = cmd.update["final_output"]["document_requests"]
        display = doc_requests[0]["display"]
        assert display["reasoning"] == (
            "No Title Fee Sheet has been submitted; both of these "
            "requirements are fully outstanding until one is received."
        )
        reqs = display["documentation_requirements"]
        assert reqs == ["Verify itemized fees.", "Confirm dated within 90 days."]
        assert all(isinstance(r, str) for r in reqs)

    def test_no_reasoning_key_when_document_has_none(self):
        """Graceful degradation / fully-satisfied documents: if
        dr["reasoning"] was never set (no open specs, or generation never
        ran), display["reasoning"] is omitted entirely -- never a crash,
        never an empty-string placeholder cluttering the output."""
        state = {
            "final_output": {
                "document_requests": [{
                    "document_type": "Credit Report",
                    "specifications": [{"text": "Must be dated within 90 days"}],
                    "satisfied_specifications": [],
                }],
            },
        }
        cmd = style_document_requests.func(
            styled_displays=[{
                "document_type": "Credit Report",
                "display": {
                    "document_heading": "Credit Report",
                    "documentation_requirements": [],
                    "reason_for_requirement": [],
                    "review_notes": [],
                    "satisfied_requirements": [],
                },
            }],
            tool_call_id="t1",
            state=state,
        )
        doc_requests = cmd.update["final_output"]["document_requests"]
        display = doc_requests[0]["display"]
        assert "reasoning" not in display
        assert display["documentation_requirements"] == ["Confirm dated within 90 days."]
