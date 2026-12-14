"""Unit tests for the fixes made in response to the round-6 Predicted
Conditions accuracy report (7 Dec 2026 UAT, re-test of loans
90000108527-530 after the round-5/3 Dec fixes).

Source report: "PC-Accuracy-Round-6-2026-12-07.pdf".

Covers the "all carded items" scope (SBIQ-4275, SBIQ-4276, SBIQ-3967),
recall misses explicitly excluded per user direction:

  1. SBIQ-4275 (Loan 4): "Current Lease Agreement" linked a document but
     ticked 0 characteristics / showed empty document_ids live, even
     though the in-file Rental Agreement genuinely matches the subject
     property. Root cause was two compounding bugs in the subject-property
     address-scoping path (tools/merger_tools.py's
     _filter_to_subject_property / _is_subject_property_doc / _address_key):

       a. tools/shared/xml_parser.py's flat loan-JSON parser
          (_flat_loan_json_to_profile) never mapped the real
          "PropertyAddress" key into metadata["property_address"] at all
          -- it was hardcoded to None despite the key being present (with
          a correct value) in all 4 round-6 UAT loans' loan_file_xml. This
          made scenario_summary["property"]["address"] fall through to
          scenario_tools.py's "unknown" sentinel default for EVERY loan
          using this input shape, which includes all 4 of these.

       b. merger_tools.py's _filter_to_subject_property treated the
          literal string "unknown" as a real, comparable address instead
          of recognizing it as the project-wide "field not resolved"
          sentinel (used pervasively in scenario_tools.py) -- so a
          genuinely-matching document's real address could never equal
          the word "unknown" and got wrongly excluded, instead of safely
          skipping the filter (as happens for a merely-empty address).

     Also covers two earlier-fixed layers in the same filtering path that
     this round's fixes depend on / must not regress:

       c. _address_key()'s old "join every dict value" flattening, which
          for a {city, state, zipCode, address1, ...} shaped address
          silently dropped the real street line if other keys preceded it
          in insertion order.
       d. _address_key()'s lack of ordinal-suffix normalization ("44th"
          vs "44"), which caused a real regression on loan 2's Property
          Tax Certificate when property-tax scoping was first added.

  2. SBIQ-4276 (Loan 3): Property Tax Certificate wrong-linked an
     out-of-state (AZ) "Property Tax" document instead of the correct
     in-state "Tax Cert" document for the subject property. Fixed by
     adding "property tax certificate" to _PROPERTY_SCOPED_TYPES (riding
     on the same address-matching fixes above).

  3. SBIQ-3967 (Loans 1, 3, 4): Title Invoice / Title Fee Sheet / Smart
     Fee condition asked even though the file has the real document --
     it's indexed under the single-word Task Tile category name
     "SmartFees" (no space), never matched by the existing space-
     containing "smart fee" substring token. Fixed in TWO separate,
     independently-required places:
       a. doc_rules.py's _TITLE_INVOICE_EVIDENCE_TOKENS (substring-match
          evidence gate -- controls whether the condition is suppressed
          as already-satisfied).
       b. merger_tools.py's _DOCTYPE_ALIASES["title fee sheet"] (exact-
          match alias set -- controls whether the submitted doc actually
          LINKS as the satisfying document_id).

Run with: python3 -m pytest tests/test_pc_accuracy_round6_fixes.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from dotenv import load_dotenv
load_dotenv(REPO_DIR / ".env")

import json

from tools.doc_rules import _TITLE_INVOICE_EVIDENCE_TOKENS
from tools.merger_tools import (
    _DOCTYPE_ALIASES,
    _PROPERTY_SCOPED_TYPES,
    _address_key,
    _filter_to_subject_property,
)
from tools.shared.xml_parser import xml_to_loan_profile


class TestFlatJsonPropertyAddressMapping:
    """(a): the flat loan-JSON parser must actually read "PropertyAddress"
    into metadata["property_address"] when the key is present."""

    def test_property_address_maps_when_present(self):
        flat = {
            "FicoScore": 724, "LTV": 70, "CLTV": 70, "DTI": 41.2,
            "State": "CA", "County": "Orange",
            "PropertyAddress": "1321 ASTER DR",
        }
        meta = xml_to_loan_profile(flat)["metadata"]
        assert meta["property_address"] == "1321 ASTER DR"

    def test_property_address_still_none_when_absent(self):
        """Backward compatibility: a flat payload with no "PropertyAddress"
        key at all must still default to None, not raise or invent a
        value -- same contract as every other optional flat-shape field."""
        flat = {
            "FicoScore": 724, "LTV": 70, "CLTV": 70, "DTI": 41.2,
            "State": "CA", "County": "Orange",
        }
        meta = xml_to_loan_profile(flat)["metadata"]
        assert meta["property_address"] is None


class TestUnknownSentinelDoesNotBreakPropertyScoping:
    """(b): scenario_tools.py's "unknown" sentinel for an unresolved
    property address must behave exactly like a missing/empty address in
    _filter_to_subject_property -- i.e. skip filtering entirely -- not get
    compared as if it were a real address."""

    def _sdoc(self, name, address):
        return {
            "name": name, "doc_type": "other",
            "extracted_fields": {"propertyAddress": address},
        }

    def test_unknown_subject_address_does_not_filter_out_real_match(self):
        docs = [self._sdoc("Rental Agreement", "1321 Aster Dr")]
        scenario = {"property": {"address": "unknown"}}
        filtered = _filter_to_subject_property(docs, "rental agreement", scenario)
        assert len(filtered) == 1

    def test_unknown_subject_address_case_insensitive(self):
        docs = [self._sdoc("Hazard Insurance", "123 Main St")]
        scenario = {"property": {"address": "Unknown"}}
        filtered = _filter_to_subject_property(docs, "hazard insurance", scenario)
        assert len(filtered) == 1

    def test_real_mismatched_address_still_filters_when_subject_known(self):
        """Sanity: the "unknown" normalization must not disable real
        filtering when the subject address genuinely IS known and
        genuinely doesn't match."""
        docs = [self._sdoc("Hazard Insurance", "456 Other St, Springfield, IL")]
        scenario = {"property": {"address": "123 Main St, Springfield, IL"}}
        filtered = _filter_to_subject_property(docs, "hazard insurance", scenario)
        assert filtered == []


