"""
xml_parser.py — Dynamic MISMO XML loan file parser.

Two-layer architecture:
  1. Generic recursive extraction  — walks the entire XML tree and captures
     every leaf value, grouped by MISMO parent container.
  2. Semantic field map             — declarative dict that maps canonical
     output field names to a prioritized list of (section, tag) candidates.

Repeating elements (liabilities, parties, assets, housing expenses, owned
properties) are collected as lists of dicts with ALL leaf values from each
element.

Public API:
  - ``parse_mismo_xml(xml_content)`` — returns the full parsed dict (same
    contract as before, plus ``raw_xml``).
  - ``xml_to_loan_profile(xml_content)`` — returns a dict shaped like
    sample_case.json ``metadata`` with an ``_xml_supplemental`` key for
    data that doesn't fit the profile shape. Single-input entry point —
    see ``build_loan_profile`` for the two-input (``loan_file_xml`` +
    ``mismo_xml``) combiner used by callers that may receive both.
  - ``build_loan_profile(loan_file_xml, mismo_xml)`` — 2026-12 input-split
    entry point. Combines the formatted/flat loan-data JSON
    (``loan_file_xml``) with the real MISMO XML export (``mismo_xml``)
    when both are supplied. See its docstring for the merge contract.
"""

from __future__ import annotations

import copy
import json
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NS_RE = re.compile(r"\{[^}]*\}")

_XLINK_NS = "http://www.w3.org/1999/xlink"


def _strip_ns(tag: str) -> str:
    return _NS_RE.sub("", tag)


def _xlink(elem: ET.Element, local: str) -> Optional[str]:
    """Read an ``xlink:*`` attribute (e.g. ``label``, ``from``, ``to``,
    ``arcrole``) off *elem*, tolerating files where the xlink namespace
    prefix maps to a different URI or is absent entirely."""
    val = elem.attrib.get(f"{{{_XLINK_NS}}}{local}")
    if val is not None:
        return val
    # Fallback: some producers emit the bare attribute name without a
    # namespace, or with a different prefix binding — scan raw attrib keys.
    for k, v in elem.attrib.items():
        if k == local or k.endswith(f"}}{local}") or k.endswith(f":{local}"):
            return v
    return None


def _is_leaf(elem: ET.Element) -> bool:
    return len(elem) == 0


def _safe_float(s: Optional[str]) -> Optional[float]:
    if s is None:
        return None
    try:
        return float(s.replace(",", "").replace("%", ""))
    except ValueError:
        return None


def _bool_val(s: Optional[str]) -> Optional[bool]:
    if s is None:
        return None
    return s.strip().lower() in ("true", "yes", "1")


# ---------------------------------------------------------------------------
# Layer 1 — Generic recursive extraction
# ---------------------------------------------------------------------------

_REPEATING_CONTAINERS = frozenset({
    "LIABILITY", "ASSET", "PARTY", "HOUSING_EXPENSE",
    "OWNED_PROPERTY", "RESIDENCE", "EMPLOYER",
    "CREDIT_SCORE", "CREDIT_SCORE_DETAIL",
    "CURRENT_INCOME_ITEM", "PURCHASE_CREDIT",
    "CLOSING_ADJUSTMENT_ITEM", "COUNSELING_EVENT",
    "LOAN_IDENTIFIER",
})


def _collect_leaves(elem: ET.Element) -> Dict[str, str]:
    """Recursively collect all leaf text values under *elem*."""
    leaves: Dict[str, str] = {}
    for child in elem.iter():
        if child is elem:
            continue
        tag = _strip_ns(child.tag)
        if _is_leaf(child) and child.text and child.text.strip():
            leaves[tag] = child.text.strip()
    return leaves


def _extract_sections(root: ET.Element) -> Dict[str, Any]:
    """Walk the full XML tree and produce a section-grouped dict.

    * Singleton containers  -> ``{"TERMS_OF_LOAN": {"BaseLoanAmount": "..."}}``
    * Repeating containers  -> ``{"LIABILITY": [{"LiabilityType": "..."}, ...]}``
    """
    sections: Dict[str, Any] = {}

    for elem in root.iter():
        tag = _strip_ns(elem.tag)

        # RELATIONSHIP elements are self-closing — all their data lives in
        # xlink:from/xlink:to/xlink:arcrole ATTRIBUTES, not child text, so
        # they'd otherwise be silently dropped by the leaf-text-only walk
        # below. These edges are what let us reliably pair a borrower's
        # CURRENT_INCOME_ITEM (dollar amount) with the specific EMPLOYER it
        # belongs to, instead of guessing by list position when a borrower
        # has multiple jobs/income items (needed to cross-check 1099/W2/etc
        # income documents against the actual 1003-declared source+amount).
        if tag == "RELATIONSHIP":
            frm = _xlink(elem, "from")
            to = _xlink(elem, "to")
            arcrole = _xlink(elem, "arcrole") or ""
            if frm and to:
                sections.setdefault("RELATIONSHIP", []).append(
                    {"from": frm, "to": to, "arcrole": arcrole}
                )
            continue

        if _is_leaf(elem):
            continue

        if tag in _REPEATING_CONTAINERS:
            leaves = _collect_leaves(elem)
            if leaves:
                label = _xlink(elem, "label")
                if label:
                    leaves["_xlink_label"] = label
                sections.setdefault(tag, []).append(leaves)
            continue

        # SUBJECT_PROPERTY is the one MISMO container that unambiguously
        # identifies THE property being financed. Its nested <ADDRESS> gets
        # captured into its own dedicated section (SUBJECT_PROPERTY_ADDRESS)
        # BEFORE falling into the generic per-tag singleton merge below —
        # otherwise that generic merge treats every <ADDRESS> anywhere in the
        # file (owned properties, borrower mailing address, borrower
        # residence, even an unrelated party's/legal entity's address) as
        # the SAME bucket, so whichever one happens to appear last in
        # document order silently overwrites the real subject property's
        # street/city/zip with an unrelated address. Scoping it here fixes
        # property_address/city/zip/state/county at the source instead of
        # leaving every downstream consistency check (1003, appraisal,
        # title, hazard insurance, purchase contract, etc.) to cross-check
        # against a Frankenstein address. See _FIELD_MAP entries below,
        # which try this section first and fall back to the generic
        # ("ADDRESS", ...) candidates for MISMO variants without a
        # SUBJECT_PROPERTY wrapper.
        if tag == "SUBJECT_PROPERTY" and "SUBJECT_PROPERTY_ADDRESS" not in sections:
            for sub in elem:
                if _strip_ns(sub.tag) == "ADDRESS":
                    addr_leaves = _collect_leaves(sub)
                    if addr_leaves:
                        sections["SUBJECT_PROPERTY_ADDRESS"] = addr_leaves
                    break

        for child in elem:
            child_tag = _strip_ns(child.tag)
            if _is_leaf(child) and child.text and child.text.strip():
                sections.setdefault(tag, {})
                if isinstance(sections[tag], dict):
                    sections[tag][child_tag] = child.text.strip()

    return sections


# ---------------------------------------------------------------------------
# Layer 2 — Semantic field map
# ---------------------------------------------------------------------------

