"""Tests for the 2026-12 loan-file input split:
``loan_file_xml`` (formatted/flat loan-data JSON) + ``mismo_xml`` (real
MISMO XML) as two separate, simultaneously-sendable fields, replacing the
old either/or single-field design (see
``tests/test_flat_loan_json_input.py`` for that prior design).

See ``tools/shared/xml_parser.py::build_loan_profile`` for the merge
contract this exercises:
  - Only one field present  -> behaves exactly like the old single-field
    ``xml_to_loan_profile`` call (full backward compatibility).
  - Both fields present     -> the ~16 canonical eligibility fields
    (FICO, LTV, CLTV, DTI/DSCR, loan amount, property value/type,
    occupancy, purpose, channel, citizenship, state/county, loan type,
    income_doc/borrower_type) always come from loan_file_xml; everything
    else (and all of ``_xml_supplemental``) comes from mismo_xml.

Run with: python3 -m pytest tests/test_mismo_xml_dual_input.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from dotenv import load_dotenv

load_dotenv(REPO_DIR / ".env")

import pytest

from tools.coborrower import _xml_borrower_names
from tools.scenario_tools import parse_loan_file
from tools.shared.xml_parser import build_loan_profile, xml_to_loan_profile

SAMPLE_FLAT_JSON: dict = {
    "FicoScore": 724,
    "LTV": 70,
    "CLTV": 70,
    "DTI": 41.2,
    "LoanAmount": 420000,
    "PropertyValue": 600000,
    "PropertyType": "SFR",
    "Occupancy": "Primary",
    "LoanPurpose": "Purchase",
    "IncomeDocType": "Bank Statements: 12 Mo.",
    "Channel": "wholesale",
    "BorrowerType": "Self-Employed",
    "Citizenship": "US Citizen",
    "State": "CA",
    "County": "Orange",
    "LoanType": "Conventional",
    "ReservesMonths": 0,
}

# Minimal but real MISMO structure -- enough to exercise loan_id (an
# XML-only field, no flat-JSON equivalent) and a DEAL-level LTV (so we can
# confirm the flat-JSON value wins over it when both are present).
SAMPLE_MISMO_XML = """<DEAL xmlns="http://www.mismo.org/residential/2009/schemas">
  <LOANS>
    <LOAN>
      <LOAN_IDENTIFIERS>
        <LOAN_IDENTIFIER>
          <LoanIdentifier>XML-ONLY-LOAN-ID-999</LoanIdentifier>
        </LOAN_IDENTIFIER>
      </LOAN_IDENTIFIERS>
      <TERMS_OF_LOAN>
        <LTVRatioPercent>99.99</LTVRatioPercent>
        <BaseLoanAmount>111111</BaseLoanAmount>
      </TERMS_OF_LOAN>
    </LOAN>
  </LOANS>