class TestAddressKeyDictFlatteningAndOrdinalFixes:
    """(c)/(d): _address_key() must prefer an explicit street-line key over
    insertion-order-first dict values, and must normalize ordinal suffixes
    before truncating to tokens."""

    def test_prefers_street_key_over_earlier_dict_keys(self):
        """Tasktile's typical propertyAddress shape puts city/state/zip
        BEFORE address1 in insertion order -- the real street line must
        still be the key, not the city/state/zip prefix."""
        addr = {
            "city": "Antioch", "state": "California", "zipCode": "94509",
            "address1": "1321 Aster Dr",
        }
        assert _address_key(addr) == _address_key("1321 Aster Dr")

    def test_falls_back_to_joined_values_when_no_street_key_present(self):
        addr = {"foo": "123", "bar": "Main St"}
        # No recognized street-line key -- old behavior (join all values)
        # must still be the fallback, not an empty/crashing result.
        assert _address_key(addr) != ""

    def test_ordinal_suffix_normalized(self):
        assert _address_key("934 44th Street 1") == _address_key("934 44 Street 1")

    def test_different_streets_still_distinguished(self):
        assert _address_key("1321 Aster Dr") != _address_key("1321 Maple Dr")


class TestPropertyTaxCertificateScoping:
    """SBIQ-4276 (Loan 3): Property Tax Certificate must be subject-
    property-scoped, same mechanism as Hazard Insurance/Flood/Rental
    Agreement."""

    def test_property_tax_certificate_is_scoped_type(self):
        assert "property tax certificate" in _PROPERTY_SCOPED_TYPES

    def test_out_of_state_tax_bill_filtered_out(self):
        docs = [{
            "name": "Property Tax", "doc_type": "other",
            "extracted_fields": {"propertyAddress": "2925 W Barrel Dr, Tucson, AZ"},
        }]
        scenario = {"property": {"address": "15785 Mandan Rd, Apple Valley, CA"}}
        filtered = _filter_to_subject_property(docs, "property tax certificate", scenario)
        assert filtered == []

    def test_matching_tax_cert_kept(self):
        docs = [{
            "name": "Tax Cert", "doc_type": "other",
            "extracted_fields": {"propertyAddress": "15785 Mandan Rd, Apple Valley, CA"},
        }]
        scenario = {"property": {"address": "15785 Mandan Rd, Apple Valley, CA"}}
        filtered = _filter_to_subject_property(docs, "property tax certificate", scenario)
        assert len(filtered) == 1


class TestSmartFeesAliasForTitleInvoice:
    """SBIQ-3967: real Task Tile category name "SmartFees" (one word) must
    be recognized both as suppression evidence (doc_rules.py) and as the
    actual linking alias (merger_tools.py) -- confirmed as two separate,
    independently-required mechanisms."""

    def test_smartfees_in_evidence_tokens(self):
        assert any("smartfees" in t for t in _TITLE_INVOICE_EVIDENCE_TOKENS)

    def test_smartfees_in_doctype_aliases(self):
        assert "smartfees" in _DOCTYPE_ALIASES["title fee sheet"]