_FIELD_MAP: Dict[str, List[tuple]] = {
    "loan_id": [
        ("LOAN_IDENTIFIER", "LoanIdentifier"),
    ],
    "purpose": [
        ("TERMS_OF_LOAN", "LoanPurposeType"),
        ("TERMS_OF_MORTGAGE", "LoanPurposeType"),
    ],
    "mortgage_type": [
        ("TERMS_OF_LOAN", "MortgageType"),
        ("TERMS_OF_MORTGAGE", "MortgageType"),
    ],
    "loan_amount": [
        ("TERMS_OF_LOAN", "BaseLoanAmount"),
        ("TERMS_OF_LOAN", "NoteAmount"),
        ("TERMS_OF_MORTGAGE", "NoteAmount"),
        ("TERMS_OF_MORTGAGE", "BaseLoanAmount"),
        ("URLA_DETAIL", "BorrowerRequestedLoanAmount"),
    ],
    "note_rate": [
        ("TERMS_OF_LOAN", "NoteRatePercent"),
        ("TERMS_OF_MORTGAGE", "NoteRatePercent"),
    ],
    "lien_priority": [
        ("TERMS_OF_LOAN", "LienPriorityType"),
        ("TERMS_OF_MORTGAGE", "LienPriorityType"),
    ],
    "amortization_type": [
        ("AMORTIZATION_RULE", "AmortizationType"),
        ("AMORTIZATION_RULE", "LoanAmortizationType"),
    ],
    "loan_term_months": [
        ("AMORTIZATION_RULE", "LoanAmortizationPeriodCount"),
        ("MATURITY_RULE", "LoanMaturityPeriodCount"),
    ],
    "interest_only": [
        ("LOAN_DETAIL", "InterestOnlyIndicator"),
    ],
    "prepay_penalty": [
        ("LOAN_DETAIL", "PrepaymentPenaltyIndicator"),
    ],
    "balloon": [
        ("LOAN_DETAIL", "BalloonIndicator"),
    ],
    "borrower_count_raw": [
        ("LOAN_DETAIL", "BorrowerCount"),
    ],
    "negative_amortization": [
        ("LOAN_DETAIL", "NegativeAmortizationIndicator"),
    ],
    "construction_loan": [
        ("LOAN_DETAIL", "ConstructionLoanIndicator"),
    ],
    "renovation_loan": [
        ("LOAN_DETAIL", "RenovationLoanIndicator"),
    ],
    "total_mortgaged_properties": [
        ("LOAN_DETAIL", "TotalMortgagedPropertiesCount"),
    ],
    "cash_out_amount": [
        ("REFINANCE", "RefinanceCashOutAmount"),
    ],
    "occupancy": [
        ("PROPERTY_DETAIL", "PropertyUsageType"),
        ("SUBJECT_PROPERTY_DETAIL", "PropertyUsageType"),
    ],
    "property_state": [
        ("SUBJECT_PROPERTY_ADDRESS", "StateCode"),
        ("ADDRESS", "StateCode"),
    ],
    "property_county": [
        ("SUBJECT_PROPERTY_ADDRESS", "CountyName"),
        ("ADDRESS", "CountyName"),
    ],
    "property_city": [
        ("SUBJECT_PROPERTY_ADDRESS", "CityName"),
        ("ADDRESS", "CityName"),
    ],
    "property_zip": [
        ("SUBJECT_PROPERTY_ADDRESS", "PostalCode"),
        ("ADDRESS", "PostalCode"),
    ],
    "property_address": [
        ("SUBJECT_PROPERTY_ADDRESS", "AddressLineText"),
        ("ADDRESS", "AddressLineText"),
    ],
    "year_built": [
        ("PROPERTY_DETAIL", "PropertyStructureBuiltYear"),
    ],
    "units": [
        ("PROPERTY_DETAIL", "FinancedUnitCount"),
    ],
    "pud_indicator": [
        ("PROPERTY_DETAIL", "PUDIndicator"),
    ],
    "in_project_indicator": [
        ("PROPERTY_DETAIL", "PropertyInProjectIndicator"),
    ],
    "mixed_use_indicator": [
        ("PROPERTY_DETAIL", "PropertyMixedUsageIndicator"),
    ],
    "attachment_type": [
        ("PROPERTY_DETAIL", "AttachmentType"),
    ],
    # Confirmed against a real MISMO FNM export sample (data/input/xml/
    # FannieExport-02122025 3.xml): SpecialFloodHazardAreaIndicator lives
    # under PROPERTY > FLOOD_DETERMINATION > FLOOD_DETERMINATION_DETAIL,
    # while PropertyFloodInsuranceIndicator lives directly under
    # PROPERTY > PROPERTY_DETAIL (a sibling of AttachmentType/PUDIndicator
    # etc. above, NOT nested under FLOOD_DETERMINATION_DETAIL). Added so
    # doc_rules.py's "flood_insurance_required" canonical-spec condition
    # (data/canonical_doc_specs.json) can resolve against the loan's own
    # actual flood determination instead of being hardcoded to always-true
    # — see tools/doc_rules.py's derive_flags for how this is consumed
    # (engine accuracy report, 17 Nov 2026, PC-06).
    "special_flood_hazard": [
        ("FLOOD_DETERMINATION_DETAIL", "SpecialFloodHazardAreaIndicator"),
    ],
    "flood_insurance_required": [
        ("PROPERTY_DETAIL", "PropertyFloodInsuranceIndicator"),
    ],
    "appraised_value": [
        ("PROPERTY_VALUATION_DETAIL", "PropertyValuationAmount"),
        ("PROPERTY_DETAIL", "PropertyEstimatedValueAmount"),
    ],
    "purchase_price": [
        ("SALES_CONTRACT_DETAIL", "SalesContractAmount"),
        ("URLA_DETAIL", "PurchasePriceAmount"),
    ],
    "ltv_explicit": [
        ("LTV", "LTVRatioPercent"),
    ],
    "cltv_explicit": [
        ("COMBINED_LTV", "CombinedLTVRatioPercent"),
    ],
    "total_monthly_income": [
        ("QUALIFICATION", "TotalMonthlyIncomeAmount"),
    ],
    "total_monthly_liabilities": [
        ("QUALIFICATION", "TotalLiabilitiesMonthlyPaymentAmount"),
    ],
    "proposed_housing_expense": [
        ("QUALIFICATION", "TotalMonthlyProposedHousingExpenseAmount"),
        ("HOUSING_EXPENSE_SUMMARY", "HousingExpenseProposedTotalMonthlyPaymentAmount"),
    ],
    "citizenship": [
        ("DECLARATION_DETAIL", "CitizenshipResidencyType"),
    ],
    "military": [
        ("BORROWER_DETAIL", "SelfDeclaredMilitaryServiceIndicator"),
    ],
    "mi_coverage": [
        ("MI_DATA_DETAIL", "MICoveragePercent"),
    ],
    "application_date": [
        ("LOAN_DETAIL", "ApplicationReceivedDate"),
    ],
    "cash_from_borrower": [
        ("CLOSING_INFORMATION_DETAIL", "CashFromBorrowerAtClosingAmount"),
    ],
    "estimated_closing_costs": [
        ("URLA_DETAIL", "EstimatedClosingCostsAmount"),
    ],
    "prepaid_items": [
        ("URLA_DETAIL", "PrepaidItemsEstimatedAmount"),
    ],
    "closing_date": [
        ("CLOSING_INFORMATION_DETAIL", "ClosingDate"),
        ("CLOSING_INFORMATION_DETAIL", "LoanEstimatedClosingDate"),
    ],
    # 15 Dec 2026: split out of the merged "closing_date" above so callers
    # can tell a REAL, scheduled ClosingDate apart from a mere
    # LoanEstimatedClosingDate projection -- confirmed via a real
    # production MISMO export (Banjara loan) that actually carries both
    # tags with the same value, distinct from the generic local sample
    # fixtures (which only ever populate the estimate, if either). The
    # Note is dated at closing, so a genuine ClosingDate is a reasonable
    # stand-in for Note Date on "within N days of Note Date" freshness
    # specs -- see tools.merger_tools._build_reference_context's
    # loan_facts["closing_date"] (real) vs loan_facts["closing_date_
    # estimated"] (projection-only, never used for day-count math).
    "closing_date_actual": [
        ("CLOSING_INFORMATION_DETAIL", "ClosingDate"),
    ],
    "closing_date_projected": [
        ("CLOSING_INFORMATION_DETAIL", "LoanEstimatedClosingDate"),
    ],
    "property_estate_type": [
        ("PROPERTY_DETAIL", "PropertyEstateType"),
    ],
    "construction_method": [
        ("PROPERTY_DETAIL", "ConstructionMethodType"),
    ],
    "community_property_state": [
        ("PROPERTY_DETAIL", "CommunityPropertyStateIndicator"),
    ],
    "hmda_rate_spread": [
        ("HMDA_LOAN_DETAIL", "HMDARateSpreadPercent"),
    ],
}


def _resolve_scalar(
    sections: Dict[str, Any],
    candidates: List[tuple],
) -> Optional[str]:
    for section, tag in candidates:
        bucket = sections.get(section)
        if bucket is None:
            continue
        if isinstance(bucket, dict):
            val = bucket.get(tag)
            if val:
                return val
        elif isinstance(bucket, list):
            for item in bucket:
                val = item.get(tag)
                if val:
                    return val
    return None


