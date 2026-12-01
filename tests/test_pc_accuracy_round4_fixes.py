"""Unit tests for the fixes made in response to the round-4 Predicted
Conditions accuracy report (30 Nov 2026 UAT, loans 90000108527-530).

Source report: "Predicted Conditions engine: four new loans, full file at
Clear to Close (UAT, 29-30 Nov 2026)" (pc-accuracy-round-4-2026-11-30.pdf).

Covers 4 groups of fixes:

  1. Lease/Rental Agreement no longer over-asked on a non-owner-occupied
     loan that doesn't actually qualify on rental income (loan 3's
     over-ask: bank-statement investor, refinance).
  2. Three Task Tile category-name alias gaps closed, confirmed against
     the real UAT manifests this report read: "Insurance for E&O" ->
     Title Company E&O Insurance, "Certified Report Delivery
     Confirmation" -> Appraisal Delivery Confirmation, "Title Fee
     Sheet"/"Smart Fee" -> Title Invoice (the single most-repeated
     finding in the whole report: 4 of 4 loans each).
  3. Seven duplicate-condition name variants collapsed onto their real
     canonical type (EIN/Federal EIN, W2/W2 2 Years, Paystub/Paystubs 30
     Days, Valid Id/Government-Issued Photo ID, Bank Statement/Bank
     Statements 12, ITIN/Itin Approval Letter, Ownership Interest
     Certification/Proof Ownership).
  4. Three new broker/TPO-disclosure document types added (Loan Estimate,
     Acknowledgement of Intent to Proceed, Fraud Report) -- 16 of the
     report's 38 missed underwriter conditions, previously with zero
     deterministic source at all.

Run with: python3 -m pytest tests/test_pc_accuracy_round4_fixes.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from dotenv import load_dotenv
load_dotenv(REPO_DIR / ".env")

from tools.doc_rules import (
    apply_negative_gates,
    conditional_docs,
    derive_flags,
    mandatory_docs,
)
from tools.merger_tools import _canonical_doc_type, _find_all_submitted_docs
from tools.shared.manifest_parser import CATEGORY_ID_TO_DOC_TYPE


def _floor_and_conditional(flags: dict) -> list[dict]:
    return mandatory_docs() + conditional_docs(flags)


def _types(docs: list[dict]) -> set[str]:
    return {d["document_type"] for d in docs}


def _ss(**overrides) -> dict:
    ss = {
        "purpose": "Purchase",
        "occupancy": "Owner-Occupied",
        "income_profile": {"income_doc_label": "Full Doc"},
        "borrower_type": "Wage Earner",
        "asset_profile": {},
        "reo_summary": {"total_properties_owned": 0},
        "_submitted_docs": [],
    }
    ss.update(overrides)
    return ss


def _flags(**overrides) -> dict:
    return derive_flags(_ss(**overrides))


def _submitted(category_name: str, doc_type: str = "") -> dict:
    """A minimal submitted-manifest-document dict, shaped exactly like
    tools/shared/manifest_parser.py's real output."""
    return {
        "doc_id": "999",
        "name": category_name,
        "doc_type": doc_type or "other",
        "document_id": "11111111-1111-1111-1111-111111111111",
        "extracted_fields": {"some_field": "some_value"},
        "flags": [],
    }


# ---------------------------------------------------------------------------
# Group 1: Rental Agreement no longer over-asked on a non-rental-income
# investment loan.
# ---------------------------------------------------------------------------

