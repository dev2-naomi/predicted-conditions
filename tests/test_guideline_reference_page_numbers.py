"""Unit tests for page numbers on `guideline_reference` citations
(tools/doc_rules.py's `_guideline_citation()` / `_guidelines_page_for_heading()`
/ `_load_guidelines_page_index()`).

Added 10 Dec 2026 per user request: "could we add the page number for the
guideline reference that we are using?"

data/guidelines.md is a markdown conversion of the real PDF underwriting
guidelines, and the conversion kept the PDF's own page-footer text verbatim
("Page **N** of **130**", one per page, 130 total, strictly increasing) --
this is what lets a real page number be recovered for a citation instead of
guessing one. Two lookup passes, in order:
  1. Body text: a section heading rendered as its own bold line (optionally
     bulleted), using the nearest PRECEDING page-footer (content after
     "Page N of 130" is on page N+1 -- the footer marks page N's END, not
     N+1's start).
  2. Table of contents: a "HEADING .......... PAGE" dotted-leader line, for
     any heading with no standalone bold run in the body.
Confirmed 100% coverage (103/103) against every heading actually cited
anywhere in data/canonical_doc_specs.json or doc_rules.py's hardcoded
citations. A heading with no confirmed page (e.g. a masterlist-sourced
citation, which has no page concept at all) is cited by name alone -- never
a fabricated page number.

Run with: python3 -m pytest tests/test_guideline_reference_page_numbers.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from dotenv import load_dotenv
load_dotenv(REPO_DIR / ".env")

from tools.doc_rules import (
    _guideline_citation,
    _guidelines_page_for_heading,
    _load_guidelines_page_index,
    _masterlist_human_citation,
    guideline_source_reference,
)


class TestGuidelinesPageIndexCalibration:
    """Spot-check real, known heading/page pairs confirmed by cross-
    referencing data/guidelines.md's own table of contents against its
    body text -- not just internal self-consistency."""

    def test_credit_report_page(self):
        # TOC: "CREDIT REPORT ... 42"; confirmed independently via the
        # body's "**CREDIT REPORT**" heading immediately after the "Page
        # 41 of 130" footer.
        assert _guidelines_page_for_heading("CREDIT REPORT") == 42

    def test_zero_tolerance_fraud_page_calibrates_footer_offset(self):
        # TOC: "ZERO TOLERANCE – FRAUD ... 11"; this heading appears right
        # after the "Page 10 of 130" footer -- confirms content after a
        # footer is on page N+1, not page N.
        assert _guidelines_page_for_heading("ZERO TOLERANCE – FRAUD") == 11

    def test_case_and_whitespace_insensitive(self):
        assert (
            _guidelines_page_for_heading("credit report")
            == _guidelines_page_for_heading("CREDIT REPORT")
            == _guidelines_page_for_heading("  Credit   Report  ")
        )

    def test_trailing_colon_in_body_heading_handled(self):
        # Body has "**ELIGIBLE TRADELINES:**" (colon inside the bold run).
        assert _guidelines_page_for_heading("ELIGIBLE TRADELINES") is not None

    def test_doubled_internal_whitespace_in_toc_handled(self):
        # TOC line has "WRITTEN VERIFICATION OF EMPLOYMENT (WVOE)  (ALT DOC)"
        # with a doubled space before "(ALT DOC)"; canonical_doc_specs.json
        # cites it with a single space -- both must resolve to the same page.
        assert _guidelines_page_for_heading(
            "WRITTEN VERIFICATION OF EMPLOYMENT (WVOE) (ALT DOC)"
        ) == 74

    def test_bulleted_body_heading_handled(self):
        # Body has "- **Personal Guaranty** " (bullet-prefixed, mixed case,
        # not a standalone "**HEADING**" line like most others).
        assert _guidelines_page_for_heading("Personal Guaranty") is not None

    def test_unknown_heading_returns_none_not_fabricated(self):
        assert _guidelines_page_for_heading("THIS HEADING DOES NOT EXIST") is None

    def test_empty_heading_returns_none(self):
        assert _guidelines_page_for_heading("") is None

    def test_full_canonical_doc_specs_coverage(self):
        """Every heading actually cited anywhere in
        data/canonical_doc_specs.json must resolve to a real page -- this
        is the complete-coverage guarantee the feature was built to meet,
        not just a few spot checks."""
        specs = json.load(open(REPO_DIR / "data" / "canonical_doc_specs.json"))
        used_headings: set[str] = set()
        for v in specs.values():
            if not isinstance(v, dict):
                continue
            used_headings.update(v.get("source_headings") or [])
            for item in v.get("items", []):
                h = item.get("heading")
                if h:
                    used_headings.add(h)
        unmatched = [h for h in used_headings if _guidelines_page_for_heading(h) is None]
        assert unmatched == [], f"headings with no resolvable page: {unmatched}"

    def test_index_is_cached(self):
        assert _load_guidelines_page_index() is _load_guidelines_page_index()


class TestGuidelineCitationFormatting:
    def test_single_heading_with_page(self):
        assert _guideline_citation("CREDIT REPORT") == (
            "NQM Funding, LLC Underwriting Guidelines: CREDIT REPORT (p. 42)"
        )

    def test_multiple_headings_each_get_their_own_page(self):
        cite = _guideline_citation(
            "CONDOMINIUM AND PUD PROJECT INSURANCE REQUIREMENTS", "CONDO PROJECTS"
        )
        assert "CONDOMINIUM AND PUD PROJECT INSURANCE REQUIREMENTS (p. 115)" in cite
        assert "CONDO PROJECTS (p. 115)" in cite
        assert cite.startswith("NQM Funding, LLC Underwriting Guidelines: ")

    def test_unresolvable_heading_cited_by_name_only(self):
        cite = _guideline_citation("THIS HEADING DOES NOT EXIST")
        assert cite == "NQM Funding, LLC Underwriting Guidelines: THIS HEADING DOES NOT EXIST"
        assert "(p." not in cite

    def test_mix_of_resolvable_and_unresolvable_headings(self):
        cite = _guideline_citation("CREDIT REPORT", "THIS HEADING DOES NOT EXIST")
        assert "CREDIT REPORT (p. 42)" in cite
        assert "THIS HEADING DOES NOT EXIST" in cite
        assert "THIS HEADING DOES NOT EXIST (p." not in cite


class TestGuidelineSourceReferenceIntegration:
    """guideline_source_reference() is the public entry point most of
    doc_rules.py's hardcoded citation sites and data/canonical_doc_specs.json
    coverage route through -- confirm the page number actually surfaces at
    that level, not just in the lower-level helpers."""

    def test_doc_type_covered_by_guidelines_gets_a_page(self):
        ref = guideline_source_reference("credit report")
        assert "(p." in ref

    def test_masterlist_only_doc_type_has_no_page_fabricated(self):
        """data/conditions_masterlist.json has no page concept at all --
        a masterlist-sourced citation must never carry a fabricated page
        number."""
        ref = guideline_source_reference("payoff statement")
        if ref:
            assert "(p." not in ref

    def test_masterlist_human_citation_unaffected(self):
        """Sanity: the page-number feature only touches guidelines.md-
        sourced citations, never the separate masterlist citation
        mechanism."""
        cite = _masterlist_human_citation("MC-0773")
        assert "(p." not in cite
        assert cite.startswith("NQM Funding, LLC Submission Requirements, Condition MC-0773")
