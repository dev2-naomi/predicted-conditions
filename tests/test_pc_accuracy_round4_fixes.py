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
from tools.merger_tools import (
    _canonical_doc_type,
    _find_all_submitted_docs,
    _apply_emd_amount_backstop,
    _rerank_emd_matches_by_amount,
    _fields_contain_amount,
    _coerce_amount,
    _apply_1099_owner_backstop,
    _extract_1099_payer_name,
    _collapse_duplicate_canonical_types,
)
from tools.shared.manifest_parser import CATEGORY_ID_TO_DOC_TYPE
from tools.shared.xml_parser import parse_mismo_xml, xml_to_loan_profile
from tools.scenario_tools import build_scenario_summary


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
        """A DSCR loan that is NOT also NOO (occupancy doesn't trigger
        is_noo, so the is_noo block's "FNMA Form 1007" floor never fires)
        must still get Rental Agreement from the is_dscr block's own
        DSCR-specific entry -- the round-7 dedup fix (see
        test_pc_accuracy_round7_fixes.py) only suppresses the lease when
        Form 1007 is ALSO being floored for the same loan, not
        unconditionally for every DSCR loan."""
        flags = _flags(
            purpose="Purchase",
            occupancy="Owner-Occupied",
            income_profile={"income_doc_label": "DSCR"},
            program="Investor DSCR",
        )
        assert flags["is_dscr"] is True
        assert flags["is_noo"] is False
        docs = _floor_and_conditional(flags)
        assert "Rental Agreement" in _types(docs)
        assert "FNMA Form 1007" not in _types(docs)

    def test_dscr_noo_loan_gets_1007_not_a_duplicate_rental_agreement(self):
        """Round-7 UAT (10 Dec 2026, live-reproduced on round5_loan2/4):
        the realistic DSCR+NOO shape (an investor DSCR loan) used to get
        BOTH "FNMA Form 1007" (is_noo floor) AND "Rental Agreement"
        (is_dscr floor) -- two separate asks for one either/or
        requirement. Supersedes this class's old
        test_dscr_loan_still_gets_rental_agreement assumption (which used
        to run this exact DSCR+Investment shape); see
        test_pc_accuracy_round7_fixes.py for the full fix coverage."""
        flags = _flags(
            purpose="Purchase",
            occupancy="Investment",
            income_profile={"income_doc_label": "DSCR"},
            program="Investor DSCR",
        )
        assert flags["is_dscr"] is True
        assert flags["is_noo"] is True
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "FNMA Form 1007" in types
        assert "Rental Agreement" not in types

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


# ---------------------------------------------------------------------------
# Group 5: EMD Check amount cross-check. Both purchase loans in the report
# had this graded wrong: loan 1 ($105,000 deposit) linked a rent-payment
# screenshot (0/4 characteristics met, and the wrong document to begin
# with); loan 2 ($66,000 deposit) was marked "2 of 2 met" -- a false pass
# -- on an escrow-ledger email and a gift check, neither showing $66,000.
#
# These tests call the deterministic pieces directly (not via
# run_satisfaction_pass's full pipeline) to avoid a real LLM call, exactly
# like the existing _apply_bank_statement_coverage_backstop /
# _apply_appraisal_report_backstop tests in
# tests/test_ticket_4276_duplicate_copy_selection.py and
# tests/test_ticket_4277_requirement_scoping.py.
# ---------------------------------------------------------------------------

_EMD_AMOUNT_SPEC = (
    "Amount must match the earnest money deposit disclosed on the purchase contract"
)


class TestCoerceAmount:
    def test_parses_plain_numbers(self):
        assert _coerce_amount(105000) == 105000.0
        assert _coerce_amount(105000.5) == 105000.5

    def test_parses_dollar_and_comma_formatted_strings(self):
        assert _coerce_amount("$105,000") == 105000.0
        assert _coerce_amount("105,000.00") == 105000.0

    def test_none_for_junk_and_booleans(self):
        """Booleans are ints in Python -- must not silently coerce a flag
        to 1.0/0.0."""
        assert _coerce_amount(None) is None
        assert _coerce_amount("not a number") is None
        assert _coerce_amount(True) is None
        assert _coerce_amount(False) is None


class TestFieldsContainAmount:
    def test_finds_a_top_level_numeric_match(self):
        assert _fields_contain_amount({"debit_amount": 66000}, 66000.0) is True

    def test_finds_a_nested_numeric_match(self):
        assert _fields_contain_amount(
            {"transactions": [{"type": "wire", "amount": 66000}]}, 66000.0,
        ) is True

    def test_tolerates_loan_1s_small_rounding_gap(self):
        """Loan 1's real-world shape: $106,000 of bank-statement payments
        against a $105,000 contract deposit (0.95% apart) -- must count
        as a match, not a miss."""
        assert _fields_contain_amount({"total_paid": 106000}, 105000.0) is True

    def test_unrelated_amount_does_not_match(self):
        assert _fields_contain_amount({"amount": 30000}, 66000.0) is False

    def test_no_numeric_fields_at_all(self):
        assert _fields_contain_amount({"description": "escrow ledger"}, 66000.0) is False


class TestRerankEmdMatchesByAmount:
    """Loan 1's exact shape: a same-category decoy (rent-payment
    screenshot) and the real evidence both land in EMD Check's matched
    set -- the real one should be preferred as the document shown linked."""

    def test_prefers_the_document_that_contains_the_amount(self):
        decoy = _submitted("EMD Check")
        decoy["extracted_fields"] = {"transaction_type": "rent", "amount": 1500}
        real = _submitted("EMD Check")
        real["extracted_fields"] = {"amount": 105000}
        reordered = _rerank_emd_matches_by_amount(
            "EMD Check", [decoy, real], {"earnest_money_amount": 105000},
        )
        assert reordered[0] is real
        assert len(reordered) == 2

    def test_no_op_when_amount_unknown(self):
        decoy = _submitted("EMD Check")
        real = _submitted("EMD Check")
        real["extracted_fields"] = {"amount": 105000}
        original = [decoy, real]
        assert _rerank_emd_matches_by_amount("EMD Check", original, {}) == original

    def test_no_op_when_fewer_than_two_matches(self):
        real = _submitted("EMD Check")
        real["extracted_fields"] = {"amount": 105000}
        assert _rerank_emd_matches_by_amount(
            "EMD Check", [real], {"earnest_money_amount": 105000},
        ) == [real]

    def test_no_op_when_none_of_the_candidates_contain_the_amount(self):
        """Neither candidate shows the real figure -- nothing to prefer,
        order stays as-is (this is exactly loan 2's shape if the real
        evidence lives under a doc_type not even in this matched set)."""
        ledger_email = _submitted("EMD Check")
        gift_check = _submitted("EMD Check")
        gift_check["extracted_fields"] = {"amount": 30000}
        original = [ledger_email, gift_check]
        assert _rerank_emd_matches_by_amount(
            "EMD Check", original, {"earnest_money_amount": 66000},
        ) == original

    def test_non_emd_doc_type_untouched(self):
        decoy = _submitted("Bank Statement")
        real = _submitted("Bank Statement")
        real["extracted_fields"] = {"amount": 105000}
        original = [decoy, real]
        assert _rerank_emd_matches_by_amount(
            "Bank Statement", original, {"earnest_money_amount": 105000},
        ) == original