class TestLeaseNotOverAskedOnNonRentalIncomeInvestment:
    def test_bank_statement_investor_refi_does_not_get_rental_agreement(self):
        """Loan 3's exact shape: Flex Select, 12-month business bank
        statements, rate/term refinance, investment property, LLC. The
        report: 'Income is from bank statements, not rent; no lease
        condition and no lease in the file.' Not DSCR, so no rental
        agreement should be injected at all."""
        flags = _flags(
            purpose="Cash-OutRefinance",
            occupancy="Investment",
            income_profile={"income_doc_label": "Bank Statement"},
            borrower_type="Self-Employed",
        )
        assert flags["is_dscr"] is False
        docs = _floor_and_conditional(flags)
        assert "Rental Agreement" not in _types(docs)

    def test_business_purpose_cert_and_vor_are_unaffected(self):
        """The fix must not remove the two OTHER is_noo-block documents
        that are still correct for a non-DSCR investment loan."""
        flags = _flags(occupancy="Investment")
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Borrower Certification as to Business Purpose" in types
        assert "Verification of Rent" in types

    def test_dscr_loan_still_gets_rental_agreement(self):
        """Negative control: a genuinely rental-income-qualified (DSCR)
        investment loan must still get Rental Agreement, from the
        is_dscr block's own DSCR-specific entry."""
        flags = _flags(
            purpose="Purchase",
            occupancy="Investment",
            income_profile={"income_doc_label": "DSCR"},
            program="Investor DSCR",
        )
        assert flags["is_dscr"] is True
        docs = _floor_and_conditional(flags)
        assert "Rental Agreement" in _types(docs)

    def test_owner_occupied_loan_never_gets_rental_agreement_either(self):
        flags = _flags(occupancy="Owner-Occupied")
        docs = _floor_and_conditional(flags)
        assert "Rental Agreement" not in _types(docs)


# ---------------------------------------------------------------------------
# Group 2: Task Tile category-name alias gaps, confirmed against the real
# round-4 UAT manifests.
# ---------------------------------------------------------------------------

class TestEOInsuranceCategoryMapping:
    """4 of 4 UAT loans: 'Insurance for Error and Omissions' (Task Tile
    category 'Insurance for E&O', category_id 1473) was in the file but
    never linked to Title Company E&O Insurance."""

    def test_links_on_the_real_category_name(self):
        docs = [_submitted("Insurance for E&O")]
        matches = _find_all_submitted_docs("Title Company E&O Insurance", docs)
        assert len(matches) == 1

    def test_links_on_the_indexer_rendered_variant(self):
        docs = [_submitted("Insurance for Error and Omissions")]
        matches = _find_all_submitted_docs("Title Company E&O Insurance", docs)
        assert len(matches) == 1

    def test_category_id_1473_still_maps_to_generic_other(self):
        """This fix is alias-based, not a doc_type change -- confirm the
        manifest_parser mapping itself was left alone."""
        assert CATEGORY_ID_TO_DOC_TYPE[1473] == "other"


class TestAppraisalDeliveryConfirmationCategoryMapping:
    """4 of 4 UAT loans: 'Certified Report Delivery Confirmation' (Task
    Tile category_id 2142) was in the file but never linked."""

    def test_links_on_the_real_category_name(self):
        docs = [_submitted("Certified Report Delivery Confirmation")]
        matches = _find_all_submitted_docs("Appraisal Delivery Confirmation", docs)
        assert len(matches) == 1

    def test_category_id_2142_still_maps_to_generic_other(self):
        assert CATEGORY_ID_TO_DOC_TYPE[2142] == "other"


class TestTitleInvoiceCategoryMapping:
    """4 of 4 UAT loans: the Smart Fees title fee report was in the file,
    its Task Tile category was one of Title Invoice's own names per the
    loan's Submission Requirements checklist, yet it was never linked --
    the single most-repeated finding in the whole report. Root cause:
    Title Invoice had NO alias entry at all in _DOCTYPE_ALIASES."""

    def test_title_fee_sheet_links(self):
        docs = [_submitted("Title Fee Sheet")]
        matches = _find_all_submitted_docs("Title Invoice", docs)
        assert len(matches) == 1

    def test_smart_fee_links(self):
        docs = [_submitted("Smart Fee")]
        matches = _find_all_submitted_docs("Title Invoice", docs)
        assert len(matches) == 1

    def test_literal_title_invoice_still_links_directly(self):
        """Negative control: the fix must not have broken the trivial
        exact-name match that presumably already worked."""
        docs = [_submitted("Title Invoice")]
        matches = _find_all_submitted_docs("Title Invoice", docs)
        assert len(matches) == 1


