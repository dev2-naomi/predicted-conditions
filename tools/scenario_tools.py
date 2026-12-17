"""
scenario_tools.py — Tools for STEP_00: Scenario Builder (v2 Document-Centric).

Flow:
  1. parse_loan_file           — parses MISMO XML into loan_context data
  2. parse_manifest_documents  — converts manifest JSON into v2 documents[] array
  3. parse_eligibility_output  — enriches loan_context from eligibility engine
  4. load_doctype_masterlist   — loads the official Encompass doctype masterlist
  5. build_scenario_summary    — builds v2 scenario_summary + document_inventory
  6. detect_contradictions     — flags discrepancies across inputs
  7. route_to_facets           — partitions docs and overlays by facet
"""

from __future__ import annotations

import json
from typing import Any, List, Optional

from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.prebuilt import InjectedState
from langgraph.types import Command
from typing_extensions import Annotated

from tools.shared.manifest_parser import parse_manifest_from_string
from tools.shared.xml_parser import build_loan_profile, parse_mismo_xml


# ---------------------------------------------------------------------------
# Document name -> internal doc_type mapping
# ---------------------------------------------------------------------------

_DOC_NAME_TO_TYPE: dict[str, str] = {
    "credit report": "credit_report",
    "purchase contract": "purchase_contract",
    "bank statement": "bank_statement",
    "rental agreement": "lease",
    "lease": "lease",
    "lease agreement": "lease",
    "emd check": "emd",
    "earnest money deposit": "emd",
    "borrower certifications and disclosure": "compliance_notice",
    "borrower certification": "compliance_notice",
    "articles of organization": "business_license",
    "certificate of good standing": "business_license",
    "federal tax id number": "compliance_notice",
    "ein letter": "compliance_notice",
    "smartfees": "other",
    "appraisal": "appraisal",
    "title commitment": "title_commitment",
    "title report": "title_commitment",
    "payoff statement": "payoff_statement",
    "closing disclosure": "closing_disclosure",
    "homeowners insurance": "insurance",
    "hazard insurance": "insurance",
    "flood insurance": "insurance",
    "insurance": "insurance",
    "paystub": "paystub",
    "pay stub": "paystub",
    "w-2": "W2",
    "w2": "W2",
    "tax return": "tax_return",
    "1099": "1099",
    "1040": "tax_return",
    "profit and loss": "P_and_L",
    "p&l": "P_and_L",
    "p&l statement": "P_and_L",
    "voe": "VOE",
    "verification of employment": "VOE",
    "business license": "business_license",
    "id": "ID",
    "driver license": "ID",
    "passport": "ID",
    "government id": "ID",
    "itin letter": "ID",
    "affidavit": "affidavit",
    "compliance notice": "compliance_notice",
    "hoa questionnaire": "hoa_questionnaire",
    "condo questionnaire": "hoa_questionnaire",
    "operating agreement": "business_license",
    "1003": "loan_application",
    "uniform residential loan application": "loan_application",
    "vesting deed": "title_commitment",
    "grant deed": "title_commitment",
    "warranty deed": "title_commitment",
    "deed of trust": "title_commitment",
    "preliminary report": "title_commitment",
    "drivers license": "ID",
    "driver's license": "ID",
    "credit supplement": "credit_report",
    "mortgage statement": "mortgage_statement",
    "mortgage note": "mortgage_note",
    "verification of rent": "VOR",
    "flood certification": "insurance",
    "flood hazard determination": "insurance",
    "property insurance": "insurance",
    "property tax": "tax_record",
    "emd docs": "emd",
    "counteroffer": "purchase_contract",
    "signature affidavit": "affidavit",
    "affidavit of occupancy": "affidavit",
}


def _map_doc_name_to_type(name: str) -> str:
    key = name.strip().lower()
    if key in _DOC_NAME_TO_TYPE:
        return _DOC_NAME_TO_TYPE[key]
    for pattern, dtype in _DOC_NAME_TO_TYPE.items():
        if pattern in key or key in pattern:
            return dtype
    return "other"


# ---------------------------------------------------------------------------
# Income doc label -> income_type mapping
# ---------------------------------------------------------------------------

_INCOME_DOC_MAP: dict[str, str] = {
    "full doc": "W2",
    "full documentation": "W2",
    "w2": "W2",
    "bank statement": "bank_statement",
    "12 month bank statement": "bank_statement",
    "24 month bank statement": "bank_statement",
    "1099": "1099",
    "p&l": "P_and_L",
    "profit and loss": "P_and_L",
    "dscr": "DSCR",
    "dscr / no ratio dscr": "DSCR",
    "no ratio": "no_ratio",
    "no ratio dscr": "no_ratio",
    "asset utilization": "asset_utilization",
    "wvoe": "WVOE",
    "voe only": "WVOE",
}


def _map_income_doc_label(label: str) -> str:
    key = label.strip().lower()
    if key in _INCOME_DOC_MAP:
        return _INCOME_DOC_MAP[key]
    for pattern, itype in _INCOME_DOC_MAP.items():
        if pattern in key:
            return itype
    return "unknown"


# ---------------------------------------------------------------------------
# Program routing
# ---------------------------------------------------------------------------


def _infer_program(profile: dict, docs: list[dict]) -> str:
    """Infer NQMF program from the loan profile (which already contains XML data)."""
    meta = profile.get("metadata", {})
    loan_program = meta.get("loan_program", {})
    program_name = loan_program.get("name") or loan_program.get("originalApiKey") or ""
    if program_name and program_name.lower() not in ("", "unknown", "conventional"):
        return program_name

    occupancy = (meta.get("occupancy") or "").lower()
    citizenship = (meta.get("citizenship") or "").lower()
    units = meta.get("units") or 0
    lien = (meta.get("loan_type") or "").lower()
    loan_amount = meta.get("loan_amount") or 0
    income_doc = (meta.get("income_doc") or "").lower()

    doc_types = {d.get("doc_type", "").lower() for d in docs}
    has_income_docs = bool(
        doc_types & {"paystub", "w2", "tax_return", "1099", "p_and_l", "voe"}
    )
    has_bank_stmts = "bank_statement" in doc_types
    has_lease = "lease" in doc_types

    if "itin" in citizenship or "itin" in income_doc:
        return "ITIN"
    if "foreign" in citizenship:
        return "Foreign National"
    if "second" in lien and "lien" in lien:
        return "Second Lien Select"
    if occupancy == "investment" and units and int(units) >= 5:
        return "Multi 5-8 DSCR"
    if "dscr" in income_doc or "no ratio" in income_doc:
        return "DSCR Supreme"
    if occupancy == "investment" and not has_income_docs:
        if has_lease:
            return "DSCR Supreme"
        return "No Ratio DSCR"
    if loan_amount > 3_000_000:
        return "Super Jumbo"
    if has_bank_stmts and not has_income_docs:
        return "Flex Supreme"
    if has_income_docs:
        return "Flex Supreme"

    # Try self-employed inference from XML data
    if meta.get("self_employed"):
        return "Flex Supreme"

    return "unknown"


def _guideline_section_refs(program: str, income_types: list[str], property_type: str) -> dict:
    refs: dict[str, list[str]] = {
        "global": [
            "GENERAL UNDERWRITING REQUIREMENTS",
            "OCCUPANCY TYPES",
            "TRANSACTION TYPES",
        ],
        "income": [],
        "assets": ["ASSETS", "RESERVES"],
        "credit": [
            "CREDIT",
            "HOUSING HISTORY",
            "HOUSING EVENTS AND PRIOR BANKRUPTCY",
            "LIABILITIES",
        ],
        "property_appraisal": [
            "APPRAISALS",
            "PROPERTY CONSIDERATIONS",
            "PROPERTY TYPES",
        ],
        "title_closing": ["PROPERTY INSURANCE", "TITLE INSURANCE"],
        "compliance": ["COMPLIANCE", "BORROWER ELIGIBILITY", "VESTING AND OWNERSHIP"],
    }

    prog_lower = program.lower()
    if "dscr" in prog_lower:
        refs["income"] = [
            "DSCR RATIOS AND RENTAL INCOME REQUIREMENTS",
            "DSCR PRODUCT TERMS",
        ]
    elif any(it in income_types for it in ["bank_statement", "P_and_L", "1099", "WVOE", "asset_utilization"]):
        refs["income"] = [
            "ALTERNATIVE DOCUMENTATION (ALT DOC)",
            "RATIOS AND QUALIFYING – FULL AND ALT DOC",
        ]
    else:
        refs["income"] = [
            "FULL DOCUMENTATION",
            "EMPLOYMENT",
            "RATIOS AND QUALIFYING – FULL AND ALT DOC",
        ]

    if program == "ITIN":
        refs["income"] += ["ITIN", "ITIN – DOCUMENTATION REQUIREMENTS", "ITIN - ELIGIBILITY"]
    if program == "Foreign National":
        refs["income"] += ["FOREIGN NATIONALS"]
    if "Second Lien" in program:
        refs["income"] += ["SECOND LIEN", "SECOND LIEN SELECT SENIOR LIEN QUALIFYING TERMS"]

    pt = property_type.lower()
    if "condo" in pt:
        refs["property_appraisal"] += [
            "CONDOMINIUMS - GENERAL",
            "WARRANTABLE CONDOMINIUMS",
            "NON-WARRANTABLE CONDOMINIUMS",
        ]
    if "co-op" in pt:
        refs["property_appraisal"] += ["COOPERATIVES (CO-OP)"]

    return refs


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pick(profile_val: Any, xml_val: Any, fallback: Any = "unknown") -> Any:
    for v in (profile_val, xml_val):
        if v is not None and v != "unknown" and v != "" and v != 0:
            return v
    return fallback