def _resolve_str(
    sections: Dict[str, Any], field: str, default: str = "unknown",
) -> str:
    candidates = _FIELD_MAP.get(field, [])
    return _resolve_scalar(sections, candidates) or default


def _resolve_float(
    sections: Dict[str, Any], field: str,
) -> Optional[float]:
    candidates = _FIELD_MAP.get(field, [])
    return _safe_float(_resolve_scalar(sections, candidates))


def _resolve_bool(
    sections: Dict[str, Any], field: str,
) -> Optional[bool]:
    candidates = _FIELD_MAP.get(field, [])
    return _bool_val(_resolve_scalar(sections, candidates))


# ---------------------------------------------------------------------------
# Format detection
# ---------------------------------------------------------------------------


def detect_format(root: ET.Element) -> str:
    tag = _strip_ns(root.tag)
    if tag in ("LOAN_APPLICATION", "MESSAGE"):
        return "ilad2"
    if tag in ("DEAL_SETS", "DEAL_SET", "DEAL", "LOANS"):
        return "fnm3"
    for elem in root.iter():
        if _strip_ns(elem.tag) == "URLA_DETAIL":
            return "fnm3"
    return "ilad2"


# ---------------------------------------------------------------------------
# Property type derivation
# ---------------------------------------------------------------------------


def _derive_property_type(
    unit_count: Optional[int],
    pud: Optional[bool],
    in_project: Optional[bool],
    mixed_use: Optional[bool],
    attachment_type: Optional[str],
) -> str:
    if mixed_use:
        return "Mixed-Use"
    if unit_count is not None:
        if unit_count >= 5:
            return "Multi 5-8"
        if 2 <= unit_count <= 4:
            return "2-4 Unit"
        if unit_count == 1:
            if pud:
                return "PUD"
            if in_project:
                return "Condo"
            return "SFR"
    return "Unknown"


# ---------------------------------------------------------------------------
# Layer 3 — Repeating element extractors (field-agnostic)
# ---------------------------------------------------------------------------

def _extract_borrowers(sections: Dict[str, Any]) -> dict:
    parties = sections.get("PARTY", [])
    borrower_parties = [
        p for p in parties
        if p.get("PartyRoleType", "").lower() == "borrower"
    ]

    names: List[str] = []
    ssns: List[str] = []
    dobs: List[str] = []
    self_employed_flags: List[bool] = []
    borrower_details: List[Dict] = []

    for party in borrower_parties:
        first = party.get("FirstName", "")
        last = party.get("LastName", "")
        middle = party.get("MiddleName", "")
        suffix = party.get("SuffixName", "")
        full_name = " ".join(filter(None, [first, middle, last, suffix]))
        if full_name:
            names.append(full_name)

        ssn = party.get("TaxpayerIdentifierValue")
        if ssn:
            ssns.append(ssn)

        dob = party.get("BorrowerBirthDate")
        if dob:
            dobs.append(dob)

        se = party.get("EmploymentBorrowerSelfEmployedIndicator")
        if se:
            self_employed_flags.append(_bool_val(se) or False)

        borrower_details.append({
            "first_name": first,
            "middle_name": middle,
            "last_name": last,
            "suffix": suffix,
            "dob": dob,
            "ssn": ssn,
            "self_employed": _bool_val(se) if se else None,
            "employer": party.get("FullName"),
            "position": party.get("EmploymentPositionDescription"),
            "employment_start": party.get("EmploymentStartDate"),
            "marital_status": party.get("MaritalStatusType"),
            "dependents": _safe_float(party.get("DependentCount")),
        })

    return {
        "names": names,
        "ssns": ssns,
        "dobs": dobs,
        "self_employed": any(self_employed_flags) if self_employed_flags else None,
        "details": borrower_details,
    }


def _extract_liabilities(sections: Dict[str, Any]) -> List[Dict]:
    raw = sections.get("LIABILITY", [])
    result = []
    for item in raw:
        result.append({
            "type": item.get("LiabilityType"),
            "monthly_payment": _safe_float(item.get("LiabilityMonthlyPaymentAmount")),
            "unpaid_balance": _safe_float(item.get("LiabilityUnpaidBalanceAmount")),
            "payoff_status": item.get("LiabilityPayoffStatusIndicator"),
            "holder": item.get("FullName"),
            "excluded": _bool_val(item.get("LiabilityExclusionIndicator")),
            "remaining_months": _safe_float(item.get("LiabilityRemainingTermMonthsCount")),
            "account_id": item.get("LiabilityAccountIdentifier"),
        })
    return result


def _extract_owned_properties(sections: Dict[str, Any]) -> List[Dict]:
    raw = sections.get("OWNED_PROPERTY", [])
    owned = []
    for item in raw:
        owned.append({
            "address": item.get("AddressLineText"),
            "value": _safe_float(
                item.get("PropertyEstimatedValueAmount")
                or item.get("PropertyCurrentValueAmount")
            ),
            "lien_upb": _safe_float(
                item.get("OwnedPropertyLienUPBAmount")
                or item.get("LiabilityUnpaidBalanceAmount")
            ),
            "rental_income": _safe_float(
                item.get("OwnedPropertyRentalIncomeNetAmount")
                or item.get("OwnedPropertyRentalIncomeGrossAmount")
                or item.get("RentalEstimatedMonthlyRentAmount")
            ),
            "disposition": (
                item.get("OwnedPropertyDispositionStatusType")
                or item.get("PropertyDispositionType")
            ),
            "is_subject": _bool_val(
                item.get("OwnedPropertySubjectIndicator")
                or item.get("SubjectIndicator")
            ),
            "property_usage": item.get("PropertyCurrentUsageType") or item.get("PropertyUsageType"),
            "state": item.get("StateCode"),
            "city": item.get("CityName"),
        })
    return owned


def _extract_housing_expenses(sections: Dict[str, Any]) -> Dict[str, List[Dict]]:
    raw = sections.get("HOUSING_EXPENSE", [])
    expenses: Dict[str, List[Dict]] = {"present": [], "proposed": []}
    for item in raw:
        timing = (item.get("HousingExpenseTimingType") or "").lower()
        entry = {
            "type": item.get("HousingExpenseType", ""),
            "amount": _safe_float(item.get("HousingExpensePaymentAmount")),
        }
        if timing == "present":
            expenses["present"].append(entry)
        elif timing == "proposed":
            expenses["proposed"].append(entry)
    return expenses


def _extract_credit_scores(sections: Dict[str, Any]) -> List[Dict]:
    raw = sections.get("CREDIT_SCORE_DETAIL", []) or sections.get("CREDIT_SCORE", [])
    scores = []
    for item in raw:
        score_val = _safe_float(item.get("CreditScoreValue"))
        if score_val and score_val > 0:
            scores.append({
                "score": int(score_val),
                "source": item.get("CreditRepositorySourceType"),
                "model": item.get("CreditScoreModelType"),
            })
    return scores


def _extract_assets(sections: Dict[str, Any]) -> List[Dict]:
    raw = sections.get("ASSET", [])
    assets = []
    for item in raw:
        assets.append({
            "type": item.get("AssetType"),
            "value": _safe_float(item.get("AssetCashOrMarketValueAmount")),
            "account_id": item.get("AssetAccountIdentifier"),
            "holder": item.get("FullName"),
        })
    return assets


