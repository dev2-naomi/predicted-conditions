"""
normalize.py — Shared normalization for document request dicts.

Ensures consistent casing, valid enum values, required field presence,
and maps LLM-generated document names to canonical masterlist names.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_VALID_PRIORITIES = {"P0", "P1", "P2", "P3"}
_VALID_SEVERITIES = {"HARD-STOP", "SOFT-STOP"}
_VALID_CATEGORIES = {
    "Program Eligibility", "Income", "Assets", "Credit",
    "Property", "Appraisal", "Title", "Compliance", "Closing", "Other",
    "Cross-Cutting",
}
_VALID_STATUSES = {
    "needed", "partially_satisfied", "satisfied_but_review_required", "unknown",
}

_PRIORITY_ALIASES: dict[str, str] = {
    "p0": "P0", "p1": "P1", "p2": "P2", "p3": "P3",
    "critical": "P0", "high": "P1", "medium": "P2", "low": "P3",
    "conditional": "P2",
}

_SEVERITY_ALIASES: dict[str, str] = {
    "hard-stop": "HARD-STOP", "hard_stop": "HARD-STOP", "hardstop": "HARD-STOP",
    "soft-stop": "SOFT-STOP", "soft_stop": "SOFT-STOP", "softstop": "SOFT-STOP",
}

_CATEGORY_ALIASES: dict[str, str] = {
    "cross_cutting": "Cross-Cutting", "crosscutting": "Cross-Cutting",
    "cross-cutting": "Cross-Cutting", "program eligibility": "Program Eligibility",
    "program_eligibility": "Program Eligibility",
    "income": "Income", "assets": "Assets", "credit": "Credit",
    "property": "Property", "appraisal": "Appraisal",
    "property_appraisal": "Property", "property/appraisal": "Property",
    "title": "Title", "title_closing": "Title", "title/closing": "Title",
    "closing": "Closing", "compliance": "Compliance", "other": "Other",
}

# ---------------------------------------------------------------------------
# Document-type name mapping: LLM-generated name -> canonical masterlist name
# ---------------------------------------------------------------------------
# Keys are lowercased for case-insensitive lookup.
# This covers every variant we've seen the LLM produce across test runs.
_DOCTYPE_ALIASES: dict[str, str] = {
    # Identity — maps to primary type; acceptable_types added separately
    "government-issued photo id": "Government-Issued Photo ID",
    "government issued photo id": "Government-Issued Photo ID",
    "photo id": "Government-Issued Photo ID",
    "state id": "Government-Issued Photo ID",
    # Encompass's generic "Identifying Documentations" catch-all category —
    # not NQM-relevant on its own (data/doctype_masterlist.json, doctype_id
    # 375) and has no dedicated spec library, but every real-world document
    # it could refer to is already covered by the Government-Issued Photo ID
    # acceptable_types group. Routed there instead of being silently dropped
    # by normalize_all()'s masterlist filter.
    "identifying documentations": "Government-Issued Photo ID",
    "identifying documentation": "Government-Issued Photo ID",
    "driver's license": "Drivers License",
    "drivers license": "Drivers License",
    "non-driver id": "Non-Driver ID",

    # Authorization / 4506
    "irs form 4506-c": "IRS 4506-C Authorization",
    "irs form 4506c": "IRS 4506-C Authorization",
    "irs form 4506-c - tax transcript authorization": "IRS 4506-C Authorization",
    "4506-c": "IRS 4506-C Authorization",
    "4506c": "IRS 4506-C Authorization",
    "borrower authorization form (4506-c)": "IRS 4506-C Authorization",
    "4506-t": "4506-T",
    "borrower authorization": "Borrowers Authorization",
    "borrowers authorization": "Borrowers Authorization",
    "credit authorization": "Borrowers Authorization",
    "authorization to release information": "Authorization to Release Information",

    # Occupancy
    "occupancy certification": "Owner Occupancy Certification",
    "occupancy certification - investment property": "Owner Occupancy Certification",
    "non-owner occupancy certification / investment property affidavit": "Owner Occupancy Certification",
    "occupancy certification / declaration": "Owner Occupancy Certification",
    "occupancy declaration": "Owner Occupancy Certification",
    "occupancy certification / intent to occupy statement": "Owner Occupancy Certification",
    "occupancy certification - primary residence": "Owner Occupancy Certification",
    "investment property occupancy certification": "Owner Occupancy Certification",
    "primary residence documentation": "Owner Occupancy Certification",
    "intent to occupy statement": "Owner Occupancy Certification",
    "affidavit of occupancy": "Affidavit of Occupancy",
    "annual certification of occupancy": "Annual Certification of Occupancy",
    "primary residence verification": "Owner Occupancy Certification",

    # Purchase contract
    "purchase contract": "Purchase Contract",
    "purchase contract (fully executed)": "Purchase Contract",
    "purchase contract - fully executed": "Purchase Contract",
    "purchase contract with all addenda": "Purchase Contract",
    "fully executed purchase contract": "Purchase Contract",

    # Compliance / business purpose
    "business purpose affidavit": "Borrower Certification as to Business Purpose",
    "business purpose certification": "Borrower Certification as to Business Purpose",
    "borrower certification as to business purpose": "Borrower Certification as to Business Purpose",
    "dscr compliance agreement": "DSCR Documentation",
    "compliance agreement - dscr loans": "DSCR Documentation",
    "dscr documentation": "DSCR Documentation",
    "dscr calculator": "DSCR Calculator",
    "borrower certification": "Borrower Certifications and Disclosure",
    "borrower certifications and disclosure": "Borrower Certifications and Disclosure",
    "patriot act / cip form": "Borrower Certifications and Disclosure",

    # Income - 1099
    "1099-nec": "Form 1099-NEC",
    "1099 nec": "Form 1099-NEC",
    "form 1099-nec": "Form 1099-NEC",
    "1099-misc": "Form 1099-MISC",
    "form 1099-misc": "Form 1099-MISC",
    "consolidated 1099": "Consolidated 1099",
    "1099": "Form 1099-NEC",
    "1099 forms": "Form 1099-NEC",
    "1099 form": "Form 1099-NEC",

    # Income - tax returns
    "tax return - 1040": "Form 1040",
    "tax return (form 1040)": "Form 1040",
    "tax return 1040": "Form 1040",
    "form 1040": "Form 1040",
    "personal tax return": "Form 1040",
    "schedule c": "Form 1040",
    "form 1040a": "Form 1040A",
    "1120 corporate tax return": "1120 Corporate Tax Return",

    # Income - P&L / bank statement
    "year-to-date profit and loss statement": "Profit and Loss",
    "profit and loss statement": "Profit and Loss",
    "p&l statement": "Profit and Loss",
    "ytd p&l": "Profit and Loss",
    "profit and loss": "Profit and Loss",
    "bank statement income analysis": "Non QM Bank Statement Analysis Worksheet",
    "non qm bank statement analysis worksheet": "Non QM Bank Statement Analysis Worksheet",

    # Income - employment
    "written verification of employment": "Verification of Employment",
    "verification of employment": "Verification of Employment",
    "verbal verification of employment": "Verbal Verification of Employment",
    "vvoe": "Verbal Verification of Employment",
    "voe": "Verification of Employment",
    "paystub": "Paystub",
    "paystubs": "Paystub",
    "pay stub": "Paystub",
    "w-2": "W2",
    "w2": "W2",
    "military les paystub": "Military LES Paystub",

    # Income - rental
    "form 1007 rent schedule": "Rental Income Calculations Worksheet",
    "form 1007": "Rental Income Calculations Worksheet",
    "form 1007 rent schedule / small residential income property appraisal report": "Rental Income Calculations Worksheet",
    "1007 rent schedule": "Rental Income Calculations Worksheet",
    "rent schedule": "Rental Income Calculations Worksheet",
    "rental income calculations worksheet": "Rental Income Calculations Worksheet",
    "lease agreement": "Rental Agreement",
    "rental agreement": "Rental Agreement",
    "lease": "Rental Agreement",
    "evidence property listed for rent": "Rental Agreement",

    # Income - LOE
    "letter of explanation - declining income": "Income LOE",
    "letter of explanation - income trend (if applicable)": "Income LOE",
    "letter of explanation - income": "Income LOE",
    "income loe": "Income LOE",
    "loe on employment gap": "LOE on Employment Gap",

    # Income - other
    "business license or cpa letter": "Verification of Employment",
    "business verification letter": "Verification of Employment",
    "business verification - active status": "Verification of Employment",
    "active status verification": "Verification of Employment",
    "cpa verification letter": "Verification of Employment",
    "cpa letter / business ownership verification": "Verification of Employment",
    "cpa letter / business verification letter": "Verification of Employment",
    "cpa letter": "Verification of Employment",
    "business verification - active and operating": "Verification of Employment",
    "ssa 1099": "SSA 1099",
    "award letter": "Award Letter",
    "employment contract": "Employment Contract",

    # Assets
    "personal bank statements": "Bank Statement",
    "bank statements": "Bank Statement",
    "bank statement": "Bank Statement",
    "additional bank statements - all accounts": "Bank Statement",
    "business bank statements": "Bank Statement",
    "bank statements - rental income receipt": "Bank Statement",
    "bank statements - rental income verification": "Bank Statement",
    "bank statements - rental deposit verification": "Bank Statement",
    "earnest money deposit verification": "Verification of Deposit",
    "emd verification": "Verification of Deposit",
    "earnest money deposit": "Verification of Deposit",
    "verification of deposit": "Verification of Deposit",
    "reserve verification documentation": "Bank Statement",
    "reserve verification": "Bank Statement",
    "reserve calculation worksheet": "Bank Statement",
    "investment account statement": "Investment Account Statement",
    "401k": "401K",
    "401k statement": "401K",
    # IRA is flagged not NQM-relevant in data/doctype_masterlist.json
    # (doctype_id lookup has no nqm_relevant entry) and has no
    # canonical_doc_specs.json entry of its own — per data/guidelines.md
    # ("Vested funds from individual retirement accounts (IRA/SEP/Keogh
    # accounts)... are acceptable sources of funds"), an IRA statement is
    # documented the same way as any other brokerage/investment account
    # statement, so route it there instead of letting it fall through
    # normalize_all()'s masterlist filter and get silently dropped.
    "ira": "Investment Account Statement",
    "ira statement": "Investment Account Statement",
    "sep ira": "Investment Account Statement",
    "keogh account": "Investment Account Statement",
    "wire transfer": "Wire Transfer",
    "wire transfer receipt": "Wire Transfer",
    "gift letter": "Gift",
    "gift": "Gift",
    "gift funds": "Gift",
    "assets loe": "Assets LOE",
    "loe source of large deposits": "LOE Source of Large Deposits",
    "letter of explanation - large deposit": "LOE Source of Large Deposits",
    "large deposit loe": "LOE Source of Large Deposits",
    "letter of explanation - large deposits": "LOE Source of Large Deposits",
    "letter of explanation - large or unusual deposits": "LOE Source of Large Deposits",

    # Credit
    "credit report": "Credit Report",
    "mortgage payment history": "Verification of Mortgage",
    "mortgage payment history (vom)": "Verification of Mortgage",
    "vom": "Verification of Mortgage",
    "verification of mortgage": "Verification of Mortgage",
    "verification of rent": "Verification of Rent",
    "vor": "Verification of Rent",
    "mortgage statement": "Verification of Mortgage",
    "bankruptcy documents": "Bankruptcy Documents",
    "credit payoffs": "Credit Payoffs",
    "derogatory credit loe": "Derogatory Credit LOE",
    "loe credit docs": "LOE Credit Docs",

    # Property / Appraisal
    "appraisal report": "Appraisal Report",
    "appraisal": "Appraisal Report",
    "appraisal update": "Appraisal Update",
    "appraisal review": "Appraisal Review",
    "appraisal desk review": "Appraisal Desk Review",
    "ssr / ucdp findings": "UCDP SSR",
    "ssr/ucdp findings": "UCDP SSR",
    "ucdp ssr": "UCDP SSR",
    "ssr": "UCDP SSR",
    "flood determination": "Flood Hazard Determination",
    "flood hazard determination": "Flood Hazard Determination",
    "flood certification": "Flood Certification",
    "flood insurance": "Flood Certification",
    "property insurance": "Hazard Insurance",
    "property insurance / hazard insurance": "Hazard Insurance",
    "hazard insurance": "Hazard Insurance",
    "hazard insurance declaration page": "Hazard Insurance",
    "homeowners insurance": "Hazard Insurance",
    "rent loss insurance": "Hazard Insurance",
    "rent loss insurance evidence": "Hazard Insurance",
    "rent loss insurance / loss of rents coverage": "Hazard Insurance",
    "loss of rents coverage": "Hazard Insurance",
    "1-4 family rider": "Deed of Trust",
    "1-4 family rider / assignment of rents": "Deed of Trust",
    "1-4 family rider (assignment of rents)": "Deed of Trust",
    "assignment of rents": "Deed of Trust",
    "property inspection": "Property Inspection",
    "commercial bpo / field review": "Appraisal Report",
    "commercial bpo / evaluation": "Appraisal Report",
    "commercial bpo or field review": "Appraisal Report",
    "commercial bpo": "Appraisal Report",
    "form 1025 small residential income property appraisal report": "Appraisal Report",
    "condo questionnaire": "Condo PUD Questionnaire",
    "condo pud questionnaire": "Condo PUD Questionnaire",
    "pud questionnaire": "Condo PUD Questionnaire",
    "hoa master insurance": "Hazard Insurance",
    "property loe": "Property LOE",
    "loe collateral": "LOE Collateral",

    # Title / Closing
    "title commitment": "Title Commitment",
    # "Preliminary Report" ("prelim") is the title industry's own name for
    # the same document this pipeline tracks as "Title Commitment" — it's
    # flagged not NQM-relevant in data/doctype_masterlist.json (doctype_id
    # 194) and has no canonical_doc_specs.json entry of its own, so without
    # this alias it fell through normalize_all()'s masterlist filter and
    # was silently dropped instead of merging with the real Title
    # Commitment floor doc.
    "preliminary report": "Title Commitment",
    "preliminary title report": "Title Commitment",
    "title insurance": "Title Insurance",
    # "Title Fee Sheet" / "Smart Fee" are the NQMF submission-requirements
    # checklist's names (data/submission_documents.md, "All Transactions"
    # row) for the title company's itemized fee sheet — the SAME canonical
    # type this pipeline used to internally label "Title Invoice" before
    # being renamed (14 Dec 2026) to its real name. Aliased onto the SAME
    # canonical type so an LLM-generated "Title Fee Sheet"/"Smart Fee"
    # merges with (rather than duplicates) the deterministic floor doc.
    "title fee sheet": "Title Fee Sheet",
    "smart fee": "Title Fee Sheet",
    "smartfee": "Title Fee Sheet",
    "smartfees": "Title Fee Sheet",
    # Legacy internal name — still aliased in case anything upstream (an
    # older cached eligibility payload, etc.) still emits it literally.
    "title invoice": "Title Fee Sheet",
    # "Copy of EMD Check / Receipt" — submission_documents.md's purchase-
    # applicable earnest-money item. Distinct from "Verification of
    # Deposit" (asset/reserve verification, below) — this is proof the
    # earnest money was actually paid, not a funds-to-close check.
    "emd check": "EMD Check",
    "copy of emd check": "EMD Check",
    "copy of emd check / receipt": "EMD Check",
    "emd check / receipt": "EMD Check",
    "vesting deed": "Grant Deed",
    "grant deed": "Grant Deed",
    "warranty deed": "Warranty Deed",
    "quit claim deed": "Quit Claim Deed",
    "deed": "Deed",
    "deed of trust": "Deed of Trust",
    "payoff statement": "Payoff Statement",
    "request for payoff": "Request for Payoff",
    "closing disclosure": "Closing Disclosure",
    "settlement statement": "Settlement Statement",
    "alta settlement statement": "ALTA Settlement Statement",
    "hoa demand": "LOE for HOA Dues",
    "hoa documentation": "LOE for HOA Dues",
    "chain of title": "Chain of Title",
    "assignments of deeds": "Assignments of Deeds",
    "tax cert": "Tax Cert",
    "tax certificate": "Tax Cert",

    # Settlement / source of funds (delayed financing)
    "settlement statement - original purchase": "Settlement Statement",
    "original purchase settlement statement": "Settlement Statement",
    "source of funds - original purchase": "Bank Statement",
    "source of funds documentation": "Bank Statement",
    "source of funds documentation - delayed financing": "Bank Statement",
    "delayed financing documentation - source of funds": "Bank Statement",
    "delayed financing documentation": "Bank Statement",
    "delayed financing transaction documentation": "Bank Statement",

    # Entity / Trust / Legal
    "trust documents": "Trust Documents",
    "entity documentation": "Trust Documents",
    "entity documentation - llc operating agreement and articles of organization": "Trust Documents",
    "entity documentation - vesting verification": "Trust Documents",
    "entity documentation - llc/trust (if applicable)": "Trust Documents",
    "entity documentation package - llc/corporation": "Trust Documents",
    "entity documentation package": "Trust Documents",
    "llc operating agreement": "Trust Documents",
    "articles of organization": "Trust Documents",
    "power of attorney": "Power of Attorney",
    "divorce decree": "Divorce Decree",
    "non-borrowing owner acknowledgment letter": "Borrowers Authorization",

    # ITIN
    "itin": "ITIN",
    "itin documentation": "ITIN",
    "application for itin w7": "Application for ITIN W7",

    # EIN / Federal Tax ID — both "EIN" and "Federal Tax ID Number" are
    # flagged not NQM-relevant in data/doctype_masterlist.json (doctype_ids
    # 2301 and 2160), so on their own they'd fall through normalize_all()'s
    # masterlist filter and get silently dropped despite
    # canonical_doc_specs.json's "federal tax id number" entry having real
    # guideline-sourced specs (per data/guidelines.md's entity-vesting
    # section: "Tax Identification Number (EIN)... Single member LLC may
    # use the EIN or the guarantor's social security number; Multiple
    # member LLCs require an EIN"). Canonicalized onto "Federal Tax ID
    # Number" (matching the masterlist's own casing) so the guideline specs
    # attach and the normalize_all() filter extension below (via
    # _GUIDELINE_SPEC_NAMES_LOWER) lets it survive.
    "ein": "Federal Tax ID Number",
    "ein letter": "Federal Tax ID Number",
    "ein confirmation": "Federal Tax ID Number",
    "federal tax id": "Federal Tax ID Number",
    "federal tax id number": "Federal Tax ID Number",
    "tax id number": "Federal Tax ID Number",
    "tax identification number": "Federal Tax ID Number",
    "employer identification number": "Federal Tax ID Number",

    # Misc LOE
    "loe addresses on credit report": "LOE Addresses on Credit Report",
    "loe cash out": "LOE Cash Out",
    "loe name variation": "LOE Name Variation",
    "loe relationship of parties": "LOE Relationship of Parties",
    "loe budget": "LOE Budget",
    "loan info loe": "Loan Info LOE",
    "overdraft loe": "Overdraft LOE",

    # Schedule of RE
    "schedule of real estate owned": "Schedule of Real Estate Owned",

    # Other
    "flood insurance disclosure": "Flood Insurance Disclosure",
    "amortization schedule": "Amortization Schedule",
    "balance sheet": "Balance Sheet",
    "rsu vesting schedule": "RSU Vesting Schedule",
}

# ---------------------------------------------------------------------------
# Output display renaming: canonical masterlist name -> NQMF business wording
# ---------------------------------------------------------------------------
# Applied ONLY at the final-output boundary (generate_final_output), AFTER
# masterlist matching, dedup, and satisfaction cross-check have all run against
# the canonical names. This is a pure *label* rename so the customer-facing
# document name reads using NQMF's "Order for Presenting Documents" wording,
# while the whole pipeline keeps matching on stable canonical masterlist names.
#
# Scope = labels only: quantity/period qualifiers ("most recent 2 years",
# "30 days of pay", "dated within 90 days") stay in `specifications`, not the
# label. Keys are lowercased canonical names. Add new rows here to extend.
_OUTPUT_DISPLAY_NAMES: dict[str, str] = {
    # --- Minimum Submission Requirements (All Loans) ---
    "loan application (1003)": "Initial Loan Application (1003)",
    # 2026-10-13: was "Borrower Authorization" (singular) to match NQMF's
    # "Order for Presenting Documents" wording at the time this override was
    # added. Per explicit request, the engine's final output should now use
    # the plural form instead, matching the masterlist/canonical name (id
    # 237) and tools/doc_rules.py's floor-doc label.
    #
    # BOTH spellings are keyed here (not just "borrowers authorization")
    # because this lookup is a literal .lower() of whatever raw document_type
    # text survived merge-dedup -- NOT the canonical merge key. _merge_two()
    # never rewrites document_type; it's first-source-wins. The canonical
    # merge key for both spellings is actually "borrower authorization"
    # (singular — confirmed via _canonical_doc_type), so in practice an
    # LLM-drafted module (e.g. module 01, independently phrasing its own
    # "Borrower Authorization" text from guideline/checklist wording) very
    # often claims the merge key *before* doc_rules.py's plural floor doc
    # even gets injected, and that LLM-drafted singular text is what wins
    # and survives to this display step -- live-verified on a real dev
    # rerun. Mapping only the plural spelling silently no-ops for that (very
    # common) case, so both forms must map here to guarantee plural output
    # regardless of which source won the merge.
    "borrower authorization": "Borrowers Authorization",
    "borrowers authorization": "Borrowers Authorization",
    # --- Income / rental ---
    "rental agreement": "Current Lease Agreement",
    # --- LLC / business entity ---
    "federal tax id number": "Federal EIN",
}


def apply_output_display_name(name: str) -> str:
    """Map a canonical masterlist document name to its NQMF display label.

    Pass-through when no override is defined. Safe to call on already-renamed
    names (idempotent for keys not in the map).
    """
    if not name:
        return name
    return _OUTPUT_DISPLAY_NAMES.get(name.strip().lower(), name)


# Documents that map to multiple acceptable masterlist types
_MULTI_TYPE_DOCS: dict[str, list[str]] = {
    "Government-Issued Photo ID": [
        "Drivers License",
        "Passport",
        "Non-Driver ID",
        "Permanent Resident Card",
        "Social Security ID",
        "Travel VISA",
    ],
}

# Build the masterlist name set and lowercase lookup at import time
_MASTERLIST_NAMES: set[str] = set()
_MASTERLIST_LOWER: dict[str, str] = {}  # lowercase -> canonical


def _load_masterlist_names() -> None:
    global _MASTERLIST_NAMES, _MASTERLIST_LOWER
    if _MASTERLIST_NAMES:
        return
    ml_path = Path(__file__).parent.parent.parent / "data" / "doctype_masterlist.json"
    if not ml_path.exists():
        return
    with open(ml_path, encoding="utf-8") as f:
        data = json.load(f)
    nqm = {d["document_type"] for d in data if d.get("nqm_relevant")}
    _MASTERLIST_NAMES = nqm
    _MASTERLIST_LOWER = {n.lower(): n for n in nqm}


# Document types covered by data/canonical_doc_specs.json (the guideline-
# extracted spec library consumed by tools/doc_rules.py's
# apply_guideline_canonicalization) are real, guideline-verified document
# types regardless of their data/doctype_masterlist.json `nqm_relevant`
# flag. Several (e.g. "federal tax id number", "operating or partnership
# agreement") are flagged nqm_relevant=false in the masterlist purely
# because that flag tracks a different, unrelated Encompass taxonomy — but
# they have real, guideline-sourced specs and should never be silently
# dropped by normalize_all()'s masterlist filter just because of that flag.
_GUIDELINE_SPEC_NAMES_LOWER: set[str] = set()


def _load_guideline_spec_names() -> None:
    global _GUIDELINE_SPEC_NAMES_LOWER
    if _GUIDELINE_SPEC_NAMES_LOWER:
        return
    specs_path = Path(__file__).parent.parent.parent / "data" / "canonical_doc_specs.json"
    if not specs_path.exists():
        return
    with open(specs_path, encoding="utf-8") as f:
        data = json.load(f)
    _GUIDELINE_SPEC_NAMES_LOWER = {k.lower() for k in data.keys()}


def _fuzzy_match(name: str) -> str | None:
    """Try substring and token-based matching against the masterlist."""
    lower = name.lower().strip()

    # Strip common suffixes/prefixes the LLM adds
    for noise in [
        " - tax transcript authorization", " - fully executed",
        " with all addenda", " (fully executed)", " - all pages",
        " / intent to occupy statement", " - active status",
        " - rental income verification", " - rental income receipt",
        " - rental deposit verification",
        " - source of funds", " - original purchase",
        " - llc operating agreement and articles of organization",
        " - llc/trust (if applicable)", " - llc/corporation",
        " package - llc/corporation", " - vesting verification",
        " - active and operating",
        " (assignment of rents)",
        " - primary residence",
        " / loss of rents coverage",
        " / hazard insurance",
    ]:
        if lower.endswith(noise):
            lower = lower[: -len(noise)].strip()
            break
        if noise.lstrip(" -/") in lower:
            candidate = lower.replace(noise.lstrip(" -/"), "").strip(" -/,")
            if candidate in _MASTERLIST_LOWER:
                return _MASTERLIST_LOWER[candidate]

    if lower in _MASTERLIST_LOWER:
        return _MASTERLIST_LOWER[lower]

    # Try alias lookup on the cleaned name
    alias = _DOCTYPE_ALIASES.get(lower)
    if alias:
        return alias

    return None


def normalize_document_type(name: str) -> str:
    """Map an LLM-generated document name to the canonical masterlist name.

    Resolution order:
    1. Exact match in masterlist
    2. Exact match in _DOCTYPE_ALIASES (case-insensitive)
    3. Fuzzy match (strip LLM noise suffixes, then re-check)
    4. Pass through unchanged
    """
    if not name:
        return "Unknown"

    _load_masterlist_names()

    if name in _MASTERLIST_NAMES:
        return name

    alias = _DOCTYPE_ALIASES.get(name.lower().strip())
    if alias:
        return alias

    fuzzy = _fuzzy_match(name)
    if fuzzy:
        return fuzzy

    return name


def normalize_priority(val: Any) -> str:
    # `val` is typed `str | None` but isn't always one in practice -- a
    # document request's priority/severity/category can originate from
    # LLM-generated JSON or a source-system field (e.g. title_tools.py's
    # checklist-derived requests) where a bare int slips through instead of
    # the expected "P1"/"P2" string. Unguarded `.strip()` on that crashes
    # with AttributeError: 'int' object has no attribute 'strip' -- found
    # live 2026-10-07 via a document whose priority field was an int,
    # reached for the first time only after the hard-deadline LLM-hang fix
    # (agent.py) let runs actually progress this far instead of dying
    # earlier on the unrelated hang. str(val) first so any non-string,
    # non-None value (int, float, etc.) is handled instead of crashing.
    if not val:
        return "P2"
    val = str(val)
    key = val.strip().lower()
    if val in _VALID_PRIORITIES:
        return val
    return _PRIORITY_ALIASES.get(key, "P2")


def normalize_severity(val: Any) -> str:
    if not val:
        return "SOFT-STOP"
    val = str(val)
    if val in _VALID_SEVERITIES:
        return val
    return _SEVERITY_ALIASES.get(val.strip().lower(), "SOFT-STOP")


def normalize_category(val: Any) -> str:
    if not val:
        return "Other"
    val = str(val)
    if val in _VALID_CATEGORIES:
        return val
    return _CATEGORY_ALIASES.get(val.strip().lower(), "Other")


def normalize_document_request(dr: dict, default_category: str = "Other") -> dict:
    """Normalize a document request dict in-place and return it.

    Fixes:
    - document_type: maps to canonical masterlist name
    - priority: maps aliases like "critical" -> "P0", "high" -> "P1"
    - severity: normalizes casing
    - document_category: normalizes casing, uses default_category if missing
    """
    raw_name = dr.get("document_type") or dr.get("document_name") or dr.get("title") or "Unknown"
    canonical = normalize_document_type(raw_name)
    dr["document_type"] = canonical

    if canonical in _MULTI_TYPE_DOCS:
        dr["acceptable_types"] = _MULTI_TYPE_DOCS[canonical]

    dr["priority"] = normalize_priority(dr.get("priority"))
    dr["severity"] = normalize_severity(dr.get("severity"))

    raw_cat = dr.get("document_category") or dr.get("category")
    normalized_cat = normalize_category(raw_cat)
    if normalized_cat == "Other" and default_category != "Other":
        dr["document_category"] = normalize_category(default_category)
    else:
        dr["document_category"] = normalized_cat

    if "status" not in dr:
        dr["status"] = "needed"

    if not isinstance(dr.get("specifications"), list):
        specs = dr.get("specifications")
        if isinstance(specs, str):
            dr["specifications"] = [{"specification": specs}]
        elif specs is None:
            dr["specifications"] = []

    if not isinstance(dr.get("reasons_needed"), list):
        reasons = dr.get("reasons_needed")
        if isinstance(reasons, str):
            dr["reasons_needed"] = [{"reason": reasons}]
        elif reasons is None:
            dr["reasons_needed"] = []

    return dr


_CANONICAL_FIELDS: dict[str, Any] = {
    "document_type": "Unknown",
    "document_category": "Other",
    "party": "borrower",
    "priority": "P2",
    "severity": "SOFT-STOP",
    "status": "needed",
    "specifications": [],
    "reasons_needed": [],
    "satisfied_specifications": [],
    "document_ids": [],
    # Classifier category ids (manifest's upstream document-classification
    # category_id, e.g. "117" = Credit Report) associated with this
    # document request — merged at STEP_08 from (a) the manifest documents
    # that satisfied this request (via document_ids -> document_inventory
    # lookup) and (b) required_documents_json's per-item category_ids,
    # when this request came from that checklist. See
    # tools.merger_tools.generate_final_output.
    "category_ids": [],
    "display": {},
    "source_module": "",
    "tags": [],
    "applicable_parties": [],
    "description": "",
    # When this document is actually required (always / scenario-triggered
    # / eligibility-engine-gated / income-profile-driven / no deterministic
    # trigger) -- see tools.doc_rules.presence_requirement(). Added 7 Dec
    # 2026; split out from guideline_reference into its own field 9 Dec
    # 2026 once that field itself became per-specification.
    "presence_requirement": "",
    # Per-spec cross-document consistency check results (populated by
    # run_satisfaction_pass for any spec carrying a `cross_references` flag
    # in data/canonical_doc_specs.json — see tools/doc_rules.py's
    # guideline_cross_reference_map()). Each entry:
    #   {specification, cross_references, status, note}
    # status: "consistent" | "inconsistent" | "missing_sibling_document" |
    #   "needs_review". Empty when this document has no cross-reference
    #   specs this run.
    "cross_document_checks": [],
    # Deterministic confidence score (0.0-1.0) in how confident the pipeline
    # is that this requirement is genuinely applicable and its satisfied/
    # needed status is correct -- NOT a prediction of whether the borrower
    # will actually provide the document. Computed by
    # tools.merger_tools.assign_confidence_scores, called from
    # generate_final_output and coborrower.build_party_document_requests
    # (the two call sites for this function, both of which must set it
    # before this projection runs or it falls back to the conservative
    # default below). See assign_confidence_scores's docstring for the
    # scoring rules.
    "confidence": 0.6,
    # Single document-level, plain-language paragraph (3-5 sentences)
    # summarizing this document's full requirements picture -- what's
    # already confirmed AND what's still open/why. Set by
    # run_satisfaction_pass via tools.merger_tools._llm_summarize_
    # document_requirements (added 14 Dec 2026) whenever the document has
    # at least one open spec; empty string when fully satisfied or never
    # generated. Must be listed here or normalize_document_structure's
    # allow-list projection below silently drops it before STEP_09 (and
    # the frontend) ever sees it.
    "reasoning": "",
}

# Fields to silently drop (LLM sometimes adds these non-standard keys)
_DROP_FIELDS: set[str] = {
    "category",          # superseded by document_category
    "borrower_name",     # merged into applicable_parties
    "source_guideline",  # merged into guideline_reference
    "document_name",     # superseded by document_type
    "title",             # superseded by document_type
    "document_context",  # internal merge key, not for output
}


def normalize_document_structure(dr: dict) -> dict:
    """Enforce a fixed field schema on a document request dict.

    - Keeps only the fields in _CANONICAL_FIELDS (with defaults for missing ones).
    - Folds LLM-invented aliases into the canonical field names.
    - Returns a new dict — the original is not modified.
    """
    out: dict[str, Any] = {}

    # Fold aliased fields before projection
    if "borrower_name" in dr and not dr.get("applicable_parties"):
        bn = dr["borrower_name"]
        dr["applicable_parties"] = [bn] if isinstance(bn, str) else bn
    # NOTE: "source_guideline" -> "guideline_reference" merge removed 9 Dec
    # 2026 along with the whole-document guideline_reference field itself
    # (see tools.merger_tools.attach_per_spec_guideline_references) -- the
    # citation now lives per-item on specifications/satisfied_specifications
    # instead. "source_guideline" stays in _DROP_FIELDS below so an LLM
    # that still emits it is silently ignored rather than erroring.

    for field, default in _CANONICAL_FIELDS.items():
        val = dr.get(field)
        if val is None:
            out[field] = default
        else:
            out[field] = val

    # Coerce list fields
    for lf in ("specifications", "reasons_needed", "satisfied_specifications", "document_ids", "tags",
               "applicable_parties", "cross_document_checks", "category_ids"):
        v = out[lf]
        if isinstance(v, str):
            out[lf] = [v] if v else []
        elif not isinstance(v, list):
            out[lf] = [v] if v else []

    # Include acceptable_types when present
    if "acceptable_types" in dr:
        out["acceptable_types"] = dr["acceptable_types"]

    return out


def normalize_all(document_requests: list[dict], default_category: str = "Other") -> list[dict]:
    """Normalize a list of document request dicts.

    Documents that don't resolve to a canonical masterlist name, a
    Government-Issued-Photo-ID-style multi-type group, or a guideline-
    verified canonical_doc_specs.json entry are dropped.
    """
    _load_masterlist_names()
    _load_guideline_spec_names()
    result = []
    for dr in document_requests:
        normalize_document_request(dr, default_category)
        dt = dr.get("document_type", "")
        if (
            dt in _MASTERLIST_NAMES
            or dt in _MULTI_TYPE_DOCS
            or dt.strip().lower() in _GUIDELINE_SPEC_NAMES_LOWER
        ):
            result.append(dr)
    return result
