"""Unit tests for the real-ClosingDate vs LoanEstimatedClosingDate split
(15 Dec 2026) that lets `loan_facts["closing_date"]` serve as a Note Date
proxy for document-freshness day-count specs, while a mere projection
still only ever surfaces as `loan_facts["closing_date_estimated"]`.

Background: `tools/shared/xml_parser.py`'s original "closing_date" field
map tried the real <ClosingDate> MISMO tag first, falling back to
<LoanEstimatedClosingDate> -- but both collapsed into one ambiguous value
downstream, so `tools/merger_tools.py::_build_reference_context` always
treated it as "just a projection, never usable for precise day-count
math" even on real production files (e.g. the Banjara loan) that genuinely
carry a real, scheduled <ClosingDate>. This file uses small, self-
contained synthetic XML (no local-only fixtures required, unlike
tests/test_closing_date_and_xml_context.py) to pin down the new behavior
unambiguously.

Run with: python3 -m pytest tests/test_closing_date_note_date_proxy.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from tools.shared.xml_parser import parse_mismo_xml, xml_to_loan_profile
from tools.merger_tools import _build_reference_context, _REFERENCE_BLOCK_TEMPLATE


_REAL_CLOSING_DATE_ONLY_XML = """<MESSAGE>
  <CLOSING_INFORMATION_DETAIL>
    <ClosingDate>2026-11-28</ClosingDate>
  </CLOSING_INFORMATION_DETAIL>
</MESSAGE>"""

_ESTIMATE_ONLY_XML = """<MESSAGE>
  <CLOSING_INFORMATION_DETAIL>
    <LoanEstimatedClosingDate>2026-12-15</LoanEstimatedClosingDate>
  </CLOSING_INFORMATION_DETAIL>
</MESSAGE>"""

_BOTH_PRESENT_XML = """<MESSAGE>
  <CLOSING_INFORMATION_DETAIL>
    <ClosingDate>2026-11-28</ClosingDate>
    <LoanEstimatedClosingDate>2026-11-28</LoanEstimatedClosingDate>
  </CLOSING_INFORMATION_DETAIL>
</MESSAGE>"""

_NEITHER_PRESENT_XML = """<MESSAGE>
  <TERMS_OF_LOAN>
    <LoanPurposeType>Purchase</LoanPurposeType>
  </TERMS_OF_LOAN>