# Round-4 UAT (30 Nov 2026): the earnest money deposit amount the engine
# needs to cross-check EMD Check's "amount must match the earnest money
# deposit disclosed on the purchase contract" spec (see merger_tools.py's
# _apply_emd_amount_backstop) was never parsed from the loan file at all —
# both purchase loans in the report had the figure in their loan data
# ($105,000 / $66,000) but nothing downstream could read it. MISMO v3.4
# carries this as a PURCHASE_CREDIT entry (PURCHASE_CREDIT is already a
# _REPEATING_CONTAINER above, just never consumed).
#
# Confirmed against a real producer export (compiled_inputs/montes/
# loan.xml, a genuine Purchase loan with "EMD Docs" on file): its single
# PURCHASE_CREDIT entry carries PurchaseCreditAmount=5000.00 but NO
# PurchaseCreditType tag at all -- only PurchaseCreditSourceType=
# "BorrowerPaidOutsideClosing" (a standard MISMO enum value describing
# funds the borrower paid before/outside the closing transaction, which is
# exactly how earnest money is paid). So two lookup strategies, in order:
#   1. PurchaseCreditType containing "earnest" (the textbook MISMO v3.4
#      enum value) -- preferred whenever present.
#   2. Fallback for files like montes' that never populate
#      PurchaseCreditType at all: when there's exactly ONE PURCHASE_CREDIT
#      entry on the file and it's not explicitly tagged as some OTHER kind
#      of credit (seller concession, lender/employer paid, financed MI),
#      treat it as the earnest money deposit -- the only unambiguous
#      "purchase credit" case. Multiple untyped entries are left
#      unresolved (returns None) rather than guessing which one is EMD.
def _extract_earnest_money(sections: Dict[str, Any]) -> Optional[float]:
    raw = sections.get("PURCHASE_CREDIT", [])
    if not isinstance(raw, list) or not raw:
        return None
    for item in raw:
        credit_type = (item.get("PurchaseCreditType") or "").strip().lower()
        if "earnest" in credit_type:
            amount = _safe_float(item.get("PurchaseCreditAmount"))
            if amount is not None:
                return amount
    if len(raw) == 1:
        item = raw[0]
        credit_type = (item.get("PurchaseCreditType") or "").strip().lower()
        source_type = (item.get("PurchaseCreditSourceType") or "").strip().lower()
        non_emd_markers = (
            "seller", "concession", "lender", "employer", "realestateagent",
            "builder", "relocation", "other",
        )
        if not credit_type and not any(m in source_type for m in non_emd_markers):
            return _safe_float(item.get("PurchaseCreditAmount"))
    return None


def _extract_declarations(sections: Dict[str, Any]) -> Dict[str, Optional[bool]]:
    decl_section = sections.get("DECLARATION_DETAIL", {})
    if isinstance(decl_section, list):
        merged: Dict[str, str] = {}
        for d in decl_section:
            merged.update(d)
        decl_section = merged

    declarations: Dict[str, Any] = {}
    for tag, val in decl_section.items():
        if tag == "EXTENSION":
            continue
        if isinstance(val, str) and val.lower() in ("true", "false", "yes", "no", "1", "0"):
            declarations[tag] = _bool_val(val)
        else:
            declarations[tag] = val
    return declarations


def _extract_employers(sections: Dict[str, Any]) -> List[Dict]:
    raw = sections.get("EMPLOYER", [])
    employers = []
    for item in raw:
        employers.append({
            "name": item.get("FullName"),
            "position": item.get("EmploymentPositionDescription"),
            "start_date": item.get("EmploymentStartDate"),
            "status": item.get("EmploymentStatusType"),
            "classification": item.get("EmploymentClassificationType"),
            "self_employed": _bool_val(item.get("EmploymentBorrowerSelfEmployedIndicator")),
            "months_in_line": _safe_float(item.get("EmploymentTimeInLineOfWorkMonthsCount")),
            "ownership_interest": item.get("OwnershipInterestType"),
        })
    return employers


def _extract_income_sources(sections: Dict[str, Any]) -> List[Dict]:
    """Pair each CURRENT_INCOME_ITEM (dollar amount + income type) with the
    specific EMPLOYER it belongs to, using the RELATIONSHIP graph edges
    (``CURRENT_INCOME_ITEM_IsAssociatedWith_EMPLOYER``).

    This is the 1003-declared income-by-source breakdown needed to
    cross-check income documents (1099, W2, paystub, etc.) against what the
    borrower actually reported on the loan application — both the source
    name AND the dollar amount, not just the source name.
    """
    income_items = sections.get("CURRENT_INCOME_ITEM", [])
    if not income_items:
        return []

    employers = sections.get("EMPLOYER", [])
    employers_by_label = {
        e["_xlink_label"]: e for e in employers if e.get("_xlink_label")
    }

    edges = sections.get("RELATIONSHIP", [])
    employer_label_by_income_label = {
        e["from"]: e["to"]
        for e in edges
        if "CURRENT_INCOME_ITEM_IsAssociatedWith_EMPLOYER" in e.get("arcrole", "")
    }

    single_employer = employers[0] if len(employers) == 1 else None

    sources: List[Dict] = []
    for item in income_items:
        amount = _safe_float(item.get("CurrentIncomeMonthlyTotalAmount"))
        if amount is None:
            continue
        employer = None
        income_label = item.get("_xlink_label")
        employer_label = employer_label_by_income_label.get(income_label) if income_label else None
        if employer_label:
            employer = employers_by_label.get(employer_label)
        elif single_employer is not None:
            # Only pairs are unambiguous — one employer, one plausible match.
            employer = single_employer

        sources.append({
            "employer": (employer or {}).get("FullName"),
            "self_employed": _bool_val((employer or {}).get("EmploymentBorrowerSelfEmployedIndicator")),
            "monthly_amount": amount,
            "income_type": item.get("IncomeType"),
        })
    return sources


def _extract_residences(sections: Dict[str, Any]) -> List[Dict]:
    raw = sections.get("RESIDENCE", [])
    residences = []
    for item in raw:
        residences.append({
            "address": item.get("AddressLineText"),
            "city": item.get("CityName"),
            "state": item.get("StateCode"),
            "zip": item.get("PostalCode"),
            "basis": item.get("BorrowerResidencyBasisType"),
            "type": item.get("BorrowerResidencyType"),
            "duration_months": _safe_float(item.get("BorrowerResidencyDurationMonthsCount")),
            "monthly_rent": _safe_float(item.get("MonthlyRentAmount")),
        })
    return residences


# ---------------------------------------------------------------------------
# Flat loan-data JSON object — an alternative shape for the loan_file_xml
# input, used when no real MISMO XML document is available. The same
# channel (loan_file_xml) can carry either real XML text or a flat JSON
# object like:
#   {"FicoScore": 724, "LTV": 70, "CLTV": 70, "DTI": 41.2,
#    "LoanAmount": 420000, "PropertyValue": 600000, "Occupancy": "Primary",
#    "LoanPurpose": "Purchase", "IncomeDocType": "Bank Statements: 12 Mo.",
#    "Channel": "wholesale", "BorrowerType": "Self-Employed",
#    "Citizenship": "US Citizen", "State": "CA", "County": "Orange",
#    "LoanType": "Conventional", "ReservesMonths": 0,
#    "FirstTimeHomeBuyer": "No"}
# For a DSCR-qualified primary borrower, "DTI" is replaced by a "DSCR" tier
# field instead (one of "DSCR No Ratio", "DSCR < 1%", "DSCR 1-1.14%",
# "DSCR > 1.15%") -- see the "Incomes" array note further below and
# tools/scenario_tools.py's build_scenario_summary.
# 2026-10-12 design decision: both shapes must be supported transparently --
# xml_to_loan_profile()/parse_mismo_xml() detect which one they were given
# and produce the same profile/parsed-dict shape either way, so nothing
# downstream (build_scenario_summary, etc.) needs to know or care which
# format the input arrived in.
# ---------------------------------------------------------------------------