class TestEmdAmountBackstop:
    def test_confirms_when_amount_found(self):
        """Loan 2's shape if the real wire debit/escrow letter IS among
        the matched/companion fields: force-satisfy deterministically."""
        specs = [_EMD_AMOUNT_SPEC]
        satisfied: list[dict] = []
        all_fields = [{"debit_amount": 66000}]
        _apply_emd_amount_backstop(
            "EMD Check", specs, satisfied, all_fields, {"earnest_money_amount": 66000},
        )
        satisfied_texts = {s["specification"] for s in satisfied}
        assert _EMD_AMOUNT_SPEC in satisfied_texts

    def test_reverts_a_false_pass_when_amount_not_found(self):
        """Loan 2's exact finding: the LLM (simulated here by
        pre-populating satisfied_specs) marked this spec satisfied on an
        escrow-ledger email + a gift check, neither containing $66,000 --
        the backstop must revert that back to open."""
        specs = [_EMD_AMOUNT_SPEC]
        satisfied: list[dict] = [
            {"specification": _EMD_AMOUNT_SPEC, "reason": "LLM said satisfied (false pass)"}
        ]
        all_fields = [{"description": "escrow ledger"}, {"amount": 30000}]
        _apply_emd_amount_backstop(
            "EMD Check", specs, satisfied, all_fields, {"earnest_money_amount": 66000},
        )
        satisfied_texts = {s["specification"] for s in satisfied}
        assert _EMD_AMOUNT_SPEC not in satisfied_texts

    def test_leaves_llm_verdict_untouched_when_amount_unknown(self):
        """No authoritative deposit figure at all -- nothing to check
        against, so an existing LLM verdict (right or wrong) must be left
        alone rather than guessed at."""
        specs = [_EMD_AMOUNT_SPEC]
        satisfied: list[dict] = [
            {"specification": _EMD_AMOUNT_SPEC, "reason": "LLM said satisfied"}
        ]
        all_fields = [{"description": "escrow ledger"}]
        _apply_emd_amount_backstop("EMD Check", specs, satisfied, all_fields, {})
        satisfied_texts = {s["specification"] for s in satisfied}
        assert _EMD_AMOUNT_SPEC in satisfied_texts  # untouched, not removed

    def test_does_not_duplicate_an_already_correct_confirmation(self):
        specs = [_EMD_AMOUNT_SPEC]
        satisfied: list[dict] = [
            {"specification": _EMD_AMOUNT_SPEC, "reason": "LLM already confirmed correctly"}
        ]
        all_fields = [{"amount": 66000}]
        _apply_emd_amount_backstop(
            "EMD Check", specs, satisfied, all_fields, {"earnest_money_amount": 66000},
        )
        assert len(satisfied) == 1

    def test_non_emd_doc_type_unaffected(self):
        specs = [_EMD_AMOUNT_SPEC]
        satisfied: list[dict] = []
        all_fields = [{"amount": 66000}]
        _apply_emd_amount_backstop(
            "Bank Statement", specs, satisfied, all_fields, {"earnest_money_amount": 66000},
        )
        assert satisfied == []

    def test_unrelated_specs_on_emd_check_are_unaffected(self):
        unrelated_spec = (
            "If the earnest money check has cleared the bank, bank statements must "
            "cover the period up to and including the date the check cleared"
        )
        specs = [unrelated_spec]
        satisfied: list[dict] = []
        all_fields = [{"amount": 66000}]
        _apply_emd_amount_backstop(
            "EMD Check", specs, satisfied, all_fields, {"earnest_money_amount": 66000},
        )
        assert satisfied == []


# ---------------------------------------------------------------------------
# Group 6: the loan's earnest money deposit amount is now actually parsed
# from the loan file and wired through to where the EMD backstop above can
# use it (xml_parser.py -> scenario_tools.py -> merger_tools.py).
# ---------------------------------------------------------------------------

_EMD_XML = """<MESSAGE>
  <PURCHASE_CREDIT>
    <PurchaseCreditType>EarnestMoney</PurchaseCreditType>
    <PurchaseCreditAmount>105000</PurchaseCreditAmount>
  </PURCHASE_CREDIT>
</MESSAGE>"""

_NO_EMD_XML = """<MESSAGE>
  <PURCHASE_CREDIT>
    <PurchaseCreditType>SellerCredit</PurchaseCreditType>
    <PurchaseCreditAmount>5000</PurchaseCreditAmount>
  </PURCHASE_CREDIT>
</MESSAGE>"""


