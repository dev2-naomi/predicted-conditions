"""Unit tests for the fixes made in response to the round-7 Predicted
Conditions accuracy investigation (10 Dec 2026, live-reproduced on
round5_loan{2,3,4} and dev+prod Lambdas).

Covers 3 fixes:

  A. _DOCTYPE_BLANKET_ALIASES's "borrower certification as to business
     purpose" -> {"borrowers authorization"} entry wrongly treated a
     generic FCRA-style authorization-to-verify-information document as
     blanket-satisfying a completely different DSCR-specific
     business-purpose certification/compliance-agreement requirement,
     with zero actual content match. Live-reproduced on round5_loan2/3/4.
     Fix: removed the blanket alias entirely (tools/merger_tools.py).

  B. data/canonical_doc_specs.json's "bank statement" entry had several
     bank-statement-INCOME-PROGRAM-specific characteristics (self-
     employment requirement, 12/24-month qualifying-period account-
     holder requirement, business-to-personal transfer deposit rules)
     with `"condition": null`, so they appeared on every loan's Bank
     Statement condition regardless of loan program -- including DSCR
     loans where a bank statement is only reserves/asset evidence, not
     income-qualification evidence. Fix: gated those items with
     `"condition": "documentation_type=bank_statement"`, matching the
     already-gated sibling items in the same entry exactly (resolves to
     `flags["income_doc_type"] == "bank_statement"`, i.e. False for DSCR
     loans, where income_doc_type == "dscr").

  C. tools/doc_rules.py floored "FNMA Form 1007" (is_noo block) AND
     "Rental Agreement" (is_dscr block) as two SEPARATE, unconditional
     document_requests on a loan that is both DSCR and NOO (the common
     investor-DSCR case) -- live reasoning text describes them as ONE
     either/or requirement ("Current executed lease or market rent
     schedule (Form 1007/1025)"). Live-reproduced on round5_loan2
     (purchase) and round5_loan4 (refinance). Fix: the is_dscr block's
     Rental Agreement floor is now skipped whenever FNMA Form 1007 is
     already floored for the same loan (the is_noo block runs first).

Run with: python3 -m pytest tests/test_pc_accuracy_round7_fixes.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from dotenv import load_dotenv
load_dotenv(REPO_DIR / ".env")

import json

from tools.doc_rules import (
    apply_deterministic_rules,
    conditional_docs,
    derive_flags,
    guideline_canonical_specs,
    mandatory_docs,
)
from tools.merger_tools import (
    _DOCTYPE_ALIASES,
    _DOCTYPE_BLANKET_ALIASES,
    _canonical_doc_type,
    _get_aliases,
    _is_blanket_alias,
)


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


def _submitted(name: str, doc_type: str = "", extracted_fields: dict | None = None) -> dict:
    return {
        "name": name,
        "doc_type": doc_type or name,
        "extracted_fields": extracted_fields or {},
    }


# ---------------------------------------------------------------------------
# Fix A: Borrower Certification as to Business Purpose no longer
# blanket-satisfied by a Borrowers Authorization.
# ---------------------------------------------------------------------------

class TestFixA_NoBlanketAliasForBusinessPurposeCert:
    def test_blanket_alias_dict_no_longer_maps_borrowers_authorization(self):
        """The specific wrong entry is gone -- not just emptied by
        accident, confirmed the whole dict has no entry mapping to it."""
        for mapped_names in _DOCTYPE_BLANKET_ALIASES.values():
            assert "borrowers authorization" not in mapped_names

    def test_is_blanket_alias_returns_false_for_the_old_pairing(self):
        assert _is_blanket_alias(
            "borrower certification as to business purpose",
            "borrowers authorization",
        ) is False

    def test_legitimate_narrower_alias_is_unaffected(self):
        """The real, narrower name-variant alias (added 30 Sep 2026,
        commit 67fbbc8, for the SAME document under a different Task
        Tile category name) must still exist and still only runs the
        normal extracted-fields check (not a blanket satisfy-all),
        since it lives in _DOCTYPE_ALIASES, not _DOCTYPE_BLANKET_ALIASES."""
        aliases = _get_aliases("borrower certification as to business purpose")
        assert "borrower certifications and disclosure" in aliases
        assert _is_blanket_alias(
            "borrower certification as to business purpose",
            "borrower certifications and disclosure",
        ) is False

    def test_borrowers_authorization_own_canonical_type_is_unaffected(self):
        """Borrowers Authorization is still its own real document type
        with its own name variants -- removing the wrong blanket
        cross-link to a different condition doesn't touch its own
        identity resolution."""
        assert _canonical_doc_type("Borrower Authorization") == "borrowers authorization"
        assert _canonical_doc_type("Borrower Authorization Form") == "borrowers authorization"


# ---------------------------------------------------------------------------
# Fix B: Bank-statement-income-program-specific characteristics gated off
# DSCR (and other non-bank-statement) loans.
# ---------------------------------------------------------------------------

class TestFixB_BankStatementIncomeCharacteristicsGated:
    _PROGRAM_SPECIFIC_TEXTS = (
        "At least one of the borrowers must be self-employed",
        "All borrowers are required to be account holders of the bank "
        "accounts throughout the 12 or 24 months being used to qualify",
        "Most recent 2 months of business bank statements must be "
        "provided if available",
        "Evidence of online transfer/check from the business account to "
        "the personal account must be evident to consider allowing 100% "
        "of deposits",
        "When using 100% of online transfer/check deposits going from "
        "the business account to the personal account, all other "
        "deposits are excluded",
    )

    def test_program_specific_items_absent_on_dscr_loan(self):
        """A DSCR-shaped loan (round5_loan2/4's real shape) must not see
        any bank-statement-income-program-specific characteristic on its
        Bank Statement condition -- bank statements there are reserves/
        asset evidence only."""
        flags = _flags(
            occupancy="Investment",
            income_profile={"income_doc_label": "DSCR"},
            program="Investor DSCR",
        )
        assert flags["income_doc_type"] == "dscr"
        specs = guideline_canonical_specs("bank statement", flags)
        resolved_texts = {s["text"] for s in specs}
        for text in self._PROGRAM_SPECIFIC_TEXTS:
            assert text not in resolved_texts, (
                f"{text!r} should not resolve for a DSCR loan's Bank "
                "Statement condition"
            )

    def test_program_specific_items_present_on_bank_statement_loan(self):
        """Sanity/regression check: the exact same items must still
        resolve normally for a genuine bank-statement-income-qualified
        loan -- the fix must not over-gate them off their real program."""
        flags = _flags(
            occupancy="Investment",
            income_profile={"income_doc_label": "Bank Statement 12mo"},
            borrower_type="Self-Employed",
        )
        assert flags["income_doc_type"] == "bank_statement"
        specs = guideline_canonical_specs("bank statement", flags)
        resolved_texts = {s["text"] for s in specs}
        for text in self._PROGRAM_SPECIFIC_TEXTS:
            assert text in resolved_texts, (
                f"{text!r} should still resolve for a genuine bank-"
                "statement-income loan"
            )

    def test_universal_authenticity_item_still_applies_to_every_program(self):
        """The generic, non-program-specific item in the same entry
        ("Any documents not in English or US Currency must be
        translated.") must remain ungated -- confirms the fix didn't
        over-gate universal checks."""
        dscr_flags = _flags(
            occupancy="Investment",
            income_profile={"income_doc_label": "DSCR"},
            program="Investor DSCR",
        )
        specs = guideline_canonical_specs("bank statement", dscr_flags)
        resolved_texts = {s["text"] for s in specs}
        assert (
            "Any documents not in English or US Currency must be translated."
            in resolved_texts
        )

    def test_raw_spec_file_uses_the_same_condition_string_as_siblings(self):
        """Confirms the literal condition string written into
        data/canonical_doc_specs.json matches the already-gated sibling
        items exactly (not a typo'd/divergent variant that would silently
        fail to resolve)."""
        path = REPO_DIR / "data" / "canonical_doc_specs.json"
        specs = json.loads(path.read_text())
        items = specs["bank statement"]["items"]
        by_text = {item["text"]: item.get("condition") for item in items}
        for text in self._PROGRAM_SPECIFIC_TEXTS:
            assert by_text[text] == "documentation_type=bank_statement"


# ---------------------------------------------------------------------------
# Fix C: Rental-income evidence (lease vs Form 1007) no longer
# double-floored as two separate conditions on a DSCR+NOO loan.
# ---------------------------------------------------------------------------

class TestFixC_NoDuplicateRentalIncomeFloors:
    def test_dscr_noo_purchase_gets_exactly_one_rental_income_condition(self):
        """round5_loan2's real shape: DSCR, NOO, Purchase."""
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
        rental_income_conditions = types & {"FNMA Form 1007", "Rental Agreement"}
        assert rental_income_conditions == {"FNMA Form 1007"}

    def test_dscr_noo_refinance_gets_exactly_one_rental_income_condition(self):
        """round5_loan4's real shape: DSCR, NOO, Rate/Term Refinance --
        the bug fired on a refinance too, not just a purchase."""
        flags = _flags(
            purpose="Rate/Term Refinance",
            occupancy="Investment",
            income_profile={"income_doc_label": "DSCR"},
            program="Investor DSCR",
        )
        assert flags["is_dscr"] is True
        assert flags["is_noo"] is True
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        rental_income_conditions = types & {"FNMA Form 1007", "Rental Agreement"}
        assert rental_income_conditions == {"FNMA Form 1007"}

    def test_dscr_without_noo_still_gets_the_lease_floor(self):
        """Negative control: the suppression is scoped to "Form 1007 was
        ALSO floored", not a blanket DSCR-wide removal of Rental
        Agreement. If is_noo never fires (so Form 1007 is never
        floored), the is_dscr block's own Rental Agreement floor must
        still fire."""
        flags = _flags(
            purpose="Purchase",
            occupancy="Owner-Occupied",
            income_profile={"income_doc_label": "DSCR"},
            program="Investor DSCR",
        )
        assert flags["is_dscr"] is True
        assert flags["is_noo"] is False
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "FNMA Form 1007" not in types
        assert "Rental Agreement" in types

    def test_llm_proposed_lease_duplicate_is_swept_by_apply_deterministic_rules(self):
        """Round-7 follow-up (10 Dec 2026, live-reproduced on PROD,
        round5_loan2): the floor-level fix alone doesn't help when a
        per-module LLM (not the floor) independently proposes "Current
        Lease Agreement" / "Rental Income Calculations Worksheet" from
        its own guideline reading -- confirmed live via source_module
        "02" on the duplicate entries, with zero submitted appraisal
        rent-schedule evidence (so the pre-existing evidence-based gate
        never fires either). apply_deterministic_rules' final sweep must
        catch this regardless of which layer produced the duplicate."""
        flags = _flags(
            purpose="Purchase",
            occupancy="Investment",
            income_profile={"income_doc_label": "DSCR"},
            program="Investor DSCR",
        )
        llm_merged = [
            {
                "document_type": "Current Lease Agreement",
                "document_category": "Income", "priority": "P2",
                "severity": "SOFT-STOP", "source_module": "02",
                "specifications": [], "reasons_needed": ["LLM-proposed"],
            },
            {
                "document_type": "Rental Income Calculations Worksheet",
                "document_category": "Income", "priority": "P2",
                "severity": "SOFT-STOP", "source_module": "02",
                "specifications": [], "reasons_needed": ["LLM-proposed"],
            },
        ]
        docs, stats = apply_deterministic_rules(
            llm_merged, _ss(
                purpose="Purchase", occupancy="Investment",
                income_profile={"income_doc_label": "DSCR"},
                program="Investor DSCR",
            ),
            canonical_fn=_canonical_doc_type,
        )
        types = {d["document_type"] for d in docs}
        assert "FNMA Form 1007" in types
        assert "Current Lease Agreement" not in types
        assert "Rental Income Calculations Worksheet" not in types
        assert "Current Lease Agreement" in stats["removed"]
        assert "Rental Income Calculations Worksheet" in stats["removed"]

    def test_real_submitted_lease_is_not_swept_even_with_form_1007_present(self):
        """SBIQ-4275 regression guard (caught live on round5_loan4 before
        this carve-out landed): that loan's manifest has a GENUINE
        "Rental Agreement" document, which must keep surfacing/linking
        even though Form 1007 is also being asked for -- the sweep must
        only drop a SPECULATIVE lease ask with no real document behind
        it, never a real one. "Rental Income Calculations Worksheet" has
        no such carve-out (never a real borrower-submitted document) and
        must still be swept."""
        flags_kwargs = dict(
            purpose="Rate/Term Refinance", occupancy="Investment",
            income_profile={"income_doc_label": "DSCR"},
            program="Investor DSCR",
            _submitted_docs=[_submitted("Rental Agreement", "Rental Agreement")],
        )
        flags = _flags(**flags_kwargs)
        assert flags["is_dscr"] is True
        assert flags["is_noo"] is True
        llm_merged = [
            {
                "document_type": "Current Lease Agreement",
                "document_category": "Income", "priority": "P2",
                "severity": "SOFT-STOP", "source_module": "02",
                "specifications": [], "reasons_needed": ["LLM-proposed"],
            },
            {
                "document_type": "Rental Income Calculations Worksheet",
                "document_category": "Income", "priority": "P2",
                "severity": "SOFT-STOP", "source_module": "02",
                "specifications": [], "reasons_needed": ["LLM-proposed"],
            },
        ]
        docs, stats = apply_deterministic_rules(
            llm_merged, _ss(**flags_kwargs), canonical_fn=_canonical_doc_type,
        )
        types = {d["document_type"] for d in docs}
        assert "FNMA Form 1007" in types
        assert "Current Lease Agreement" in types
        assert "Rental Income Calculations Worksheet" not in types
        assert "Current Lease Agreement" not in stats["removed"]
        assert "Rental Income Calculations Worksheet" in stats["removed"]

    def test_noo_without_dscr_still_gets_form_1007_only(self):
        """Negative control: a non-DSCR NOO loan (e.g. bank-statement
        investor) must still get Form 1007 from the is_noo block, and
        never gets Rental Agreement at all (unaffected by this fix --
        the is_dscr block's floor never runs for a non-DSCR loan)."""
        flags = _flags(
            purpose="Cash-OutRefinance",
            occupancy="Investment",
            income_profile={"income_doc_label": "Bank Statement 12mo"},
            program="Flex Select",
            borrower_type="Self-Employed",
        )
        assert flags["is_dscr"] is False
        assert flags["is_noo"] is True
        docs = _floor_and_conditional(flags)
        types = _types(docs)
        assert "FNMA Form 1007" in types
        assert "Rental Agreement" not in types
