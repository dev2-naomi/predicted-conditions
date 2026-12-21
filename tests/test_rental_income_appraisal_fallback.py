"""Unit tests for the Appraisal Report -> Rental Income / FNMA Form 1007
fallback document link in run_satisfaction_pass().

When Form 1007 is bundled inside the multi-page Appraisal Report PDF with no
separate manifest entry, Rental Income / FNMA Form 1007 should still link the
Appraisal Report's document_ids (dual-tagged alongside Appraisal Report) with
status="satisfied_but_review_required" and specifications kept open for review
/ OCR Auditor verification.
"""
from unittest.mock import patch

from tools.merger_tools import _find_appraisal_report_docs, run_satisfaction_pass


def test_find_appraisal_report_docs_filters_non_report_docs():
    submitted = [
        {"name": "Appraisal Delivery Confirmation", "doc_type": "appraisal_delivery_confirmation", "document_ids": ["deliv-1"]},
        {"name": "Appraisal Invoice", "doc_type": "appraisal_invoice", "document_ids": ["inv-1"]},
        {"name": "Appraisal Report", "doc_type": "appraisal_report", "document_ids": ["app-1"]},
        {"name": "Credit Report", "doc_type": "credit_report", "document_ids": ["cr-1"]},
    ]
    found = _find_appraisal_report_docs(submitted)
    assert [d["document_ids"] for d in found] == [["app-1"]]


@patch("tools.merger_tools._llm_summarize_document_requirements", return_value="Review appraisal for embedded Form 1007.")
def test_rental_income_links_appraisal_report_when_no_standalone_1007(mock_summary):
    submitted = [
        {
            "name": "Appraisal Report",
            "doc_type": "appraisal_report",
            "document_ids": ["ef872244-9c2e-45b1-8dec-d41e0d1bb0da"],
            "extracted_fields": {"value": 600000, "appraisalDate": "2026-11-20"},
        },
    ]
    drs = [
        {
            "document_type": "Rental Income",
            "status": "needed",
            "specifications": ["Current executed lease or market rent schedule (Form 1007/1025)"],
            "satisfied_specifications": [],
            "document_ids": [],
            "reasons_needed": ["Proof of Rental Income: Current Lease or 1007"],
        },
        {
            "document_type": "FNMA Form 1007",
            "status": "needed",
            "specifications": ["Single Family Comparable Rent Schedule (Form 1007)"],
            "satisfied_specifications": [],
            "document_ids": [],
            "reasons_needed": ["Required for non-owner-occupied investment property"],
        },
    ]

    run_satisfaction_pass(drs, submitted, scenario_summary={})

    for dr in drs:
        assert dr["document_ids"] == ["ef872244-9c2e-45b1-8dec-d41e0d1bb0da"]
        assert dr["status"] == "satisfied_but_review_required"
        assert dr["satisfied_specifications"] == []
        assert len(dr["specifications"]) == 1
        assert dr["reasoning"] == "Review appraisal for embedded Form 1007."


@patch("tools.merger_tools._llm_summarize_document_requirements", return_value="Missing rental income doc.")
def test_rental_income_stays_needed_when_no_appraisal_report(mock_summary):
    submitted = [
        {
            "name": "Appraisal Delivery Confirmation",
            "doc_type": "appraisal_delivery_confirmation",
            "document_ids": ["deliv-1"],
        },
    ]
    drs = [
        {
            "document_type": "Rental Income",
            "status": "needed",
            "specifications": ["Current executed lease or market rent schedule (Form 1007/1025)"],
            "satisfied_specifications": [],
            "document_ids": [],
        },
    ]

    run_satisfaction_pass(drs, submitted, scenario_summary={})

    assert drs[0]["document_ids"] == []
    assert drs[0]["status"] == "needed"
    assert drs[0]["satisfied_specifications"] == []