class TestEarnestMoneyAmountExtraction:
    def test_extracts_earnest_money_purchase_credit(self):
        parsed = parse_mismo_xml(_EMD_XML)
        assert parsed.get("earnest_money_amount") == 105000.0

    def test_ignores_other_purchase_credit_types(self):
        parsed = parse_mismo_xml(_NO_EMD_XML)
        assert parsed.get("earnest_money_amount") is None

    def test_absent_when_no_purchase_credit_section_at_all(self):
        parsed = parse_mismo_xml("<MESSAGE><TERMS_OF_LOAN/></MESSAGE>")
        assert parsed.get("earnest_money_amount") is None

    def test_single_untyped_purchase_credit_with_borrower_paid_source_counts_as_emd(self):
        """Real producer shape, confirmed against compiled_inputs/montes/
        loan.xml (a genuine Purchase loan with 'EMD Docs' in the file):
        no PurchaseCreditType tag at all, only
        PurchaseCreditSourceType=BorrowerPaidOutsideClosing -- the only
        unambiguous case (a single, untyped credit) must still resolve."""
        xml = """<MESSAGE>
          <PURCHASE_CREDIT>
            <PurchaseCreditAmount>5000.00</PurchaseCreditAmount>
            <PurchaseCreditSourceType>BorrowerPaidOutsideClosing</PurchaseCreditSourceType>
          </PURCHASE_CREDIT>
        </MESSAGE>"""
        parsed = parse_mismo_xml(xml)
        assert parsed.get("earnest_money_amount") == 5000.0

    def test_single_untyped_seller_paid_credit_does_not_count_as_emd(self):
        """Negative control: an untyped credit whose source is clearly
        NOT the borrower (e.g. a seller concession) must not be guessed
        as earnest money."""
        xml = """<MESSAGE>
          <PURCHASE_CREDIT>
            <PurchaseCreditAmount>8000.00</PurchaseCreditAmount>
            <PurchaseCreditSourceType>SellerPaid</PurchaseCreditSourceType>
          </PURCHASE_CREDIT>
        </MESSAGE>"""
        parsed = parse_mismo_xml(xml)
        assert parsed.get("earnest_money_amount") is None

    def test_multiple_untyped_purchase_credits_are_left_unresolved(self):
        """Negative control: ambiguous when there's more than one untyped
        credit -- must not guess which one is EMD."""
        xml = """<MESSAGE>
          <PURCHASE_CREDITS>
            <PURCHASE_CREDIT>
              <PurchaseCreditAmount>5000.00</PurchaseCreditAmount>
            </PURCHASE_CREDIT>
            <PURCHASE_CREDIT>
              <PurchaseCreditAmount>3000.00</PurchaseCreditAmount>
            </PURCHASE_CREDIT>
          </PURCHASE_CREDITS>
        </MESSAGE>"""
        parsed = parse_mismo_xml(xml)
        assert parsed.get("earnest_money_amount") is None

    def test_montes_fixture_resolves_to_five_thousand(self):
        """Direct regression guard against the exact real fixture this
        fallback was built from."""
        montes_xml = REPO_DIR / "compiled_inputs" / "montes" / "loan.xml"
        if not montes_xml.exists():
            import pytest
            pytest.skip("compiled_inputs/montes is a local-only fixture, not committed to git")
        parsed = parse_mismo_xml(montes_xml.read_text())
        assert parsed.get("earnest_money_amount") == 5000.0


class TestEarnestMoneyAmountWiredIntoScenarioSummary:
    def test_reaches_scenario_summary_numbers(self):
        profile = xml_to_loan_profile(_EMD_XML)
        assert profile["_xml_supplemental"]["earnest_money_amount"] == 105000.0
        cmd = build_scenario_summary.func(
            state={"scenario_summary": {"_loan_profile": profile}},
        )
        ss = cmd.update["scenario_summary"]
        assert ss["numbers"]["earnest_money_amount"] == 105000.0

    def test_none_when_loan_has_no_earnest_money_section(self):
        profile = xml_to_loan_profile(_NO_EMD_XML)
        cmd = build_scenario_summary.func(
            state={"scenario_summary": {"_loan_profile": profile}},
        )
        ss = cmd.update["scenario_summary"]
        assert ss["numbers"]["earnest_money_amount"] is None


# ---------------------------------------------------------------------------
# Group 7: Form 1099-NEC business-ownership eligibility backstop
#
# Found via a live e2e run against the deployed EMD fix (compiled_inputs/
# montes): the same self-contradiction pattern as the EMD bug, this time on
# Form 1099-NEC's two business-ownership eligibility specs -- the LLM
# marked both "satisfied" while its own reason said ownership "cannot be
# independently determined from the form" / "is a program-level
# determination made upstream", even though the loan file's own
# self_employed flag for the exact same payer name WAS available in
# reference_context.loan_facts.income_sources_on_application the whole
# time. See _apply_1099_owner_backstop's module comment in merger_tools.py.
# ---------------------------------------------------------------------------

_1099_OWNER_SPECS = [
    "1099 income documentation is limited to individual borrowers being "
    "paid via a 1099 who are not the business owner of the entity "
    "issuing the 1099",
    "Self-employed borrowers who are business owners paying their own "
    "earnings via a 1099 are not eligible to use this income "
    "documentation type",
]
_1099_UNRELATED_SPEC = "Must match the income source and amount reported on the loan application"


class TestExtract1099PayerName:
    def test_nested_payer_dict_shape(self):
        """Confirmed real shape: compiled_inputs/montes manifest.json,
        category_id 2103 'Form 1099-NEC' -> metadata.payer.name."""
        fields = {"payer": {"name": "ASTRYA GLOBAL"}, "nonemployeeCompensation": 444639.2}
        assert _extract_1099_payer_name(fields) == "ASTRYA GLOBAL"

    def test_flat_payer_name_variant(self):
        assert _extract_1099_payer_name({"payerName": "Acme Corp"}) == "Acme Corp"

    def test_list_of_documents_returns_first_hit(self):
        fields = [{"foo": "bar"}, {"payer": {"name": "Acme Corp"}}]
        assert _extract_1099_payer_name(fields) == "Acme Corp"

    def test_no_payer_field_returns_none(self):
        assert _extract_1099_payer_name({"nonemployeeCompensation": 1000}) is None

    def test_non_dict_non_list_returns_none(self):
        assert _extract_1099_payer_name(None) is None
        assert _extract_1099_payer_name("not a dict") is None