# NOTE: kept in sync BY HAND with tools/scenario_tools.py's
# _ELIGIBILITY_FIELD_MAP (duplicated here, not imported, to avoid a
# circular import -- scenario_tools.py imports FROM this module), EXCEPT
# for "DSCR" below, which is intentionally flat-JSON-only (not part of the
# 16-field eligibility bare-minimum contract -- see "DSCR" note just below).
_FLAT_JSON_FIELD_MAP: Dict[str, str] = {
    "FicoScore": "fico",
    "LTV": "ltv_pct",
    "CLTV": "cltv_pct",
    "DTI": "dti",
    # 2026-11-03: DSCR borrowers (primary borrower's Incomes-array entry has
    # borrower_type == "DSCR") don't carry a DTI -- a DSCR tier takes its
    # place instead for program-eligibility purposes. Possible values:
    # "DSCR No Ratio", "DSCR < 1%", "DSCR 1-1.14%", "DSCR > 1.15%". See
    # tools/scenario_tools.py's build_scenario_summary required-fields logic
    # (DTI required unless primary borrower_type == "DSCR", in which case
    # this field is required instead).
    "DSCR": "dscr",
    "LoanAmount": "loan_amount",
    "PropertyValue": "property_value",
    "PropertyType": "property_type",
    "Occupancy": "occupancy",
    "LoanPurpose": "purpose",
    "IncomeDocType": "income_doc",
    "Channel": "channel",
    "BorrowerType": "borrower_type",
    "Citizenship": "citizenship",
    "State": "state",
    "County": "county",
    "LoanType": "loan_type",
    # Added 9 Dec 2026 (round-6 UAT, SBIQ-4275 investigation): this flat
    # shape DOES carry the subject property's street address under
    # "PropertyAddress" (confirmed on all 4 round5_loan1-4 UAT fixtures,
    # e.g. "1321 ASTER DR") -- it was never mapped here, so every loan
    # using this input shape got "property_address": None regardless, which
    # scenario_tools.py's build_scenario_summary then defaulted to the
    # literal string "unknown". That sentinel, in turn, silently broke
    # merger_tools.py's property-scoping filter (_filter_to_subject_property/
    # _is_subject_property_doc): "unknown" was treated as a real, comparable
    # address instead of "no address known", so a Rental Agreement/Property
    # Tax/Hazard Insurance/Flood Hazard Determination document correctly
    # matching the real subject property got wrongly excluded (its real
    # address never equals the literal word "unknown"). Root cause of Loan
    # 4's "Current Lease Agreement" never linking its in-file lease.
    "PropertyAddress": "property_address",
}

# Minimum number of recognized keys required before we treat a JSON blob as
# this flat loan-data shape (rather than, say, some unrelated small JSON
# object) -- avoids false positives on a stray `{"State": "CA"}`-ish value.
_FLAT_JSON_MIN_MATCHING_KEYS = 3

# 2026-10-13: the flat shape's old top-level "IncomeDocType"/"BorrowerType"
# scalar fields are being replaced by an "Incomes" array, to accommodate
# multiple borrowers' income documentation (primary, secondary, co-borrower)
# instead of just one -- matching the same array shape the eligibility
# engine itself consumes:
#   "Incomes": [
#       {"income_tier": "Primary", "is_primary_borrower": true,
#        "borrower_type": "Retired / Fixed Income",
#        "income_doc": "Asset Utilization", "bank_statements_kind": null},
#       {"income_tier": "Secondary", "is_primary_borrower": true,
#        "borrower_type": "Wage Earner", "income_doc": "Written VOE",
#        "bank_statements_kind": null},
#       {"income_tier": "Primary", "is_primary_borrower": false,
#        "borrower_type": "Self-Employed",
#        "income_doc": "Bank Statements: 12 Mo.",
#        "bank_statements_kind": "Personal"},
#   ]
# A DSCR-qualified primary borrower's entry looks like:
#   "Incomes": [
#       {"income_tier": "Primary", "is_primary_borrower": true,
#        "borrower_type": "DSCR", "income_doc": "DSCR Long Term Rent",
#        "bank_statements_kind": null},
#   ]
# -- borrower_type == "DSCR" (not an income_doc-label substring match) is
# what tools/scenario_tools.py's build_scenario_summary uses to swap the
# DTI requirement out for a DSCR-tier requirement instead (sourced from the
# top-level "DSCR" field above, NOT from this array).
#
# Only the PRIMARY BORROWER's entry -- income_tier == "Primary" AND
# is_primary_borrower == True -- is required for/consumed by the
# bare-minimum-fields gate (tools/scenario_tools.py's _ELIGIBILITY_FIELD_MAP
# check against metadata["income_doc"]/["borrower_type"]); note that
# "Primary" here is a TIER label (this borrower's own primary income
# source), not a borrower-order label, so a non-primary-borrower's income
# can also carry income_tier == "Primary" (their own primary income) --
# is_primary_borrower is what actually identifies the primary borrower,
# income_tier narrows down to THEIR primary (as opposed to secondary)
# income. Secondary-income and co-borrower entries are preserved verbatim
# in `_xml_supplemental["incomes"]` for any downstream consumer that wants
# them, but are not required for the gate.
#
# The OLD flat top-level "IncomeDocType"/"BorrowerType" keys are still
# honored as a fallback for any caller not yet sending "Incomes" (and for
# this flat shape's existing field-mapping detection logic below).
_PRIMARY_INCOME_TIER = "primary"


def _primary_borrower_income(incomes: Any) -> Dict[str, Any]:
    """Finds the primary borrower's entry in a flat-JSON "Incomes" array
    (income_tier == "Primary" and is_primary_borrower == True, both
    case/type-tolerant). Returns ``{}`` if ``incomes`` isn't a non-empty
    list or no entry matches -- callers should treat a ``{}`` result the
    same as "no income_doc/borrower_type known from this array", not
    raise or special-case it."""
    if not isinstance(incomes, list):
        return {}
    for entry in incomes:
        if not isinstance(entry, dict):
            continue
        tier = str(entry.get("income_tier") or "").strip().lower()
        if tier == _PRIMARY_INCOME_TIER and bool(entry.get("is_primary_borrower")):
            return entry
    return {}


def _try_parse_flat_loan_json(xml_content: Any) -> Optional[Dict[str, Any]]:
    """Detects whether ``xml_content`` is actually a flat loan-data JSON
    object rather than real MISMO XML text, and returns the parsed dict if
    so, else ``None``."""
    data: Any
    if isinstance(xml_content, dict):
        data = xml_content
    elif isinstance(xml_content, str):
        stripped = xml_content.strip()
        if not stripped or stripped.startswith("<"):
            return None  # empty, or looks like XML -- not our concern here
        try:
            data = json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            return None
    else:
        return None

    if not isinstance(data, dict):
        return None
    matching_keys = set(data.keys()) & set(_FLAT_JSON_FIELD_MAP.keys())
    if len(matching_keys) < _FLAT_JSON_MIN_MATCHING_KEYS:
        return None
    return data