</DEAL>"""

_NYARKO_XML_PATH = REPO_DIR / "compiled_inputs/nyarko/loan.xml"
_requires_nyarko_case = pytest.mark.skipif(
    not _NYARKO_XML_PATH.exists(),
    reason="nyarko is a local-only, untracked real-loan-data fixture (not committed to git).",
)


class TestBuildLoanProfileSingleFieldBackCompat:
    """With only one of the two fields present, build_loan_profile must
    behave identically to the pre-split xml_to_loan_profile(single_field)
    call."""

    def test_loan_file_xml_only_matches_xml_to_loan_profile(self):
        combined = build_loan_profile(json.dumps(SAMPLE_FLAT_JSON), "")
        solo = xml_to_loan_profile(json.dumps(SAMPLE_FLAT_JSON))
        assert combined == solo

    def test_mismo_xml_only_matches_xml_to_loan_profile(self):
        combined = build_loan_profile("", SAMPLE_MISMO_XML)
        solo = xml_to_loan_profile(SAMPLE_MISMO_XML)
        assert combined == solo

    def test_loan_file_xml_still_auto_detects_raw_xml_when_sent_there(self):
        """Pre-split callers that send real XML text under loan_file_xml
        (with mismo_xml absent) must keep working unchanged."""
        combined = build_loan_profile(SAMPLE_MISMO_XML, "")
        assert combined["metadata"]["loan_number"] == "XML-ONLY-LOAN-ID-999"

    def test_neither_field_returns_parse_error(self):
        profile = build_loan_profile("", "")
        assert "parse_error" in profile


class TestBuildLoanProfileMergeWhenBothPresent:
    def test_canonical_fields_come_from_loan_file_xml(self):
        meta = build_loan_profile(json.dumps(SAMPLE_FLAT_JSON), SAMPLE_MISMO_XML)["metadata"]
        assert meta["fico"] == 724
        assert meta["ltv_pct"] == 70  # NOT the XML's 99.99
        assert meta["loan_amount"] == 420000  # NOT the XML's 111111
        assert meta["channel"] == "wholesale"
        assert meta["citizenship"] == "US Citizen"
        assert meta["property_type"] == "SFR"
        assert meta["occupancy"] == "Primary"
        assert meta["purpose"] == "Purchase"
        assert meta["income_doc"] == "Bank Statements: 12 Mo."
        assert meta["borrower_type"] == "Self-Employed"
        assert meta["state"] == "CA"
        assert meta["county"] == "Orange"
        assert meta["loan_type"] == "Conventional"

    def test_xml_only_fields_come_from_mismo_xml(self):
        """loan_number has no flat-JSON equivalent -- must come from the
        real XML even though loan_file_xml (JSON) was also supplied."""
        meta = build_loan_profile(json.dumps(SAMPLE_FLAT_JSON), SAMPLE_MISMO_XML)["metadata"]
        assert meta["loan_number"] == "XML-ONLY-LOAN-ID-999"

    def test_xml_supplemental_comes_from_mismo_xml(self):
        profile = build_loan_profile(json.dumps(SAMPLE_FLAT_JSON), SAMPLE_MISMO_XML)
        # The flat-JSON path's _xml_supplemental is always empty/minimal;
        # confirm we got the real XML's richer supplemental block instead
        # (identifiable via its raw_sections, which only real XML parsing
        # populates).
        assert profile["_xml_supplemental"]["raw_sections"]

    def test_json_side_parse_error_falls_back_to_xml_only(self):
        """A broken loan_file_xml shouldn't sink an otherwise-good
        mismo_xml."""
        profile = build_loan_profile("{not valid json nor xml", SAMPLE_MISMO_XML)
        assert "parse_error" not in profile
        assert profile["metadata"]["loan_number"] == "XML-ONLY-LOAN-ID-999"

    def test_xml_side_parse_error_falls_back_to_json_only(self):
        profile = build_loan_profile(json.dumps(SAMPLE_FLAT_JSON), "<not <valid< xml")
        assert "parse_error" not in profile
        assert profile["metadata"]["fico"] == 724

    @_requires_nyarko_case
    def test_merge_with_a_real_mismo_xml_fixture(self):
        real_xml = _NYARKO_XML_PATH.read_text(encoding="utf-8")
        profile = build_loan_profile(json.dumps(SAMPLE_FLAT_JSON), real_xml)
        assert "parse_error" not in profile
        meta = profile["metadata"]
        # Canonical fields still come from the flat JSON...
        assert meta["fico"] == 724
        assert meta["loan_amount"] == 420000
        # ...while real supplemental data (e.g. borrower identity) comes
        # from the real XML, which the flat JSON never carries.
        assert meta["borrower"]["last_name"]


class TestParseLoanFileToolWithBothFields:
    def test_tool_accepts_both_fields(self):
        state = {
            "loan_file_xml": json.dumps(SAMPLE_FLAT_JSON),
            "mismo_xml": SAMPLE_MISMO_XML,
        }
        cmd = parse_loan_file.func(state=state)
        meta = cmd.update["scenario_summary"]["_loan_profile"]["metadata"]
        assert meta["fico"] == 724
        assert meta["loan_number"] == "XML-ONLY-LOAN-ID-999"

    def test_tool_still_works_with_loan_file_xml_alone(self):
        state = {"loan_file_xml": json.dumps(SAMPLE_FLAT_JSON)}
        cmd = parse_loan_file.func(state=state)
        meta = cmd.update["scenario_summary"]["_loan_profile"]["metadata"]
        assert meta["fico"] == 724

    def test_tool_works_with_mismo_xml_alone(self):
        state = {"mismo_xml": SAMPLE_MISMO_XML}
        cmd = parse_loan_file.func(state=state)
        meta = cmd.update["scenario_summary"]["_loan_profile"]["metadata"]
        assert meta["loan_number"] == "XML-ONLY-LOAN-ID-999"

    def test_tool_graceful_no_op_when_neither_field_present(self):
        cmd = parse_loan_file.func(state={})
        assert cmd.update["scenario_summary"]["_loan_profile"] == {"metadata": {}}

    def test_tool_does_not_crash_when_loan_file_xml_is_a_dict(self):
        """Real production payloads send loan_file_xml as a dict (not a
        JSON string) -- parse_mismo_xml must not be called with it
        directly (it only accepts XML text)."""
        state = {"loan_file_xml": SAMPLE_FLAT_JSON}
        cmd = parse_loan_file.func(state=state)
        assert cmd.update["scenario_summary"]["_loan_profile"]["metadata"]["fico"] == 724


class TestCoborrowerXmlNamesPrefersMismoXml:
    def test_prefers_mismo_xml_over_loan_file_xml(self):
        state = {
            "loan_file_xml": json.dumps(SAMPLE_FLAT_JSON),  # never carries names
            "mismo_xml": SAMPLE_MISMO_XML,  # also carries none here, but is the field checked first
        }
        # Doesn't raise, and doesn't crash on the dict-shaped loan_file_xml
        # fallback path either.
        names = _xml_borrower_names(state)
        assert isinstance(names, list)

    def test_falls_back_to_loan_file_xml_when_mismo_xml_absent(self):
        state = {"loan_file_xml": SAMPLE_MISMO_XML}
        names = _xml_borrower_names(state)
        assert isinstance(names, list)

    def test_flat_json_loan_file_xml_with_no_mismo_xml_yields_no_names(self):
        state = {"loan_file_xml": SAMPLE_FLAT_JSON}
        assert _xml_borrower_names(state) == []