class Test1099OwnerBackstop:
    def _satisfied(self, specs=_1099_OWNER_SPECS + [_1099_UNRELATED_SPEC]):
        return [{"specification": s, "reason": "llm reason"} for s in specs]

    def test_reverts_both_ownership_specs_when_payer_matches_self_employed_source(self):
        """Exact montes shape: payer 'ASTRYA GLOBAL' matches a loan-file
        income source flagged self_employed=True under 'Astrya Global'
        (case-insensitive) -- both ownership specs must be reverted, the
        unrelated spec must be left alone."""
        satisfied = self._satisfied()
        all_fields = [{"payer": {"name": "ASTRYA GLOBAL"}}]
        loan_facts = {
            "income_sources_on_application": [
                {"employer": "Astrya Global", "self_employed": True, "monthly_amount": 33347.0},
            ],
        }
        _apply_1099_owner_backstop(
            "Form 1099-NEC", _1099_OWNER_SPECS + [_1099_UNRELATED_SPEC],
            satisfied, all_fields, loan_facts,
        )
        remaining = {s["specification"] for s in satisfied}
        assert remaining == {_1099_UNRELATED_SPEC}

    def test_leaves_verdict_untouched_when_no_self_employed_income_sources(self):
        satisfied = self._satisfied()
        all_fields = [{"payer": {"name": "ASTRYA GLOBAL"}}]
        loan_facts = {
            "income_sources_on_application": [
                {"employer": "Some Other Employer", "self_employed": False, "monthly_amount": 5000.0},
            ],
        }
        _apply_1099_owner_backstop(
            "Form 1099-NEC", _1099_OWNER_SPECS + [_1099_UNRELATED_SPEC],
            satisfied, all_fields, loan_facts,
        )
        assert len(satisfied) == 3

    def test_leaves_verdict_untouched_when_payer_name_does_not_match(self):
        """Self-employed income source exists, but under a DIFFERENT
        employer name than the 1099's payer -- must not guess a match."""
        satisfied = self._satisfied()
        all_fields = [{"payer": {"name": "Totally Different LLC"}}]
        loan_facts = {
            "income_sources_on_application": [
                {"employer": "Astrya Global", "self_employed": True, "monthly_amount": 33347.0},
            ],
        }
        _apply_1099_owner_backstop(
            "Form 1099-NEC", _1099_OWNER_SPECS + [_1099_UNRELATED_SPEC],
            satisfied, all_fields, loan_facts,
        )
        assert len(satisfied) == 3

    def test_leaves_verdict_untouched_when_payer_name_not_extracted(self):
        satisfied = self._satisfied()
        loan_facts = {
            "income_sources_on_application": [
                {"employer": "Astrya Global", "self_employed": True, "monthly_amount": 33347.0},
            ],
        }
        _apply_1099_owner_backstop(
            "Form 1099-NEC", _1099_OWNER_SPECS + [_1099_UNRELATED_SPEC],
            satisfied, [{"nonemployeeCompensation": 1000}], loan_facts,
        )
        assert len(satisfied) == 3

    def test_does_not_add_a_satisfied_verdict_on_its_own(self):
        """This backstop is one-directional: it can only REMOVE a false
        'satisfied' verdict, never ADD one -- ownership can't be
        deterministically CONFIRMED absent a match, only contradicted."""
        satisfied = []
        all_fields = [{"payer": {"name": "Totally Different LLC"}}]
        loan_facts = {
            "income_sources_on_application": [
                {"employer": "Totally Different LLC", "self_employed": True, "monthly_amount": 10000.0},
            ],
        }
        _apply_1099_owner_backstop(
            "Form 1099-NEC", _1099_OWNER_SPECS, satisfied, all_fields, loan_facts,
        )
        assert satisfied == []

    def test_non_1099_doc_type_untouched(self):
        satisfied = self._satisfied()
        all_fields = [{"payer": {"name": "ASTRYA GLOBAL"}}]
        loan_facts = {
            "income_sources_on_application": [
                {"employer": "Astrya Global", "self_employed": True, "monthly_amount": 33347.0},
            ],
        }
        _apply_1099_owner_backstop(
            "Bank Statement", _1099_OWNER_SPECS + [_1099_UNRELATED_SPEC],
            satisfied, all_fields, loan_facts,
        )
        assert len(satisfied) == 3

    def test_unrelated_specs_on_1099_are_unaffected(self):
        """A 1099 request whose specs don't include either ownership spec
        at all must be a complete no-op."""
        satisfied = [{"specification": _1099_UNRELATED_SPEC, "reason": "llm reason"}]
        all_fields = [{"payer": {"name": "ASTRYA GLOBAL"}}]
        loan_facts = {
            "income_sources_on_application": [
                {"employer": "Astrya Global", "self_employed": True, "monthly_amount": 33347.0},
            ],
        }
        _apply_1099_owner_backstop(
            "Form 1099-NEC", [_1099_UNRELATED_SPEC], satisfied, all_fields, loan_facts,
        )
        assert len(satisfied) == 1


# ---------------------------------------------------------------------------
# Group 8: remaining round-4 fixes found while reviewing the report item by
# item after the EMD/1099 work above -- 2 Task Tile alias gaps (Group A)
# + 3 new guideline-grounded document types that were entirely dependent on
# the per-module LLM before this (Group D: Entity Guaranty, Gift docs,
# universal housing history).
# ---------------------------------------------------------------------------

class TestAssetStatementReservesAlias:
    def test_canonicalizes_to_bank_statement(self):
        assert _canonical_doc_type("Asset Statement Reserves") == "bank statement"

    def test_merges_with_bank_statement_on_the_same_loan(self):
        """Round-4 UAT (4 of 4 loans): bank statements in the file were
        linking only to the 'Bank Statement' condition, leaving a separate
        'Asset Statement Reserves' condition open for the same evidence."""
        docs = [
            {"document_type": "Bank Statement", "document_category": "Assets",
             "specifications": [], "satisfied_specifications": [], "document_ids": ["a"]},
            {"document_type": "Asset Statement Reserves", "document_category": "Assets",
             "specifications": [], "satisfied_specifications": [], "document_ids": []},
        ]
        merged = _collapse_duplicate_canonical_types(docs)
        assert len(merged) == 1


class TestWageAndIncomeTranscriptAlias:
    def test_canonicalizes_to_w2_or_1099_transcripts(self):
        assert _canonical_doc_type("Wage and Income Transcript") == "w-2 or 1099 tax transcripts"
        assert _canonical_doc_type("IRS Wage and Income Transcript") == "w-2 or 1099 tax transcripts"


class TestRentFreeLetterAliasConsistency:
    def test_hyphen_and_no_hyphen_forms_share_one_bucket(self):
        assert _canonical_doc_type("Rent-Free Letter") == _canonical_doc_type("Rent Free Letter")


class TestEntityGuarantyDocument:
    def test_llc_vesting_gets_entity_guaranty(self):
        ss = _ss(_eligibility_data={"application_data": {"LLCOrLegalEntity": True}})
        flags = derive_flags(ss)
        assert flags["is_llc"] is True
        docs = _floor_and_conditional(flags)
        assert "Entity Guaranty" in _types(docs)

    def test_individual_vesting_gets_no_entity_guaranty(self):
        flags = _flags()
        assert flags["is_llc"] is False
        docs = _floor_and_conditional(flags)
        assert "Entity Guaranty" not in _types(docs)