</MESSAGE>"""


# ---------------------------------------------------------------------------
# Parser layer: closing_date_actual / closing_date_projected are resolved
# independently of each other and of the merged "closing_date".
# ---------------------------------------------------------------------------

class TestClosingDateActualVsProjectedParsing:
    def test_real_closing_date_populates_actual_only(self):
        parsed = parse_mismo_xml(_REAL_CLOSING_DATE_ONLY_XML)
        assert parsed.get("closing_date_actual") == "2026-11-28"
        assert parsed.get("closing_date_projected") is None
        # Merged/legacy field still works for any other existing caller.
        assert parsed.get("closing_date") == "2026-11-28"

    def test_estimate_only_populates_projected_only(self):
        parsed = parse_mismo_xml(_ESTIMATE_ONLY_XML)
        assert parsed.get("closing_date_actual") is None
        assert parsed.get("closing_date_projected") == "2026-12-15"
        assert parsed.get("closing_date") == "2026-12-15"

    def test_both_present_resolves_both_independently(self):
        """Real production shape (confirmed on the Banjara loan): both
        tags present with the same value -- both new fields must resolve,
        not just whichever the merged field happened to pick first."""
        parsed = parse_mismo_xml(_BOTH_PRESENT_XML)
        assert parsed.get("closing_date_actual") == "2026-11-28"
        assert parsed.get("closing_date_projected") == "2026-11-28"

    def test_neither_present_both_none(self):
        parsed = parse_mismo_xml(_NEITHER_PRESENT_XML)
        assert parsed.get("closing_date_actual") is None
        assert parsed.get("closing_date_projected") is None
        assert parsed.get("closing_date") is None

    def test_surfaced_in_xml_supplemental_of_loan_profile(self):
        profile = xml_to_loan_profile(_REAL_CLOSING_DATE_ONLY_XML)
        supplemental = profile["_xml_supplemental"]
        assert supplemental["closing_date_actual"] == "2026-11-28"
        assert supplemental["closing_date_projected"] is None


# ---------------------------------------------------------------------------
# _build_reference_context layer: loan_facts["closing_date"] (real) vs
# loan_facts["closing_date_estimated"] (projection), with real always
# taking priority and the two keys being mutually exclusive.
# ---------------------------------------------------------------------------

def _ctx_for(closing_date_actual=None, closing_date_projected=None) -> dict:
    scenario_summary = {
        "closing_date_actual": closing_date_actual,
        "closing_date_projected": closing_date_projected,
    }
    return _build_reference_context(scenario_summary, [])


class TestLoanFactsClosingDateSplit:
    def test_real_closing_date_surfaces_as_bare_closing_date_key(self):
        ctx = _ctx_for(closing_date_actual="2026-11-28")
        loan_facts = ctx["loan_facts"]
        assert loan_facts["closing_date"] == "2026-11-28"
        assert "closing_date_estimated" not in loan_facts

    def test_projection_only_surfaces_as_estimated_key(self):
        ctx = _ctx_for(closing_date_projected="2026-12-15")
        loan_facts = ctx["loan_facts"]
        assert loan_facts["closing_date_estimated"] == "2026-12-15"
        assert "closing_date" not in loan_facts

    def test_real_closing_date_wins_when_both_present(self):
        """Mirrors the real Banjara shape: ClosingDate and
        LoanEstimatedClosingDate both populated. The real value must win
        and the estimated key must be omitted entirely -- never both keys
        at once (would be redundant/confusing to the satisfaction LLM)."""
        ctx = _ctx_for(closing_date_actual="2026-11-28", closing_date_projected="2026-11-28")
        loan_facts = ctx["loan_facts"]
        assert loan_facts["closing_date"] == "2026-11-28"
        assert "closing_date_estimated" not in loan_facts

    def test_neither_present_omits_both_keys(self):
        ctx = _ctx_for()
        loan_facts = ctx.get("loan_facts", {})
        assert "closing_date" not in loan_facts
        assert "closing_date_estimated" not in loan_facts


# ---------------------------------------------------------------------------
# Prompt-template documentation: the LLM-facing caveat text must actually
# explain both keys, not just the old estimate-only caveat.
# ---------------------------------------------------------------------------

class TestReferenceBlockTemplateDocumentsBothKeys:
    def test_mentions_real_closing_date_as_note_date_proxy(self):
        assert "Note Date" in _REFERENCE_BLOCK_TEMPLATE
        assert "`closing_date`" in _REFERENCE_BLOCK_TEMPLATE

    def test_still_warns_against_day_count_math_on_estimate(self):
        assert "`closing_date_estimated`" in _REFERENCE_BLOCK_TEMPLATE
        assert "PROJECTION" in _REFERENCE_BLOCK_TEMPLATE


# ---------------------------------------------------------------------------
# Generalization (15 Dec 2026): other already-parsed MISMO/loan-profile
# fields newly exposed in loan_facts for cross-checking, alongside the
# ClosingDate fix above -- note_rate, fico, dti. Each is backed by real
# spec text in data/canonical_doc_specs.json (see the comment in
# _build_reference_context for the specific specs cited).
# ---------------------------------------------------------------------------

def _ctx_for_numbers(numbers=None, credit=None) -> dict:
    scenario_summary = {
        "numbers": numbers or {},
        "credit": credit or {},
    }
    return _build_reference_context(scenario_summary, [])


class TestLoanFactsExposesRateFicoDti:
    def test_note_rate_exposed_when_present(self):
        ctx = _ctx_for_numbers(numbers={"note_rate": 6.75})
        assert ctx["loan_facts"]["note_rate"] == 6.75

    def test_note_rate_omitted_when_absent(self):
        ctx = _ctx_for_numbers(numbers={})
        assert "note_rate" not in ctx.get("loan_facts", {})

    def test_dti_exposed_when_present(self):
        ctx = _ctx_for_numbers(numbers={"DTI": 42.5})
        assert ctx["loan_facts"]["dti"] == 42.5

    def test_dti_omitted_when_absent(self):
        ctx = _ctx_for_numbers(numbers={})
        assert "dti" not in ctx.get("loan_facts", {})

    def test_fico_exposed_when_present(self):
        ctx = _ctx_for_numbers(credit={"fico": 712})
        assert ctx["loan_facts"]["fico"] == 712

    def test_fico_omitted_when_absent(self):
        ctx = _ctx_for_numbers(credit={})
        assert "fico" not in ctx.get("loan_facts", {})

    def test_all_three_together_do_not_clobber_each_other_or_closing_date(self):
        scenario_summary = {
            "numbers": {"note_rate": 6.75, "DTI": 42.5, "loan_amount": 500000},
            "credit": {"fico": 712},
            "closing_date_actual": "2026-11-28",
        }
        ctx = _build_reference_context(scenario_summary, [])
        loan_facts = ctx["loan_facts"]
        assert loan_facts["note_rate"] == 6.75
        assert loan_facts["dti"] == 42.5
        assert loan_facts["fico"] == 712
        assert loan_facts["loan_amount"] == 500000
        assert loan_facts["closing_date"] == "2026-11-28"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