def _flat_loan_json_to_profile(data: Dict[str, Any]) -> Dict[str, Any]:
    """Builds a profile dict in the SAME shape ``xml_to_loan_profile``
    normally produces from real MISMO XML, but sourced directly from a flat
    loan-data JSON object. Fields with no equivalent in this flat shape
    (borrower name, liabilities, declarations, etc.) are left at the same
    None/empty defaults the real MISMO-XML path uses when that data is
    genuinely absent from the XML -- i.e. this is a strict subset of what
    real XML can supply, never a richer/different shape. Property address
    IS available in this shape (see "PropertyAddress" in
    _FLAT_JSON_FIELD_MAP) and is mapped below."""
    incomes = data.get("Incomes")
    primary_income = _primary_borrower_income(incomes)

    metadata: Dict[str, Any] = {
        "dti": data.get("DTI"),
        # DSCR tier label for a DSCR-qualified primary borrower (see
        # "DSCR" field map note above and the "Incomes" array comment) --
        # e.g. "DSCR No Ratio", "DSCR < 1%", "DSCR 1-1.14%", "DSCR > 1.15%".
        # Only sourced from this flat loan_file_xml shape's top-level
        # "DSCR" field today; real MISMO XML and the eligibility engine do
        # not currently supply it.
        "dscr": data.get("DSCR"),
        "fico": data.get("FicoScore"),
        "itin": None,
        "state": data.get("State"),
        "units": 0,
        "county": data.get("County"),
        "escrow": None,
        "channel": data.get("Channel"),
        "ltv_pct": data.get("LTV"),
        "purpose": data.get("LoanPurpose"),
        "borrower": {"suffix": "", "last_name": "", "first_name": "", "middle_name": ""},
        "cltv_pct": data.get("CLTV"),
        "loan_type": data.get("LoanType"),
        "occupancy": data.get("Occupancy"),
        # "Incomes" array (primary borrower's entry) takes priority over the
        # old flat IncomeDocType/BorrowerType fields when both are somehow
        # present -- see the _primary_borrower_income() module comment above.
        "income_doc": primary_income.get("income_doc") or data.get("IncomeDocType"),
        "citizenship": data.get("Citizenship"),
        "co_borrower": None,
        "loan_amount": data.get("LoanAmount"),
        "loan_number": None,
        "is_us_credit": None,
        "loan_program": {
            "id": None, "name": None, "rate": None, "type": None,
            "rateRange": None, "originalApiKey": None,
        },
        "borrower_type": primary_income.get("borrower_type") or data.get("BorrowerType"),
        "property_type": data.get("PropertyType"),
        "property_value": data.get("PropertyValue"),
        # Distinct, non-collapsed values — see property_value note in
        # xml_to_loan_profile. The flat shape doesn't distinguish
        # appraised_value from purchase_price, so both default to the same
        # PropertyValue figure (a reasonable best-effort approximation).
        "appraised_value": data.get("PropertyValue"),
        "purchase_price": None,
        "rural_property": None,
        "months_reserves": data.get("ReservesMonths"),
        "property_address": data.get("PropertyAddress"),
        "secondary_income": None,
        "first_lien_amount": None,
        "prepayment_penalty": None,
        "total_liquid_assets": None,
        "secondary_income_doc": None,
        "subordinate_amount_pct": None,
        "total_investment_assets": None,
        "total_retirement_assets": None,
        "closed_end_second_amount": None,
        "from_peoples_republic_of_china": None,
        "self_employed": None,
        "military": None,
    }

    known_keys = set(_FLAT_JSON_FIELD_MAP.keys()) | {"ReservesMonths", "Incomes"}
    extra_fields = {k: v for k, v in data.items() if k not in known_keys}

    supplemental: Dict[str, Any] = {
        "liabilities": [],
        "declarations": {},
        "housing_expenses": {},
        "owned_properties": [],
        "credit_scores": [],
        "assets": [],
        "employers": [],
        "residences": [],
        "income_sources": [],
        "borrower_ssns": [],
        "borrower_dobs": [],
        "loan_terms": {
            "amortization_type": None, "term_months": None,
            "interest_only": None, "prepay_penalty": None,
            "balloon": None, "lien_priority": None,
        },
        "cash_out_amount": None,
        # Best-effort guess at this flat shape's key name for the earnest
        # money deposit amount — no sample flat loan JSON seen carries this
        # field, so both plausible names are tried; falls back to None
        # (same as every other field this flat shape can't supply) rather
        # than guessing a wrong default.
        "earnest_money_amount": data.get("EarnestMoney") or data.get("EarnestMoneyAmount"),
        "total_monthly_income": None,
        "total_monthly_liabilities": None,
        "proposed_housing_expense": None,
        "closing_date": None,
        "closing_date_actual": None,
        "closing_date_projected": None,
        "year_built": None,
        "property_city": None,
        "property_zip": None,
        "format": "flat_json",
        "raw_sections": {},
        # Any top-level keys not in the recognized field map (e.g.
        # FirstTimeHomeBuyer) -- preserved here rather than silently
        # dropped, even though no profile field consumes them today.
        "extra_flat_json_fields": extra_fields,
        # Full "Incomes" array verbatim (not just the primary borrower's
        # entry already folded into metadata["income_doc"]/["borrower_type"]
        # above) -- secondary-income and co-borrower entries have no
        # metadata field of their own yet, but are preserved here for any
        # future consumer (e.g. coborrower.py) rather than silently dropped.
        # Distinct from the unrelated, differently-shaped "income_sources"
        # key above (1003-declared income-by-source for real MISMO XML).
        "incomes": incomes if isinstance(incomes, list) else [],
    }

    return {
        "id": None,
        "workspace_id": None,
        "template_id": None,
        "template_version_id": None,
        "external_ref": None,
        "title": "Loan",
        "status": "pending",
        "metadata": metadata,
        "_xml_supplemental": supplemental,
        "created_at": None,
        "updated_at": None,
        "deleted_at": None,
    }


# ---------------------------------------------------------------------------
# Main parser — parse_mismo_xml
# ---------------------------------------------------------------------------


def parse_mismo_xml(xml_content: str) -> Dict[str, Any]:
    """Parse a MISMO XML loan file and return a structured dict.

    Return contract is compatible with the previous implementation so
    ``scenario_tools.py`` works without changes.  A new ``raw_xml`` key
    contains the full section-grouped extraction for LLM reasoning.

    ``xml_content`` may also be a flat loan-data JSON object/string (see
    ``_try_parse_flat_loan_json``) instead of real MISMO XML -- in that
    case a minimal, non-error dict is returned (no section-level raw XML
    data exists to extract from a flat JSON object).
    """
    flat = _try_parse_flat_loan_json(xml_content)
    if flat is not None:
        return {"raw_xml": {}, "format": "flat_json", "_flat_json_source": flat}

    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as e:
        return {"parse_error": str(e)}

    fmt = detect_format(root)
    sections = _extract_sections(root)

    purpose = _resolve_str(sections, "purpose")
    mortgage_type = _resolve_str(sections, "mortgage_type")
    loan_amount = _resolve_float(sections, "loan_amount")
    note_rate = _resolve_float(sections, "note_rate")
    lien_priority = _resolve_str(sections, "lien_priority")
    amort_type = _resolve_str(sections, "amortization_type")
    loan_term = _resolve_float(sections, "loan_term_months")
    interest_only = _resolve_bool(sections, "interest_only")
    prepay_penalty = _resolve_bool(sections, "prepay_penalty")
    balloon = _resolve_bool(sections, "balloon")
    cash_out_amount = _resolve_float(sections, "cash_out_amount")
    occupancy = _resolve_str(sections, "occupancy")
    prop_state = _resolve_str(sections, "property_state")
    prop_county = _resolve_str(sections, "property_county")
    prop_city = _resolve_str(sections, "property_city")
    prop_zip = _resolve_str(sections, "property_zip")
    prop_address = _resolve_str(sections, "property_address")
    year_built = _resolve_float(sections, "year_built")
    units = _resolve_float(sections, "units")
    appraised_value = _resolve_float(sections, "appraised_value")
    purchase_price = _resolve_float(sections, "purchase_price")
    earnest_money_amount = _extract_earnest_money(sections)
    citizenship = _resolve_str(sections, "citizenship")
    military = _resolve_bool(sections, "military")
    total_monthly_income = _resolve_float(sections, "total_monthly_income")
    total_monthly_liabilities_val = _resolve_float(sections, "total_monthly_liabilities")
    proposed_housing_expense = _resolve_float(sections, "proposed_housing_expense")
    borrower_count_raw = _resolve_float(sections, "borrower_count_raw")
    closing_date = _resolve_str(sections, "closing_date", default=None)
    closing_date_actual = _resolve_str(sections, "closing_date_actual", default=None)
    closing_date_projected = _resolve_str(sections, "closing_date_projected", default=None)

    special_flood_hazard = _resolve_bool(sections, "special_flood_hazard")
    flood_insurance_required = _resolve_bool(sections, "flood_insurance_required")

    # Round-4 UAT (30 Nov 2026) dig-more item 9 (Certificate of
    # Occupancy / Tax Estimate for new construction): these two resolver
    # keys (CONSTRUCTION_LOAN_INDICATOR / ConstructionMethodType) already
    # existed in the registry but were never actually called here -- dead
    # code, confirmed via a real 4-fixture check that every one of them
    # resolves to ConstructionMethodType="SiteBuilt" / ConstructionLoanIndicator
    # =false (i.e. the field names/values are real and well-formed MISMO,
    # just never wired into the result dict). No local fixture has an
    # actual new-construction loan, so the "is new construction" heuristic
    # below is grounded in confirmed real field names/values but NOT
    # live-verified against a true-positive sample -- see
    # doc_rules.py's is_new_construction flag for how it's consumed.
    construction_loan_indicator = _resolve_bool(sections, "construction_loan")
    construction_method = _resolve_str(sections, "construction_method")

    pud = _resolve_bool(sections, "pud_indicator")
    in_project = _resolve_bool(sections, "in_project_indicator")
    mixed_use = _resolve_bool(sections, "mixed_use_indicator")
    attachment = _resolve_str(sections, "attachment_type", default="")
    units_int = int(units) if units is not None else None
    property_type = _derive_property_type(
        units_int, pud, in_project, mixed_use, attachment or None,
    )

    ltv = None
    if loan_amount and appraised_value and appraised_value > 0:
        ltv = round(loan_amount / appraised_value * 100, 3)
    ltv_explicit = _resolve_float(sections, "ltv_explicit")
    if ltv_explicit:
        ltv = ltv_explicit
    cltv = _resolve_float(sections, "cltv_explicit")

    dti = None
    if total_monthly_income and total_monthly_income > 0:
        total_liabs = total_monthly_liabilities_val or 0
        dti = round(total_liabs / total_monthly_income * 100, 2)

    borrower_data = _extract_borrowers(sections)
    credit_scores = _extract_credit_scores(sections)
    fico = min(cs["score"] for cs in credit_scores) if credit_scores else None
    housing_expenses = _extract_housing_expenses(sections)
    liabilities = _extract_liabilities(sections)
    owned_properties = _extract_owned_properties(sections)
    declarations = _extract_declarations(sections)
    assets = _extract_assets(sections)
    employers = _extract_employers(sections)
    residences = _extract_residences(sections)

    loan_id = "unknown"
    loan_id_entries = sections.get("LOAN_IDENTIFIER", [])
    if isinstance(loan_id_entries, list):
        for entry in loan_id_entries:
            lid = entry.get("LoanIdentifier")
            if lid:
                loan_id = lid
                break

    borrower_count = int(borrower_count_raw) if borrower_count_raw else None
    if not borrower_count and borrower_data["names"]:
        borrower_count = len(borrower_data["names"])

    result: Dict[str, Any] = {
        "format": fmt,
        "loan_id": loan_id,
        "purpose": purpose,
        "mortgage_type": mortgage_type,
        "loan_amount": loan_amount,
        "note_rate": note_rate,
        "amortization_type": amort_type,
        "loan_term_months": loan_term,
        "interest_only": interest_only,
        "prepay_penalty": prepay_penalty,
        "balloon": balloon,
        "occupancy": occupancy,
        "property_state": prop_state,
        "property_county": prop_county,
        "property_city": prop_city,
        "property_zip": prop_zip,
        "property_address": prop_address,
        "units": units,
        "property_type": property_type,
        "year_built": year_built,
        "appraised_value": appraised_value,
        "purchase_price": purchase_price,
        "earnest_money_amount": earnest_money_amount,
        "special_flood_hazard": special_flood_hazard,
        "flood_insurance_required": flood_insurance_required,
        "construction_loan_indicator": construction_loan_indicator,
        "construction_method": construction_method,
        "lien_priority": lien_priority,
        "fico": fico,
        "ltv": ltv,
        "cltv": cltv,
        "borrower_count": borrower_count,
        "self_employed": borrower_data["self_employed"],
        "borrower_names": borrower_data["names"],
        "borrower_ssns": borrower_data["ssns"],
        "borrower_dobs": borrower_data["dobs"],
        "citizenship": citizenship,
        "military": military,
        "declarations": declarations,
        "liabilities": liabilities,
        "owned_properties": owned_properties,
        "credit_scores": credit_scores,
        "cash_out_amount": cash_out_amount,
        "total_monthly_income": total_monthly_income,
        "total_monthly_liabilities": total_monthly_liabilities_val,
        "proposed_housing_expense": proposed_housing_expense,
        "closing_date": closing_date,
        "closing_date_actual": closing_date_actual,
        "closing_date_projected": closing_date_projected,
        "housing_expenses": housing_expenses,
        "assets": assets,
        "employers": employers,
        "residences": residences,
        "income_sources": _extract_income_sources(sections),
        "borrower_details": borrower_data["details"],
        "raw_xml": sections,
    }

    if dti is not None:
        result["dti"] = dti

    return result