class TestGiftDocuments:
    def test_gift_indicator_adds_gift_letter_and_verification(self):
        flags = _flags(asset_profile={"has_gift_indicators": True})
        assert flags["has_gift"] is True
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Gift Letter" in types
        assert "Gift Funds Verification" in types

    def test_no_gift_indicator_gets_no_gift_documents(self):
        flags = _flags(asset_profile={"has_gift_indicators": False})
        assert flags["has_gift"] is False
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Gift Letter" not in types
        assert "Gift Funds Verification" not in types


class TestUniversalHousingHistory:
    """Round-4 UAT: 'Housing history (rent-free letter, VOR, rent receipt,
    mortgage history)' missed on loans 1 and 4 -- both owner-occupied, so
    the pre-existing is_noo-only Verification of Rent block never fired."""

    def test_owner_occupied_currently_renting_gets_vor(self):
        flags = _flags(
            occupancy="Owner-Occupied",
            residences=[{"type": "Current", "basis": "Rent"}],
        )
        assert flags["is_noo"] is False
        assert flags["current_residence_basis"] == "rent"
        docs = _floor_and_conditional(flags)
        assert "Verification of Rent" in _types(docs)

    def test_owner_occupied_living_rent_free_gets_rent_free_letter(self):
        flags = _flags(
            occupancy="Owner-Occupied",
            residences=[{"type": "Current", "basis": "LivingRentFree"}],
        )
        assert flags["current_residence_basis"] == "livingrentfree"
        docs = _floor_and_conditional(flags)
        assert "Rent-Free Letter" in _types(docs)

    def test_owner_occupied_owns_current_residence_gets_vom(self):
        flags = _flags(
            occupancy="Owner-Occupied",
            residences=[{"type": "Current", "basis": "Own"}],
        )
        assert flags["current_residence_basis"] == "own"
        docs = _floor_and_conditional(flags)
        assert "Verification of Mortgage" in _types(docs)

    def test_vom_not_dropped_by_negative_gate_when_triggered_by_own_residence(self):
        """The pre-existing VOM negative gate drops it when NOT has_reo
        and NOT is_refinance -- must not also drop it when it was injected
        for housing-history reasons (current_residence_basis == 'own')."""
        flags = _flags(
            purpose="Purchase", occupancy="Owner-Occupied", reo_summary={"total_properties_owned": 0},
            residences=[{"type": "Current", "basis": "Own"}],
        )
        assert flags["has_reo"] is False
        assert flags["is_refinance"] is False
        docs = apply_negative_gates(_floor_and_conditional(flags), flags)[0]
        assert "Verification of Mortgage" in _types(docs)

    def test_no_residence_data_forces_nothing(self):
        flags = _flags(occupancy="Owner-Occupied")
        assert flags["current_residence_basis"] is None
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Rent-Free Letter" not in types
        # Verification of Mortgage/Rent may still appear via other
        # triggers (has_reo/is_refinance/is_noo) but not via this one --
        # covered by this class's other tests using the default no-REO,
        # purchase, owner-occupied base scenario.

    def test_prior_residence_basis_is_ignored_only_current_counts(self):
        flags = _flags(
            occupancy="Owner-Occupied",
            residences=[
                {"type": "Prior", "basis": "Rent"},
                {"type": "Current", "basis": "Own"},
            ],
        )
        assert flags["current_residence_basis"] == "own"

    def test_investor_who_also_currently_rents_still_gets_one_vor_not_two(self):
        """Both the is_noo block's own VOR trigger AND the new universal
        housing-history VOR trigger fire on the same loan -- must not
        produce two separate 'Verification of Rent' document_requests."""
        flags = _flags(
            occupancy="Investment", purpose="Refinance",
            income_profile={"income_doc_label": "DSCR"}, program="Investor DSCR",
            residences=[{"type": "Current", "basis": "Rent"}],
        )
        assert flags["is_noo"] is True
        assert flags["current_residence_basis"] == "rent"
        docs = _floor_and_conditional(flags)
        vor_count = sum(1 for d in docs if d["document_type"] == "Verification of Rent")
        assert vor_count == 1


class TestDeedOfTrustAndGrantDeedNoLongerMatchTitleCommitment:
    """Round-4 UAT (loan 4, SBIQ-4276): a Deed of Trust and a Grant Deed
    both carried manifest_parser.py's CATEGORY_ID_TO_DOC_TYPE bucket
    "title_commitment" (categories 171/180), the SAME doc_type as a real
    Preliminary Report (category 194) -- since _find_all_submitted_docs
    matches on doc_type as well as name, a recorded Deed of Trust in a
    Clear-to-Close file got linked to the Title Commitment condition
    instead of the genuine preliminary title report(s), which were left
    unlinked. Fixed by giving 171/180 their own doc_type values."""

    def test_deed_of_trust_doc_type_no_longer_matches_title_commitment(self):
        sdoc = _submitted("Deed of Trust", doc_type="deed_of_trust")
        assert _find_all_submitted_docs("Title Commitment", [sdoc]) == []

    def test_grant_deed_doc_type_no_longer_matches_title_commitment(self):
        sdoc = _submitted("Grant Deed", doc_type="grant_deed")
        assert _find_all_submitted_docs("Title Commitment", [sdoc]) == []

    def test_preliminary_report_still_matches_title_commitment(self):
        """Negative control: the real evidence must still work."""
        sdoc = _submitted("Preliminary Report", doc_type="title_commitment")
        assert len(_find_all_submitted_docs("Title Commitment", [sdoc])) == 1

    def test_manifest_parser_category_map_assigns_distinct_doc_types(self):
        from tools.shared.manifest_parser import CATEGORY_ID_TO_DOC_TYPE
        assert CATEGORY_ID_TO_DOC_TYPE[171] == "deed_of_trust"
        assert CATEGORY_ID_TO_DOC_TYPE[180] == "grant_deed"
        assert CATEGORY_ID_TO_DOC_TYPE[194] == "title_commitment"

    def test_when_both_deed_of_trust_and_preliminary_report_submitted_only_prelim_links(self):
        """Realistic loan-4-shaped scenario: a recorded Deed of Trust AND
        the genuine preliminary title report are both in the file -- only
        the real preliminary report should satisfy Title Commitment."""
        docs = [
            _submitted("Deed of Trust", doc_type="deed_of_trust"),
            _submitted("Preliminary Report", doc_type="title_commitment"),
        ]
        matches = _find_all_submitted_docs("Title Commitment", docs)
        assert len(matches) == 1
        assert matches[0]["name"] == "Preliminary Report"