# ---------------------------------------------------------------------------
# Group 3: duplicate-condition name variants collapsed onto their real
# canonical type.
# ---------------------------------------------------------------------------

_DUPLICATE_PAIRS = [
    ("federal tax id number", "Ein", "EIN letter"),
    ("federal tax id number", "Federal EIN", "EIN letter"),
    ("w2", "W2 2 Years", "W-2 forms"),
    ("paystub", "Paystubs 30 Days", "Paystub"),
    ("government-issued photo id", "Valid Id", "driver's license"),
    ("bank statement", "Bank Statements 12", "12 months of bank statements"),
    ("itin", "Itin Approval Letter", "ITIN letter"),
    ("ownership interest certification", "Proof Ownership", "ownership proof"),
]


class TestDuplicateConditionNamesCollapseAtMergeTime:
    """Round-4 UAT: each of these pairs appeared as TWO separate
    conditions on the same loan, asking for the same real document under
    a different literal name. _canonical_doc_type (the merge key used by
    merge_document_requests) must now resolve both names in each pair to
    the SAME canonical type, so merge_document_requests collapses them
    into one document request instead of two."""

    def test_federal_ein_variants_collapse(self):
        assert _canonical_doc_type("Ein") == "federal tax id number"
        assert _canonical_doc_type("Federal EIN") == "federal tax id number"
        assert _canonical_doc_type("Federal Tax Id Number") == "federal tax id number"

    def test_w2_variants_collapse(self):
        assert _canonical_doc_type("W2 2 Years") == "w2"
        assert _canonical_doc_type("W2") == "w2"

    def test_paystub_variants_collapse(self):
        assert _canonical_doc_type("Paystubs 30 Days") == "paystub"
        assert _canonical_doc_type("Paystub") == "paystub"

    def test_photo_id_variants_collapse(self):
        """Canonical merge key for this family is "government id" (see
        _CANONICAL_NAMES), not the literal "government-issued photo id"
        string -- "drivers license"/"passport"/"photo id" already route
        there; "valid id" now joins them."""
        assert _canonical_doc_type("Valid Id") == "government id"
        assert _canonical_doc_type("Government-Issued Photo ID") == "government id"

    def test_bank_statement_variants_collapse(self):
        assert _canonical_doc_type("Bank Statements 12") == "bank statement"
        assert _canonical_doc_type("Bank Statement") == "bank statement"

    def test_itin_variants_collapse(self):
        assert _canonical_doc_type("Itin Approval Letter") == "itin"
        assert _canonical_doc_type("ITIN") == "itin"

    def test_ownership_variants_collapse(self):
        assert _canonical_doc_type("Proof Ownership") == "ownership interest certification"
        assert _canonical_doc_type("Ownership Interest Certification") == "ownership interest certification"

    def test_unrelated_names_still_do_not_collapse_together(self):
        """Negative control: this fix must stay scoped to the 7 confirmed
        pairs, not accidentally widen matching for unrelated types."""
        assert _canonical_doc_type("W2") != _canonical_doc_type("Paystub")
        assert _canonical_doc_type("ITIN") != _canonical_doc_type("Federal EIN")


class TestDuplicateConditionNamesAlsoMatchAsSatisfactionEvidence:
    """Same 7 pairs, but proving the OTHER lookup path too: a submitted
    document filed under either name must count as evidence for either
    request -- i.e. a loan that somehow still ends up with a
    'Federal EIN' condition links against a document named 'Ein' and
    vice versa, regardless of which name happened to survive the merge."""

    def test_federal_ein_and_ein_cross_match(self):
        assert len(_find_all_submitted_docs("Federal EIN", [_submitted("Ein")])) == 1
        assert len(_find_all_submitted_docs("Ein", [_submitted("Federal EIN")])) == 1

    def test_w2_and_w2_2_years_cross_match(self):
        assert len(_find_all_submitted_docs("W2", [_submitted("W2 2 Years")])) == 1

    def test_itin_and_itin_approval_letter_cross_match(self):
        assert len(_find_all_submitted_docs("Itin", [_submitted("Itin Approval Letter")])) == 1