# ---------------------------------------------------------------------------
# xml_to_loan_profile — produces sample_case.json-shaped output
# ---------------------------------------------------------------------------

_LIEN_MAP = {
    "FirstLien": "First Lien",
    "SecondLien": "Second Lien",
}

_CITIZENSHIP_MAP = {
    "USCitizen": "US Citizen",
    "PermanentResidentAlien": "Permanent Resident",
    "NonPermanentResidentAlien": "Non-Permanent Resident",
}


def xml_to_loan_profile(xml_content: str) -> Dict[str, Any]:
    """Parse MISMO XML and return a dict shaped like sample_case.json.

    The ``metadata`` block mirrors the fields from the platform JSON.
    Fields that cannot be derived from the XML are set to ``None``.
    An ``_xml_supplemental`` key carries rich data (liabilities,
    declarations, housing expenses, etc.) that the profile shape
    doesn't accommodate.

    ``xml_content`` may also be a flat loan-data JSON object/string (e.g.
    ``{"FicoScore": 724, "LTV": 70, ...}``) instead of real MISMO XML --
    see ``_try_parse_flat_loan_json``/``_flat_loan_json_to_profile``. Both
    shapes return a profile dict in the same contract.
    """
    flat = _try_parse_flat_loan_json(xml_content)
    if flat is not None:
        return _flat_loan_json_to_profile(flat)

    parsed = parse_mismo_xml(xml_content)

    if "parse_error" in parsed:
        return {"parse_error": parsed["parse_error"]}

    borrower_details = parsed.get("borrower_details", [])
    primary = borrower_details[0] if borrower_details else {}
    co_borrower = borrower_details[1] if len(borrower_details) > 1 else None

    # NOTE: property_value below deliberately COLLAPSES appraised_value and
    # purchase_price into a single "best available property value" figure —
    # kept only for existing consumers that want a single fallback number
    # (e.g. detect_contradictions' appraisal-vs-profile VALUE_MISMATCH
    # check). Do NOT use property_value as a stand-in for purchase_price
    # specifically: on a real purchase transaction both appraised_value and
    # purchase_price are commonly present AND DIFFERENT (e.g. contract price
    # vs. appraised value), and property_value here always prefers
    # appraised_value when both exist — so a consumer reading
    # property_value as "the purchase price" would silently get the
    # appraised value instead whenever the two differ (observed live: a
    # Purchase Contract consistency spec embedding the WRONG dollar figure).
    # appraised_value/purchase_price are also exposed below as their OWN
    # distinct keys so downstream code (build_scenario_summary) can read
    # the correct one without this collapsing.
    property_value = parsed.get("appraised_value") or parsed.get("purchase_price")

    metadata: Dict[str, Any] = {
        "dti": parsed.get("dti"),
        # No real MISMO XML tag is currently mapped for this -- DSCR tier
        # is only sourced from the flat loan_file_xml shape's "DSCR" field
        # (see _flat_loan_json_to_profile above) or an eligibility_json
        # overlay, never from real XML text.
        "dscr": None,
        "fico": parsed.get("fico"),
        "itin": None,
        "state": parsed.get("property_state"),
        # Round-4 UAT (30 Nov 2026) dig-more item 9 -- see the module
        # comment above parse_mismo_xml's own construction_loan_indicator/
        # construction_method resolution for what is and isn't confirmed
        # here. True whenever the MISMO construction-loan indicator is
        # explicitly set, OR the construction method is a real,
        # non-"SiteBuilt" value (new construction, manufactured, etc.) --
        # None (unknown) when the loan carries no construction section at
        # all, same "unknown stays unknown" convention as
        # flood_insurance_required above.
        "is_new_construction": (
            True if parsed.get("construction_loan_indicator") is True
            else (
                True if (
                    parsed.get("construction_method")
                    and parsed.get("construction_method") != "SiteBuilt"
                )
                else (
                    False if (
                        parsed.get("construction_loan_indicator") is False
                        or parsed.get("construction_method") == "SiteBuilt"
                    )
                    else None
                )
            )
        ),
        "units": int(parsed["units"]) if parsed.get("units") else 0,
        "county": parsed.get("property_county"),
        "escrow": None,
        "channel": None,
        "ltv_pct": parsed.get("ltv"),
        "purpose": parsed.get("purpose"),
        "borrower": {
            "suffix": primary.get("suffix", ""),
            "last_name": primary.get("last_name", ""),
            "first_name": primary.get("first_name", ""),
            "middle_name": primary.get("middle_name", ""),
        },
        # NOTE: intentionally no "or 0" fallback here (unlike some other
        # fields) -- a genuinely-unknown CLTV must stay None, not silently
        # become a false "0% CLTV" sentinel. build_scenario_summary's
        # bare-minimum-fields gate (tools/scenario_tools.py) relies on None
        # to detect "CLTV truly unknown" vs. a real value; defaulting to 0
        # would make that check permanently unable to catch missing CLTV.
        "cltv_pct": parsed.get("cltv"),
        "loan_type": _LIEN_MAP.get(parsed.get("lien_priority", ""), parsed.get("lien_priority")),
        "occupancy": parsed.get("occupancy"),
        "income_doc": None,
        "citizenship": _CITIZENSHIP_MAP.get(
            parsed.get("citizenship", ""), parsed.get("citizenship"),
        ),
        "co_borrower": {
            "suffix": co_borrower.get("suffix", ""),
            "last_name": co_borrower.get("last_name", ""),
            "first_name": co_borrower.get("first_name", ""),
            "middle_name": co_borrower.get("middle_name", ""),
        } if co_borrower else None,
        "loan_amount": parsed.get("loan_amount"),
        "loan_number": parsed.get("loan_id"),
        "is_us_credit": None,
        "loan_program": {
            "id": None,
            "name": None,
            "rate": parsed.get("note_rate"),
            "type": parsed.get("mortgage_type"),
            "rateRange": None,
            "originalApiKey": None,
        },
        "borrower_type": None,
        "property_type": parsed.get("property_type"),
        "property_value": property_value,
        # Distinct, non-collapsed values — see property_value note above.
        "appraised_value": parsed.get("appraised_value"),
        "purchase_price": parsed.get("purchase_price"),
        "special_flood_hazard": parsed.get("special_flood_hazard"),
        "flood_insurance_required": parsed.get("flood_insurance_required"),
        "rural_property": None,
        "months_reserves": None,
        "property_address": parsed.get("property_address"),
        "secondary_income": None,
        "first_lien_amount": None,
        "prepayment_penalty": parsed.get("prepay_penalty"),
        "total_liquid_assets": None,
        "secondary_income_doc": None,
        "subordinate_amount_pct": None,
        "total_investment_assets": None,
        "total_retirement_assets": None,
        "closed_end_second_amount": None,
        "from_peoples_republic_of_china": None,
        "self_employed": parsed.get("self_employed"),
        "military": parsed.get("military"),
    }

    supplemental: Dict[str, Any] = {
        "liabilities": parsed.get("liabilities", []),
        "declarations": parsed.get("declarations", {}),
        "housing_expenses": parsed.get("housing_expenses", {}),
        "owned_properties": parsed.get("owned_properties", []),
        "credit_scores": parsed.get("credit_scores", []),
        "assets": parsed.get("assets", []),
        "employers": parsed.get("employers", []),
        "residences": parsed.get("residences", []),
        "income_sources": parsed.get("income_sources", []),
        "borrower_ssns": parsed.get("borrower_ssns", []),
        "borrower_dobs": parsed.get("borrower_dobs", []),
        "loan_terms": {
            "amortization_type": parsed.get("amortization_type"),
            "term_months": parsed.get("loan_term_months"),
            "interest_only": parsed.get("interest_only"),
            "prepay_penalty": parsed.get("prepay_penalty"),
            "balloon": parsed.get("balloon"),
            "lien_priority": parsed.get("lien_priority"),
        },
        "cash_out_amount": parsed.get("cash_out_amount"),
        "earnest_money_amount": parsed.get("earnest_money_amount"),
        "total_monthly_income": parsed.get("total_monthly_income"),
        "total_monthly_liabilities": parsed.get("total_monthly_liabilities"),
        "proposed_housing_expense": parsed.get("proposed_housing_expense"),
        "closing_date": parsed.get("closing_date"),
        "closing_date_actual": parsed.get("closing_date_actual"),
        "closing_date_projected": parsed.get("closing_date_projected"),
        "year_built": parsed.get("year_built"),
        "property_city": parsed.get("property_city"),
        "property_zip": parsed.get("property_zip"),
        "format": parsed.get("format"),
        "raw_sections": parsed.get("raw_xml", {}),
    }

    return {
        "id": None,
        "workspace_id": None,
        "template_id": None,
        "template_version_id": None,
        "external_ref": None,
        "title": "Loan",
        "status": "pending",
        "metadata": metadata,
        "_xml_supplemental": supplemental,
        "created_at": None,
        "updated_at": None,
        "deleted_at": None,
    }