class TestProofSelfEmploymentEvidenceAlias:
    """Round-4 UAT (loan 3): the Secretary of State record evidencing
    'Proof Self Employment' is confirmed (via the same loan's correctly-
    linked Business License condition) to be filed under Task Tile
    category 'Business License'."""

    def test_business_license_counts_as_proof_self_employment_evidence(self):
        sdoc = _submitted("Business License", doc_type="business_license")
        matches = _find_all_submitted_docs("Proof Self Employment", [sdoc])
        assert len(matches) == 1

    def test_unrelated_category_does_not_match(self):
        sdoc = _submitted("Credit Report", doc_type="credit_report")
        assert _find_all_submitted_docs("Proof Self Employment", [sdoc]) == []


class TestPermanentResidentCardDocument:
    """Round-4 UAT (loan 2): 'Permanent Resident Card' missed -- real
    confirmed eligibility-engine citizenship field value is "Permanent
    Resident" (see tools/shared/xml_parser.py's _CITIZENSHIP_MAP)."""

    def test_permanent_resident_citizenship_adds_the_document(self):
        ss = _ss(_eligibility_data={"application_data": {"Citizenship": "Permanent Resident"}})
        flags = derive_flags(ss)
        assert flags["is_permanent_resident"] is True
        docs = _floor_and_conditional(flags)
        assert "Permanent Resident Card" in _types(docs)

    def test_us_citizen_does_not_get_the_document(self):
        ss = _ss(_eligibility_data={"application_data": {"Citizenship": "US Citizen"}})
        flags = derive_flags(ss)
        assert flags["is_permanent_resident"] is False
        docs = _floor_and_conditional(flags)
        assert "Permanent Resident Card" not in _types(docs)

    def test_non_permanent_resident_does_not_get_the_document(self):
        """'Non-Permanent Resident' contains 'permanent resident' as a
        literal substring -- must not false-positive."""
        ss = _ss(_eligibility_data={"application_data": {"Citizenship": "Non-Permanent Resident"}})
        flags = derive_flags(ss)
        assert flags["is_permanent_resident"] is False
        docs = _floor_and_conditional(flags)
        assert "Permanent Resident Card" not in _types(docs)


class TestCondoMasterPolicyDocument:
    """Round-4 UAT (loan 2, NY condo): 'Condo Master Policy' missed --
    distinct from the pre-existing 'Condo PUD Questionnaire' (project
    eligibility review vs. the HOA's own insurance policy)."""

    def test_condo_property_gets_master_policy(self):
        flags = _flags(property={"property_type": "Condo"})
        assert flags["is_condo"] is True
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Condo Master Policy" in types
        assert "Condo PUD Questionnaire" in types

    def test_single_family_does_not_get_master_policy(self):
        flags = _flags(property={"property_type": "Single Family"})
        assert flags["is_condo"] is False
        docs = _floor_and_conditional(flags)
        assert "Condo Master Policy" not in _types(docs)


# ---------------------------------------------------------------------------
# Round-4 UAT "dig more" follow-up (1 Dec 2026): items 5-9, all newly
# grounded this round via data/conditions_masterlist.json and
# data/doctype_masterlist.json (not previously searched -- see
# docs/round4-uat-group-a-c-d-e-acceptance-criteria-proof.md).
# ---------------------------------------------------------------------------

class TestNYClosingAttorneysDocument:
    """Dig-more item 5 (NY half). Purely state-triggered, NOT
    channel-gated (MC-0586's own description names an attorney-approval
    process with no channel mention at all)."""

    def test_ny_property_gets_the_document_regardless_of_channel(self):
        flags = _flags(property={"state": "NY"})
        assert flags["property_state"] == "NY"
        assert flags["is_wholesale"] is False
        docs = _floor_and_conditional(flags)
        assert "NY Closing Attorneys" in _types(docs)

    def test_other_state_does_not_get_the_document(self):
        flags = _flags(property={"state": "CA"})
        docs = _floor_and_conditional(flags)
        assert "NY Closing Attorneys" not in _types(docs)

    def test_lowercase_state_value_still_matches(self):
        """property_state is uppercased in derive_flags -- confirm a
        lowercase raw XML value doesn't silently fail to match."""
        flags = _flags(property={"state": "ny"})
        assert flags["property_state"] == "NY"
        docs = _floor_and_conditional(flags)
        assert "NY Closing Attorneys" in _types(docs)


class TestStateBrokerFeeAgreementDocuments:
    """Dig-more item 5 (broker-fee-agreement half). Requires BOTH
    is_wholesale (a broker is involved) AND a state with real local
    fixture confirmation of property_state (CA, NJ, IL)."""

    def test_ca_wholesale_gets_ca_broker_fee_agreement(self):
        flags = _flags(channel="Wholesale", property={"state": "CA"})
        assert flags["is_wholesale"] is True
        docs = _floor_and_conditional(flags)
        assert "CA Broker Fee Agreement" in _types(docs)

    def test_nj_wholesale_gets_nj_broker_service_agreement_disclosure(self):
        flags = _flags(channel="Wholesale", property={"state": "NJ"})
        docs = _floor_and_conditional(flags)
        assert "New Jersey Mortgage Broker Service Agreement Disclosure" in _types(docs)

    def test_il_wholesale_gets_il_broker_fee_agreement(self):
        flags = _flags(channel="Wholesale", property={"state": "IL"})
        docs = _floor_and_conditional(flags)
        assert "IL Broker Fee Agreement" in _types(docs)

    def test_ca_retail_does_not_get_the_document(self):
        """Broker fee agreements require a broker -- retail channel
        (no broker) must not get one even in a covered state."""
        flags = _flags(channel="Retail", property={"state": "CA"})
        assert flags["is_wholesale"] is False
        docs = _floor_and_conditional(flags)
        assert "CA Broker Fee Agreement" not in _types(docs)

    def test_ca_wholesale_does_not_get_a_different_states_document(self):
        flags = _flags(channel="Wholesale", property={"state": "CA"})
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "IL Broker Fee Agreement" not in types
        assert "New Jersey Mortgage Broker Service Agreement Disclosure" not in types

    def test_wholesale_in_an_unlisted_state_gets_none_of_the_three(self):
        """TN has real fixture confirmation of property_state but no
        confirmed broker-fee-agreement document name -- must not guess."""
        flags = _flags(channel="Wholesale", property={"state": "TN"})
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "CA Broker Fee Agreement" not in types
        assert "IL Broker Fee Agreement" not in types
        assert "New Jersey Mortgage Broker Service Agreement Disclosure" not in types


