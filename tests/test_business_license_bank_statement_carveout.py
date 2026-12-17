"""Unit tests for the "Business License" carve-out in
tools/merger_tools.py's run_satisfaction_pass.

Background: doc_rules.py's `_eligibility_category_doc_map()` floors an
unconditional, HARD-STOP "Business License" document_request for every
self-employed borrower whenever the eligibility engine's generic "Income
Documentation (Bank Statement - Business)" checklist template includes
"Business License" as an `expected` key -- which it does for essentially
every bank-statement-income self-employed borrower, regardless of whether
the specific business actually needs a license. But NQM Funding's own
"VERIFICATION OF SELF- EMPLOYMENT" guideline (p. 55) treats a business
license as only ONE of several acceptable ways to independently verify the
business exists -- it explicitly also accepts "evidence of receipt of
business income ... supported by ... bank statements showing business
deposits". Confirmed against a real loan (self-employed borrower, "Prestige
Adult Care Home LLC", income documented via 12-month business bank
statements) where a submitted CPA letter independently confirms "The
company is currently active for 2026" -- i.e. real alternative
verification was present in the file; the pipeline just didn't recognize
business bank statements as a valid substitute for a literal license.

Run with:
    python3 -m pytest tests/test_business_license_bank_statement_carveout.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from dotenv import load_dotenv
load_dotenv(REPO_DIR / ".env")

from tools.merger_tools import (
    run_satisfaction_pass,
    _business_license_satisfied_via_bank_statements,
)


def _base_ss(**overrides):
    ss = {
        "purpose": "Cash-Out Refinance",
        "occupancy": "Investment",
        "income_profile": {
            "income_types": ["bank_statement"],
            "primary_income_type": "bank_statement",
            "income_doc_label": "Bank Statements: 12 Mo.",
        },
        "asset_profile": {},
        "reo_summary": {"total_properties_owned": 0},
        "property": {},
        "_submitted_docs": [],
    }
    ss.update(overrides)
    return ss


def _business_license_dr():
    return {
        "document_type": "Business License",
        "document_category": "Income",
        "party": "borrower",
        "priority": "P1",
        "severity": "HARD-STOP",
        "status": "needed",
        "specifications": [
            {"text": "Current, unexpired business license (or equivalent "
                     "registration) for the borrower's self-employed "
                     "business"},
            {"text": "Business name matches the business name on the loan "
                     "application"},
        ],
        "reasons_needed": [
            "Program eligibility requires proof of active business "
            "licensure for self-employed borrowers"
        ],
        "satisfied_specifications": [],
        "document_ids": [],
    }


_BUSINESS_BANK_STATEMENT_DOC = {
    "document_id": "bs-1",
    "document_ids": ["bs-1"],
    "name": "Bank Statement",
    "doc_type": "bank_statement",
    "extracted_fields": {
        "bank": {"name": "KeyBank"},
        "accounts": [{"accountHolderTypes": ["business"]}],
    },
}


class TestBusinessLicenseSatisfiedViaBankStatements:
    def test_helper_returns_bank_statement_docs_for_bank_statement_income(self):
        ss = _base_ss(_submitted_docs=[_BUSINESS_BANK_STATEMENT_DOC])
        docs = _business_license_satisfied_via_bank_statements(
            ss["_submitted_docs"], ss,
        )
        assert docs == [_BUSINESS_BANK_STATEMENT_DOC]

    def test_helper_returns_empty_when_income_is_not_bank_statement(self):
        ss = _base_ss(
            income_profile={
                "income_types": ["W2"],
                "primary_income_type": "w2",
                "income_doc_label": "W-2",
            },
            _submitted_docs=[_BUSINESS_BANK_STATEMENT_DOC],
        )
        assert _business_license_satisfied_via_bank_statements(
            ss["_submitted_docs"], ss,
        ) == []

    def test_helper_returns_empty_when_no_bank_statement_submitted(self):
        ss = _base_ss(_submitted_docs=[])
        assert _business_license_satisfied_via_bank_statements(
            ss["_submitted_docs"], ss,
        ) == []

    def test_satisfaction_pass_satisfies_business_license_via_bank_statements(self):
        ss = _base_ss(_submitted_docs=[_BUSINESS_BANK_STATEMENT_DOC])
        dr = _business_license_dr()
        run_satisfaction_pass([dr], ss["_submitted_docs"], ss)

        assert dr["status"] == "satisfied_but_review_required"
        assert dr["specifications"] == []
        assert len(dr["satisfied_specifications"]) == 2
        assert dr["document_ids"] == ["bs-1"]
        for spec in dr["satisfied_specifications"]:
            assert "bank statements" in spec["reason"].lower()
            assert spec["satisfied_by_document_ids"] == ["bs-1"]

    def test_satisfaction_pass_leaves_business_license_needed_without_bank_statements(self):
        ss = _base_ss(_submitted_docs=[])
        dr = _business_license_dr()
        run_satisfaction_pass([dr], ss["_submitted_docs"], ss)

        assert dr["status"] == "needed"
        assert dr["document_ids"] == []
        assert dr["satisfied_specifications"] == []

    def test_satisfaction_pass_leaves_business_license_needed_for_w2_borrower(self):
        ss = _base_ss(
            income_profile={
                "income_types": ["W2"],
                "primary_income_type": "w2",
                "income_doc_label": "W-2",
            },
            _submitted_docs=[_BUSINESS_BANK_STATEMENT_DOC],
        )
        dr = _business_license_dr()
        run_satisfaction_pass([dr], ss["_submitted_docs"], ss)

        assert dr["status"] == "needed"
        assert dr["document_ids"] == []

    def test_literal_business_license_document_still_satisfies_normally(self):
        """A real Business License document, if one IS submitted, must
        still go through the normal satisfaction path -- this carve-out
        only ever fires in the `if not matches` (no literal match at all)
        branch, so it must not short-circuit/interfere when a genuine
        Business License document exists."""
        ss = _base_ss(_submitted_docs=[
            _BUSINESS_BANK_STATEMENT_DOC,
            {
                "document_id": "bl-1",
                "document_ids": ["bl-1"],
                "name": "Business License",
                "doc_type": "business_license",
                "extracted_fields": {},
            },
        ])
        dr = _business_license_dr()
        run_satisfaction_pass([dr], ss["_submitted_docs"], ss)

        # Matched the literal Business License doc (not the bank statement
        # carve-out) -- document_ids should point at the real license doc.
        assert dr["document_ids"] == ["bl-1"]