# ---------------------------------------------------------------------------
# build_loan_profile — 2026-12 two-input combiner
# ---------------------------------------------------------------------------
# Design change: ``loan_file_xml`` and the real MISMO XML export used to be
# ONE EITHER/OR field (auto-detected as flat loan-data JSON or real XML
# text -- see ``_try_parse_flat_loan_json`` above). Callers now send BOTH,
# as two separate fields:
#   - ``loan_file_xml``  -> the formatted/flat loan-data JSON object (the
#     ~16 canonical eligibility fields: FICO, LTV, CLTV, DTI/DSCR, loan
#     amount, property value/type, occupancy, purpose, channel,
#     citizenship, state/county, loan type, and the "Incomes" array).
#   - ``mismo_xml``       -> the real MISMO XML loan export -- richer
#     borrower identity, liabilities, declarations, owned properties,
#     housing expenses, etc. that the flat JSON shape never carries.
#
# Merge rule when both are present: the canonical fields above ALWAYS come
# from loan_file_xml's JSON value when it supplies one -- real MISMO XML
# essentially never carries FicoScore/IncomeDocType/Channel/BorrowerType/
# DSCR, and even for the fields it occasionally does carry (LTV, CLTV,
# PropertyType, Occupancy, ...), the flat JSON is the deliberately-curated
# value the caller wants used. Everything else (metadata fields the flat
# JSON shape never populates, plus the entire ``_xml_supplemental`` block)
# comes from mismo_xml, since the flat JSON shape is a strict subset and
# always leaves those at None/empty.
#
# Backward compatibility: ``loan_file_xml`` alone still auto-detects flat
# JSON vs. real XML exactly as before (pre-split callers that only ever
# sent one field, with real XML text, keep working unchanged). ``mismo_xml``
# alone (no loan_file_xml) is treated as an XML-only input, equivalent to
# the old real-XML-in-loan_file_xml case.
_FLAT_JSON_CANONICAL_METADATA_KEYS = frozenset(_FLAT_JSON_FIELD_MAP.values())


def build_loan_profile(loan_file_xml: Any = "", mismo_xml: Any = "") -> Dict[str, Any]:
    """Combine ``loan_file_xml`` (formatted JSON) and ``mismo_xml`` (real
    MISMO XML) into a single profile dict. See the module comment just
    above this function for the full merge contract.

    Behaves exactly like ``xml_to_loan_profile(loan_file_xml)`` when
    ``mismo_xml`` is empty/absent, and exactly like
    ``xml_to_loan_profile(mismo_xml)`` when ``loan_file_xml`` is
    empty/absent -- i.e. a strict superset of the pre-split single-field
    behavior.
    """
    json_profile = xml_to_loan_profile(loan_file_xml) if loan_file_xml else None
    xml_profile = xml_to_loan_profile(mismo_xml) if mismo_xml else None

    # A parse error on one side shouldn't sink an otherwise-good input on
    # the other side -- only surface a parse_error if the side we'd
    # otherwise fall back to is itself absent or also broken.
    if json_profile is not None and "parse_error" in json_profile:
        if xml_profile is None or "parse_error" in xml_profile:
            return json_profile
        json_profile = None
    if xml_profile is not None and "parse_error" in xml_profile:
        xml_profile = None

    if json_profile is not None and xml_profile is None:
        return json_profile
    if xml_profile is not None and json_profile is None:
        return xml_profile
    if json_profile is None and xml_profile is None:
        # Neither field was provided at all -- preserve the old "empty
        # string -> parse_error" behavior callers may rely on.
        return xml_to_loan_profile(loan_file_xml or mismo_xml or "")

    # Both present and both parsed cleanly -- merge, XML as the richer
    # base, JSON's canonical fields overriding on top.
    merged = copy.deepcopy(xml_profile)
    merged_meta = merged.setdefault("metadata", {})
    json_meta = json_profile.get("metadata", {})
    for key in _FLAT_JSON_CANONICAL_METADATA_KEYS:
        val = json_meta.get(key)
        if val is not None:
            merged_meta[key] = val
    return merged