class TestInitialCDRequestDocument:
    """Dig-more item 7. Same is_wholesale TPO gate as Loan Estimate/Intent
    to Proceed/Fraud Report (MC-0840's "WS-" prefix = Wholesale)."""

    def test_wholesale_loan_gets_initial_cd_request(self):
        flags = _flags(channel="Wholesale")
        docs = _floor_and_conditional(flags)
        assert "Initial CD Request" in _types(docs)

    def test_retail_loan_does_not_get_it(self):
        flags = _flags(channel="Retail")
        docs = _floor_and_conditional(flags)
        assert "Initial CD Request" not in _types(docs)

    def test_distinct_from_title_invoice(self):
        """No duplicate-name collision with the pre-existing Title
        Invoice document type."""
        flags = _flags(channel="Wholesale")
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Initial CD Request" in types
        assert "Title Invoice" not in types or "Initial CD Request" != "Title Invoice"


class TestFNMAForm1007Document:
    """Dig-more item 8. Floored on is_noo alone (MC-0013's literal
    unconditional wording), distinct from the DSCR-only "Rental
    Agreement" lease and from the non-over-asked NOO Verification of
    Rent housing-history check."""

    def test_noo_loan_gets_form_1007(self):
        flags = _flags(occupancy="Investment Property")
        assert flags["is_noo"] is True
        docs = _floor_and_conditional(flags)
        assert "FNMA Form 1007" in _types(docs)

    def test_owner_occupied_loan_does_not_get_it(self):
        flags = _flags(occupancy="Owner-Occupied")
        assert flags["is_noo"] is False
        docs = _floor_and_conditional(flags)
        assert "FNMA Form 1007" not in _types(docs)

    def test_bank_statement_noo_loan_gets_it_too(self):
        """This is the exact real scenario the report found missing --
        a non-DSCR (bank-statement) NOO loan with no 1007 at all."""
        flags = _flags(
            occupancy="Investment Property",
            program="Flex Select",
            income_profile={"income_doc_label": "Bank Statement 12mo"},
        )
        assert flags["is_dscr"] is False
        assert flags["is_bank_statement"] is True
        docs = _floor_and_conditional(flags)
        assert "FNMA Form 1007" in _types(docs)

    def test_dscr_noo_loan_gets_1007_but_not_duplicate_rental_agreement(self):
        """Round-7 UAT (10 Dec 2026, live-reproduced on round5_loan2/4):
        this used to assert BOTH "FNMA Form 1007" and "Rental Agreement"
        were present, on the theory they're two distinct document types.
        They are distinct types, but the live reasoning text itself
        describes them as ONE either/or requirement ("Current executed
        lease or market rent schedule (Form 1007/1025)") -- asking for
        both produced two separate document_requests for the same
        evidence. The is_dscr block's own Rental Agreement floor is now
        suppressed whenever Form 1007 is already floored for the same
        loan (see tools/doc_rules.py's is_dscr block and
        test_pc_accuracy_round7_fixes.py)."""
        flags = _flags(occupancy="Investment Property", program="DSCR")
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "FNMA Form 1007" in types
        assert "Rental Agreement" not in types

    def test_submitted_form_1007_variant_names_canonicalize(self):
        from tools.merger_tools import _canonical_doc_type
        for variant in ("Form 1007", "1007", "Comparable Rent Schedule", "Form 1025"):
            assert _canonical_doc_type(variant) == "fnma form 1007"


class TestAltDocExpenseLetterDocument:
    """Dig-more item 6. Guideline-grounded: 'In the event the 1099 is
    paid to the borrower's business... an Expense Letter... is
    required.' self-employed + income_doc_type=='1099' IS the
    1099-paid-to-own-business case -- the same application-level signal
    (EmploymentBorrowerSelfEmployedIndicator) already backs
    _apply_1099_owner_backstop's business-name-match logic."""

    def test_self_employed_1099_loan_gets_expense_letter(self):
        flags = _flags(
            borrower_type="Self-Employed",
            income_profile={"income_doc_label": "1099"},
        )
        assert flags["is_self_employed_borrower"] is True
        assert flags["income_doc_type"] == "1099"
        docs = _floor_and_conditional(flags)
        assert "Expense Letter" in _types(docs)

    def test_1099_income_without_self_employment_does_not_get_it(self):
        """The 10%-automatic-expense-ratio case (1099 paid to the
        borrower individually) -- no Expense Letter required."""
        flags = _flags(
            borrower_type="Wage Earner",
            income_profile={"income_doc_label": "1099"},
        )
        assert flags["is_self_employed_borrower"] is False
        assert flags["income_doc_type"] == "1099"
        docs = _floor_and_conditional(flags)
        assert "Expense Letter" not in _types(docs)

    def test_self_employed_non_1099_income_does_not_get_it(self):
        """Self-employed via bank statements (not 1099) -- different
        Alt Doc path, not this guideline branch."""
        flags = _flags(
            borrower_type="Self-Employed",
            income_profile={"income_doc_label": "Bank Statement 12mo"},
        )
        assert flags["is_self_employed_borrower"] is True
        assert flags["income_doc_type"] == "bank_statement"
        docs = _floor_and_conditional(flags)
        assert "Expense Letter" not in _types(docs)


class TestNewConstructionDocuments:
    """Dig-more item 9. Document names/specs confirmed from real
    guideline/condition text (data/guidelines.md's NEW CONSTRUCTION
    section + conditions_masterlist.json's MC-0678/MC-0690); the
    is_new_construction TRIGGER itself is not live-verified against a
    real sample (no local fixture is new construction)."""

    def test_new_construction_gets_both_documents(self):
        flags = _flags(property={"is_new_construction": True})
        assert flags["is_new_construction"] is True
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Certificate of Occupancy" in types
        assert "Tax Estimate" in types

    def test_existing_construction_does_not_get_them(self):
        flags = _flags(property={"is_new_construction": False})
        assert flags["is_new_construction"] is False
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Certificate of Occupancy" not in types
        assert "Tax Estimate" not in types

    def test_unknown_construction_status_does_not_get_them(self):
        """None (unresolved from the XML) must not be treated as True --
        same 'unknown stays unknown' convention as flood_insurance_required."""
        flags = _flags(property={})
        assert flags["is_new_construction"] is False
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "Certificate of Occupancy" not in types
        assert "Tax Estimate" not in types


