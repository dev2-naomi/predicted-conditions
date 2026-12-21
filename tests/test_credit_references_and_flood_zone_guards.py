"""Unit tests for:
1. Credit Report 'verification of all credit references provided on the loan
   application' requiring 100% of declared liability holders (not majority).
2. Flood Hazard Determination SFHA / flood-zone specs defaulting to
   unsatisfied when flood-zone metadata is absent from the document schema.
"""
from tools.merger_tools import (
    _guard_credit_references_all_verified,
    _guard_flood_zone_metadata_required,
)

_CREDIT_REF_SPEC = (
    "Credit report must include verification of all credit references provided on the loan application"
)
_SFHA_SPEC = (
    "Flood insurance is required when property is located in a Special Flood Hazard Area (SFHA), "
    "Coastal Barrier System (CBRS), or Otherwise Protected Area (OPA)"
)
_FEMA_BASE_SPEC = "Flood Certificate must be provided by the Federal Emergency Management Agency (FEMA)"


def test_credit_references_rejects_majority_match_jaime_pressly():
    satisfied = [{"specification": _CREDIT_REF_SPEC, "reason": "3 of 4 matched"}]
    all_fields = [{
        "creditTradeLines": [
            {"lender": {"name": "SBA"}},
            {"lender": {"name": "BMW FIN SVC"}},
            {"lender": {"name": "CITI"}},
            {"lender": {"name": "CAPITAL ONE BANK USA"}},
        ]
    }]
    ref_ctx = {
        "loan_facts": {
            "liability_holders_on_application": ["SBA", "BMW FIN SVC", "CITI", "PRIVATE MORTGAGE"]
        }
    }
    _guard_credit_references_all_verified("Credit Report", satisfied, all_fields, ref_ctx)
    assert satisfied == []


def test_credit_references_rejects_majority_match_nick_thong():
    satisfied = [{"specification": _CREDIT_REF_SPEC, "reason": "5 of 6 matched"}]
    all_fields = [{
        "creditTradeLines": [
            {"lender": {"name": "SUN WEST MORTGAGE CO"}},
            {"lender": {"name": "SELECT PORTFOLIO SVCIN"}},
            {"lender": {"name": "EAST WEST BANK"}},
            {"lender": {"name": "CITI"}},
            {"lender": {"name": "BANK OF AMERICA"}},
        ]
    }]
    ref_ctx = {
        "loan_facts": {
            "liability_holders_on_application": [
                "SUN WEST MORTGAGE CO I",
                "SELECT PORTFOLIO SVCIN",
                "EAST WEST BANK",
                "CITI",
                "BANK OF AMERICA",
                "SHELLPOINT",
            ]
        }
    }
    _guard_credit_references_all_verified("Credit Report", satisfied, all_fields, ref_ctx)
    assert satisfied == []


def test_credit_references_allows_when_all_holders_verified():
    satisfied = [{"specification": _CREDIT_REF_SPEC, "reason": "All 5 matched"}]
    all_fields = [{
        "creditTradeLines": [
            {"lender": {"name": "SUN WEST MORTGAGE CO"}},
            {"lender": {"name": "SELECT PORTFOLIO SVCIN"}},
            {"lender": {"name": "EAST WEST BANK"}},
            {"lender": {"name": "CITI"}},
            {"lender": {"name": "BANK OF AMERICA"}},
        ]
    }]
    ref_ctx = {
        "loan_facts": {
            "liability_holders_on_application": [
                "SUN WEST MORTGAGE CO I",
                "SELECT PORTFOLIO SVCIN",
                "EAST WEST BANK",
                "CITI",
                "BANK OF AMERICA",
            ]
        }
    }
    _guard_credit_references_all_verified("Credit Report", satisfied, all_fields, ref_ctx)
    assert len(satisfied) == 1
    assert satisfied[0]["specification"] == _CREDIT_REF_SPEC


def test_flood_zone_guard_drops_sfha_spec_when_metadata_missing():
    satisfied = [
        {"specification": _FEMA_BASE_SPEC, "reason": "Flood cert on file"},
        {"specification": _SFHA_SPEC, "reason": "Assumed not in SFHA"},
    ]
    # Real Jaime Pressly Flood Certification metadata — no floodZone/SFHA field
    all_fields = [{
        "date": "2026-11-04",
        "lender": "Atlantic Coast Mortgage, LLC",
        "category": "538_Flood Certification",
        "borrowers": [{"firstName": "Jaime", "lastName": "Pressly"}],
    }]
    _guard_flood_zone_metadata_required("Flood Hazard Determination", satisfied, all_fields)
    assert [s["specification"] for s in satisfied] == [_FEMA_BASE_SPEC]


def test_flood_zone_guard_keeps_sfha_spec_when_flood_zone_present():
    satisfied = [
        {"specification": _FEMA_BASE_SPEC, "reason": "Flood cert on file"},
        {"specification": _SFHA_SPEC, "reason": "Zone X confirmed"},
    ]
    all_fields = [{
        "date": "2026-11-04",
        "floodZone": "X",
        "specialFloodHazardArea": False,
    }]
    _guard_flood_zone_metadata_required("Flood Hazard Determination", satisfied, all_fields)
    assert len(satisfied) == 2