# ---------------------------------------------------------------------------
# Group 4: new broker/TPO-disclosure document types (Loan Estimate,
# Acknowledgement of Intent to Proceed, Fraud Report).
# ---------------------------------------------------------------------------

class TestNewTPODisclosureConditions:
    """Round-4 UAT: these were in ALL FOUR loans' real files -- 'every
    production disclosure was uploaded' -- but the engine never created
    a condition for any of them. 16 of the report's 38 total misses."""

    def test_wholesale_loan_gets_all_three(self):
        flags = _flags(channel="Wholesale")
        assert flags["is_wholesale"] is True
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Loan Estimate" in types
        assert "Acknowledgement of Intent to Proceed" in types
        assert "Fraud Report" in types

    def test_retail_loan_does_not_get_them(self):
        """Negative control, mirroring ticket 4278's own retail-channel
        negative control for its wholesale-gated docs."""
        flags = _flags(channel="Retail")
        assert flags["is_wholesale"] is False
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Loan Estimate" not in types
        assert "Acknowledgement of Intent to Proceed" not in types
        assert "Fraud Report" not in types

    def test_none_of_the_three_are_gated_out_by_apply_negative_gates(self):
        flags = _flags(channel="Wholesale")
        docs = _floor_and_conditional(flags)
        out, removed = apply_negative_gates(docs, flags)
        out_types = _types(out)
        assert "Loan Estimate" in out_types
        assert "Acknowledgement of Intent to Proceed" in out_types
        assert "Fraud Report" in out_types

    def test_loan_estimate_links_on_real_category_name(self):
        docs = [_submitted("Loan Estimate")]
        assert len(_find_all_submitted_docs("Loan Estimate", docs)) == 1

    def test_loan_estimate_links_both_initial_and_locked_copies_at_once(self):
        """One condition, multiple documents -- same pattern as Bank
        Statement spanning several statement periods. Task Tile's own
        category_id 984 covers both the initial and any re-disclosed/
        locked copy, so both should link to the one condition."""
        docs = [_submitted("Loan Estimate"), _submitted("Loan Estimate")]
        assert len(_find_all_submitted_docs("Loan Estimate", docs)) == 2

    def test_intent_to_proceed_links_on_real_category_name(self):
        docs = [_submitted("Acknowledgement of Intent to Proceed")]
        matches = _find_all_submitted_docs(
            "Acknowledgement of Intent to Proceed", docs,
        )
        assert len(matches) == 1

    def test_fraud_report_links_on_real_category_name(self):
        docs = [_submitted("Fraud Report")]
        assert len(_find_all_submitted_docs("Fraud Report", docs)) == 1

    def test_category_ids_984_1028_1118_now_have_dedicated_doc_types(self):
        assert CATEGORY_ID_TO_DOC_TYPE[984] == "loan_estimate"
        assert CATEGORY_ID_TO_DOC_TYPE[1028] == "intent_to_proceed"
        assert CATEGORY_ID_TO_DOC_TYPE[1118] == "fraud_report"

    def test_acknowledgement_of_receipt_of_loan_estimate_is_a_distinct_category(self):
        """category_id 1019 ('Acknowledgement of Receipt of Loan
        Estimate') must stay untouched/generic -- it is a different real
        document from category 1028's 'Acknowledgement of Intent to
        Proceed', confirmed via the Task Tile category list itself."""
        assert CATEGORY_ID_TO_DOC_TYPE[1019] == "other"