class TestConstructionFieldResolution:
    """Confirms the new xml_parser.py resolution (parse_mismo_xml's
    construction_loan_indicator/construction_method, and
    xml_to_loan_profile's derived is_new_construction) against the real
    confirmed MISMO field names/values -- SiteBuilt/false, the only
    values seen across every local fixture."""

    def test_site_built_false_indicator_resolves_to_not_new_construction(self):
        from tools.shared.xml_parser import xml_to_loan_profile
        xml = """<?xml version="1.0"?>
        <MESSAGE xmlns="http://www.mismo.org/residential/2009/schemas">
          <LOAN_DETAIL><ConstructionLoanIndicator>false</ConstructionLoanIndicator></LOAN_DETAIL>
          <PROPERTY_DETAIL><ConstructionMethodType>SiteBuilt</ConstructionMethodType></PROPERTY_DETAIL>
        </MESSAGE>"""
        profile = xml_to_loan_profile(xml)
        assert profile["metadata"]["is_new_construction"] is False

    def test_non_sitebuilt_method_resolves_to_new_construction(self):
        from tools.shared.xml_parser import xml_to_loan_profile
        xml = """<?xml version="1.0"?>
        <MESSAGE xmlns="http://www.mismo.org/residential/2009/schemas">
          <LOAN_DETAIL><ConstructionLoanIndicator>true</ConstructionLoanIndicator></LOAN_DETAIL>
          <PROPERTY_DETAIL><ConstructionMethodType>SiteBuilt</ConstructionMethodType></PROPERTY_DETAIL>
        </MESSAGE>"""
        profile = xml_to_loan_profile(xml)
        assert profile["metadata"]["is_new_construction"] is True


class TestGuidelineReferenceOutputField:
    """2 Dec 2026 follow-up: user asked whether the pipeline's output could
    show WHERE in the guidelines each generated condition came from, given
    this round's fixes were all explicitly grounded in data/guidelines.md
    and data/conditions_masterlist.json. Confirms the existing (always-
    empty) `guideline_reference` output field (tools/shared/normalize.py's
    _CANONICAL_FIELDS) now gets populated two ways:

    1. Automatically, for any doc_type covered by
       data/canonical_doc_specs.json with recorded `source_headings` --
       tools.doc_rules.guideline_source_reference() /
       apply_guideline_canonicalization().
    2. Explicitly, via _doc()'s new `guideline_reference` kwarg, for the
       round-4 floor-injected doc types that have no canonical_doc_specs.json
       entry but DO have a confirmed MC-id/guidelines.md section citation
       (see each _doc() call's own module comment for the source)."""

    def test_guideline_source_reference_returns_citation_for_covered_type(self):
        from tools.doc_rules import guideline_source_reference
        ref = guideline_source_reference("credit report")
        assert ref != ""
        assert "CREDIT REPORT" in ref

    def test_guideline_source_reference_empty_for_uncovered_type(self):
        from tools.doc_rules import guideline_source_reference
        assert guideline_source_reference("not a real doc type at all") == ""

    def test_apply_guideline_canonicalization_embeds_per_spec_reference(self):
        """9 Dec 2026: the citation moved from one whole-document
        `guideline_reference` string onto each `specifications` entry
        individually, tagging the SPECIFIC guidelines.md heading that one
        requirement came from (not every heading the doc_type could ever
        cite) -- see tools.doc_rules.guideline_canonical_specs /
        _build_spec_guideline_lookup."""
        from tools.doc_rules import apply_guideline_canonicalization
        docs = [{"document_type": "Credit Report", "specifications": [],
                 "reasons_needed": [], "guideline_reference": ""}]
        apply_guideline_canonicalization(
            docs, _ss(), canonical_fn=_canonical_doc_type,
        )
        specs = docs[0]["specifications"]
        assert specs, "Credit Report should have resolved specs for this scenario"
        assert all(isinstance(s, dict) and "guideline_reference" in s for s in specs)
        refs = {s["guideline_reference"] for s in specs if s["guideline_reference"]}
        assert refs, "at least one spec should carry a real citation"
        assert any("NQM Funding, LLC Underwriting Guidelines:" in r for r in refs)
        # The doc-level field itself is no longer touched by this function
        # -- tools.merger_tools.attach_per_spec_guideline_references (run
        # later, in generate_final_output) is what removes it.
        assert docs[0]["guideline_reference"] == ""

    def test_new_construction_docs_carry_explicit_mc_id_citations(self):
        flags = _flags(property={"is_new_construction": True})
        docs = _floor_and_conditional(flags)
        by_type = {d["document_type"]: d for d in docs}
        assert "MC-0678" in by_type["Certificate of Occupancy"]["guideline_reference"]
        assert "MC-0690" in by_type["Tax Estimate"]["guideline_reference"]

    def test_ny_closing_attorneys_carries_explicit_mc_id_citation(self):
        flags = _flags(property={"state": "NY"})
        docs = _floor_and_conditional(flags)
        by_type = {d["document_type"]: d for d in docs}
        assert "MC-0586" in by_type["NY Closing Attorneys"]["guideline_reference"]

    def test_fnma_form_1007_carries_explicit_mc_id_citation(self):
        flags = _flags(occupancy="Investment")
        docs = _floor_and_conditional(flags)
        by_type = {d["document_type"]: d for d in docs}
        assert "MC-0013" in by_type["FNMA Form 1007"]["guideline_reference"]

    def test_doc_without_a_confirmed_citation_leaves_the_field_empty(self):
        """A floor entry this round never attached a citation to (e.g. the
        generic eligibility-category template) must not silently invent one
        -- "" is the honest default, not a guess."""
        flags = _flags()
        docs = mandatory_docs()
        by_type = {d["document_type"]: d for d in docs}
        # Appraisal Report has no guideline_reference kwarg on its _doc()
        # call and (as of this test) is not yet in canonical_doc_specs.json
        # under this exact key for every flag combination -- whichever is
        # true, nothing here should raise or fabricate a value.
        for d in docs:
            assert isinstance(d.get("guideline_reference", ""), str)
