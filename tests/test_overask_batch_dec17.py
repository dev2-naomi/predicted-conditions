"""Unit tests for the 17 Dec 2026 dashboard over-ask QA batch fixes
(tools/doc_rules.py).

Background: a QA dashboard flagged 8 "over-ask"/"asked twice" document
patterns across 13 real loans. Root-caused and fixed here:

  1. Verification of Deposit asked next to Bank Statement/EMD Check --
     required_documents_json's own "asset_statement_reserves" checklist
     category floors VOD unconditionally even when Bank Statement is also
     an open ask for the same future submission. Fixed via
     _CONSOLIDATE_INTO folding VOD into Bank Statement.
  2. Business License asked next to Proof Self Employment -- both trace to
     the guideline's SAME "VERIFICATION OF SELF- EMPLOYMENT" section
     (confirmed via data/canonical_doc_specs.json's shared source_heading)
     but reach document_requests via two different deterministic layers.
     Fixed via _CONSOLIDATE_INTO folding Business License into Proof Self
     Employment.
  3. Bank Statement asked on a DSCR loan (alongside Asset Statement
     Reserves) -- initial diagnosis (loan 92010221488, Investor DSCR
     program) suspected "Bank Statement" itself was an over-ask, since its
     reasons_needed text says "Program eligibility requires bank-statement
     income documentation" on a loan that doesn't qualify on income at
     all. Live E2E against the real loan DISPROVED this: "Bank Statement"
     is this pipeline's canonical name for the universal, mandatory-for-
     all-loans reserves-proof document (tools/merger_tools.py's
     `_DOCTYPE_ALIASES["bank statement"]` deliberately folds "Asset
     Statement Reserves" into this same bucket -- confirmed by schema id
     502 and a prior Round-4 UAT fix), so it's a legitimate ask and the
     alias system already collapses it with Asset Statement Reserves into
     one request (no duplicate reaches document_requests on any of the 8
     real loans checked). Only "Non QM Bank Statement Analysis Worksheet"
     (an income-from-deposits analysis document, never applicable when a
     loan doesn't use bank-statement income) is suppressed via
     _DSCR_SUPPRESSED -- "Bank Statement" itself is deliberately left
     alone. No real-loan evidence of this worksheet being over-asked on a
     DSCR loan in our fixture set; the heuristic is added defensively
     since it mirrors this set's existing reasoning and has zero known
     legitimate DSCR use case.
  4. Current Lease Agreement asked next to FNMA Form 1007 -- confirmed
     real (loan 92300220661): a real submitted lease already satisfied
     the Current Lease Agreement ask, yet FNMA Form 1007 stayed open on
     the same purchase loan with no suppression in that direction. Fixed
     via a new has_lease_evidence flag + negative gate (the reverse of
     the existing has_appraisal_rent_schedule gate).
  5. Verification of Rent asked when the 1003 shows the borrower pays no
     rent -- confirmed real (loan 92010221488): current residence
     basis="LivingRentFree" yet the is_noo block's own universal VOR
     floor ignored residency basis entirely. Fixed by skipping that
     floor when basis is "livingrentfree" or "own" (the universal
     housing-history block below already injects the correct alternative
     document from that same 1003 field).
  8. W2 1 Year asked next to W2 -- confirmed real (loans 92300221420,
     92300221791): the deterministic Wage-Earner floor's "W2 1 Year" and
     step_02's own independent "W2" LLM ask both show up as separate open
     items for the same document. Fixed via _CONSOLIDATE_INTO folding W2
     into W2 1 Year.

(Rows 6 and 7 are not covered here: row 7 -- Profit and Loss over-ask --
is a prompt-text fix in orchestrator and focused md prompts/02_Income.md,
not doc_rules.py, and isn't unit-testable the same way; row 6 -- the
appraisal's own rent schedule not being reflected in its sparse
extracted_fields -- has no code-only fix available in this pipeline and
is tracked separately.)

Run with: python3 -m pytest tests/test_overask_batch_dec17.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from dotenv import load_dotenv
load_dotenv(REPO_DIR / ".env")

from tools.doc_rules import apply_negative_gates, derive_flags, conditional_docs


def _doc(document_type: str, reasons=None) -> dict:
    return {
        "document_type": document_type,
        "document_category": "Income",
        "priority": "P1",
        "severity": "HARD-STOP",
        "specifications": ["some spec"],
        "reasons_needed": reasons if reasons is not None else [f"{document_type} reason"],
    }


def _flags(**overrides) -> dict:
    ss = {
        "purpose": "Purchase",
        "occupancy": "Owner-Occupied",
        "income_profile": {"income_types": ["W2"]},
        "asset_profile": {},
        "reo_summary": {"total_properties_owned": 0},
    }
    ss.update(overrides)
    return derive_flags(ss)


# ---------------------------------------------------------------------------
# Row 1: Verification of Deposit next to Bank Statement
# ---------------------------------------------------------------------------
class TestVODFoldsIntoBankStatement:
    def test_vod_dropped_when_bank_statement_also_open(self):
        docs = [_doc("Verification of Deposit"), _doc("Bank Statement"), _doc("Credit Report")]
        out, removed = apply_negative_gates(docs, _flags())
        out_types = {d["document_type"] for d in out}
        assert out_types == {"Bank Statement", "Credit Report"}
        assert "Verification of Deposit" in removed

    def test_vod_reasons_folded_onto_bank_statement(self):
        docs = [
            _doc("Verification of Deposit", reasons=["VOD-specific reason"]),
            _doc("Bank Statement", reasons=["Bank Statement reason"]),
        ]
        out, _removed = apply_negative_gates(docs, _flags())
        bs = next(d for d in out if d["document_type"] == "Bank Statement")
        assert "VOD-specific reason" in bs["reasons_needed"]
        assert "Bank Statement reason" in bs["reasons_needed"]

    def test_vod_survives_when_no_bank_statement_present(self):
        """VOD shouldn't vanish just because the consolidation rule
        exists -- only when its merge partner is actually also present."""
        docs = [_doc("Verification of Deposit"), _doc("Credit Report")]
        out, removed = apply_negative_gates(docs, _flags())
        out_types = {d["document_type"] for d in out}
        assert "Verification of Deposit" in out_types
        assert "Verification of Deposit" not in removed


# ---------------------------------------------------------------------------
# Row 2: Business License next to Proof Self Employment
# ---------------------------------------------------------------------------
class TestBusinessLicenseFoldsIntoProofSelfEmployment:
    def test_business_license_dropped_when_proof_self_employment_present(self):
        docs = [_doc("Business License"), _doc("Proof Self Employment"), _doc("Business Narrative")]
        out, removed = apply_negative_gates(docs, _flags())
        out_types = {d["document_type"] for d in out}
        # Business Narrative is a genuinely separate NQMF intake form (no
        # shared source_heading with the self-employment-verification
        # alternatives) -- must NOT be collapsed away.
        assert out_types == {"Proof Self Employment", "Business Narrative"}
        assert "Business License" in removed

    def test_business_license_survives_without_proof_self_employment(self):
        docs = [_doc("Business License"), _doc("Credit Report")]
        out, removed = apply_negative_gates(docs, _flags())
        out_types = {d["document_type"] for d in out}
        assert "Business License" in out_types
        assert not removed

    def test_cross_source_fold_via_apply_deterministic_rules(self):
        """Real-loan regression (loan 92300220957): apply_negative_gates()
        alone only ever sees the LLM-merged docs, before
        eligibility_required_docs()/required_documents_floor() have
        injected their own candidates -- so "Business License" sourced from
        the eligibility engine's own floor never got a chance to fold into
        an LLM-proposed "Proof Self Employment" (or vice versa), since the
        two never appeared in the same apply_negative_gates() call. Fixed
        by a final _consolidate_duplicates() pass in
        apply_deterministic_rules() itself, after every injection source
        has run."""
        from tools.doc_rules import apply_deterministic_rules

        llm_merged = [{
            "document_type": "Proof Self Employment", "document_category": "Income",
            "party": "borrower", "priority": "P1", "severity": "HARD-STOP",
            "status": "needed", "specifications": [], "document_ids": [],
            "satisfied_specifications": [],
            "reasons_needed": ["LLM-proposed self-employment verification"],
        }]
        ss = {
            "purpose": "Purchase",
            "occupancy": "Investment",
            "income_profile": {"income_types": ["bank_statement"], "income_doc_label": "Bank Statement"},
            "asset_profile": {},
            "reo_summary": {"total_properties_owned": 0},
            "_submitted_docs": [],
            "_eligibility_data": {"required_doc_categories": ["business license"]},
        }
        docs, stats = apply_deterministic_rules(llm_merged, ss)
        types = {d["document_type"] for d in docs}
        assert "Proof Self Employment" in types
        assert "Business License" not in types
        assert "Business License" in stats["removed"]


# ---------------------------------------------------------------------------
# Row 3: Bank Statement suppressed on DSCR loans
# ---------------------------------------------------------------------------
class TestBankStatementSuppressedOnDSCR:
    def test_analysis_worksheet_dropped_on_dscr_loan_but_bank_statement_survives(self):
        """The exact real-world shape (loan 92010221488, Investor DSCR):
        "Bank Statement" is this pipeline's canonical name for the
        universal reserves-proof document (see _DOCTYPE_ALIASES["bank
        statement"] in merger_tools.py, which folds "Asset Statement
        Reserves" into this same bucket on purpose) -- it must NOT be
        suppressed just because DSCR loans don't use it for income. Only
        "Non QM Bank Statement Analysis Worksheet" (an income-from-
        deposits analysis document) is DSCR-irrelevant and should drop."""
        docs = [
            _doc("Bank Statement"),
            _doc("Non QM Bank Statement Analysis Worksheet"),
        ]
        flags = _flags(occupancy="Investment", income_profile={"income_types": ["DSCR"]})
        assert flags["is_dscr"] is True
        assert flags["has_any_income_data"] is False
        out, removed = apply_negative_gates(docs, flags)
        out_types = {d["document_type"] for d in out}
        assert out_types == {"Bank Statement"}
        assert "Non QM Bank Statement Analysis Worksheet" in removed
        assert "Bank Statement" not in removed

    def test_bank_statement_survives_on_a_real_bank_statement_program_loan(self):
        docs = [_doc("Bank Statement")]
        flags = _flags(
            occupancy="Investment",
            income_profile={"income_types": ["Bank Stmt - 12 Mo"]},
        )
        assert flags["is_dscr"] is False
        out, removed = apply_negative_gates(docs, flags)
        assert {d["document_type"] for d in out} == {"Bank Statement"}
        assert not removed


# ---------------------------------------------------------------------------
# Row 4: FNMA Form 1007 suppressed when a real lease is already on file
# ---------------------------------------------------------------------------
class TestFNMA1007SuppressedByLeaseEvidence:
    def test_1007_dropped_on_purchase_with_submitted_lease(self):
        docs = [_doc("FNMA Form 1007"), _doc("Current Lease Agreement")]
        ss = {
            "purpose": "Purchase",
            "occupancy": "Investment",
            "income_profile": {"income_types": ["Bank Stmt - 12 Mo"]},
            "asset_profile": {},
            "reo_summary": {"total_properties_owned": 0},
            "_submitted_docs": [{"name": "Current Lease Agreement", "doc_type": "lease"}],
        }
        flags = derive_flags(ss)
        assert flags["has_lease_evidence"] is True
        out, removed = apply_negative_gates(docs, flags)
        out_types = {d["document_type"] for d in out}
        assert out_types == {"Current Lease Agreement"}
        assert "FNMA Form 1007" in removed

    def test_1007_survives_without_lease_evidence(self):
        docs = [_doc("FNMA Form 1007")]
        flags = _flags(occupancy="Investment", income_profile={"income_types": ["Bank Stmt - 12 Mo"]})
        assert flags.get("has_lease_evidence") is False
        out, removed = apply_negative_gates(docs, flags)
        assert {d["document_type"] for d in out} == {"FNMA Form 1007"}
        assert not removed

    def test_1007_survives_on_a_refinance_even_with_lease_evidence(self):
        """The lease-vs-1007 alternative relationship is purchase-scoped
        (mirrors the existing has_appraisal_rent_schedule gate's own
        is_purchase scoping) -- a refinance keeps both."""
        docs = [_doc("FNMA Form 1007"), _doc("Current Lease Agreement")]
        ss = {
            "purpose": "Rate/Term Refinance",
            "occupancy": "Investment",
            "income_profile": {"income_types": ["Bank Stmt - 12 Mo"]},
            "asset_profile": {},
            "reo_summary": {"total_properties_owned": 0},
            "_submitted_docs": [{"name": "Current Lease Agreement", "doc_type": "lease"}],
        }
        flags = derive_flags(ss)
        out, removed = apply_negative_gates(docs, flags)
        out_types = {d["document_type"] for d in out}
        assert out_types == {"FNMA Form 1007", "Current Lease Agreement"}
        assert not removed


# ---------------------------------------------------------------------------
# Row 5: Verification of Rent respects the 1003's own residency basis
# ---------------------------------------------------------------------------
class TestVORRespectsResidencyBasis:
    def test_noo_block_skips_vor_when_basis_is_livingrentfree(self):
        """The exact real scenario (loan 92010221488): NOO/Investment
        occupancy, current residence basis LivingRentFree, monthly_rent
        None. conditional_docs() must not float "Verification of Rent" at
        all -- the universal housing-history block should inject
        "Rent-Free Letter" instead."""
        ss = {
            "purpose": "Rate/Term Refinance",
            "occupancy": "Investment",
            "income_profile": {"income_types": ["DSCR"]},
            "asset_profile": {},
            "reo_summary": {"total_properties_owned": 0},
            "residences": [
                {"type": "Current", "basis": "LivingRentFree", "monthly_rent": None},
            ],
        }
        docs = conditional_docs(derive_flags(ss))
        doc_types = {d["document_type"] for d in docs}
        assert "Verification of Rent" not in doc_types
        assert "Rent-Free Letter" in doc_types

    def test_noo_block_skips_vor_when_basis_is_own(self):
        ss = {
            "purpose": "Purchase",
            "occupancy": "Investment",
            "income_profile": {"income_types": ["DSCR"]},
            "asset_profile": {},
            "reo_summary": {"total_properties_owned": 0},
            "residences": [{"type": "Current", "basis": "Own", "monthly_rent": None}],
        }
        docs = conditional_docs(derive_flags(ss))
        doc_types = {d["document_type"] for d in docs}
        assert "Verification of Rent" not in doc_types
        assert "Verification of Mortgage" in doc_types

    def test_noo_block_still_floors_vor_when_basis_is_rent(self):
        """basis=="rent" must still produce exactly one Verification of
        Rent request (both triggers agree, collapsed into one)."""
        ss = {
            "purpose": "Purchase",
            "occupancy": "Investment",
            "income_profile": {"income_types": ["DSCR"]},
            "asset_profile": {},
            "reo_summary": {"total_properties_owned": 0},
            "residences": [{"type": "Current", "basis": "Rent", "monthly_rent": 1500}],
        }
        docs = conditional_docs(derive_flags(ss))
        vor_count = sum(1 for d in docs if d["document_type"] == "Verification of Rent")
        assert vor_count == 1

    def test_noo_block_still_floors_vor_when_no_residence_data(self):
        """No residence data at all (basis=None) must still fall through
        to the unconditional NOO floor -- erring toward asking, not
        under-asking, when we have no contrary evidence."""
        ss = {
            "purpose": "Purchase",
            "occupancy": "Investment",
            "income_profile": {"income_types": ["DSCR"]},
            "asset_profile": {},
            "reo_summary": {"total_properties_owned": 0},
        }
        docs = conditional_docs(derive_flags(ss))
        doc_types = {d["document_type"] for d in docs}
        assert "Verification of Rent" in doc_types


# ---------------------------------------------------------------------------
# Row 8: W2 next to W2 1 Year
# ---------------------------------------------------------------------------
class TestW2FoldsIntoW2OneYear:
    def test_w2_dropped_when_w2_1_year_present(self):
        docs = [_doc("W2"), _doc("W2 1 Year")]
        out, removed = apply_negative_gates(docs, _flags())
        out_types = {d["document_type"] for d in out}
        assert out_types == {"W2 1 Year"}
        assert "W2" in removed

    def test_w2_dropped_when_only_tax_transcripts_present(self):
        docs = [_doc("W2"), _doc("W-2 or 1099 Tax Transcripts")]
        out, removed = apply_negative_gates(docs, _flags())
        out_types = {d["document_type"] for d in out}
        assert out_types == {"W-2 or 1099 Tax Transcripts"}
        assert "W2" in removed

    def test_w2_survives_alone(self):
        docs = [_doc("W2")]
        out, removed = apply_negative_gates(docs, _flags())
        assert {d["document_type"] for d in out} == {"W2"}
        assert not removed


# ---------------------------------------------------------------------------
# Row 7 (revisited): Profit and Loss asked when the qualifying income is W2
# ---------------------------------------------------------------------------
# The first pass at this row (orchestrator/02_Income.md prompt scoping) was
# necessary but not sufficient: live re-verification on loan 92300221791
# showed the LLM still generating a "Profit and Loss" ask post-fix, via a
# different justification than self-employment ("Supports income stability
# when tax return is stale") that the prompt wording didn't anticipate.
#
# Re-investigation of the real loan's own eligibility data settled the
# ambiguity: the resolved income entry is unambiguous --
# borrower_type="Wage Earner", resolved_doc="Full Doc: 12 Mo. (Limited)" --
# i.e. the eligibility engine itself does NOT consider this borrower
# self-employed for qualification purposes, even though the loan's raw
# MISMO employer record carries self_employed=true (CEO/Founder,
# ownership_interest unspecified) on this borrower's sole/current/primary
# employer. That raw flag is exactly the kind of non-qualifying,
# employer-level fact the Step-1 scoping comment already describes -- it
# just wasn't being reliably respected by the LLM. Added a deterministic
# negative-gate backstop in apply_negative_gates for this.
class TestProfitAndLossSuppressedForWageEarnerFullDoc:
    def test_pnl_dropped_when_resolved_borrower_type_is_wage_earner(self):
        # Mirrors loan 92300221791: raw employer self_employed=true flag,
        # but the eligibility engine's OWN resolved entry says Wage Earner.
        docs = [_doc("Profit and Loss"), _doc("W2 1 Year")]
        flags = _flags(
            income_profile={
                "income_types": ["W2"],
                "primary_income_type": "W2",
                "income_doc_label": "Full Doc 1 Year",
            },
            employers=[{
                "name": "Lugg Inc.", "position": "CEO / Founder",
                "status": "Current", "classification": "Primary",
                "self_employed": True, "ownership_interest": None,
            }],
            _eligibility_data={
                "application_data": {
                    "_all_resolved_income_entries": [{
                        "tier": "Primary",
                        "resolved_doc": "Full Doc: 12 Mo. (Limited)",
                        "borrower_type": "Wage Earner",
                        "is_primary_borrower": True,
                    }],
                },
            },
        )
        assert flags["income_doc_type"] == "full_doc"
        assert flags["is_self_employed_borrower"] is False
        out, removed = apply_negative_gates(docs, flags)
        out_types = {d["document_type"] for d in out}
        assert "Profit and Loss" not in out_types
        assert "W2 1 Year" in out_types
        assert "Profit and Loss" in removed

    def test_pnl_survives_for_genuinely_self_employed_full_doc_borrower(self):
        # Sanity check the gate isn't overbroad: the legitimate "S/E Full
        # Doc" supplement case (derive_income_docs' full-doc +
        # is_self_employed branch) must still keep its P&L ask.
        docs = [_doc("Profit and Loss"), _doc("Form 1040")]
        flags = _flags(
            income_profile={
                "income_types": ["W2"],
                "primary_income_type": "W2",
                "income_doc_label": "Full Doc 1 Year",
            },
            _eligibility_data={
                "application_data": {
                    "_all_resolved_income_entries": [{
                        "tier": "Primary",
                        "resolved_doc": "Full Doc: 12 Mo. (Limited)",
                        "borrower_type": "Self-Employed",
                        "is_primary_borrower": True,
                    }],
                },
            },
        )
        assert flags["income_doc_type"] == "full_doc"
        assert flags["is_self_employed_borrower"] is True
        out, removed = apply_negative_gates(docs, flags)
        out_types = {d["document_type"] for d in out}
        assert "Profit and Loss" in out_types
        assert "Profit and Loss" not in removed

    def test_pnl_survives_on_genuine_pnl_program_loan(self):
        # Must not touch an actual P&L-qualified loan (income_doc_type ==
        # "p_and_l") even if, hypothetically, no entry's borrower_type
        # happens to say "self".
        docs = [_doc("Profit and Loss")]
        flags = _flags(
            income_profile={"income_types": ["W2"]},
            _eligibility_data={
                "application_data": {
                    "_all_resolved_income_entries": [{
                        "tier": "Primary", "resolved_doc": "P&L Only (Alt Doc)",
                        "borrower_type": "Business Owner", "is_primary_borrower": True,
                    }],
                },
            },
        )
        assert flags["income_doc_type"] == "p_and_l"
        out, removed = apply_negative_gates(docs, flags)
        assert "Profit and Loss" in {d["document_type"] for d in out}
        assert not removed