def _build_borrower_name(b: dict) -> str:
    parts = [
        b.get("first_name", ""),
        b.get("middle_name", ""),
        b.get("last_name", ""),
    ]
    suffix = b.get("suffix", "")
    name = " ".join(p for p in parts if p).strip()
    if suffix:
        name = f"{name} {suffix}"
    return name or "unknown"


def _safe_float_local(val) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return None


def _deep_merge(base: dict, override: dict) -> dict:
    """Merge override into base. Override wins for non-None values."""
    result = dict(base)
    for k, v in override.items():
        if v is None:
            continue
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@tool
def parse_loan_file(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Parse the loan file input(s) and produce a loan profile JSON.

    Two input fields are supported (2026-12 input split — see
    tools.shared.xml_parser.build_loan_profile for the full merge
    contract):
      - loan_file_xml: the formatted/flat loan-data JSON object (FICO, LTV,
        CLTV, DTI/DSCR, loan amount, property value/type, occupancy,
        purpose, channel, citizenship, state/county, loan type, Incomes
        array). For backward compatibility, may also still be raw MISMO
        XML text (auto-detected), for callers from before the split.
      - mismo_xml: the real MISMO XML loan export, when available —
        supplies borrower identity, liabilities, declarations, housing
        expenses, owned properties, etc. that the flat JSON never carries.

    When both are present, the canonical eligibility fields always come
    from loan_file_xml; everything else (and all XML-only supplemental
    data) comes from mismo_xml. Either field may be omitted.
    """
    s = state or {}
    loan_file_xml = s.get("loan_file_xml", "")
    mismo_xml = s.get("mismo_xml", "")

    if not loan_file_xml and not mismo_xml:
        return Command(update={
            "scenario_summary": {
                "_loan_profile": {"metadata": {}},
                "_xml_supplemental": {},
                "_parsed_xml": {},
            },
            "messages": [ToolMessage(
                "No loan_file_xml or mismo_xml provided. Continuing with "
                "empty loan profile; data will be populated from "
                "eligibility JSON and/or manifest.",
                tool_call_id=tool_call_id,
            )],
        })

    profile = build_loan_profile(loan_file_xml, mismo_xml)

    if "parse_error" in profile:
        return Command(update={
            "module_outputs": {"00": {"conditions": [{
                "category": "Program Eligibility",
                "severity": "HARD-STOP",
                "priority": "P0",
                "title": "XML Parse Error",
                "description": f"XML parse error: {profile['parse_error']}",
                "required_documents": ["Corrected MISMO XML loan file"],
                "required_data_elements": [],
                "condition_family_id": "xml_parse_error",
                "source_module": "00",
            }]}},
            "messages": [ToolMessage(f"HARD-STOP: XML parse error: {profile['parse_error']}", tool_call_id=tool_call_id)],
        })

    meta = profile.get("metadata", {})
    borrower = meta.get("borrower", {})
    name = _build_borrower_name(borrower)

    # Also store the full raw MISMO extraction for backward compatibility /
    # inspect_raw_xml_data — prefer the real XML (mismo_xml) when present,
    # falling back to loan_file_xml for pre-split callers that still send
    # raw XML there. Guard on isinstance(str): loan_file_xml is routinely a
    # dict/flat-JSON-string now (not real XML), and parse_mismo_xml expects
    # XML text — passing it a dict raises TypeError, not the ET.ParseError
    # it already handles.
    raw_xml_source = mismo_xml or loan_file_xml
    parsed = (
        parse_mismo_xml(raw_xml_source)
        if isinstance(raw_xml_source, str) and raw_xml_source.strip()
        else {}
    )

    return Command(update={
        "scenario_summary": {
            "_loan_profile": profile,
            "_xml_supplemental": profile.get("_xml_supplemental", {}),
            "_parsed_xml": parsed,
        },
        "messages": [ToolMessage(
            f"Loan file parsed and loan profile generated. Borrower: {name}. "
            f"Loan amount: {meta.get('loan_amount')}, LTV: {meta.get('ltv_pct')}, "
            f"Purpose: {meta.get('purpose')}, Occupancy: {meta.get('occupancy')}",
            tool_call_id=tool_call_id,
        )],
    })


@tool
def load_doctype_masterlist(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Load the official Encompass doctype masterlist from data/doctype_masterlist.json.
    Returns only the NQM-relevant entries for use in document routing and naming.
    """
    from pathlib import Path
    masterlist_path = Path(__file__).parent.parent / "data" / "doctype_masterlist.json"
    if not masterlist_path.exists():
        return Command(update={
            "messages": [ToolMessage(
                "Warning: doctype_masterlist.json not found. Document type matching will use fallback names.",
                tool_call_id=tool_call_id,
            )],
        })

    with open(masterlist_path, encoding="utf-8") as f:
        all_types = json.load(f)

    nqm_types = [t for t in all_types if t.get("nqm_relevant")]
    categories = {}
    for t in nqm_types:
        cat = t.get("category") or "Uncategorized"
        categories[cat] = categories.get(cat, 0) + 1

    cat_summary = ", ".join(f"{k}: {v}" for k, v in sorted(categories.items()))
    return Command(update={
        "scenario_summary": {"_doctype_masterlist": nqm_types},
        "messages": [ToolMessage(
            f"Loaded doctype masterlist: {len(nqm_types)} NQM-relevant types "
            f"(of {len(all_types)} total). Categories: {cat_summary}",
            tool_call_id=tool_call_id,
        )],
    })


@tool
def parse_manifest_documents(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Parse the manifest JSON into the v2 documents array.
    Each document gets a doc_id, detected_document_type, doc_type (internal),
    and any extracted entities / flags from the manifest.
    """
    s = state or {}
    manifest_raw = s.get("manifest_json", "")

    if not manifest_raw:
        return Command(update={
            "scenario_summary": {"_submitted_docs": []},
            "messages": [ToolMessage(
                "No manifest_json provided. No submitted documents available.",
                tool_call_id=tool_call_id,
            )],
        })

    try:
        doc_list = parse_manifest_from_string(
            manifest_raw if isinstance(manifest_raw, str) else json.dumps(manifest_raw)
        )
        doc_summary = ", ".join(f"{d['name']} ({d['doc_type']})" for d in doc_list[:20])
        if len(doc_list) > 20:
            doc_summary += f" ... and {len(doc_list) - 20} more"
        return Command(update={
            "scenario_summary": {"_submitted_docs": doc_list},
            "messages": [ToolMessage(
                f"Parsed manifest_json -> {len(doc_list)} submitted documents: {doc_summary}",
                tool_call_id=tool_call_id,
            )],
        })
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        return Command(update={
            "scenario_summary": {"_submitted_docs": []},
            "messages": [ToolMessage(
                f"Error parsing manifest JSON: {e}. No documents available.",
                tool_call_id=tool_call_id,
            )],
        })


# ---------------------------------------------------------------------------
# Eligibility engine field mapping
# ---------------------------------------------------------------------------

_ELIGIBILITY_FIELD_MAP: dict[str, str] = {
    "FicoScore": "fico",
    "LTV": "ltv_pct",
    "CLTV": "cltv_pct",
    "DTI": "dti",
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
}

# Field pairs where EITHER member being present satisfies the bare-minimum
# requirement for that pair (the other, if also present, is just additional
# supporting info -- it is never required on its own). Per explicit design
# decision 2026-10-12:
#   - LTV/CLTV: two measures of the same leverage concept (CLTV folds in
#     subordinate financing on top of LTV); knowing either one is enough to
#     proceed, only fail if NEITHER is known.
#   - State/County: two granularities of the same location concept; knowing
#     either one is enough, only fail if NEITHER is known.
# This only changes the bare-minimum FAILURE GATE's behavior -- it does not
# change how LTV/CLTV or State/County are stored, merged, or surfaced
# elsewhere (each still flows into its own independent metadata key/summary
# field, with no cross-validation between the two members of a pair).
_ELIGIBILITY_EITHER_OF_PAIRS: tuple[tuple[str, str], ...] = (
    ("LTV", "CLTV"),
    ("State", "County"),
)
_PAIRED_ELIGIBILITY_KEYS: set[str] = {k for pair in _ELIGIBILITY_EITHER_OF_PAIRS for k in pair}


def _mine_fico_from_passed_programs(
    program_results: dict[str, Any],
    eligible_programs: list[str],
) -> int | None:
    """Extract FICO from passed requirement checks in eligible programs.

    Scans the ``passed`` array of each eligible program for FICO-related
    requirement entries and returns the minimum ``actual`` score found.
    Returns None if no FICO data can be extracted.
    """
    import re as _re
    fico_vals: list[int] = []
    eligible_set = {p.lower() for p in eligible_programs}

    for _prog_key, prog_data in program_results.items():
        prog_name = (prog_data.get("program") or _prog_key).lower()
        if prog_name not in eligible_set and prog_data.get("overall_status") != "PASS":
            continue
        for check in prog_data.get("passed", []):
            req = (check.get("requirement") or "").lower()
            if "fico" not in req:
                continue
            actual = check.get("actual")
            if isinstance(actual, (int, float)) and actual > 0:
                fico_vals.append(int(actual))
            elif isinstance(actual, str):
                nums = _re.findall(r"\d{3}", actual)
                for n in nums:
                    v = int(n)
                    if 300 <= v <= 850:
                        fico_vals.append(v)
    return min(fico_vals) if fico_vals else None


# Keywords that, when present in a single-field "HasXxx" missing-field flag
# from the eligibility engine, indicate the flag is tracking the PRESENCE OF
# A DOCUMENT (rather than some other boolean business-rule flag). Confirmed
# via an exhaustive grep of every real eligibility.json sample under
# compiled_inputs/ for "field":"Has*" entries: only HasCPALetter and
# HasBusinessLicense (both document-presence flags) appeared alongside
# HasCreditLimits and HasPPPRestrictions (neither a document — both are
# plain compliance/business-rule flags), so a bare "starts with Has" match
# would false-positive on those. Requiring one of these keywords in the
# remainder of the field name is what distinguishes the two groups in every
# real sample seen so far.
_HAS_FIELD_DOC_KEYWORDS = (
    "letter", "license", "statement", "certificate", "certification",
    "agreement", "authorization", "disclosure", "affidavit",
    "verification", "invoice", "deed", "policy", "report", "document",
    "form",
)


def _split_camel_case(name: str) -> str:
    """Turn a CamelCase identifier (acronym-aware) into space-separated
    words, e.g. "CPALetter" -> "CPA Letter", "BusinessLicense" ->
    "Business License"."""
    import re as _re_camel
    s = _re_camel.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    s = _re_camel.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", s)
    return s.strip()


def _has_field_doc_category(entry: dict) -> str | None:
    """If a missing_fields entry is a single-field "HasXxx" flag whose name
    indicates it's tracking document presence (see
    ``_HAS_FIELD_DOC_KEYWORDS``), return the human-readable document
    category name (e.g. "CPA Letter"). Otherwise return None.

    This is how we catch document requirements the eligibility engine
    expresses as a single boolean flag (e.g. ``HasCPALetter`` for Foreign
    National borrowers) rather than as a key in a "Minimum Required
    Documents"/"Income Documentation" ``expected`` dict — a real gap found
    when a user asked whether we request CPA Letters: the engine already
    flags it, we just weren't reading this particular shape.
    """
    field = entry.get("field")
    if not isinstance(field, str) or not field.startswith("Has") or len(field) <= 3:
        return None
    remainder = field[3:]
    if not remainder or not remainder[0].isupper():
        return None
    if not any(kw in remainder.lower() for kw in _HAS_FIELD_DOC_KEYWORDS):
        return None
    return _split_camel_case(remainder)


def _extract_required_doc_categories(
    program_results: dict[str, Any],
    eligible_programs: list[str],
    entity_missing_fields: list[dict] | None = None,
) -> list[str]:
    """Collect document category names from the eligibility engine's doc requirements.

    Sources (checked in order, results unioned):
      1. ``entity.metadata.loan_program.missing_fields`` — the entity-level
         list supplied directly by the eligibility JSON wrapper.
      2. ``program_results[prog].{passed,failed,missing_fields}`` — the
         per-program evaluation arrays.

    From both sources we collect two shapes of document requirement:
      a. Requirement entries whose name contains "minimum required
         documents" or "income documentation" — we collect the keys of
         their ``expected`` dicts (e.g. "LLC Member List", "Articles of
         Organization").
      b. Single-field "HasXxx" missing-field flags whose name indicates a
         document-presence check (e.g. "HasCPALetter" -> "CPA Letter") —
         see ``_has_field_doc_category``.

    NOTE (17 Dec 2026 dashboard over-ask audit): the "Minimum Required
    Documents" requirement's own `expected["Bank Statement"]` key always
    pairs with message text describing "Most Recent Asset Statement for
    Proof Reserves" rather than literally "bank statement" -- this looks
    like a mismatch at first glance, but it's intentional: "Bank Statement"
    is this pipeline's canonical name for the universal reserves-proof
    document (see tools/merger_tools.py's `_DOCTYPE_ALIASES["bank
    statement"]`, which deliberately folds "Asset Statement Reserves" into
    this same bucket, confirmed via Round-4 UAT 30 Nov 2026). Do NOT filter
    or rename this key here -- verified via live E2E against 8 real loans
    (including an Investor DSCR loan) that doing so would remove a
    legitimate, mandatory-for-all-loans requirement.
    """
    categories: set[str] = set()

    # 1. Entity-level missing_fields (authoritative for the selected program)
    for entry in (entity_missing_fields or []):
        req = (entry.get("requirement") or "").lower()
        if "minimum required documents" in req or "income documentation" in req:
            expected = entry.get("expected")
            if isinstance(expected, dict):
                categories.update(expected.keys())
        has_doc_cat = _has_field_doc_category(entry)
        if has_doc_cat:
            categories.add(has_doc_cat)

    # 2. Evaluation-level program_results
    eligible_set = {p.lower() for p in eligible_programs}
    for _prog_key, prog_data in program_results.items():
        prog_name = (prog_data.get("program") or _prog_key).lower()
        if prog_name not in eligible_set and prog_data.get("overall_status") != "PASS":
            continue
        for array_key in ("passed", "failed", "missing_fields"):
            for check in prog_data.get(array_key, []):
                req = (check.get("requirement") or "").lower()
                if "minimum required documents" in req or "income documentation" in req:
                    expected = check.get("expected")
                    if isinstance(expected, dict):
                        categories.update(expected.keys())
                has_doc_cat = _has_field_doc_category(check)
                if has_doc_cat:
                    categories.add(has_doc_cat)

    return sorted(categories)


@tool
def parse_eligibility_output(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Parse the eligibility engine output JSON and enrich the loan profile.

    Extracts:
      - application_data: loan fields (FICO, LTV, CLTV, DTI, reserves,
        property type, etc.) that fill in any fields the loan XML didn't
        supply. When the loan XML also provides a value for one of these
        fields, the XML value wins (see build_scenario_summary's re-apply
        step) -- eligibility data only fills genuine gaps.
      - eligible_programs: list of programs that passed eligibility.
      - program_results: per-program pass/fail details.

    If no eligibility_json is provided, returns gracefully with no changes.
    """
    s = state or {}
    raw = s.get("eligibility_json", "")
    if not raw:
        return Command(update={
            "messages": [ToolMessage(
                "No eligibility_json provided. Skipping eligibility enrichment.",
                tool_call_id=tool_call_id,
            )],
        })

    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError) as e:
        return Command(update={
            "module_outputs": {"00": {"conditions": [{
                "category": "Program Eligibility",
                "severity": "SOFT-STOP",
                "priority": "P1",
                "title": "Invalid Eligibility JSON",
                "description": f"The eligibility engine JSON could not be parsed: {e}.",
                "required_documents": [],
                "required_data_elements": ["Corrected eligibility engine output"],
                "condition_family_id": "invalid_eligibility_json",
                "source_module": "00",
            }]}},
            "messages": [ToolMessage(f"SOFT-STOP: Invalid eligibility JSON: {e}", tool_call_id=tool_call_id)],
        })

    # Support multiple layout formats:
    #   1. Flat: top-level program_results, application_data, etc.
    #   2. Nested under "detailed_results" (skip if empty)
    #   3. Wrapped in entity.metadata.eligibility_response.complete_results.evaluation_results
    #   4. Top-level eligibility_response.complete_results.evaluation_results (no entity wrapper)
    def _find_elig_root(d: dict) -> dict:
        if "program_results" in d:
            return d
        dr = d.get("detailed_results")
        if isinstance(dr, dict) and dr:
            return dr
        # Path via entity.metadata
        ent = d.get("entity", {})
        meta = ent.get("metadata", {}) if isinstance(ent, dict) else {}
        er = (
            meta.get("eligibility_response", {})
            .get("complete_results", {})
            .get("evaluation_results", {})
        )
        if er:
            return er.get("detailed_results", er)
        # Path via top-level eligibility_response (Aubrey-style layout)
        er2 = (
            d.get("eligibility_response", {})
            .get("complete_results", {})
            .get("evaluation_results", {})
        )
        if er2 and isinstance(er2, dict):
            return er2
        return d

    # Extract entity-level metadata (authoritative for program & income_doc).
    # Supports both entity-wrapped and flat top-level layouts.
    entity_meta: dict[str, Any] = {}
    entity_loan_program: dict[str, Any] = {}
    entity_missing_fields: list[dict] = []
    ent = data.get("entity", {})
    if isinstance(ent, dict) and ent:
        entity_meta = ent.get("metadata", {}) or {}
        entity_loan_program = entity_meta.get("loan_program", {}) or {}
        entity_missing_fields = entity_loan_program.get("missing_fields", []) or []
    elif "loan_program" in data and not ent:
        entity_meta = data
        entity_loan_program = data.get("loan_program", {}) or {}
        entity_missing_fields = entity_loan_program.get("missing_fields", []) or []

    detailed = _find_elig_root(data)
    app_data = detailed.get("application_data", {})
    eligible = detailed.get("eligible_programs", [])
    ineligible = detailed.get("ineligible_programs", [])
    program_results = detailed.get("program_results", {})

    # Map application_data fields to profile metadata shape
    meta_overlay: dict[str, Any] = {}
    for elig_key, meta_key in _ELIGIBILITY_FIELD_MAP.items():
        val = app_data.get(elig_key)
        if val is not None:
            meta_overlay[meta_key] = val

    # Entity-level fields override / fill gaps in application_data
    if entity_meta.get("fico") is not None and meta_overlay.get("fico") is None:
        meta_overlay["fico"] = entity_meta["fico"]
    if entity_meta.get("ltv_pct") is not None and meta_overlay.get("ltv_pct") is None:
        meta_overlay["ltv_pct"] = entity_meta["ltv_pct"]
    if entity_meta.get("cltv_pct") is not None and meta_overlay.get("cltv_pct") is None:
        meta_overlay["cltv_pct"] = entity_meta["cltv_pct"]
    if entity_meta.get("dti") is not None and meta_overlay.get("dti") is None:
        meta_overlay["dti"] = entity_meta["dti"]

    # Authoritative income_doc from entity metadata
    entity_income_doc = entity_meta.get("income_doc")
    if entity_income_doc:
        meta_overlay["income_doc"] = entity_income_doc

    # Fallback: if FICO is missing from application_data, mine it from
    # passed requirement checks in eligible programs only.
    if meta_overlay.get("fico") is None and app_data.get("FicoScore") is None:
        _mined = _mine_fico_from_passed_programs(program_results, eligible)
        if _mined is not None:
            meta_overlay["fico"] = _mined
            app_data["FicoScore"] = _mined

    # Extra fields that don't map 1:1 into metadata but are useful
    extra_fields: dict[str, Any] = {}
    for key in ("ReservesMonths", "FirstTimeHomeBuyer", "HousingHistory30DayLates12Months",
                "HousingHistory12DayLates24Months", "CreditEventSeasoning",
                "AssetSeasoningDays", "BorrowerContribution", "IPCs",
                "DecliningMarket", "CashOutAmount", "SeasoningMonths",
                "SSRScore", "Acres", "HPMLStatus", "InterestOnly", "Buydown"):
        val = app_data.get(key)
        if val is not None:
            extra_fields[key] = val

    # Build compact program results for downstream use
    program_detail: dict[str, dict] = {}
    for prog_key, prog_data in program_results.items():
        prog_name = prog_data.get("program", prog_key)
        program_detail[prog_name] = {
            "status": prog_data.get("overall_status", "UNKNOWN"),
            "passed_count": len(prog_data.get("passed", [])),
            "failed_count": len(prog_data.get("failed", [])),
            "failed_rules": [
                {"requirement": f.get("requirement", "?"), "message": f.get("message", "")}
                for f in prog_data.get("failed", [])
            ],
        }

    # Extract required document categories from both entity-level and
    # evaluation-level sources
    required_doc_categories = _extract_required_doc_categories(
        program_results, eligible, entity_missing_fields,
    )

    # Determine the program: entity-level loan_program is authoritative,
    # fall back to the first eligible program from evaluation results.
    entity_program_name = entity_loan_program.get("name") if entity_loan_program else None
    primary_program = entity_program_name or (eligible[0] if eligible else None)

    if primary_program:
        meta_overlay["loan_program"] = {"name": primary_program}

    summary_msg = (
        f"Eligibility engine output parsed. "
        f"Program: {primary_program or 'unknown'}. "
        f"Income doc: {entity_income_doc or app_data.get('IncomeDocType', 'unknown')}. "
        f"Eligible programs: {eligible or 'none'}. "
        f"Ineligible: {ineligible or 'none'}. "
        f"Required doc categories: {required_doc_categories}. "
        f"Application data fields: {list(app_data.keys())[:10]}..."
    )
    if extra_fields:
        summary_msg += f" Extra fields: {list(extra_fields.keys())}"

    # NOTE: intentionally NOT writing meta_overlay into scenario_summary's
    # _loan_profile here (unlike earlier versions of this tool). Doing so
    # would let eligibility values silently clobber XML-derived values in
    # state (via agent.py's _merge_dicts reducer, "last writer wins")
    # whenever this tool happens to run after parse_loan_file -- before
    # build_scenario_summary ever gets a chance to apply the intended
    # precedence. Instead, stash the fully-resolved eligibility metadata
    # (meta_overlay, which already incorporates the entity-level/FICO-mining
    # fallbacks above) under _eligibility_data.resolved_metadata, where
    # build_scenario_summary's single, authoritative re-apply step (below)
    # can compare it against the untouched XML metadata and decide
    # precedence explicitly -- XML wins when both are present (2026-10-12
    # design decision: eligibility output can be an earlier snapshot run
    # before final loan terms were locked in the closing package), and
    # eligibility only fills genuine gaps.
    return Command(update={
        "scenario_summary": {
            "_eligibility_data": {
                "application_data": app_data,
                "resolved_metadata": meta_overlay,
                "extra_fields": extra_fields,
                "eligible_programs": eligible,
                "ineligible_programs": ineligible,
                "program_detail": program_detail,
                "required_doc_categories": required_doc_categories,
            },
        },
        "messages": [ToolMessage(summary_msg, tool_call_id=tool_call_id)],
    })


@tool
def parse_required_documents(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Parse the loan's Submission Requirements checklist (required_documents_json)
    supplied by the origination system — the same `minimum_required_documents`
    item rendered by the Submission Requirements tab.

    Shape: {program_name, program_results_key, documents: [{label, category,
    category_ids, borrower?, status}]}. `status` is "completed" for steps
    already satisfied on their side, "pending" otherwise.

    This checklist is AUTHORITATIVE but additive: every document on it is
    guaranteed to be floor-injected as a document request later in the
    pipeline (STEP_08 — see tools.doc_rules.required_documents_floor()),
    regardless of whether this run's own guideline reasoning (STEP_01-07)
    independently proposes it. That reasoning is NOT replaced — it can
    still add further documents beyond this checklist.

    If no required_documents_json is provided, this is a graceful no-op —
    the pipeline falls back entirely to guideline-reasoning-derived
    document requests, as before.
    """
    s = state or {}
    raw = s.get("required_documents_json", "")
    if not raw:
        return Command(update={
            "messages": [ToolMessage(
                "No required_documents_json provided. Skipping Submission "
                "Requirements checklist intake.",
                tool_call_id=tool_call_id,
            )],
        })

    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError) as e:
        return Command(update={
            "messages": [ToolMessage(
                f"Could not parse required_documents_json: {e}. Skipping "
                "Submission Requirements checklist intake.",
                tool_call_id=tool_call_id,
            )],
        })

    if not isinstance(data, dict):
        return Command(update={
            "messages": [ToolMessage(
                "required_documents_json did not parse to an object. Skipping.",
                tool_call_id=tool_call_id,
            )],
        })

    documents = data.get("documents")
    if not isinstance(documents, list) or not documents:
        return Command(update={
            "messages": [ToolMessage(
                "required_documents_json has no 'documents' list. Skipping.",
                tool_call_id=tool_call_id,
            )],
        })

    program_name = data.get("program_name")
    program_results_key = data.get("program_results_key")
    completed = sum(1 for d in documents if isinstance(d, dict) and d.get("status") == "completed")
    pending = len(documents) - completed

    return Command(update={
        "scenario_summary": {
            "_required_documents_data": {
                "program_name": program_name,
                "program_results_key": program_results_key,
                "documents": documents,
            },
        },
        "messages": [ToolMessage(
            f"Submission Requirements checklist parsed. Program: {program_name or 'unknown'}. "
            f"{len(documents)} checklist items ({completed} completed, {pending} pending). "
            "These are floor-injected as authoritative document requests at STEP_08, "
            "in addition to (not instead of) this run's own guideline-driven proposals.",
            tool_call_id=tool_call_id,
        )],
    })


@tool
def build_scenario_summary(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Build the full scenario_summary from the unified loan profile.
    The loan profile (from XML, optionally overridden by external JSON)
    is the primary source. Supplemental XML data fills in liabilities,
    declarations, housing expenses, etc.
    """
    s = state or {}
    ss = s.get("scenario_summary", {})
    profile: dict = ss.get("_loan_profile", {})
    supplemental: dict = ss.get("_xml_supplemental", {}) or profile.get("_xml_supplemental", {})
    submitted_docs: list[dict] = ss.get("_submitted_docs", [])

    # Re-apply eligibility engine data -- fills gaps the XML didn't supply.
    #
    # 2026-10-12 design decision: when BOTH the loan XML and the eligibility
    # engine output supply a value for the same field, the loan XML wins
    # (it's the more current/authoritative source -- the eligibility engine
    # can run on an earlier snapshot, before final loan terms are locked in
    # the closing package's XML). Eligibility data is only used to fill
    # fields the XML left genuinely blank; it never overrides an XML value
    # that's already present. (Previously eligibility always won on
    # conflict -- see git history if that behavior is ever needed again.)
    eligibility_data = ss.get("_eligibility_data", {})
    elig_app = eligibility_data.get("application_data", {})
    elig_resolved_meta = eligibility_data.get("resolved_metadata", {})
    if not elig_resolved_meta and elig_app:
        # Backward-compat fallback for any caller (e.g. tests) that passes
        # application_data directly without going through
        # parse_eligibility_output's resolved_metadata.
        elig_resolved_meta = {
            meta_key: val
            for elig_key, meta_key in _ELIGIBILITY_FIELD_MAP.items()
            if (val := elig_app.get(elig_key)) is not None
        }
    if elig_resolved_meta:
        xml_meta = profile.get("metadata", {})
        elig_fill_ins = {
            meta_key: val
            for meta_key, val in elig_resolved_meta.items()
            if xml_meta.get(meta_key) in (None, "", "unknown")
        }
        if elig_fill_ins:
            profile = dict(profile)
            profile["metadata"] = _deep_merge(xml_meta, elig_fill_ins)

    meta = profile.get("metadata", {})
    loan_program = meta.get("loan_program", {})

    # Determine income types. Moved ahead of the bare-minimum-fields gate
    # below (it used to live further down, right before `program =
    # _infer_program(...)`) so the gate's DSCR/DTI substitution can use the
    # same income_types-derived DSCR signal as the advisory-only
    # `missing_core_variables` check further down this function (see "2026-
    # 11-25: bare-minimum gate DSCR fallback" comment below for why).
    #
    # When the eligibility engine provides an authoritative income_doc,
    # use ONLY that -- do not infer additional types from document presence.
    doc_types = [d.get("doc_type") for d in submitted_docs if d.get("doc_type")]
    income_doc_label = meta.get("income_doc") or ""
    primary_income_from_label = _map_income_doc_label(income_doc_label) if income_doc_label else "unknown"

    income_types: list[str] = []
    if primary_income_from_label != "unknown":
        income_types.append(primary_income_from_label)

    has_authoritative_income = bool(eligibility_data and income_doc_label)

    if not has_authoritative_income:
        for dt in doc_types:
            if dt in ("paystub", "W2", "VOE"):
                if "W2" not in income_types:
                    income_types.append("W2")
            elif dt == "bank_statement" and "bank_statement" not in income_types:
                income_types.append("bank_statement")
            elif dt == "tax_return" and "self_employed" not in income_types:
                income_types.append("self_employed")
            elif dt == "1099" and "1099" not in income_types:
                income_types.append("1099")
            elif dt == "P_and_L" and "P_and_L" not in income_types:
                income_types.append("P_and_L")
            elif dt == "lease" and "DSCR" not in income_types:
                income_types.append("DSCR")

    if not income_types:
        income_types = ["unknown"]

    # --- Bare-minimum-fields failure gate -----------------------------------
    # Empirically confirmed across all 16 local sample loan files: when NO
    # eligibility_json is provided at all, the MISMO XML alone NEVER supplies
    # FicoScore, IncomeDocType, Channel, or BorrowerType, and almost never
    # supplies DTI -- these are genuinely eligibility-engine-exclusive data,
    # not a parsing gap (see tests/ and the live field-coverage check run
    # 2026-10-09). Rather than silently generating a full document-request
    # set reasoned off a loan file missing these fundamental inputs, fail the
    # run deterministically here and let agent.py's route_after_tools /
    # fail_fast_node skip STEP_01-08 entirely instead of trusting the
    # orchestrator LLM to notice and stop on its own (c.f. the softer
    # advisory-only `missing_core_variables` below, which the LLM can ignore).
    #
    # LTV/CLTV and State/County are each treated as an "either-of" pair
    # (see _ELIGIBILITY_EITHER_OF_PAIRS) rather than two independently
    # required fields: either member being known is sufficient, and the
    # other (if also present) is just additional supporting info -- only
    # fail the pair if NEITHER member is known.
    critical_failure: dict[str, Any] | None = None
    if not s.get("eligibility_json"):
        missing_bare_minimum = [
            elig_key for elig_key, meta_key in _ELIGIBILITY_FIELD_MAP.items()
            if elig_key not in _PAIRED_ELIGIBILITY_KEYS
            and meta.get(meta_key) in (None, "", "unknown")
        ]
        # Either-of pairs (LTV/CLTV, State/County): only missing if BOTH
        # members of the pair are unknown -- see _ELIGIBILITY_EITHER_OF_PAIRS.
        for key_a, key_b in _ELIGIBILITY_EITHER_OF_PAIRS:
            a_present = meta.get(_ELIGIBILITY_FIELD_MAP[key_a]) not in (None, "", "unknown")
            b_present = meta.get(_ELIGIBILITY_FIELD_MAP[key_b]) not in (None, "", "unknown")
            if not a_present and not b_present:
                missing_bare_minimum.extend([key_a, key_b])

        # 2026-11-03: DTI/DSCR substitution -- a DSCR-qualified primary
        # borrower (borrower_type == "DSCR", from loan_file_xml's "Incomes"
        # array / legacy BorrowerType field) never carries a DTI; a DSCR
        # tier value (metadata["dscr"], sourced from loan_file_xml's
        # top-level "DSCR" field -- see xml_parser.py) satisfies this
        # bare-minimum requirement in DTI's place instead. Without this,
        # every eligibility_json-less DSCR loan would permanently fail
        # this gate on a field (DTI) that DSCR borrowers structurally never
        # have. Mirrors the advisory-only DTI/DSCR swap further down in
        # this function (missing_core_variables / _REQUIRED_FIELDS).
        #
        # 2026-11-25: this used to check ONLY borrower_type == "DSCR", with
        # no fallback -- unlike the advisory-only check below, which ALSO
        # falls back to income_types when borrower_type doesn't cleanly say
        # "DSCR" (e.g. a DSCR-program loan with blank/missing income data,
        # where the upstream loan-file source derives BorrowerType from
        # income data rather than the loan program itself). Without this
        # fallback, that exact case would CRITICALLY FAIL the whole run on
        # "missing DTI" for a loan that structurally never has one, instead
        # of correctly substituting DSCR. Now mirrors the advisory check's
        # fallback exactly (see `is_dscr` below) so both paths agree.
        if "DTI" in missing_bare_minimum:
            is_dscr_bare_minimum = (
                str(meta.get("borrower_type") or "").strip().lower() == "dscr"
                or any(t in ("DSCR", "dscr") for t in income_types)
            )
            if is_dscr_bare_minimum:
                missing_bare_minimum.remove("DTI")
                if meta.get("dscr") in (None, "", "unknown"):
                    missing_bare_minimum.append("DSCR")

        if missing_bare_minimum:
            critical_failure = {
                "reason": "missing_bare_minimum_fields",
                "message": (
                    "No eligibility_json was provided, and the loan_file_xml "
                    "input (MISMO XML or flat loan-data JSON) alone does not "
                    "supply all fields required to "
                    "generate reliable document conditions. Missing: "
                    + ", ".join(missing_bare_minimum)
                ),
                "missing_fields": missing_bare_minimum,
            }

    program = _infer_program(profile, submitted_docs)
    # Override program from eligibility engine if available
    elig_programs = eligibility_data.get("eligible_programs", [])
    if elig_programs and (not program or program in ("unknown", "Flex Select", "Conventional")):
        program = elig_programs[0]

    property_type = meta.get("property_type") or "Unknown"

    # Purpose
    raw_purpose = meta.get("purpose") or "unknown"
    purpose = raw_purpose
    if isinstance(raw_purpose, str) and raw_purpose.lower() in ("refinance", "nocash-outrefinance"):
        cash_out = supplemental.get("cash_out_amount")
        purpose = "Cash-OutRefinance" if (cash_out and cash_out > 0) else "NoCash-OutRefinance"

    # Borrowers from profile metadata. The caller's own top-level `borrower` /
    # `coborrower` payload objects (explicit first_name/middle_name/last_name)
    # are the most authoritative identity source -- prefer them over the name
    # inferred from the XML/eligibility text, which can tokenize a middle name
    # differently depending on the source system (e.g. folding it into the
    # first-name string). This is also what downstream identity/consistency
    # checks (name matches the loan application, etc. -- see
    # tools/merger_tools.py's reference context) end up keying off of via
    # this same `borrowers` list, so getting it right here fixes it
    # everywhere at once. Falls back to the XML-derived profile borrower when
    # the caller didn't send one.
    payload_borrower = s.get("borrower") if isinstance(s.get("borrower"), dict) else {}
    payload_coborrower = s.get("coborrower") if isinstance(s.get("coborrower"), dict) else {}

    borrowers: list[dict] = []
    profile_borrower = meta.get("borrower", {})
    supplemental_ssns = supplemental.get("borrower_ssns", [])
    supplemental_dobs = supplemental.get("borrower_dobs", [])

    primary_source = payload_borrower if any(payload_borrower.values()) else profile_borrower
    if primary_source and any(primary_source.values()):
        borrowers.append({
            "name": _build_borrower_name(primary_source),
            "ssn": supplemental_ssns[0] if supplemental_ssns else None,
            "dob": supplemental_dobs[0] if supplemental_dobs else None,
            "role": "primary",
            "self_employed": meta.get("self_employed"),
            "citizenship": meta.get("citizenship", "unknown"),
            "military": meta.get("military"),
        })

    co_borrower = meta.get("co_borrower")
    co_source = payload_coborrower if any(payload_coborrower.values()) else co_borrower
    if co_source and isinstance(co_source, dict) and any(co_source.values()):
        borrowers.append({
            "name": _build_borrower_name(co_source),
            "ssn": supplemental_ssns[1] if len(supplemental_ssns) > 1 else None,
            "dob": supplemental_dobs[1] if len(supplemental_dobs) > 1 else None,
            "role": "co-borrower",
            "self_employed": meta.get("self_employed"),
            "citizenship": meta.get("citizenship", "unknown"),
            "military": None,
        })

    # Numbers from profile metadata (already merged from XML + external)
    loan_amount = meta.get("loan_amount")
    # meta["property_value"] COLLAPSES appraised_value and purchase_price
    # into one number, always preferring appraised_value when both exist
    # (see the note in xml_to_loan_profile) — using it for BOTH numbers.
    # appraised_value and numbers.purchase_price meant a purchase loan with
    # a real, DIFFERENT contract price silently got the appraised value
    # instead (e.g. a "Must show purchase price of $X consistent with loan
    # application" Purchase Contract spec embedding the wrong dollar
    # figure). Prefer the distinct, non-collapsed metadata keys — which
    # xml_to_loan_profile now also exposes — and only fall back to the
    # collapsed property_value when the specific one isn't available at all
    # (e.g. a non-XML/eligibility-only profile that never set them).
    appraised_value = meta.get("appraised_value")
    if appraised_value is None:
        appraised_value = meta.get("property_value")
    purchase_price = meta.get("purchase_price")
    if purchase_price is None:
        purchase_price = meta.get("property_value")
    # Round-4 UAT (30 Nov 2026): the earnest money deposit amount, sourced
    # from the loan file's PURCHASE_CREDIT section (see
    # tools/shared/xml_parser.py's _extract_earnest_money) — lets EMD
    # Check's "amount must match the earnest money deposit disclosed on
    # the purchase contract" spec be checked against a real figure instead
    # of trusting whichever document happened to get linked (see
    # merger_tools.py's _apply_emd_amount_backstop).
    earnest_money_amount = supplemental.get("earnest_money_amount")
    note_rate = loan_program.get("rate")
    ltv = meta.get("ltv_pct")
    cltv = meta.get("cltv_pct")
    fico = meta.get("fico")
    dti = meta.get("dti")

    units_raw = meta.get("units")
    units = units_raw if units_raw and units_raw > 0 else None

    # Declarations & credit events from supplemental
    declarations = supplemental.get("declarations", {})
    credit_events = []
    if declarations.get("BankruptcyIndicator"):
        credit_events.append("BK")
    if declarations.get("PriorPropertyForeclosureCompletedIndicator"):
        credit_events.append("FC")
    if declarations.get("PriorPropertyShortSaleCompletedIndicator"):
        credit_events.append("SS")
    if declarations.get("PriorPropertyDeedInLieuConveyedIndicator"):
        credit_events.append("DIL")

    loan_terms = supplemental.get("loan_terms", {})
    owned_properties = supplemental.get("owned_properties", [])
    housing_expenses = supplemental.get("housing_expenses", {"present": [], "proposed": []})

    summary: dict[str, Any] = {
        "program": program,
        # Caller-supplied "current" program assignment from the input
        # payload (see the current_program override block below, which
        # overwrites both this and "program" above when current_program is
        # provided). None when the caller didn't send it (or sent only
        # whitespace).
        "current_program": (s.get("current_program") or "").strip() or None,
        "product_variant": loan_program.get("type", "unknown"),
        "purpose": purpose,
        "occupancy": meta.get("occupancy") or "unknown",
        "property": {
            "address": meta.get("property_address") or "unknown",
            "state": meta.get("state") or "unknown",
            "county": meta.get("county") or "unknown",
            "city": supplemental.get("property_city", "unknown"),
            "zip": supplemental.get("property_zip", "unknown"),
            "units": units,
            "property_type": property_type,
            "year_built": supplemental.get("year_built"),
            "rural_property": meta.get("rural_property", False),
            # Sourced from the loan XML's own FLOOD_DETERMINATION_DETAIL /
            # PROPERTY_DETAIL fields (tools/shared/xml_parser.py) when
            # present — used by doc_rules.py's derive_flags to resolve the
            # "flood_insurance_required" canonical-spec condition against
            # this loan's actual flood determination instead of a hardcoded
            # always-true default (engine accuracy report, 17 Nov 2026,
            # PC-06). None when the XML has no flood determination section
            # at all (unknown, not "no").
            "special_flood_hazard": meta.get("special_flood_hazard"),
            "flood_insurance_required": meta.get("flood_insurance_required"),
            # Round-4 UAT (30 Nov 2026) dig-more item 9 -- see
            # tools/shared/xml_parser.py's xml_to_loan_profile for what's
            # confirmed/unconfirmed about this field.
            "is_new_construction": meta.get("is_new_construction"),
        },
        "numbers": {
            "loan_amount": loan_amount,
            "purchase_price": purchase_price,
            "appraised_value": appraised_value,
            "earnest_money_amount": earnest_money_amount,
            "note_rate": note_rate,
            "LTV": ltv,
            "CLTV": cltv,
            "DTI": dti,
        },
        "loan_terms": {
            "amortization_type": loan_terms.get("amortization_type", "unknown"),
            "term_months": loan_terms.get("term_months"),
            "interest_only": loan_terms.get("interest_only"),
            "prepay_penalty": loan_terms.get("prepay_penalty"),
            "balloon": loan_terms.get("balloon"),
            "lien_priority": meta.get("loan_type") or loan_terms.get("lien_priority", "unknown"),
        },
        "credit": {
            "fico": fico,
            "credit_scores": supplemental.get("credit_scores", []),
            "fico_source": "loan_profile" if meta.get("fico") else "unknown",
            "is_us_credit": meta.get("is_us_credit", True),
            "mortgage_history_flags": [],
            "credit_events": credit_events or ["none"],
            "declarations": declarations,
        },
        "borrowers": borrowers,
        "income_profile": {
            "income_types": income_types,
            "primary_income_type": income_types[0] if income_types else "unknown",
            "income_doc_label": income_doc_label,
            "secondary_income": meta.get("secondary_income", "N/A"),
            "secondary_income_doc": meta.get("secondary_income_doc", "N/A"),
        },
        "asset_profile": {
            "has_bank_statements": "bank_statement" in doc_types,
            "has_large_deposit_flags": any(
                "large_deposit" in (d.get("flags") or []) for d in submitted_docs
            ),
            "has_gift_indicators": any(
                "gift" in str(d.get("extracted_fields", {})).lower() for d in submitted_docs
            ),
            "has_reserves_indicators": bool(meta.get("months_reserves")),
            "months_reserves": meta.get("months_reserves"),
            "total_liquid_assets": meta.get("total_liquid_assets"),
            "total_investment_assets": meta.get("total_investment_assets"),
            "total_retirement_assets": meta.get("total_retirement_assets"),
        },
        "reo_summary": {
            "total_properties_owned": len(owned_properties),
            "total_lien_balance": None,
            "subject_property_rental_income": None,
        },
        "doc_profile": list(set(doc_types)),
        "housing_expenses": housing_expenses,
        "cash_out_amount": supplemental.get("cash_out_amount"),
        # Pre-closing snapshot caveat (same reasoning as Note Date — see
        # merger_tools.py's 1099 "90 days from Note Date" handling): the loan
        # hasn't closed yet at this stage, so this is always, at best, an
        # ESTIMATED closing date (the XML's own LoanEstimatedClosingDate tag
        # in the one sample file that has this field at all). Exposed to the
        # satisfaction-check LLM as loan_facts["closing_date_estimated"] (see
        # merger_tools.py:_build_reference_context) — never treated as a firm
        # anchor for precise day-count math on document-freshness specs.
        "closing_date": supplemental.get("closing_date"),
        # 15 Dec 2026: split out of the merged "closing_date" above --
        # "closing_date_actual" is ONLY populated from the MISMO XML's
        # real ClosingDate tag (never the LoanEstimatedClosingDate
        # fallback), so callers can tell a genuine scheduled closing date
        # apart from a mere projection. See tools.shared.xml_parser's
        # "closing_date_actual"/"closing_date_projected" _FIELD_MAP
        # entries and tools.merger_tools._build_reference_context, which
        # uses this distinction to expose a Note-Date-proxy loan_facts
        # key only when a real ClosingDate exists.
        "closing_date_actual": supplemental.get("closing_date_actual"),
        "closing_date_projected": supplemental.get("closing_date_projected"),
        "channel": meta.get("channel", "unknown"),
        "loan_number": meta.get("loan_number"),
        "dscr_label": meta.get("dscr"),
        "borrower_type": meta.get("borrower_type"),
        "employers": supplemental.get("employers", []),
        "residences": supplemental.get("residences", []),
        "assets": supplemental.get("assets", []),
        "liabilities": supplemental.get("liabilities", []),
        "owned_properties": owned_properties,
        # 1003-declared income-by-source (employer name + monthly $ amount +
        # income type), paired via the XML's RELATIONSHIP graph edges — lets
        # income documents (1099, W2, paystub, etc.) be cross-checked against
        # BOTH the source name and the dollar amount the borrower actually
        # declared, not just the name.
        "income_sources": supplemental.get("income_sources", []),
    }

    # Enrich with eligibility engine data if available
    if eligibility_data:
        summary["eligible_programs"] = eligibility_data.get("eligible_programs", [])
        summary["ineligible_programs"] = eligibility_data.get("ineligible_programs", [])
        summary["program_eligibility_detail"] = eligibility_data.get("program_detail", {})
        extra = eligibility_data.get("extra_fields", {})
        if extra:
            summary["eligibility_extra"] = extra
            if extra.get("ReservesMonths") is not None:
                summary["asset_profile"]["months_reserves"] = extra["ReservesMonths"]
                summary["asset_profile"]["has_reserves_indicators"] = True
            if extra.get("FirstTimeHomeBuyer") is not None:
                summary["is_fthb"] = extra["FirstTimeHomeBuyer"]
            if extra.get("DecliningMarket") is not None:
                summary["is_declining_market"] = extra["DecliningMarket"]
            if extra.get("CashOutAmount") is not None and summary.get("cash_out_amount") is None:
                summary["cash_out_amount"] = extra["CashOutAmount"]
            # Best-effort eligibility-engine fallback for the earnest money
            # amount, same reasoning as CashOutAmount above — unconfirmed
            # key name, no local fixture carries it, only used when the
            # loan XML itself didn't already supply one.
            if summary["numbers"].get("earnest_money_amount") is None:
                for key in ("EarnestMoneyAmount", "EarnestMoney"):
                    if extra.get(key) is not None:
                        summary["numbers"]["earnest_money_amount"] = extra[key]
                        break

    # Missing core variables — structured with why_it_matters and likely_document_or_source
    _REQUIRED_FIELDS: list[tuple[str, Any, str, str]] = [
        (
            "purpose",
            summary["purpose"],
            "Loan purpose (purchase, refi, cash-out) drives LTV limits, seasoning, and document requirements.",
            "Loan Application (1003) / Loan Scenario Summary",
        ),
        (
            "occupancy",
            summary["occupancy"],
            "Occupancy type determines LTV limits, reserve requirements, pricing adjustments, and program eligibility.",
            "Owner Occupancy Certification / Loan Application (1003)",
        ),
        (
            "property_state",
            summary["property"]["state"],
            "State affects allowable programs, prepayment penalties, title requirements, and compliance rules.",
            "Loan Application (1003) / Appraisal Report",
        ),
        (
            "loan_amount",
            summary["numbers"]["loan_amount"],
            "Loan amount is required to calculate LTV, CLTV, reserve months, and program eligibility.",
            "Loan Application (1003) / Loan Scenario Summary",
        ),
        (
            "LTV",
            summary["numbers"]["LTV"],
            "LTV is required to determine program eligibility, required reserves, and pricing adjustments.",
            "Appraisal Report / Loan Application (1003)",
        ),
        (
            "FICO",
            summary["credit"]["fico"],
            "Credit score is required to validate program eligibility and pricing matrix.",
            "Credit Report",
        ),
        (
            "program",
            summary["program"],
            "The loan program determines all guideline requirements, documentation rules, and eligibility criteria.",
            "Loan Scenario Summary / Eligibility Engine Output",
        ),
        (
            "income_documentation_type",
            summary["income_profile"]["primary_income_type"],
            "Income documentation type drives all income document requirements for qualification.",
            "Loan Application (1003) / Loan Scenario Summary",
        ),
    ]
    # DTI is required for non-DSCR loans only. The authoritative signal is
    # the PRIMARY BORROWER's borrower_type (from loan_file_xml's "Incomes"
    # array -- income_tier == "Primary" AND is_primary_borrower == True --
    # or the legacy flat "BorrowerType" field / eligibility_json) being
    # exactly "DSCR"; the income_types-derived check (income_doc label
    # text / submitted-document inference) is kept only as a fallback for
    # inputs that never populate borrower_type at all.
    #
    # 2026-11-03: for DSCR borrowers, DTI is replaced -- not just dropped --
    # by a required DSCR tier value instead, sourced from loan_file_xml's
    # top-level "DSCR" field (see xml_parser.py metadata["dscr"] /
    # summary["dscr_label"]). Possible values: "DSCR No Ratio",
    # "DSCR < 1%", "DSCR 1-1.14%", "DSCR > 1.15%".
    primary_borrower_type = str(meta.get("borrower_type") or "").strip().lower()
    is_dscr = primary_borrower_type == "dscr" or any(t in ("DSCR", "dscr") for t in income_types)
    if is_dscr:
        _REQUIRED_FIELDS.append((
            "DSCR",
            summary["dscr_label"],
            "DSCR (debt service coverage ratio) tier replaces DTI for DSCR-qualified "
            "borrowers; cannot validate program eligibility without it.",
            "loan_file_xml 'DSCR' field / Eligibility Engine Output",
        ))
    else:
        _REQUIRED_FIELDS.append((
            "DTI",
            summary["numbers"]["DTI"],
            "DTI must be within program cap; cannot validate program eligibility without it.",
            "Income Documents / Loan Application (1003)",
        ))

    missing: list[dict] = []
    for field, val, why, doc in _REQUIRED_FIELDS:
        if val in (None, "unknown"):
            missing.append({
                "field": field,
                "why_it_matters": why,
                "likely_document_or_source": doc,
            })

    guideline_refs = _guideline_section_refs(program, income_types, property_type)

    # Build document_inventory from submitted docs
    doc_inventory: list[dict] = []
    for doc in submitted_docs:
        ef = doc.get("extracted_fields", {}) or {}

        # Physical file UUID(s) for THIS specific submitted doc — "doc_id"
        # below is the shared CATEGORY id (e.g. every Bank Statement has the
        # same category), so on its own it can't tell 12 separate monthly
        # statements apart or let the frontend deep-link to a specific file.
        ids = doc.get("document_ids")
        if isinstance(ids, list) and ids:
            document_ids = [str(i) for i in ids if i]
        else:
            one = doc.get("document_id") or doc.get("id")
            document_ids = [str(one)] if one else []

        # Distinguishing sub-label for doc types that can legitimately have
        # several separate physical files sharing the same category/name
        # (e.g. 12 monthly Bank Statements) — without this every one of
        # those rows shows up as an identical, indistinguishable
        # "Bank Statement" entry, hiding that all 12 were actually submitted.
        detected_type = doc.get("name", "")
        stmt_from, stmt_to = ef.get("statementPeriodFrom"), ef.get("statementPeriodTo")
        if stmt_from or stmt_to:
            detected_type = f"{detected_type} ({stmt_from or '?'} to {stmt_to or '?'})"

        doc_inventory.append({
            "doc_id": doc.get("doc_id", ""),
            "document_ids": document_ids,
            "detected_document_type": detected_type,
            # The manifest's own classifier category_id (e.g. "117" = Credit
            # Report) — same value as "doc_id" above, exposed under this key
            # too since downstream consumers (e.g. data/doctype_masterlist.json
            # lookups) expect a "doctype_id" field. This used to be hardcoded
            # to None and never populated.
            "doctype_id": doc.get("doc_id") or None,
            "category": doc.get("category_name", "") or doc.get("doc_type", ""),
            "available": True,
            "completeness_signals": [],
            "detected_forms_or_attachments": [],
            "key_entities_found": list(ef.keys())[:5],
        })

    missing_str = (
        ", ".join(m["field"] for m in missing) if missing else "none"
    )

    # --- Eligibility/XML Consistency Check (Scenario Lock) ---
    # 2026-10-12 design decision: occupancy/loan_amount/LTV/income_doc are
    # each already resolved with "XML wins when both present" semantics by
    # the re-apply step above (meta already reflects that precedence by the
    # time `summary` was built from it). So when this check finds a
    # discrepancy here, it means XML had a value AND eligibility disagreed --
    # that's surfaced as an informational note only; the already-resolved
    # (XML-priority) value in `summary` is kept, NOT overridden back to
    # eligibility. `program` has no XML equivalent (XML never names a
    # retail loan program), so it's the one field still force-set from
    # eligibility's eligible_programs list.
    override_warnings: list[str] = []
    if elig_app:
        _LOCK_FIELDS = {
            "occupancy": ("Occupancy", elig_app.get("Occupancy")),
            "program": ("Program", None),
            "numbers.loan_amount": ("LoanAmount", elig_app.get("LoanAmount")),
            "numbers.LTV": ("LTV", elig_app.get("LTV")),
            "income_profile.income_doc_label": ("IncomeDocType", elig_app.get("IncomeDocType")),
        }
        # Check program from eligible list
        elig_programs = eligibility_data.get("eligible_programs", [])
        if elig_programs:
            _LOCK_FIELDS["program"] = ("Program", elig_programs[0])

        # Fields with a genuine XML source where XML must win on conflict
        # (c.f. _ELIGIBILITY_FIELD_MAP) -- "program" is NOT in this set, so
        # it keeps the old force-override behavior below.
        _XML_PRIORITY_FIELDS = {"occupancy", "numbers.loan_amount", "numbers.LTV", "income_profile.income_doc_label"}

        for field_path, (label, elig_val) in _LOCK_FIELDS.items():
            if elig_val is None:
                continue
            # Navigate the summary to get current value
            parts = field_path.split(".")
            current = summary
            for p in parts[:-1]:
                current = current.get(p, {})
            current_val = current.get(parts[-1]) if isinstance(current, dict) else None

            # Normalize for comparison
            elig_norm = str(elig_val).strip().lower()
            curr_norm = str(current_val).strip().lower() if current_val else ""

            if curr_norm and elig_norm and curr_norm != elig_norm:
                if field_path in _XML_PRIORITY_FIELDS:
                    override_warnings.append(
                        f"NOTE: {label} is '{current_val}' per the loan XML, but the eligibility "
                        f"engine says '{elig_val}' -- keeping the XML value (XML takes priority "
                        f"over eligibility engine data when both are present)."
                    )
                    continue
                override_warnings.append(
                    f"OVERRIDE: {label} was '{current_val}' but eligibility engine says '{elig_val}' — using eligibility value"
                )
                # Force the override (program only -- no XML source to prioritize)
                if field_path == "program":
                    summary["program"] = str(elig_val)

    # --- current_program (new top-level input field) ---------------------
    # The caller can optionally pass `current_program` — a plain string
    # naming the loan's CURRENT, already-assigned program (e.g. from the
    # LOS/origination system). When present, this is the single most
    # authoritative program source available: it outranks both the
    # XML-inferred program AND the eligibility engine's eligible_programs
    # list (handled just above) — those are both derived/inferred, whereas
    # current_program is an explicit, already-decided assignment. Optional:
    # absent/blank is a no-op, falling through entirely to the existing
    # eligibility/XML-derived `program` resolution above.
    current_program = s.get("current_program")
    if isinstance(current_program, str) and current_program.strip():
        current_program = current_program.strip()
        if summary["program"] not in (current_program, None, "", "unknown"):
            override_warnings.append(
                f"OVERRIDE: Program resolved to '{summary['program']}' from eligibility/XML data, "
                f"but current_program='{current_program}' was explicitly provided in the input "
                "payload -- using current_program (highest-priority authoritative source)."
            )
        summary["program"] = current_program
        summary["current_program"] = current_program

    lock_msg = (
        f"\n\n*** SCENARIO LOCK (AUTHORITATIVE — DO NOT DEVIATE) ***\n"
        f"  Program: {summary['program']}\n"
        f"  Occupancy: {summary['occupancy']}\n"
        f"  Purpose: {summary['purpose']}\n"
        f"  LTV: {summary['numbers']['LTV']}\n"
        f"  FICO: {summary['credit']['fico']}\n"
        f"  Income Type: {summary['income_profile']['primary_income_type']}\n"
        f"  Property Type: {summary['property']['property_type']} in {summary['property']['state']}\n"
        f"  Loan Amount: {summary['numbers']['loan_amount']}\n"
        f"{'  Source: XML/Manifest, with Eligibility Engine filling any gaps (XML takes priority if both are present)' if elig_app else '  Source: XML/Manifest (no eligibility engine data available)'}\n"
        f"{'  Program Source Override: current_program input field (highest priority, overrides eligibility/XML program resolution above)' if summary.get('current_program') else ''}\n"
        f"*** ALL SUBSEQUENT STEPS MUST USE THESE VALUES ***"
    )
    if override_warnings:
        lock_msg += "\n  WARNINGS:\n    " + "\n    ".join(override_warnings)

    # Curated XML-supplemental facts that otherwise never reach the model's
    # context anywhere (no later tool message surfaces them either) — e.g.
    # declarations (bankruptcy/foreclosure/undisclosed-mortgage/etc),
    # liabilities, owned properties, housing expenses, employers/residences,
    # and credit scores. Without this, STEP_02-07's document-request
    # generation is reasoning blind to all of it even though it's fully
    # parsed and sitting in scenario_summary -- confirmed live missing for
    # closing_date before it was added here; same gap applied to everything
    # below. Deliberately EXCLUDES borrower_ssns/borrower_dobs (PII with no
    # bearing on which documents to request) and raw_sections (the full
    # generic MISMO dump — too large to always include; available on-demand
    # via inspect_raw_xml_data instead).
    _SUPPLEMENTAL_CONTEXT_KEYS = (
        "declarations", "liabilities", "owned_properties", "housing_expenses",
        "credit_scores", "assets", "employers", "residences", "income_sources",
        "loan_terms", "closing_date",
    )
    supplemental_context = {
        key: supplemental[key]
        for key in _SUPPLEMENTAL_CONTEXT_KEYS
        if supplemental.get(key) not in (None, "", [], {}, "unknown")
    }
    supplemental_block = (
        "\n\nAdditional loan file details from the XML (use these to inform "
        "document requests — e.g. a declared bankruptcy/foreclosure needs an "
        "explanation letter, an owned rental property may need a lease/VOR, "
        "declared liabilities may need verification, etc.):\n"
        + json.dumps(supplemental_context, indent=2, default=str)
        if supplemental_context else ""
    )

    failure_msg = ""
    if critical_failure:
        failure_msg = (
            "\n\n*** CRITICAL FAILURE — RUN CANNOT PROCEED ***\n"
            f"{critical_failure['message']}\n"
            "This run will stop here; no document requests will be generated."
        )

    return Command(update={
        "scenario_summary": summary,
        "missing_core_variables": missing,
        "document_inventory": doc_inventory,
        "guideline_section_refs": guideline_refs,
        "critical_failure": critical_failure,
        "messages": [ToolMessage(
            f"Scenario summary built. Program: {summary['program']}, Purpose: {purpose}, "
            f"Occupancy: {summary['occupancy']}, LTV: {summary['numbers']['LTV']}, FICO: {fico}, "
            f"Property: {property_type} in {summary['property']['state']}. "
            f"Income types: {income_types}. "
            f"Document inventory: {len(doc_inventory)} docs. "
            f"Missing core variables ({len(missing)}): {missing_str}. "
            + (
                "Resolve via: " + "; ".join(
                    f"{m['field']} → {m['likely_document_or_source']}"
                    for m in missing
                ) if missing else ""
            )
            + lock_msg
            + supplemental_block
            + failure_msg,
            tool_call_id=tool_call_id,
        )],
    })


@tool
def detect_contradictions(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Compare XML-derived fields against external profile and submitted documents.
    Only flags contradictions when both an external profile AND XML data exist.
    """
    s = state or {}
    ss = s.get("scenario_summary", {})
    profile: dict = ss.get("_loan_profile", {})
    supplemental: dict = ss.get("_xml_supplemental", {}) or profile.get("_xml_supplemental", {})
    submitted_docs: list[dict] = ss.get("_submitted_docs", [])
    has_external = ss.get("_external_profile_provided", False)

    contradictions = []
    meta = profile.get("metadata", {})

    xml_address = meta.get("property_address", "")
    xml_value = meta.get("property_value")

    # Only check XML vs external when external was provided
    if has_external and meta.get("property_value"):
        pass  # XML values are already merged into profile; contradictions
              # would have been visible at merge time. Future: compare
              # pre-merge XML vs external values.

    # Check submitted docs for flagged contradictions
    for doc in submitted_docs:
        fields = doc.get("extracted_fields", {})
        flags = doc.get("flags", [])

        if "name_mismatch" in flags:
            borrower = meta.get("borrower", {})
            borrower_name = _build_borrower_name(borrower)
            entity_name = fields.get("borrower_name") or fields.get("account_holder") or ""
            contradictions.append({
                "type": "NAME_MISMATCH",
                "source_a": "loan_profile",
                "source_b": doc.get("doc_id", "unknown"),
                "details": (
                    f"Profile borrower: {borrower_name}. "
                    f"Entity name: {entity_name}. "
                    f"Document flagged name_mismatch."
                ),
            })

        if "address_mismatch" in flags:
            entity_address = (
                fields.get("subject_address")
                or fields.get("property_address")
                or ""
            )
            contradictions.append({
                "type": "ADDRESS_MISMATCH",
                "source_a": "loan_profile",
                "source_b": doc.get("doc_id", "unknown"),
                "details": (
                    f"Profile address: {xml_address}. "
                    f"Entity address: {entity_address}."
                ),
            })

        if doc.get("doc_type") == "appraisal":
            entity_value = _safe_float_local(fields.get("appraised_value"))
            if (
                xml_value
                and entity_value
                and abs(xml_value - entity_value) / max(xml_value, entity_value) > 0.01
            ):
                contradictions.append({
                    "type": "VALUE_MISMATCH",
                    "source_a": "loan_profile",
                    "source_b": doc.get("doc_id", "unknown"),
                    "details": (
                        f"Profile property value: {xml_value}. "
                        f"Appraisal entity value: {entity_value}."
                    ),
                })

    msg = f"Found {len(contradictions)} contradiction(s)." if contradictions else "No contradictions detected."
    return Command(update={
        "contradictions_detected": contradictions,
        "messages": [ToolMessage(msg, tool_call_id=tool_call_id)],
    })


@tool
def inspect_raw_xml_data(
    section_names: Optional[List[str]] = None,
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> str:
    """
    On-demand access to the FULL raw MISMO XML extraction -- every leaf tag
    value from the loan file, grouped by MISMO container (e.g.
    TERMS_OF_LOAN, LIABILITY, DECLARATION_DETAIL), not just the curated
    fields already surfaced in the scenario summary and its supplemental
    data. Use this when you suspect a document requirement or condition
    depends on an XML fact that isn't already visible elsewhere in your
    context -- e.g. a specific MISMO section/tag you know or suspect exists
    in this loan file but that isn't one of the fields this pipeline
    extracts by name into scenario_summary.

    Call with no arguments first to see which MISMO sections exist in this
    loan file (and how many entries each has). Call again with
    section_names=[...] naming the ones you need to get their full content.

    Args:
        section_names: MISMO container names to retrieve in full (e.g.
                       ["LIABILITY", "DECLARATION_DETAIL"]). Omit to just
                       list available section names instead of dumping
                       content.
    """
    s = state or {}
    ss = s.get("scenario_summary", {}) or {}
    parsed = ss.get("_parsed_xml") or {}
    raw = parsed.get("raw_xml") or {}

    if not raw:
        return (
            "No raw XML data available -- loan_file_xml was empty/not "
            "provided, or parse_loan_file hasn't run yet."
        )

    if not section_names:
        listing = []
        for name, val in sorted(raw.items()):
            count = len(val) if isinstance(val, list) else 1
            unit = "entry" if count == 1 else "entries"
            listing.append(f"  {name} ({count} {unit})")
        return (
            f"{len(raw)} MISMO section(s) available in this loan file's raw "
            "XML extraction. Call again with section_names=[...] to "
            "retrieve full content for specific ones:\n" + "\n".join(listing)
        )

    result = {name: raw[name] for name in section_names if name in raw}
    missing = [name for name in section_names if name not in raw]
    out = json.dumps(result, indent=2, default=str)
    if missing:
        out += f"\n\n(Not present in this loan file: {', '.join(missing)})"
    return out


@tool
def route_to_facets(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Partition submitted documents into per-facet buckets based on doc_type.
    Returns docs_by_facet and overlays_by_facet.
    """
    s = state or {}
    ss = s.get("scenario_summary", {})
    submitted_docs: list[dict] = ss.get("_submitted_docs", [])

    is_bank_stmt_income = "bank_statement" in (
        ss.get("income_profile", {}).get("income_types", []) if isinstance(ss, dict) else []
    )

    facets = ["crosscutting", "income", "assets", "credit", "property_appraisal", "title_closing", "compliance"]
    docs_by_facet: dict[str, list[str]] = {f: [] for f in facets}
    overlays_by_facet: dict[str, list[str]] = {f: [] for f in facets}
    overlays_by_facet["program"] = []

    _DOC_FACET_MAP = {
        "credit_report": ["credit"],
        "appraisal": ["property_appraisal"],
        "title_commitment": ["title_closing"],
        "payoff_statement": ["title_closing"],
        "closing_disclosure": ["title_closing"],
        "insurance": ["title_closing"],
        "mortgage_statement": ["credit", "assets"],
        "mortgage_note": ["title_closing"],
        "tax_record": ["compliance"],
        "VOR": ["income", "assets"],
        "income_worksheet": ["income"],
        "paystub": ["income"],
        "W2": ["income"],
        "VOE": ["income"],
        "tax_return": ["income"],
        "1099": ["income"],
        "P_and_L": ["income"],
        "business_license": ["income", "compliance"],
        "lease": ["income"],
        "affidavit": ["compliance"],
        "compliance_notice": ["compliance"],
        "ID": ["crosscutting"],
        "loan_application": ["crosscutting"],
        "purchase_contract": ["title_closing", "crosscutting"],
        "emd": ["assets"],
        "hoa_questionnaire": ["property_appraisal"],
        "other": ["crosscutting"],
    }

    for doc in submitted_docs:
        dt = doc.get("doc_type", "other")
        doc_id = doc.get("doc_id", "")
        mapped_facets = _DOC_FACET_MAP.get(dt, ["crosscutting"])

        if dt == "bank_statement":
            mapped_facets = ["assets"]
            if is_bank_stmt_income:
                mapped_facets = ["assets", "income"]

        for f in mapped_facets:
            if f in docs_by_facet and doc_id not in docs_by_facet[f]:
                docs_by_facet[f].append(doc_id)

    facet_summary = ", ".join(f"{f}: {len(ids)}" for f, ids in docs_by_facet.items() if ids)
    return Command(update={
        "docs_by_facet": docs_by_facet,
        "overlays_by_facet": overlays_by_facet,
        "messages": [ToolMessage(
            f"Documents routed to facets: {facet_summary}",
            tool_call_id=tool_call_id,
        )],
    })
