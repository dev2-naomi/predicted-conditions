"""
doc_rules.py — Deterministic document-set rules for the main pipeline.

Ported and adapted from agent_fast.py's deterministic layers, but keyed to the
MAIN pipeline's scenario_summary schema (occupancy="OO"/"NOO", purpose,
program, property.property_type, income_profile.income_doc_label, etc.).

Design principle: **LLM proposes, deterministic rules dispose.**
The per-step LLM generation is untouched (LLM decision-making retained). At the
STEP_08 merge choke point we reconcile the LLM output against these rules:

  1. MANDATORY floor    — docs that must always be present (guarantees baseline)
  2. CONDITIONAL docs   — docs triggered by unambiguous scenario facts
  3. INCOME docs        — derived deterministically from the eligibility engine's
                          resolved income entries (fixes W2/Paystub/P&L drift)
  4. NEGATIVE gates     — remove docs that are clearly wrong for the scenario
                          (e.g. income docs on a DSCR loan, purchase docs on refi)

Everything the LLM added that isn't gated out is KEPT, so it can still catch
edge-case documents the rules don't know about.
"""

from __future__ import annotations

from typing import Any


# ---------------------------------------------------------------------------
# Scenario flag derivation
# ---------------------------------------------------------------------------

def derive_flags(ss: dict) -> dict:
    """Normalize the scenario_summary into a flat set of boolean flags."""
    occ = str(ss.get("occupancy") or "").strip().lower()
    purpose = str(ss.get("purpose") or "").strip().lower()
    program = str(ss.get("program") or "").strip().lower()
    dscr_label = str(ss.get("dscr_label") or "").strip().lower()
    # dscr_label (scenario_tools.py's meta.get("dscr")) is an LLM-populated
    # field that can come back empty even on a real DSCR loan (live local
    # run, round-5 UAT follow-up investigation, 2 Dec 2026, aubrey fixture:
    # program="Flex Select" + dscr_label="" both missed a loan whose own
    # income_profile unambiguously said DSCR) -- income_profile is sourced
    # from the eligibility engine's own income resolution (same field
    # derive_income_docs() already treats as authoritative, see its
    # income_doc_label fallback above), so check it too rather than relying
    # on program/dscr_label alone.
    income_profile = ss.get("income_profile") or {}
    income_doc_label = str(income_profile.get("income_doc_label") or "").strip().lower()
    income_types = income_profile.get("income_types") or []
    if not isinstance(income_types, list):
        income_types = [income_types]
    # Exact (not substring) match against income_types -- mirrors
    # scenario_tools.py's own is_dscr check for the DTI-replacement logic
    # (`any(t in ("DSCR", "dscr") for t in income_types)`), which avoids a
    # "Non-DSCR"-style false positive. income_doc_label's confirmed real
    # values ("DSCR No Ratio", "DSCR < 1%", "DSCR 1-1.14%", "DSCR > 1.15%",
    # per that same module's comment) all start with "DSCR" with no
    # "non-"-prefixed variant, so substring containment is safe there.
    income_types_dscr = any(str(t).strip().lower() == "dscr" for t in income_types)
    prop = ss.get("property") or {}
    prop_type = str(prop.get("property_type") or "").strip().lower()
    reo = ss.get("reo_summary") or {}
    try:
        total_props = int(reo.get("total_properties_owned") or 0)
    except (TypeError, ValueError):
        total_props = 0

    assets = ss.get("asset_profile") or {}

    # Resolved from the loan XML's own flood determination, when present
    # (tools/shared/xml_parser.py -> scenario_tools.py's
    # property.flood_insurance_required / property.special_flood_hazard).
    # Prefers the explicit PropertyFloodInsuranceIndicator when the XML
    # carries it; falls back to SpecialFloodHazardAreaIndicator as a proxy
    # (an SFHA property requires flood insurance per the same canonical
    # spec text); None when neither is present in the XML at all (unknown,
    # not "no") — see _resolve_atomic's "flood_insurance_required" branch,
    # which treats None the SAME as True (preserves the prior
    # always-include-the-spec default) and only excludes flood-insurance-
    # specific specs when this is POSITIVELY known to be False (engine
    # accuracy report, 17 Nov 2026, PC-06).
    prop_flood_required = prop.get("flood_insurance_required")
    prop_special_flood_hazard = prop.get("special_flood_hazard")
    if isinstance(prop_flood_required, bool):
        flood_insurance_required = prop_flood_required
    elif isinstance(prop_special_flood_hazard, bool):
        flood_insurance_required = prop_special_flood_hazard
    else:
        flood_insurance_required = None

    # Ticket 4277 (PC-06 follow-up): the loan XML frequently carries NO
    # flood determination at all (flood_insurance_required stays None
    # above), but the actual submitted Flood Hazard Determination
    # document's own extracted data DOES say whether the property is in a
    # flood zone -- that's the real-world source of truth the underwriter
    # used, and the one case the 17 Nov UAT report's loans actually hit
    # (all 4 showed 18 open flood-insurance specs despite a flood cert
    # being on file). Only overrides when the XML side left this
    # unresolved (None) -- an explicit XML signal still wins.
    if flood_insurance_required is None:
        doc_flood_required = _flood_required_from_submitted_doc(ss)
        if doc_flood_required is not None:
            flood_insurance_required = doc_flood_required

    is_noo = occ in (
        "noo", "investment", "non-owner occupied", "non owner occupied",
        "investor", "investment property",
    )
    is_dscr = (
        "dscr" in program or "dscr" in dscr_label
        or "dscr" in income_doc_label or income_types_dscr
    )

    # Bank-statement qualification: only true when EVERY income entry is a
    # bank-statement type (protects multi-borrower loans with a full-doc or
    # wage co-borrower, where traditional income docs are still required).
    income_labels = _income_labels(ss)
    is_bank_statement = bool(income_labels) and all(
        ("bank stmt" in lbl or "bank statement" in lbl) for lbl in income_labels
    )
    # Distinct from is_bank_statement (which requires EVERY entry to be bank
    # statement): this is True if ANY borrower is bank-statement qualified,
    # used only to NEGATIVELY gate bank-statement-only docs (Bank Statement,
    # Non QM Bank Statement Analysis Worksheet) off of loans where NO
    # borrower is bank-statement at all — e.g. observed on a live rerun
    # where the LLM hallucinated a "Non QM Bank Statement Analysis
    # Worksheet" for a Full Doc + CPA-prepared-P&L borrower pair on one
    # rerun but not another. has_any_income_data distinguishes "we know
    # income types and none are bank-statement" (safe to suppress) from
    # "we have no income label data at all" (e.g. DSCR loans return early
    # without labels — don't suppress based on absence of data).
    has_any_income_data = bool(income_labels)
    has_bank_statement_income = any(
        ("bank stmt" in lbl or "bank statement" in lbl) for lbl in income_labels
    )

    is_multi_unit = any(tok in prop_type for tok in ("2-4", "2 unit", "3 unit", "4 unit",
                                                       "duplex", "triplex", "fourplex", "multi"))
    is_5_8_unit = any(tok in prop_type for tok in ("5-8", "5 unit", "6 unit", "7 unit", "8 unit",
                                                     "multi 5", "multi-5"))

    # Normalized income-documentation-type bucket, used to resolve guideline
    # condition strings like "documentation_type=full_doc" (see
    # _resolve_condition below). Falls back to "unknown" (unresolvable) when
    # income entries don't clearly indicate a single bucket, e.g. mixed
    # multi-borrower income types.
    income_doc_type = "unknown"
    if is_dscr:
        income_doc_type = "dscr"
    elif is_bank_statement:
        income_doc_type = "bank_statement"
    elif income_labels:
        if all("1099" in lbl for lbl in income_labels):
            income_doc_type = "1099"
        elif all("asset" in lbl for lbl in income_labels):
            income_doc_type = "asset_utilization"
        elif all(("p&l" in lbl or "pnl" in lbl or "profit" in lbl) for lbl in income_labels):
            income_doc_type = "p_and_l"
        elif all(("full doc" in lbl or "full documentation" in lbl or "wage" in lbl or "w2" in lbl)
                 for lbl in income_labels):
            income_doc_type = "full_doc"

    # Added for the w2/paystub/VOE/profit-and-loss/grant-deed/VOD guideline
    # coverage extension: these condition vocabularies reference
    # borrower_type (self-employed/ITIN/foreign national) and a P&L program
    # sub-variant (Alt Doc P&L-only vs Alt Doc P&L+2mo-bank-statements vs
    # S/E Full Doc supplement) that the flags above didn't previously track.
    elig = ss.get("_eligibility_data") or {}
    app = elig.get("application_data") or {}
    borrower_type_raw = str(ss.get("borrower_type") or "").strip().lower()
    entries = app.get("_all_resolved_income_entries") or []
    is_self_employed_borrower = "self" in borrower_type_raw or any(
        "self" in str(e.get("borrower_type") or "").lower() for e in entries
    )
    citizenship_raw = str(app.get("citizenship") or app.get("Citizenship") or "").strip().lower()
    is_itin = "itin" in citizenship_raw or any("itin" in lbl for lbl in income_labels)
    is_foreign_national = "foreign" in citizenship_raw and "non-foreign" not in citizenship_raw
    # Round-4 UAT (30 Nov 2026, loan 2): "Permanent Resident Card" missed --
    # real, confirmed eligibility-engine field value (application_data.
    # Citizenship, confirmed "US Citizen" on 4 local fixtures via
    # tools/shared/xml_parser.py's _CITIZENSHIP_MAP, which also confirms
    # the real MISMO-sourced friendly string is "Permanent Resident" for
    # PermanentResidentAlien). Guideline-grounded (data/guidelines.md's
    # "PERMANENT RESIDENT ALIENS" section). "non-permanent resident"
    # contains "permanent resident" as a substring, so it must be excluded
    # explicitly, same pattern as is_foreign_national/non-foreign above.
    is_permanent_resident = (
        "permanent resident" in citizenship_raw
        and "non-permanent resident" not in citizenship_raw
    )

    # LLC/entity-vesting flag — drives canonical_doc_specs.json's
    # "entity_type=LLC" conditions on the "operating or partnership
    # agreement" entry (Operating Agreement must list owners/ownership %,
    # identify managing members, be signed, etc.). Previously unresolvable
    # (no "entity_type" case existed in _resolve_atomic at all), which
    # silently wiped that doc type's specifications to an empty list on
    # every single run regardless of whether the borrower was actually an
    # LLC — confirmed via a real production sample
    # (consistency_check/omalley_1_10x.json's O'Malley LLC loan had
    # "specifications": [] despite LLCOrLegalEntity=true). Sourced from
    # the eligibility engine's own application_data field (confirmed real
    # key/shape via that same sample: "LLCOrLegalEntity": true,
    # "llc_or_legal_entity": "Yes"). "Partnership" has no equivalent signal
    # available yet, so entity_type=Partnership stays unresolvable
    # (excluded) rather than guessed.
    llc_flag_raw = app.get("LLCOrLegalEntity")
    if llc_flag_raw is None:
        llc_flag_raw = app.get("llc_or_legal_entity")
    if isinstance(llc_flag_raw, bool):
        is_llc = llc_flag_raw
    else:
        is_llc = str(llc_flag_raw or "").strip().lower() in ("true", "yes", "1")

    # Ticket 4278: "Any Wholesale loan" gates title-company docs, the
    # closing protection letter, and the property tax certificate.
    # scenario_tools.py already resolves the loan XML/eligibility
    # "Channel" field onto scenario_summary["channel"] (confirmed via
    # tools/shared/xml_parser.py's CATEGORY_ID_TO_DOC_TYPE-style map and
    # data/canonical_doc_specs.json's own dormant "channel=Wholesale"/
    # "channel=retail_or_wholesale" conditions -- those conditions were
    # silently unresolvable before this flag existed, since
    # _resolve_atomic had no "channel" case at all; see the new case
    # added there alongside this flag) -- just never had a derive_flags
    # entry to actually surface it.
    channel_raw = str(ss.get("channel") or "").strip().lower()
    is_wholesale = "wholesale" in channel_raw
    is_retail = channel_raw == "retail"
    is_correspondent = "correspondent" in channel_raw

    # Round-4 UAT (30 Nov 2026) dig-more items 5 and 9. property_state is
    # already a real, confirmed field (tools/shared/xml_parser.py's
    # "property_state" -> scenario_tools.py's summary["property"]["state"]
    # -- confirmed real values across all local fixtures: CA, TN, NJ, NY,
    # VA, IL). is_new_construction is new this round -- see
    # xml_parser.py's xml_to_loan_profile for what's confirmed/unconfirmed
    # about it (field names/values are real; no local fixture is actually
    # new construction, so the heuristic itself is unverified against a
    # true positive).
    prop = ss.get("property") or {}
    property_state = str(prop.get("state") or "").strip().upper() or None
    is_new_construction = bool(prop.get("is_new_construction") is True)

    # "any" (not "all") variant of the full_doc bucket check — needed so W2/
    # Paystub/VOE guideline canonicalization still applies on a mixed-income
    # multi-borrower loan (e.g. one wage-earning co-borrower + one
    # bank-statement-qualified co-borrower), where income_doc_type falls
    # back to "unknown" because not EVERY entry is full_doc.
    has_full_doc_income = any(
        ("full doc" in lbl or "full documentation" in lbl or "wage" in lbl or "w2" in lbl)
        for lbl in income_labels
    )

    income_doc_subtype = None
    if income_doc_type == "p_and_l":
        combo = any(
            ("w/ bank statement" in lbl or "with bank statement" in lbl or "bank statement" in lbl)
            for lbl in income_labels
        )
        income_doc_subtype = "p_and_l_bank_stmt_combo" if combo else "p_and_l_standalone"

    return {
        "is_noo": is_noo,
        "is_owner_occupied": not is_noo,
        "is_purchase": "purchase" in purpose,
        "is_refinance": "refi" in purpose,
        "is_dscr": is_dscr,
        "is_condo": "condo" in prop_type,
        "is_multi_unit": is_multi_unit,
        "is_5_8_unit": is_5_8_unit,
        "is_bank_statement": is_bank_statement,
        "has_any_income_data": has_any_income_data,
        "has_bank_statement_income": has_bank_statement_income,
        "income_doc_type": income_doc_type,
        "income_doc_subtype": income_doc_subtype,
        "has_full_doc_income": has_full_doc_income,
        "is_self_employed_borrower": is_self_employed_borrower,
        "is_itin": is_itin,
        "is_foreign_national": is_foreign_national,
        "is_permanent_resident": is_permanent_resident,
        "is_llc": is_llc,
        "has_reo": total_props > 0,
        "has_large_deposits": bool(assets.get("has_large_deposit_flags")),
        "has_gift": bool(assets.get("has_gift_indicators")),
        "current_residence_basis": _current_residence_basis(ss),
        "has_loan_application": _has_loan_application(ss),
        "has_asset_statement": _has_asset_statement(ss),
        "flood_insurance_required": flood_insurance_required,
        "is_wholesale": is_wholesale,
        "is_retail": is_retail,
        "is_correspondent": is_correspondent,
        "property_state": property_state,
        "is_new_construction": is_new_construction,
        # Ticket 4278: "W-2 or 1099 tax transcripts: when wage income is
        # used to qualify" / "DSCR loan, no wage income -> no tax
        # transcripts". Reuses the same income_doc_type bucket the rest of
        # this function already resolves -- full_doc and 1099 are the two
        # documentation types that mean a borrower's income is backstopped
        # by an actual W-2/1099, as opposed to DSCR (no income used at
        # all), bank-statement, P&L, or asset-utilization qualification.
        "has_wage_or_1099_income": income_doc_type in ("full_doc", "1099"),
        # Ticket 4277 (EMD Check "either-or"): True once a document that
        # would stand in as EMD-clearing evidence (bank statement /
        # transaction-history-style activity, or the EMD Check doc itself)
        # is on file -- see _has_emd_evidence's docstring.
        "has_emd_evidence": _has_emd_evidence(ss),
        # Ticket 4278: "Appraisal transfer letter and AIR certification:
        # when the appraisal was ordered for a different lender." Best-
        # effort: compares the submitted Appraisal Report's own extracted
        # lender name (when present) against this loan's own lender name
        # (scenario_summary["lender"]/eligibility "ClientName", when
        # present). Both sides frequently absent in local fixtures, so
        # this defaults to False (don't over-ask) rather than None/unknown
        # -- see _appraisal_ordered_for_different_lender's docstring.
        "appraisal_different_lender": _appraisal_ordered_for_different_lender(ss),
        # Ticket 4274: "On a purchase, no Current Lease Agreement / Rental
        # Income Calculations Worksheet when rent comes from the appraisal
        # rent schedule." Guideline basis: data/canonical_doc_specs.json's
        # "Single Family Comparable Rent Schedule (FNMA Form 1007) must be
        # included for all 1-unit Investment Properties when rental income
        # is used to qualifying" / conditions_masterlist.json's "provide
        # Form 1007 Comparative Rent Schedule (if income is being used)" --
        # the 1007/1025 rent schedule is an accepted ALTERNATIVE to a lease,
        # not an additional requirement on top of it, exactly like PC-03's
        # VOD-vs-bank-statement pattern. See
        # _has_appraisal_rent_schedule's docstring for the detection.
        "has_appraisal_rent_schedule": _has_appraisal_rent_schedule(ss),
        # See _has_lease_evidence's module comment -- the reverse-direction
        # counterpart to has_appraisal_rent_schedule above (drops FNMA Form
        # 1007 when a real lease is already on file, same alternative-
        # evidence relationship in the other direction).
        "has_lease_evidence": _has_lease_evidence(ss),
        # Ticket 4274: "no VOR when mortgage statements or a rent-free
        # letter are in file" -- Verification of Rent is an accepted
        # ALTERNATIVE to either piece of evidence already being on file,
        # not an additional requirement on top of them (same PC-03
        # reasoning as has_asset_statement/VOD above). Guideline basis:
        # data/canonical_doc_specs.json "Borrowers living rent-free must
        # provide a rent-free letter from the property owner instead of a
        # VOR"; data/doctype_masterlist.json has "Mortgage Statement" as
        # its own real document type distinct from Verification of
        # Mortgage.
        "has_mortgage_statement_evidence": _has_mortgage_statement_evidence(ss),
        "has_rent_free_letter": _has_rent_free_letter(ss),
        # Ticket 4274: see _has_title_invoice_evidence's docstring (defined
        # near _TITLE_INVOICE_EVIDENCE_TOKENS, below mandatory_docs()/
        # conditional_docs() since it's a negative-gate helper).
        "has_title_invoice_evidence": _has_title_invoice_evidence(ss),
    }


# Tokens identifying the borrower's loan application (URLA/1003) among
# submitted documents. Kept intentionally narrower than merger_tools.py's
# full _DOCTYPE_ALIASES table (which also handles addendum-vs-primary
# precedence, multi-borrower-1003 merging, etc.) -- this only needs a
# presence check, and importing from merger_tools here would create a
# circular import (merger_tools already imports doc_rules at call time).
_LOAN_APPLICATION_TOKENS = ("1003", "urla", "loan application", "loan_application")


def _has_loan_application(ss: dict) -> bool:
    """True when the borrower's loan application (URLA/1003) was itself
    submitted as a document in this manifest.

    Gates specs that can only be checked against data that lives on the
    loan application itself -- e.g. the Credit Report's "verification of
    all credit references provided on the loan application" spec cross-
    checks the report's tradeline lender names against the liabilities the
    borrower declared on their 1003. Without the 1003 in the file at all,
    there is no reference list to check against, so leaving that spec
    "unsatisfied"/open is misleading -- it reads as a real documentation
    gap when it's actually "not checkable, the loan application wasn't
    submitted." Observed live on Mark Kashana's file: no 1003/URLA/loan
    application document anywhere in the manifest, yet this spec still
    showed up as a permanently-open Credit Report requirement.
    """
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if any(tok in name or tok in dtype for tok in _LOAN_APPLICATION_TOKENS):
            return True
    return False


# Tokens identifying an asset/bank/retirement account statement among
# submitted documents — used to gate "Verification of Deposit" off as an
# over-ask once a real statement already documents the same funds (see
# PC-03's "accepted alternative" finding: VOD and bank/401K statements are
# alternatives for showing liquid assets, not two separate requirements).
_ASSET_STATEMENT_TOKENS = (
    "bank statement", "bank_statement", "401k", "401(k)", "retirement",
    "investment account statement", "brokerage statement", "other asset",
    "asset statement",
)


def _has_asset_statement(ss: dict) -> bool:
    """True when a bank/retirement/brokerage account statement was itself
    submitted as a document in this manifest -- see _ASSET_STATEMENT_TOKENS
    module comment for why this gates Verification of Deposit."""
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if any(tok in name or tok in dtype for tok in _ASSET_STATEMENT_TOKENS):
            return True
    return False


# Tokens identifying a submitted Flood Hazard Determination document among
# submitted docs (ticket 4277 / PC-06 follow-up).
_FLOOD_DOC_TOKENS = ("flood", "flood hazard determination", "flood certification",
                      "flood determination")

# Candidate extracted-field keys an indexer might use to carry a flood
# cert's own "is this property in a flood zone" verdict -- checked in
# order, first non-None value wins. Kept broad (several plausible real-
# world key names) since no local fixture happens to include a Flood
# Hazard Determination document to confirm the exact key against.
_FLOOD_ZONE_BOOL_KEYS = (
    "specialFloodHazardArea", "isInFloodZone", "inFloodZone",
    "floodInsuranceRequired", "flood_insurance_required",
)
_FLOOD_ZONE_STRING_KEY = "floodZone"
# FEMA zone letters that themselves denote a Special Flood Hazard Area --
# zones starting with A or V require flood insurance; "X"/"B"/"C"/"D" do
# not (see data/canonical_doc_specs.json's own
# "flood_zone=A or flood_zone=V" condition).
_SFHA_ZONE_PREFIXES = ("a", "v")


def _flood_required_from_submitted_doc(ss: dict) -> bool | None:
    """Return True/False when a submitted Flood Hazard Determination
    document's own extracted data says whether the property is in a
    flood zone, or None when no such document (or no usable field) is
    present. See derive_flags' flood_insurance_required override comment
    for why this exists -- the loan XML routinely has no flood
    determination at all, but the flood cert document itself does."""
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if not any(tok in name or tok in dtype for tok in _FLOOD_DOC_TOKENS):
            continue
        fields = sdoc.get("extracted_fields") or {}
        for key in _FLOOD_ZONE_BOOL_KEYS:
            val = fields.get(key)
            if isinstance(val, bool):
                return val
        zone = fields.get(_FLOOD_ZONE_STRING_KEY)
        if isinstance(zone, str) and zone.strip():
            return zone.strip().lower().startswith(_SFHA_ZONE_PREFIXES)
    return None


def _has_emd_evidence(ss: dict) -> bool:
    """True when a document matching EMD Check's own alias set (see
    tools/merger_tools.py's _DOCTYPE_ALIASES "emd check" entry --
    "transaction history", "emd", "earnest money...") is on file. Ticket
    4277's EMD Check "either-or": once this is True, the "check has not
    yet cleared" branch of the requirement should drop out (the funds
    evidence on file is affirmative proof of clearing, not a pending
    check), leaving only the "cleared" branch open for real grading.
    Mirrors _has_asset_statement's pattern; kept here rather than
    importing from merger_tools.py to avoid the same circular-import
    issue _has_loan_application's docstring already explains."""
    tokens = ("emd", "earnest money", "transaction history")
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if any(tok in name or tok in dtype for tok in tokens):
            return True
    return False


# Field keys and free-text tokens that signal a submitted Appraisal Report
# actually carries a comparable rent schedule (FNMA Form 1007/1025) -- see
# derive_flags' has_appraisal_rent_schedule comment for the guideline basis.
# Best-effort: no local fixture carries real appraisal extraction data with
# these fields populated, so this defaults to False (don't over-suppress
# the lease/rental-worksheet docs) whenever none of these are found, same
# "absence of evidence isn't evidence of absence -- but it's not evidence
# FOR suppression either" principle as _appraisal_ordered_for_different_lender.
_RENT_SCHEDULE_FIELD_KEYS = (
    "rentSchedule", "rent_schedule", "marketRent", "market_rent",
    "estimatedMonthlyMarketRent", "monthlyMarketRent", "grossMonthlyRent",
    "estimatedFairMarketRent", "fairMarketRent", "form1007", "form_1007",
    "comparableRentSchedule",
)
_RENT_SCHEDULE_TEXT_TOKENS = (
    "form 1007", "form 1025", "1007/1025", "comparable rent schedule",
    "rent schedule",
)


def _has_appraisal_rent_schedule(ss: dict) -> bool:
    """True when a submitted Appraisal Report's own extracted fields show
    a populated comparable rent schedule (Form 1007/1025) -- see the
    module constants above and derive_flags' has_appraisal_rent_schedule
    comment for the guideline basis (ticket 4274)."""
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if "appraisal" not in name and "appraisal" not in dtype:
            continue
        fields = sdoc.get("extracted_fields") or {}
        if not isinstance(fields, dict):
            continue
        for key in _RENT_SCHEDULE_FIELD_KEYS:
            val = fields.get(key)
            if val not in (None, "", [], {}):
                return True
        for val in fields.values():
            if isinstance(val, str) and any(
                tok in val.lower() for tok in _RENT_SCHEDULE_TEXT_TOKENS
            ):
                return True
    return False


# Verification of Rent's two accepted alternatives (ticket 4274) -- see
# derive_flags' has_mortgage_statement_evidence/has_rent_free_letter
# comment for the guideline basis.
_MORTGAGE_STATEMENT_EVIDENCE_TOKENS = (
    "mortgage statement", "mortgage payment history",
)
_RENT_FREE_LETTER_TOKENS = (
    "rent free letter", "rent-free letter", "letter of rent free",
    "letter of rent-free",
)


def _has_mortgage_statement_evidence(ss: dict) -> bool:
    """True when a Mortgage Statement (or equivalent mortgage-payment-
    history document) was itself submitted -- see
    _MORTGAGE_STATEMENT_EVIDENCE_TOKENS and derive_flags' comment."""
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if any(tok in name or tok in dtype for tok in _MORTGAGE_STATEMENT_EVIDENCE_TOKENS):
            return True
    return False


def _has_rent_free_letter(ss: dict) -> bool:
    """True when a rent-free letter was itself submitted -- see
    _RENT_FREE_LETTER_TOKENS and derive_flags' comment."""
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if any(tok in name or tok in dtype for tok in _RENT_FREE_LETTER_TOKENS):
            return True
    return False


# Dashboard over-ask audit (17 Dec 2026, QA batch, loan 92300220661): a
# real, submitted Current Lease Agreement already satisfied that request,
# yet "FNMA Form 1007" still floored as its own open ask on the same
# purchase loan. _RENT_SCHEDULE_SUPPRESSED (below) only drops the LEASE
# side when the appraisal has its own rent schedule -- there was no
# equivalent rule dropping the 1007 side when a real lease is already on
# file. Per the same guideline basis already cited for
# _RENT_SCHEDULE_SUPPRESSED (current lease OR 1007 are accepted
# alternatives for establishing the subject property's rental income, not
# a cumulative requirement), this closes the gap in the other direction.
_LEASE_EVIDENCE_TOKENS = ("lease agreement", "rental agreement", "current lease")


def _has_lease_evidence(ss: dict) -> bool:
    """True when a real Current Lease Agreement / Rental Agreement was
    itself submitted -- see _LEASE_EVIDENCE_TOKENS and this module's
    _RENT_SCHEDULE_SUPPRESSED comment for the alternative-evidence
    reasoning."""
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if any(tok in name or tok in dtype for tok in _LEASE_EVIDENCE_TOKENS):
            return True
    return False


# Round-4 UAT (30 Nov 2026): "Housing history (rent-free letter, VOR, rent
# receipt, mortgage history)" was missed on loans 1 and 4 -- guideline-
# grounded (data/guidelines.md's "HOUSING HISTORY" section: "All programs
# require verification of the borrower's housing history"), this is a
# UNIVERSAL requirement, not something gated on investment/NOO occupancy
# the way the existing is_noo-only Verification of Rent block is. Confirmed
# against real loan XML data (BorrowerResidencyBasisType is present on all
# 4 local fixtures with residence data: "Own"/"Rent"/"LivingRentFree") --
# not a guess at field names, an actual confirmed MISMO enum.
def _current_residence_basis(ss: dict) -> str | None:
    """Lowercased BorrowerResidencyBasisType ("own"/"rent"/"livingrentfree")
    of the CURRENT residence (BorrowerResidencyType == "Current"), or None
    when no residence data is present at all. See module comment above and
    tools/shared/xml_parser.py's _extract_residences()."""
    for res in ss.get("residences") or []:
        if not isinstance(res, dict):
            continue
        if str(res.get("type") or "").strip().lower() == "current":
            basis = res.get("basis")
            return str(basis).strip().lower() if basis else None
    return None


def _appraisal_ordered_for_different_lender(ss: dict) -> bool:
    """Best-effort check for ticket 4278's "appraisal was ordered for a
    different lender" trigger (Appraisal Transfer Letter + AIR
    Certification). Compares the submitted Appraisal Report's own
    extracted lender/client name against this loan's own lender name.
    Defaults to False (don't add the two extra documents) whenever either
    side of the comparison is missing -- no local fixture carries both
    values populated to confirm the real field names against, so erring
    toward under-asking here is safer than guessing an over-ask."""
    own_lender = str(
        ss.get("lender") or ss.get("client_name")
        or (ss.get("_eligibility_data") or {}).get("client_name") or ""
    ).strip().lower()
    if not own_lender:
        return False
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if "appraisal" not in name and "appraisal" not in dtype:
            continue
        fields = sdoc.get("extracted_fields") or {}
        doc_lender = str(
            fields.get("lenderName") or fields.get("lender") or fields.get("clientName") or ""
        ).strip().lower()
        if doc_lender and doc_lender not in own_lender and own_lender not in doc_lender:
            return True
    return False


def _income_labels(ss: dict) -> list[str]:
    """Return lowercased income-doc labels, one per resolved income entry
    (falling back to the single income_doc_label when entries are absent)."""
    elig = ss.get("_eligibility_data") or {}
    app = elig.get("application_data") or {}
    entries = app.get("_all_resolved_income_entries") or []
    if entries:
        return [str(e.get("resolved_doc") or "").lower() for e in entries]
    label = str((ss.get("income_profile") or {}).get("income_doc_label") or "").lower()
    return [label] if label else []


# ---------------------------------------------------------------------------
# Income-document derivation (from eligibility resolved income entries)
# ---------------------------------------------------------------------------

def _income_docs_for_entry(resolved_doc: str, borrower_type: str) -> list[dict]:
    """Map one resolved income entry to the document(s) it requires."""
    rd = str(resolved_doc or "").lower()
    bt = str(borrower_type or "").lower()
    is_self_employed = "self" in bt

    docs: list[dict] = []

    # DSCR is handled by the DSCR conditional block, not income docs.
    if "dscr" in rd:
        return docs

    if "bank statement" in rd or "bank stmt" in rd:
        docs.append(_doc(
            "Bank Statement", "Income", "P1", "HARD-STOP",
            ["12 or 24 months of consecutive bank statements", "All pages included",
             "Account holder name matches borrower"],
            ["Bank statement income qualification requires the underlying statements"],
        ))
        docs.append(_doc(
            "Non QM Bank Statement Analysis Worksheet", "Income", "P1", "HARD-STOP",
            ["Income calculation methodology documented", "Deposit totals and adjustments",
             "Expense factor applied"],
            ["Bank statement programs require a documented income calculation worksheet"],
        ))
        return docs

    if "p&l" in rd or "pnl" in rd or "profit" in rd:
        docs.append(_doc(
            "Profit and Loss", "Income", "P1", "HARD-STOP",
            ["Covers the required 12 or 24 month period", "Signed by borrower or CPA",
             "Shows gross revenue, expenses, and net income"],
            ["P&L income qualification requires a profit and loss statement"],
        ))
        if "cpa" in rd:
            docs.append(_doc(
                "CPA Prepared P&L Letter", "Income", "P2", "SOFT-STOP",
                ["Prepared and signed by a licensed CPA", "References the subject business",
                 "Confirms the P&L period"],
                ["CPA-prepared P&L programs require CPA attestation"],
            ))
        return docs

    if "1099" in rd:
        docs.append(_doc(
            "1099", "Income", "P1", "HARD-STOP",
            ["Most recent 1 or 2 years of 1099 forms", "Matches income source on application"],
            ["1099 income qualification requires the 1099 forms"],
        ))
        return docs

    if "asset" in rd:
        docs.append(_doc(
            "Asset Depletion Worksheet", "Income", "P1", "HARD-STOP",
            ["Qualifying asset balances documented", "Depletion calculation methodology"],
            ["Asset-based qualification requires an asset depletion calculation"],
        ))
        return docs

    # Full documentation
    if "full doc" in rd or "full documentation" in rd:
        if is_self_employed:
            docs.append(_doc(
                "Form 1040", "Income", "P1", "HARD-STOP",
                # This is the deterministic FLOOR/backstop for Form 1040 —
                # it only fires when the LLM income-requirements step
                # (STEP_02) didn't already produce its own Form 1040 entry
                # (see apply_deterministic_rules' existing-key dedup), so
                # it's the only thing guaranteeing this borrower's Form
                # 1040 requirement even shows up at all. Wording below is
                # matched 1:1 to the richer LLM-authored version (module 02)
                # seen in production, rather than a distinct shorthand, so
                # the floor and the LLM path never present differently
                # worded/differently-scoped requirements for the same
                # document depending purely on which one happened to fire.
                ["Must include complete personal tax returns for the most recent 2 tax years",
                 "Must include all schedules and attachments (Schedule E, Schedule K-1, etc.)",
                 "Must show borrower name and SSN matching loan application",
                 "Must be signed and dated or include electronic filing confirmation",
                 # Self-employed borrowers are frequently S-corp/partnership
                 # shareholders (25%+ ownership already qualifies as
                 # self-employed per NQMF guidelines), whose K-1 is a
                 # SEPARATE physical document from the 1040 itself. Kept as
                 # its own explicit spec (not folded into the "all schedules"
                 # line above) so it can't be silently dropped, and so it
                 # gives cross_check_satisfaction's K-1-companion-document
                 # lookup (merger_tools._find_k1_companion_fields) a "k-1"
                 # keyword to trigger on and verify against any K-1 actually
                 # submitted in the file.
                 "Must include Schedule K-1 showing S-Corporation distributions and ownership percentage"],
                ["Full documentation self-employed borrowers require personal tax returns"],
            ))
            docs.append(_doc(
                "Profit and Loss", "Income", "P2", "SOFT-STOP",
                ["Year-to-date profit and loss statement", "Signed by borrower or CPA"],
                ["Self-employed income requires a current P&L"],
            ))
        else:
            docs.append(_doc(
                "W2", "Income", "P1", "HARD-STOP",
                ["Most recent 2 years W-2 forms", "Matches employer on application"],
                ["Full documentation wage earners require W-2 forms"],
            ))
            docs.append(_doc(
                "Paystub", "Income", "P1", "HARD-STOP",
                ["Most recent 30 days of paystubs", "Shows YTD earnings",
                 "Employer and employee name"],
                ["Full documentation wage earners require recent paystubs"],
            ))
            docs.append(_doc(
                "Verification of Employment", "Income", "P2", "SOFT-STOP",
                ["Employer name and contact", "Position and start date", "Current employment status"],
                ["Employment verification required for wage earners"],
            ))
    return docs


def derive_income_docs(ss: dict) -> list[dict]:
    """Derive required income documents from the eligibility resolved entries.

    Falls back to income_profile.income_doc_label when the resolved-entries
    list is unavailable.
    """
    elig = ss.get("_eligibility_data") or {}
    app = elig.get("application_data") or {}
    entries = app.get("_all_resolved_income_entries") or []

    docs: list[dict] = []
    seen: set[str] = set()

    def _add(doc_list: list[dict]) -> None:
        for d in doc_list:
            key = d["document_type"].strip().lower()
            if key not in seen:
                seen.add(key)
                docs.append(d)

    if entries:
        for e in entries:
            _add(_income_docs_for_entry(
                e.get("resolved_doc", ""), e.get("borrower_type", ""),
            ))
    else:
        # Fallback: single income_doc_label
        label = ss.get("income_profile", {}).get("income_doc_label", "")
        bt = ss.get("borrower_type", "")
        _add(_income_docs_for_entry(label, bt))

    return docs


# ---------------------------------------------------------------------------
# Eligibility-engine required document categories
# ---------------------------------------------------------------------------
#
# The eligibility engine (parse_eligibility_output, tools/scenario_tools.py)
# evaluates the loan against each program's rule set and surfaces a
# "Minimum Required Documents" / "Income Documentation" requirement check
# per program, whose `expected` keys are the document CATEGORIES that
# program mandates (e.g. "Business License", "Ownership Interest
# Certification", "Title Invoice") — stored on
# scenario_summary._eligibility_data.required_doc_categories. Today this is
# surfaced ONLY as informational text in a ToolMessage; nothing guarantees
# these categories actually turn into document_requests — it's entirely up
# to the per-module LLM steps (01-07) to happen to generate a matching
# document this run. Since the eligibility engine treats these as
# pass/fail program-qualification checks, silently dropping one is a real
# underwriting-completeness risk, not just cosmetic wording drift.
#
# _ELIGIBILITY_CATEGORY_DOC_MAP maps each known category name to the
# document template it corresponds to. Categories that already have a
# dedicated deterministic source (Credit Report/URLA via mandatory_docs(),
# Bank Statement/Profit and Loss via derive_income_docs(), and — as of the
# submission-requirements-coverage audit below — Title Invoice/Borrower
# Authorization, now ALSO in mandatory_docs()) map to the SAME canonical
# document_type, so apply_deterministic_rules' existing-key dedup naturally
# no-ops instead of double-injecting. This map stays in place even for
# those two as a second, independent backstop: mandatory_docs() guarantees
# them unconditionally, this map additionally merges in the eligibility
# engine's own program-specific reasoning (via _merge_reasons in _inject)
# whenever the eligibility JSON actually flags the category. Categories
# with no OTHER deterministic source (Business License, Ownership Interest
# Certification, ITIN, LoanNex/Prequal) get a new floor doc here so they
# can no longer be silently omitted by LLM run-to-run variance.
# ---------------------------------------------------------------------------

def _eligibility_category_doc_map() -> dict[str, dict]:
    return {
        "credit report": _doc(
            "Credit Report", "Credit", "P0", "HARD-STOP",
            ["Tri-merge credit report from all three bureaus",
             "Credit scores from each reporting bureau", "All borrowers included"],
            ["Credit report required for all loans to verify creditworthiness"],
        ),
        "urla 1003": _doc(
            "Loan Application (1003)", "Cross-Cutting", "P1", "HARD-STOP",
            ["Final signed and dated URLA (Form 1003) for all borrowers",
             "All sections complete and consistent with the loan terms and program"],
            ["Final signed loan application required for all loans"],
        ),
        # Alias variants observed in the wild for the same two categories —
        # mapped to the SAME canonical document_type as their base entry so
        # they dedup against mandatory_docs()'s floor instead of creating a
        # redundant second doc (confirmed via multi-loan audit: niccum's
        # eligibility engine used "Initial Loan Application (1003)" and
        # "LoanNex Product and Pricing Results or Completed Submission
        # Form" instead of the shorter names, producing exact-string-match
        # duplicates before this was added).
        "initial loan application (1003)": _doc(
            "Loan Application (1003)", "Cross-Cutting", "P1", "HARD-STOP",
            ["Final signed and dated URLA (Form 1003) for all borrowers",
             "All sections complete and consistent with the loan terms and program"],
            ["Final signed loan application required for all loans"],
        ),
        "borrower authorization (when nqmf is pulling credit)": _doc(
            "Borrowers Authorization", "Cross-Cutting", "P1", "HARD-STOP",
            ["Signed authorization for the lender to verify credit, employment, "
             "income, and asset information", "Signed and dated by all borrowers"],
            ["Program eligibility requires a general borrower authorization on file"],
        ),
        # Explicit entry so the display name matches the eligibility engine's
        # own normalized acronym ("ITIN") instead of falling through to the
        # generic `.title()` fallback, which mangles it to "Itin".
        "itin": _doc(
            "ITIN", "Cross-Cutting", "P1", "HARD-STOP",
            ["ITIN Card or Letter from the IRS (ITIN Approval Letter / CP-565)",
             "ITIN must be assigned to the borrower prior to application"],
            ["Program eligibility engine flagged ITIN documentation as a minimum "
             "required document category for this borrower/program"],
        ),
        "loannex product and pricing results or completed submission form": _doc(
            "Prequal Response Form", "Cross-Cutting", "P1", "HARD-STOP",
            ["LoanNex product and pricing results matching the loan program, rate, and price "
             "reflected in the loan file — or, if LoanNex results are unavailable, the "
             "completed Submission Form (Program, Loan Purpose, Loan Amount, Appraised Value, "
             "Purchase Price, Occupancy, Property Type, Product Type, Term, Interest Rate, "
             "Interest Only, 2/1 Buydown, and Prepayment Penalty selections), or a signed Rate "
             "Lock Confirmation / Interest Rate Lock In Agreement confirming the locked rate "
             "and terms"],
            ["Required for all transactions per NQMF submission requirements — confirms the "
             "priced product/rate/terms match the loan file"],
        ),
        "bank statement": _doc(
            "Bank Statement", "Income", "P1", "HARD-STOP",
            ["12 or 24 months of consecutive bank statements", "All pages included",
             "Account holder name matches borrower"],
            ["Program eligibility requires bank-statement income documentation"],
        ),
        "profit and loss": _doc(
            "Profit and Loss", "Income", "P1", "HARD-STOP",
            ["Covers the required 12 or 24 month period", "Signed by borrower or CPA",
             "Shows gross revenue, expenses, and net income"],
            ["Program eligibility requires a profit and loss statement"],
        ),
        "borrower authorization": _doc(
            "Borrowers Authorization", "Cross-Cutting", "P1", "HARD-STOP",
            ["Signed authorization for the lender to verify credit, employment, "
             "income, and asset information", "Signed and dated by all borrowers"],
            ["Program eligibility requires a general borrower authorization on file"],
        ),
        # Distinct from "borrower authorization" above — this is evidence
        # that whoever is signing the loan/closing docs is actually
        # authorized to bind the entity (LLC/partnership), not a credit-
        # pull authorization. Per data/guidelines.md ("If all members are
        # not borrowers, evidence the borrower has authority to sign on
        # behalf of the entity... can be validated through the Operating
        # Agreement or Certificate of Authorization. If not available, a
        # Borrowing Certificate is required"), so Operating Agreement,
        # Certificate of Authorization, or a Borrowing Certificate can all
        # satisfy it — added as satisfaction aliases in
        # tools/merger_tools.py's _DOCTYPE_ALIASES rather than folded away
        # like "llc member list" was, since this one has its own real
        # canonical_doc_specs.json content and isn't purely redundant with
        # the Operating Agreement. Was previously falling through to the
        # generic eligibility placeholder (P2/SOFT-STOP, generic wording)
        # despite the eligibility engine flagging it as a key in the
        # "Minimum Required Documents" expected dict on every LLC loan —
        # given an explicit HARD-STOP entry here instead.
        "borrower authorization to sign": _doc(
            "Borrower Authorization to Sign", "Cross-Cutting", "P1", "HARD-STOP",
            ["Must identify the individual being authorized to sign loan "
             "and/or closing documents",
             "Must identify the borrower or entity on whose behalf the "
             "individual is authorized to sign",
             "Must be signed and dated by the borrower (or an authorized "
             "officer/manager of the entity) granting the authorization",
             "Must specify the scope of documents/transactions the "
             "authorization covers"],
            ["Program eligibility engine flagged evidence of authority to "
             "sign on behalf of the entity as required for this LLC/entity-"
             "owned loan"],
        ),
        "business license": _doc(
            "Business License", "Income", "P1", "HARD-STOP",
            ["Current, unexpired business license (or equivalent registration) "
             "for the borrower's self-employed business",
             "Business name matches the business name on the loan application"],
            ["Program eligibility requires proof of active business licensure "
             "for self-employed borrowers"],
        ),
        # Surfaced via _extract_required_doc_categories's "HasXxx" single-
        # field detection (tools/scenario_tools.py) — the eligibility
        # engine flags this as "HasCPALetter" (a boolean, not a
        # "Minimum Required Documents" dict key) for Foreign National Full
        # Doc Self-Employed borrowers. Per data/guidelines.md: "CPA Letter
        # with most recent 2 years income & YTD Earnings" (Foreign National
        # – Full Doc Self Employed) and data/submission_documents.md's
        # Foreign National row. Added so this gets real guideline-sourced
        # specs instead of the generic eligibility-category placeholder.
        "cpa letter": _doc(
            "CPA Letter", "Income", "P1", "HARD-STOP",
            ["Letter from the borrower's licensed CPA, on CPA letterhead, "
             "signed and dated",
             "States the borrower's self-employment income for the most "
             "recent 2 years and year-to-date earnings"],
            ["Foreign National Full Doc Self-Employed borrowers must document "
             "self-employment income via a CPA letter per NQMF guidelines"],
        ),
        "ownership interest certification": _doc(
            "Ownership Interest Certification", "Income", "P1", "HARD-STOP",
            ["Certifies borrower's percentage of ownership interest in the business",
             "Signed and dated by the borrower",
             "Ownership percentage consistent with tax returns/K-1"],
            ["Program eligibility requires certification of the borrower's "
             "ownership percentage in the qualifying business"],
        ),
        "title invoice": _doc(
            "Title Fee Sheet", "Title", "P2", "SOFT-STOP",
            ["Itemized title/closing fees from the title company",
             "Matches fees disclosed on the Closing Disclosure/Loan Estimate"],
            ["Program eligibility requires the title company's itemized invoice"],
        ),
        # The eligibility engine flags "LLC Member List" as its own
        # category (confirmed via real omalley eligibility.json: a key in
        # the "Minimum Required Documents" expected-dict), but per request
        # its content — members/ownership %, managing member ID — is
        # already covered by the Operating Agreement and kept there
        # instead of as a second, redundant document (see
        # data/canonical_doc_specs.json's "operating or partnership
        # agreement" entry, and tools/merger_tools.py's
        # _DOCTYPE_ALIASES "operating or partnership agreement" entry for
        # the satisfaction-matching side). Mapped directly to that
        # document_type here (rather than left to fall through to the
        # generic placeholder + alias-based merge-time dedup) so this
        # collapses correctly even on the very first injection, before any
        # other module has drafted an Operating Agreement request yet.
        "llc member list": _doc(
            "Operating Or Partnership Agreement", "Income", "P1", "HARD-STOP",
            ["Operating Agreement must contain a list of owners along with "
             "titles and their respective ownership percentages"],
            ["Program eligibility engine flagged LLC member/ownership "
             "documentation as required for this LLC-owned loan — satisfied "
             "by the Operating Agreement rather than a separate document"],
        ),
    }


# ---------------------------------------------------------------------------
# Layer 1b: Submission Requirements checklist floor (required_documents_json)
# ---------------------------------------------------------------------------
#
# Maps the Submission Requirements checklist's own `category` field onto
# this pipeline's canonical document_type display names. NOTE: this is a
# SEPARATE vocabulary from Tasktile's manifest category_id/
# CATEGORY_ID_TO_DOC_TYPE (tools/shared/manifest_parser.py) — confirmed by
# cross-checking the one real payload seen so far (Sahay Vibhor
# Binayprasad, thread b152c710-7746-4b3b-bc57-1ae6977ca5c9): category_ids
# 349/117/502/237 do coincidentally match our Tasktile map, but 14/17/
# 2211/2174/2173/2064 do not appear in it at all, nor in any real
# submitted-document sample in this repo — so `category_ids` is NOT used
# as the primary join key here, only `category` (this checklist's own
# string enum). Unmapped categories still get a humanized fallback rather
# than being silently dropped (e.g. the newly-added "borrower_authorization
# _to_sign" / "llc_member_list" categories the frontend mentioned).
_REQUIRED_DOCS_CATEGORY_MAP: dict[str, str] = {
    "urla_1003": "Loan Application (1003)",
    "credit_report": "Credit Report",
    "bank_statement": "Bank Statement",
    "borrowers_authorization": "Borrowers Authorization",
    "title_invoice": "Title Fee Sheet",
    "title_fee_sheet": "Title Fee Sheet",
    "non_qm_bank_statement_analysis_worksheet": "Non QM Bank Statement Analysis Worksheet",
    "business_license": "Business License",
    "profit_and_loss": "Profit and Loss",
    "ownership_interest_certification": "Ownership Interest Certification",
}


def _humanize_required_doc_category(category: str, label: str) -> str:
    """Fallback display name for a checklist category this table hasn't
    been taught yet, so nothing from the authoritative checklist silently
    vanishes just because its category string is unrecognized."""
    base = category or label
    return str(base).replace("_", " ").strip().title()


def required_documents_floor(ss: dict) -> list[dict]:
    """Return floor documents for every item on the loan's Submission
    Requirements checklist (required_documents_json — the same
    `minimum_required_documents` item the Submission Requirements tab
    renders). Every checklist item is guaranteed to be represented as a
    document request (via the bypass_negative_gates injection path), on
    top of — not instead of — whatever STEP_01-07's own guideline
    reasoning already produced.

    The checklist's own `status` ("completed"/"pending") is carried into
    reasons_needed as a supplementary signal, but the final
    satisfied-vs-outstanding determination is still left to this
    pipeline's own manifest-grounded satisfaction check at STEP_08 rather
    than trusted blindly — our own evidence can be more current than the
    checklist snapshot, and this keeps a single source of truth for
    status instead of two potentially-conflicting ones."""
    data = ss.get("_required_documents_data") or {}
    items = data.get("documents") or []
    program_name = data.get("program_name") or "this loan's program"

    docs: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        if not label:
            continue
        category = str(item.get("category") or "").strip().lower()
        status = item.get("status")
        doc_type = _REQUIRED_DOCS_CATEGORY_MAP.get(category) or \
            _humanize_required_doc_category(category, label)

        if status == "completed":
            status_note = (
                f'Submission Requirements checklist already marks this item as '
                f'completed (checklist label: "{label}") — verify against the '
                f"manifest rather than assuming satisfied."
            )
        else:
            status_note = (
                f'Submission Requirements checklist marks this item as pending/'
                f'outstanding (checklist label: "{label}").'
            )

        floor_doc = _doc(
            doc_type, "Cross-Cutting", "P1", "HARD-STOP",
            [label],
            [f"Required by the loan's Submission Requirements checklist for "
             f"{program_name}.", status_note],
            category_ids=item.get("category_ids"),
        )
        # Marks this candidate as sourced from the loan's own itemized,
        # authoritative checklist (as opposed to a generic eligibility-
        # category or universal floor guess) -- see apply_deterministic_
        # rules()'s _inject() Title Fee Sheet carve-out, which exempts
        # candidates carrying this flag from the has_title_invoice_evidence
        # gate. Popped by _inject() before the final doc is kept, so it
        # never reaches the API response.
        floor_doc["_submission_checklist_authoritative"] = True
        docs.append(floor_doc)
    return docs


def eligibility_required_docs(ss: dict) -> list[dict]:
    """Return floor documents for every category the eligibility engine
    flagged as a minimum-required-document for the qualifying program.
    Unmapped/unknown category names still get a generic floor doc (rather
    than being silently dropped) so nothing from the authoritative
    eligibility list can vanish just because this table hasn't been taught
    that category name yet."""
    elig = ss.get("_eligibility_data") or {}
    categories = elig.get("required_doc_categories") or []
    doc_map = _eligibility_category_doc_map()
    docs: list[dict] = []
    seen: set[str] = set()
    for cat in categories:
        key = str(cat or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        template = doc_map.get(key)
        if template is None:
            # Unknown category — still guarantee SOMETHING gets requested
            # rather than silently dropping an eligibility-flagged
            # requirement just because this table hasn't been taught it yet.
            template = _doc(
                str(cat).strip().title(), "Cross-Cutting", "P2", "SOFT-STOP",
                [f"Provide documentation satisfying the \"{cat}\" requirement "
                 "flagged by the eligibility engine for this program"],
                ["Program eligibility engine flagged this as a minimum "
                 "required document category"],
            )
        docs.append(template)
    return docs


# ---------------------------------------------------------------------------
# Document builders
# ---------------------------------------------------------------------------

def _doc(
    document_type: str,
    category: str,
    priority: str,
    severity: str,
    specifications: list[str],
    reasons_needed: list[str],
    category_ids: list | None = None,
    guideline_reference: str = "",
) -> dict:
    out = {
        "document_type": document_type,
        "document_category": category,
        "priority": priority,
        "severity": severity,
        "specifications": list(specifications),
        "reasons_needed": list(reasons_needed),
    }
    if category_ids:
        # Carried through verbatim from the Submission Requirements
        # checklist's (required_documents_json) per-item `category_ids`
        # array, so the classifier's own category ids survive onto this
        # floor-injected document request. Merged at STEP_08
        # (generate_final_output) with any category ids derived from the
        # manifest documents that ended up satisfying this request.
        out["category_ids"] = [str(c) for c in category_ids if c is not None]
    if guideline_reference:
        # Explicit citation for floor-injected document types that aren't
        # covered by data/canonical_doc_specs.json (apply_guideline_
        # canonicalization() fills guideline_reference automatically for
        # the 35 covered types -- this is the manual equivalent for
        # mandatory_docs()/conditional_docs() entries whose grounding was
        # confirmed directly against data/conditions_masterlist.json (an
        # "MC-xxxx" id) or a specific data/guidelines.md section during
        # this round's "dig more" follow-up, rather than guessed. Only set
        # where a source was actually confirmed -- left "" (the
        # _CANONICAL_FIELDS default) for every other floor entry so an
        # absent citation never implies a false one.
        out["guideline_reference"] = guideline_reference
    return out


# ---------------------------------------------------------------------------
# Layer 1: Mandatory floor (all loans)
# ---------------------------------------------------------------------------

def mandatory_docs() -> list[dict]:
    return [
        _doc("Loan Application (1003)", "Cross-Cutting", "P1", "HARD-STOP",
             ["Final signed and dated URLA (Form 1003) for all borrowers",
              "All sections complete and consistent with the loan terms and program"],
             ["Final signed loan application required for all loans"]),
        _doc("Government-Issued Photo ID", "Cross-Cutting", "P1", "HARD-STOP",
             ["Valid, unexpired government-issued photo identification for all borrowers",
              "Name matches the loan application"],
             ["Identity verification required for all borrowers"]),
        _doc("IRS 4506-C Authorization", "Cross-Cutting", "P1", "HARD-STOP",
             ["Signed by all borrowers", "Correct tax years and SSN"],
             ["IRS tax transcript authorization required for income/identity verification"]),
        _doc("Credit Report", "Credit", "P0", "HARD-STOP",
             ["Tri-merge credit report from all three bureaus",
              "Credit scores from each reporting bureau", "All borrowers included"],
             ["Credit report required for all loans to verify creditworthiness"]),
        _doc("Bank Statement", "Assets", "P1", "HARD-STOP",
             ["Most recent 2 months", "All pages included",
              "Account holder name and ending balances"],
             ["Asset verification required for funds to close and reserves"]),
        # Verification of Deposit is an ALTERNATIVE to bank/retirement
        # account statements, not an additional requirement on top of them
        # — kept in the unconditional floor so it still fires when no asset
        # statements exist yet, but suppressed by apply_negative_gates
        # (via _VOD_DOCS/has_asset_statement below) once real statements
        # are in the file. Confirmed as a universal over-ask otherwise:
        # predicted on all 3 UAT test loans even though bank (and, on one
        # loan, 401K) statements were already present on every single one
        # (engine accuracy report, 17 Nov 2026, PC-03).
        _doc("Verification of Deposit", "Assets", "P2", "SOFT-STOP",
             ["Current and 2-month average balance", "Account holder name"],
             ["Verify sufficient liquid assets for down payment and reserves"]),
        _doc("Appraisal Report", "Property", "P1", "HARD-STOP",
             ["Completed appraisal form (URAR or applicable)", "Subject and comparable photos",
              "Market value opinion and condition assessment"],
             ["Property valuation required for all mortgage lending"]),
        _doc("Flood Hazard Determination", "Property", "P1", "HARD-STOP",
             ["FEMA flood zone determination", "Community and panel number",
              "Property address verification"],
             ["Flood zone determination required for all properties"]),
        _doc("Hazard Insurance", "Property", "P1", "HARD-STOP",
             ["Coverage amount meets or exceeds loan amount / guideline minimum",
              "Named insured matches borrower/entity", "Effective date covers closing"],
             ["Property insurance required to protect the collateral"]),
        _doc("UCDP SSR", "Property", "P2", "SOFT-STOP",
             ["Submission Summary Report from the UCDP portal", "Document ID and submission date"],
             ["Standard quality-control requirement accompanying the appraisal"]),
        _doc("Title Commitment", "Title", "P1", "HARD-STOP",
             ["Schedule A — ownership and property description",
              "Schedule B — exceptions and requirements", "All recorded liens and encumbrances"],
             ["Title examination required to ensure clear and marketable title"]),
        # Deed of Trust and Owner Occupancy Certification REMOVED from the
        # floor (previously unconditional, every loan) per a real-loan
        # accuracy audit (engine accuracy report, 17 Nov 2026, PC-01/PC-04):
        # both are closing-stage/closing-table documents (the security
        # instrument is recorded AT closing; an occupancy
        # affidavit/certification is typically executed alongside it) —
        # they cannot exist in a pre-closing file by definition, and on 3
        # real loans that had already reached Clear to Close, neither was
        # ever in the file nor conditioned for by the underwriter (0 of 3
        # for Deed of Trust, 0 of 3 for Owner Occupancy Certification).
        # Predicting a document that can never be satisfied before closing
        # is a pure over-ask, not a real missing-document signal. Revisit
        # if/when the pipeline gains a loan-stage signal and these need to
        # surface as closing-stage (not pre-closing document-collection)
        # items instead of being dropped outright.
        _doc("Prequal Response Form", "Cross-Cutting", "P1", "HARD-STOP",
             ["LoanNex product and pricing results matching the loan program, rate, and price "
              "reflected in the loan file — or, if LoanNex results are unavailable, the "
              "completed Submission Form (Program, Loan Purpose, Loan Amount, Appraised Value, "
              "Purchase Price, Occupancy, Property Type, Product Type, Term, Interest Rate, "
              "Interest Only, 2/1 Buydown, and Prepayment Penalty selections), or a signed Rate "
              "Lock Confirmation / Interest Rate Lock In Agreement confirming the locked rate "
              "and terms"],
             ["Required for all transactions per NQMF submission requirements — confirms the "
              "priced product/rate/terms match the loan file"]),
        # Title Fee Sheet / "Smart Fee" (data/submission_documents.md, "All
        # Transactions" row) — promoted from eligibility-only
        # (_eligibility_category_doc_map's "title invoice" entry) to the
        # universal floor: this item is required on every NQMF submission,
        # not just when the eligibility engine happens to flag "title
        # invoice" as a missing-doc category for the qualifying program.
        # Audited (10x consistency run across bibby/montes/segoviano/pisa/
        # omalley/kashana/kelly_goldberg/otodo_augustine/pullings) — this
        # item was absent on every single loan that should have listed it,
        # confirming the eligibility-only path alone wasn't reliably
        # surfacing it.
        _doc("Title Fee Sheet", "Title", "P1", "HARD-STOP",
             ["Itemized title/closing fees from the title company",
              "Matches fees disclosed on the Closing Disclosure/Loan Estimate"],
             ["Required for all transactions per NQMF submission requirements "
              "(Title Fee Sheet / Smart Fee)"]),
        # Borrower Authorization (data/submission_documents.md, "All
        # Transactions" row: "Borrower Certification Form — if NQMF is
        # pulling credit"). Previously relied solely on the eligibility
        # engine flagging a "borrower authorization" missing-doc category
        # (_eligibility_category_doc_map) AND was explicitly blocked from
        # organic LLM generation by plans/step_01_cross_cutting.md's old
        # "DO NOT include — the 4506-C covers it" instruction — the 4506-C
        # only authorizes IRS tax-transcript retrieval, it does NOT cover
        # general credit/employment/income/asset verification, so it was
        # never actually a substitute. Promoted to the universal floor so
        # this doesn't depend on either the plan wording or the eligibility
        # engine's per-run category output.
        _doc("Borrowers Authorization", "Cross-Cutting", "P1", "HARD-STOP",
             ["Signed authorization for the lender to verify credit, employment, "
              "income, and asset information", "Signed and dated by all borrowers"],
             ["Required for all transactions per NQMF submission requirements "
              "when NQMF is pulling credit"]),
    ]


# ---------------------------------------------------------------------------
# Layer 2: Conditional docs (unambiguous scenario triggers)
# ---------------------------------------------------------------------------

def conditional_docs(flags: dict) -> list[dict]:
    docs: list[dict] = []

    if flags["is_purchase"]:
        docs.append(_doc("Purchase Contract", "Cross-Cutting", "P1", "HARD-STOP",
             ["Fully executed by all buyers and sellers",
              "Purchase price, property address, closing date",
              "All addenda, amendments, and counter-offers"],
             ["Purchase transactions require a fully executed purchase contract"]))
        # Grant Deed REMOVED (previously injected unconditionally on every
        # purchase) — same closing-stage reasoning as Deed of Trust/Owner
        # Occupancy Certification above (see mandatory_docs()'s comment):
        # a Grant Deed records the ownership transfer AT closing, so it
        # cannot exist in a pre-closing file. Confirmed over-asked on all 3
        # UAT purchase test loans, 0 of 3 ever in the file or conditioned
        # for by the underwriter (engine accuracy report, 17 Nov 2026,
        # PC-01).
        # "Copy of EMD Check / Receipt" — data/submission_documents.md
        # marks this "as applicable for purchase" (i.e. purchase-only,
        # unlike Purchase Contract/Grant Deed which are universal for
        # purchases). Had NO deterministic source at all before this —
        # not in mandatory_docs(), not in conditional_docs(), not in
        # _eligibility_category_doc_map() — entirely dependent on the
        # per-module LLM happening to generate it, which audits showed it
        # consistently did not. See normalize.py's "emd check"/"copy of
        # emd check" aliases for how LLM-phrased variants map onto this
        # canonical type.
        docs.append(_doc("EMD Check", "Title", "P2", "SOFT-STOP",
             ["Copy of the earnest money deposit check or receipt",
              "Amount matches the EMD disclosed in the purchase contract"],
             ["Purchase transactions require evidence the earnest money "
              "deposit was paid, per NQMF submission requirements"]))

    if flags["is_refinance"]:
        docs.append(_doc("Payoff Statement", "Title", "P1", "SOFT-STOP",
             ["Current payoff amount for existing mortgage", "Per-diem interest and good-through date",
              "Loan account number and lender contact"],
             ["Payoff statement required to determine funds to satisfy existing liens"]))

    if flags["is_noo"]:
        docs.append(_doc("Borrower Certification as to Business Purpose", "Compliance", "P1", "HARD-STOP",
             ["Signed by all borrowers", "Identifies the subject property address",
              "Declares the property will not be owner-occupied"],
             ["Investment/NOO loans require a business-purpose certification"]))
        # Verification of Rent stays universal to every NOO loan (it is a
        # borrower housing-history check, not a subject-property income
        # document) -- its own evidence-based suppression already exists
        # below (_VOR_DOCS, gated on mortgage-statement/rent-free-letter
        # evidence, ticket 4274 AC6) and is correct as-is -- UNLESS the
        # 1003's own current-residence data already answers the housing-
        # history question a different way (confirmed real over-ask,
        # dashboard QA batch 17 Dec 2026, loan 92010221488: current
        # residence basis="LivingRentFree", monthly_rent=None -- the 1003
        # itself shows the borrower pays no rent at all, yet this
        # unconditional block still floored "Verification of Rent"). When
        # basis is "livingrentfree" or "own", the universal housing-
        # history block below already injects the CORRECT alternative
        # (Rent-Free Letter / Verification of Mortgage) from that same
        # 1003 field -- so skip the NOO block's own VOR here rather than
        # fight it with a contradictory ask. Only basis=="rent" (or no
        # residence data at all, i.e. None) still falls through to this
        # floor, matching the housing-history block's own "same canonical
        # type either way" collapse-into-one-request behavior.
        if flags.get("current_residence_basis") not in ("livingrentfree", "own"):
            docs.append(_doc("Verification of Rent", "Income", "P2", "SOFT-STOP",
                 ["Tenant verification and monthly rent confirmed", "Payment history if available"],
                 ["Rental income verification required for investment properties"]))
        # Round-4 UAT (30 Nov 2026) dig-more item 8: "FNMA Form 1007" was
        # missing on a non-DSCR NOO loan (Flex Select, 12-month business
        # bank-statement income) -- this pipeline previously only ever
        # floored Form 1007/1025 as ALTERNATIVE evidence for the DSCR
        # block's own "Rental Agreement" entry below, never as its own
        # document_request. Guideline-grounded, confirmed via two
        # independent real data sources: data/conditions_masterlist.json's
        # MC-0013 ("Appraisal: 1007" -- "For non-owner occupied
        # transactions, provide Form 1007 Comparative Rent Analysis") and
        # MC-0740 ("Property: NOO" -- same requirement, with a signed
        # rent-intent letter as the fallback when rental income isn't
        # actually being used to qualify). Floored unconditionally on
        # is_noo (matching MC-0013's literal unconditional wording) --
        # distinct from "Rental Agreement" (a lease, which requires an
        # existing tenant and is already correctly NOT over-asked per the
        # fix below); Form 1007 is the appraiser's own market-rent form
        # and carries no equivalent "no tenant yet" false-ask risk.
        docs.append(_doc("FNMA Form 1007", "Property", "P2", "SOFT-STOP",
             ["Single Family Comparable Rent Schedule completed by the appraiser",
              "Market rent opinion for the subject property"],
             ["Non-owner-occupied transactions require Form 1007 (or 1025 for 2-4 "
              "units) to establish the subject property's market rent"],
             guideline_reference=(
                 _masterlist_human_citation("MC-0013") + "; " +
                 _masterlist_human_citation("MC-0740")
             )))
        # "Rental Agreement" (the lease) used to be injected here
        # unconditionally for EVERY non-owner-occupied loan, regardless of
        # how the loan actually qualifies. Round-4 UAT (30 Nov 2026) found
        # this as an over-ask on loan 3 (Flex Select, 12-month business
        # bank-statement income, investment, rate/term refi, LLC): "Income
        # is from bank statements, not rent; no lease condition and no
        # lease in the file" -- there is no underwriter condition, no
        # document, and it is not on the loan's Submission Requirements
        # list. A lease is only relevant when the subject property's
        # rental income is actually being used to qualify (DSCR), which is
        # already covered below by the `is_dscr` block's own
        # DSCR-specific "Rental Agreement" entry (lease OR Form 1007/1025
        # market rent schedule). Removed from this universal is_noo block
        # so a bank-statement/full-doc/1099/asset-depletion-qualified
        # investor no longer gets an unneeded lease request.

    # Universal housing-history floor (round-4 UAT, 30 Nov 2026 -- see
    # _current_residence_basis' module comment): "all programs require
    # verification of the borrower's housing history" per guideline, keyed
    # off the CURRENT residence's own basis rather than occupancy/NOO
    # status. Deliberately separate from the is_noo block's own
    # NOO-always Verification of Rent above -- on an owner-occupied loan
    # where the borrower currently rents their existing home (e.g. loan 1:
    # new-construction primary purchase), nothing above would ever inject
    # VOR at all. Same canonical type either way, so if BOTH triggers fire
    # on the same loan (e.g. an investor who also currently rents) they
    # collapse into one request downstream, not two.
    basis = flags.get("current_residence_basis")
    if basis == "rent" and "Verification of Rent" not in {d["document_type"] for d in docs}:
        docs.append(_doc("Verification of Rent", "Income", "P2", "SOFT-STOP",
             ["Institutional VOR or, if a private-party landlord, a copy of the lease plus "
              "12 consecutive months of canceled checks/bank statements/Venmo-PayPal "
              "records", "Combined late mortgage/rental payments over the past 12 months "
              "must be current at closing"],
             ["Housing history verification is required for every program when the "
              "borrower's current residence is rented"]))
    elif basis == "livingrentfree":
        docs.append(_doc("Rent-Free Letter", "Income", "P2", "SOFT-STOP",
             ["Signed by the property owner", "Confirms the borrower resides there free of "
              "any rent obligation"],
             ["Borrowers living rent-free must provide a rent-free letter from the "
              "property owner in place of a Verification of Rent"]))
    elif basis == "own":
        docs.append(_doc("Verification of Mortgage", "Credit", "P1", "SOFT-STOP",
             ["12-month payment history for the current residence's mortgage",
              "Current balance and payment amount"],
             ["Housing history verification is required for every program when the "
              "borrower's current residence carries its own mortgage"]))

    # Injected whenever has_reo OR is_refinance — mirrors _VOM_DOCS' own
    # negative-gate keep-condition below (`not has_reo and not is_refinance`
    # drops it), so VOM's presence is no longer purely up to whichever way
    # the per-module LLM happened to lean this run. Previously this only
    # fired on is_noo AND has_reo, which left an owner-occupied cash-out
    # refi with 1+ REO property (e.g. Segoviano) with ZERO deterministic
    # backing for VOM — confirmed via 3x rerun testing to flip the doc-type
    # set 1-in-3 runs even though occupancy/REO/purpose were 100% stable
    # across those reruns (see _segoviano_consistency.py results).
    if (
        (flags["has_reo"] or flags["is_refinance"])
        and "Verification of Mortgage" not in {d["document_type"] for d in docs}
    ):
        docs.append(_doc("Verification of Mortgage", "Credit", "P1", "SOFT-STOP",
             ["12-month payment history for all mortgages", "Current balance and payment amount"],
             ["Mortgage payment verification required for borrowers with existing real estate "
              "or an existing mortgage being refinanced"]))

    if flags["is_dscr"]:
        # "Rental Income Calculations Worksheet" (the DSCR ratio calc itself)
        # used to be floored here unconditionally. Round-4 UAT (30 Nov 2026)
        # AND round-5 UAT (2 Dec 2026, same real DSCR loan both times) both
        # confirmed this as an over-ask: no underwriter condition, no such
        # document in the file, not on the loan's Submission Requirements
        # list, on both rounds. The DSCR ratio is underwriting's own
        # internal work product computed FROM the lease/market-rent
        # schedule below, not a separate document a borrower submits --
        # removed. See _DSCR_SUPPRESSED (this also drops any LLM-freeform
        # version of the same request, not just this floor).
        #
        # Round-7 UAT (10 Dec 2026, live-reproduced on dev+prod, loans 2
        # and 4): a loan that is BOTH is_dscr AND is_noo (the common DSCR
        # investor case) used to get this "Rental Agreement" floor AND the
        # is_noo block's own "FNMA Form 1007" floor above, producing TWO
        # separate document_requests for what this very reasoning string
        # calls one either/or requirement ("Current executed lease OR
        # market rent schedule (Form 1007/1025)"). The two canonical doc
        # types have no alias linking them (by design -- they're genuinely
        # different documents, see _DOCTYPE_ALIASES's "fnma form 1007"
        # entry), so the duplicate-collapse pass never merges them. Per
        # this condition's own canonical spec text ("Short-term rentals are
        # not permitted" is one of Rental Agreement's own characteristics),
        # a lease genuinely may not exist yet for an investor DSCR
        # purchase -- Form 1007's appraiser-produced market-rent schedule
        # is the real universal fallback evidence, so when is_noo already
        # floored it above (which happens earlier in this function), skip
        # floor-asking for the lease separately; the lease is still asked
        # for the pure-DSCR-without-NOO case (if that combination is ever
        # possible) since FNMA Form 1007 is only floored inside the is_noo
        # block.
        if "FNMA Form 1007" not in {d["document_type"] for d in docs}:
            docs.append(_doc("Rental Agreement", "Income", "P1", "SOFT-STOP",
                 ["Current executed lease or market rent schedule (Form 1007/1025)",
                  "Monthly rent amount"],
                 ["DSCR income is documented via lease or market rent schedule"]))

    if flags["is_condo"]:
        docs.append(_doc("Condo PUD Questionnaire", "Property", "P1", "SOFT-STOP",
             ["HOA budget and financials", "Owner-occupancy ratio", "Litigation and insurance status",
              "Delinquent-dues percentage"],
             ["Condominium project review required for condo property types"]))
        # Round-4 UAT (30 Nov 2026, loan 2, NY condo): "Condo Master
        # Policy" missed -- distinct from the Condo PUD Questionnaire
        # above (that's the HOA project-eligibility review; this is the
        # HOA's own insurance policy). Guideline-grounded (data/
        # guidelines.md's "CONDOMINIUM AND PUD PROJECT INSURANCE
        # REQUIREMENTS"/"CONDO PROJECTS" sections).
        docs.append(_doc("Condo Master Policy", "Property", "P1", "HARD-STOP",
             ["HOA (or an HOA-authorized representative/trustee, if permitted by the "
              "condo's legal documents) is the named insured",
              "Covers the building/common areas under an \"all risk\"/\"special form\" "
              "endorsement, or at minimum a \"broad form\" covered-causes-of-loss policy",
              "Coverage amount is adequate for full replacement cost of the project",
              "Not expired -- the earlier of 180 days prior to the note date or the "
              "policy's own stated property-insurance expiration date"],
             ["Master property insurance policy required for condominium projects per "
              "NQMF guidelines"],
             guideline_reference=_guideline_citation(
                 "CONDOMINIUM AND PUD PROJECT INSURANCE REQUIREMENTS", "CONDO PROJECTS"
             )))

    # --- Ticket 4278: documents almost every loan needs ------------------
    # These were asked for on nearly every one of the 4 UAT test loans
    # (90000108510-513) but had no deterministic source at all -- entirely
    # dependent on the per-module LLM happening to generate them, which it
    # consistently did not (0 of 66 predicted-vs-153-underwriter-asked
    # documents came from this bucket). None of these claim to close the
    # full engine/underwriter gap -- see the ticket's own framing ("this
    # isn't about matching the underwriter's whole list") -- just the
    # subset that's unconditional-enough on its trigger to floor safely.

    if flags["is_wholesale"]:
        docs.append(_doc("Title Company Wiring Instructions", "Title", "P2", "SOFT-STOP",
             ["Wiring instructions on title company letterhead",
              "Bank name, routing number, and account number for funds transfer"],
             ["Wholesale transactions require the title company's own wiring instructions "
              "on file before funds are disbursed"],
             guideline_reference=_masterlist_human_citation("MC-0773")))
        docs.append(_doc("Title Company E&O Insurance", "Title", "P2", "SOFT-STOP",
             ["Current, unexpired Errors & Omissions insurance certificate",
              "Title company name matches the title company handling this transaction"],
             ["Wholesale transactions require evidence the title company carries active "
              "E&O coverage"],
             guideline_reference=_masterlist_human_citation("MC-0773")))
        docs.append(_doc("Closing Protection Letter", "Title", "P1", "HARD-STOP",
             ["Issued by the title insurance underwriter",
              "Names the lender as the party protected",
              "Covers the closing agent handling this transaction"],
             ["Wholesale transactions require a Closing Protection Letter protecting the "
              "lender against closing-agent errors or fraud"],
             guideline_reference=_masterlist_human_citation("MC-0774")))
        docs.append(_doc("Property Tax Certificate", "Title", "P2", "SOFT-STOP",
             ["Current tax amount and assessed value", "Shows taxes are current (no delinquency)",
              "Property address matches the subject property"],
             ["Wholesale transactions require a property tax certificate confirming the "
              "subject property's current tax status"],
             guideline_reference=_masterlist_human_citation("MC-0754")))

    docs.append(_doc("Appraisal Delivery Confirmation", "Property", "P2", "SOFT-STOP",
         ["Evidence the appraisal report was delivered to the borrower",
          "Delivery date on or before closing"],
         ["Every loan with an appraisal requires proof of the borrower's own copy of the "
          "appraisal being delivered (TILA/ECOA appraisal-delivery rule)"],
         guideline_reference=_masterlist_human_citation("MC-0016")))

    # --- Round-4 UAT (30 Nov 2026): broker/TPO disclosures and the Fraud
    # Report. These were in ALL FOUR UAT loans' real files -- "every
    # production disclosure was uploaded" -- but the engine never created
    # a condition for any of them at all: not a satisfaction-matching
    # gap like the ones above, a complete absence of any deterministic or
    # reliable-LLM source. Broker disclosures (Initial LE/Intent to
    # Proceed/Locked LE) + Fraud Report alone were 16 of the report's 38
    # total misses; closing them lifts measured recall from 65% to 80%
    # (the report's own explicitly stated target) on these 4 loans.
    # TPO-gated (is_wholesale) to match the report's own "(TPO)" labeling
    # of every one of these conditions.
    #
    # "Loan Estimate" intentionally covers both "Initial LE" and "Locked
    # LE" as ONE condition (same pattern as Bank Statement spanning
    # multiple statement periods) rather than two separate document
    # types: Task Tile's own category_id 984 ("Loan Estimate") is the
    # same category for both the initial and any re-disclosed/locked
    # copy, and there is no second, distinct category to split them on --
    # see tools/shared/manifest_parser.py's CATEGORY_ID_TO_DOC_TYPE.
    if flags["is_wholesale"]:
        docs.append(_doc("Loan Estimate", "Compliance", "P1", "HARD-STOP",
             ["Issued within 3 business days of application",
              "Reflects the loan program, rate, and terms being originated",
              "Re-disclosed after the rate is locked, if the locked terms "
              "differ from the initial disclosure"],
             ["TILA-RESPA requires a Loan Estimate be issued at application and "
              "re-disclosed if terms change (e.g. at rate lock)"],
             guideline_reference=(
                 _masterlist_human_citation("MC-0638") + "; " +
                 _masterlist_human_citation("MC-0651")
             )))
        docs.append(_doc("Acknowledgement of Intent to Proceed", "Compliance", "P2", "SOFT-STOP",
             ["Signed and dated by the borrower",
              "Dated on or after the Loan Estimate it acknowledges"],
             ["TILA-RESPA requires evidence the borrower affirmatively elected to "
              "proceed with the transaction after receiving the Loan Estimate"],
             guideline_reference=_masterlist_human_citation("MC-0639")))
        docs.append(_doc("Fraud Report", "Compliance", "P1", "HARD-STOP",
             ["Third-party fraud/identity-verification report covering the subject "
              "transaction and all borrowers", "No unresolved high-severity alerts"],
             ["TPO-originated loans require a fraud report on file before approval"],
             guideline_reference=_masterlist_human_citation("MC-0625")))
        # Round-4 UAT (30 Nov 2026) dig-more item 7: "Initial CD Request"
        # missing, same TPO-gated family as the 3 disclosures above.
        # Guideline-grounded: data/conditions_masterlist.json's MC-0840
        # ("WS- Closing: Initial CD Request- TO BE COMPLETED BY BROKER" --
        # "WS" = Wholesale -- "Upload completed ICD Request Form or DSCR -
        # ICD Waiver Request along with most recent prelim CD from title
        # company and all applicable invoices", documents: "ICD
        # Request/Waiver & Invoices"). Distinct document name from Title
        # Invoice's existing "Matches fees disclosed on the Closing
        # Disclosure/Loan Estimate" spec text -- no duplicate-name risk.
        docs.append(_doc("Initial CD Request", "Compliance", "P2", "SOFT-STOP",
             ["Completed ICD Request Form (or DSCR ICD Waiver Request)",
              "Most recent preliminary Closing Disclosure from the title company",
              "All applicable third-party invoices (appraisal, credit, etc.)"],
             ["TPO/Wholesale transactions require the broker to submit an Initial CD "
              "Request package before the Closing Disclosure can be issued"],
             guideline_reference=_masterlist_human_citation("MC-0840")))

    # Round-4 UAT (30 Nov 2026) dig-more item 5: "Broker fee agreement /
    # NY closing attorneys" missed. Two separate, independently-confirmed
    # triggers (not guessed) -- data/conditions_masterlist.json's MC-0586/
    # MC-0627/MC-0628/MC-0629 plus data/doctype_masterlist.json's full
    # state-by-state broker/attorney-disclosure matrix:
    #
    # 1. NY Closing Attorneys is purely state-triggered, NOT
    #    channel-gated -- New York requires attorney-supervised closings
    #    on every loan regardless of broker/wholesale/retail channel (MC-
    #    0586's own description names an attorney-approval process with
    #    no channel mention at all).
    # 2. State Broker Fee/Brokerage Agreements inherently require a
    #    broker, i.e. is_wholesale (same reasoning already used for the
    #    Loan Estimate/Intent to Proceed/Fraud Report TPO gate above).
    #    Scoped to the states with real local fixture confirmation of the
    #    property_state field itself (CA, NJ, IL) rather than guessing at
    #    the other ~20 states doctype_masterlist.json also lists --
    #    expanding this list is a confirmed-data question, not a code
    #    change (see the round-4 acceptance-criteria doc).
    if flags["property_state"] == "NY":
        docs.append(_doc("NY Closing Attorneys", "Legal", "P1", "HARD-STOP",
             ["Attorney is on the lender's approved NY Closing Attorney list, or a "
              "completed NY Attorney Approval Form plus the attorney's E&O policy and "
              "wiring instructions were submitted for an attorney not yet on that list"],
             ["New York requires an approved attorney to close Non-QM loans"],
             guideline_reference=_masterlist_human_citation("MC-0586")))
    if flags["is_wholesale"] and flags["property_state"] in ("CA", "NJ", "IL"):
        _state_broker_doc_names = {
            "CA": "CA Broker Fee Agreement",
            "NJ": "New Jersey Mortgage Broker Service Agreement Disclosure",
            "IL": "IL Broker Fee Agreement",
        }
        _state_broker_mc_ids = {"CA": "MC-0627", "NJ": "MC-0628", "IL": "MC-0629"}
        _broker_state = flags["property_state"]
        docs.append(_doc(_state_broker_doc_names[_broker_state], "Compliance", "P2", "SOFT-STOP",
             ["Fully executed by the borrower and the broker",
              "States the exact broker compensation/fee amount for this transaction"],
             [f"{_broker_state} requires a fully executed broker fee/compensation "
              "agreement disclosure on wholesale-originated loans"],
             guideline_reference=_masterlist_human_citation(_state_broker_mc_ids[_broker_state])))

    if flags["has_wage_or_1099_income"]:
        docs.append(_doc("W-2 or 1099 Tax Transcripts", "Income", "P1", "HARD-STOP",
             ["IRS tax transcripts for the qualifying tax year(s)",
              "Transcript income matches the W-2/1099 used to qualify"],
             ["Wage/1099-qualified income must be cross-checked against the borrower's own "
              "IRS tax transcripts"]))

    # Round-4 UAT (30 Nov 2026) dig-more item 6: "Alt Doc Expense Letter"
    # missing on a self-employed borrower whose income is 1099. Guideline-
    # grounded: data/guidelines.md's IRS FORM 1099 (ALT DOC) section --
    # "A 10% automatic expense ratio will apply when the 1099 is paid to
    # the borrower individually. In the event the 1099 is paid to the
    # borrower's business, the loan may be considered, however an Expense
    # Letter from the borrower's CPA/EA/PTIN licensed tax preparer is
    # required." income_doc_type == "1099" is only set when EVERY income
    # label is 1099 (derive_flags above), and is_self_employed_borrower
    # is sourced from the SAME application-level signal
    # (EmploymentBorrowerSelfEmployedIndicator on that 1099 income
    # source's own employer record -- see xml_parser.py's
    # _extract_income_sources) that already backs the existing
    # _apply_1099_owner_backstop business-name-match logic in
    # merger_tools.py -- i.e. "self-employed AND 1099-qualified" IS the
    # "1099 paid to the borrower's own business" case, not a guess at a
    # separate undiscovered field.
    if flags["is_self_employed_borrower"] and flags["income_doc_type"] == "1099":
        docs.append(_doc("Expense Letter", "Income", "P1", "HARD-STOP",
             ["Prepared and signed by the borrower's CPA, EA, or PTIN-licensed tax "
              "preparer", "States the expense ratio used to determine qualifying income "
              "from the 1099 paid to the borrower's business"],
             ["1099 income paid to the borrower's own business requires an Expense "
              "Letter to determine qualifying income, per NQMF Alt Doc guidelines"],
             guideline_reference=_guideline_citation("IRS FORM 1099 (ALT DOC)")))

    # Round-4 UAT (30 Nov 2026) dig-more item 9: "Certificate of
    # Occupancy / Tax Estimate" for new construction. Guideline-grounded,
    # confirmed via TWO independent real data sources: data/guidelines.md's
    # NEW CONSTRUCTION section ("Certificate of Occupancy, when required
    # per municipality"; "Taxes must be based on the improved value...
    # use 1.5% of the purchase price or the documented tax rate") and
    # data/conditions_masterlist.json's MC-0678 ("New Construction:
    # Certificate of Occupancy Required.") and MC-0690 ("New Construction:
    # Tax Estimate" -- "Provide a copy of the tax bill and an estimate
    # from the county or other acceptable source showing the estimated
    # taxes of the improved property", documents: "Title: New
    # Construction Property Estimator"). The document names/specs are
    # confirmed from real guideline/condition text; the is_new_construction
    # TRIGGER itself is not live-verified against a real sample -- no
    # local fixture is new construction (see xml_parser.py's module
    # comment). Certificate of Occupancy kept SOFT-STOP (the guideline's
    # own "when required per municipality" caveat means it may genuinely
    # not apply on every new-construction loan).
    if flags["is_new_construction"]:
        docs.append(_doc("Certificate of Occupancy", "Property", "P2", "SOFT-STOP",
             ["Issued by the municipality, when required by the municipality",
              "Confirms the improved property passed final inspection"],
             ["New construction properties require a Certificate of Occupancy when "
              "the municipality requires one"],
             guideline_reference=(
                 _guideline_citation("NEW CONSTRUCTION") + " | " +
                 _masterlist_human_citation("MC-0678")
             )))
        docs.append(_doc("Tax Estimate", "Property", "P1", "HARD-STOP",
             ["Copy of the tax bill", "Estimate from the county (or other acceptable "
              "source) of the taxes on the improved property"],
             ["New construction properties have no assessed tax history yet -- "
              "qualifying taxes must be based on the improved value via a documented "
              "estimate (guideline default: 1.5% of the purchase price if no estimate "
              "is available)"],
             guideline_reference=(
                 _guideline_citation("NEW CONSTRUCTION") + " | " +
                 _masterlist_human_citation("MC-0690")
             )))

    if flags["is_llc"]:
        # Operating Or Partnership Agreement is already handled separately
        # (eligibility-category-driven, see _eligibility_category_doc_map's
        # "operating or partnership agreement"/"llc member list" entries)
        # -- these two round out the rest of data/canonical_doc_specs.json's
        # already-existing "articles of organization"/"federal tax id
        # number" entries, which had specs but no deterministic request
        # generation gated on is_llc at all before this.
        docs.append(_doc("Articles of Organization", "Compliance", "P1", "HARD-STOP",
             ["Filed with the Secretary of State", "Entity name matches the loan application",
              "Identifies the entity's members/managers"],
             ["Program eligibility requires the entity's Articles of Organization for "
              "LLC-vested loans"]))
        docs.append(_doc("Federal Tax Id Number", "Compliance", "P2", "SOFT-STOP",
             ["IRS-issued EIN document (CP 575, EIN confirmation, or SS-4)",
              "Entity name matches the loan application and vesting documents"],
             ["Multi-member LLCs require an EIN on file per NQMF guidelines"]))
        # Round-4 UAT (30 Nov 2026): "Entity Guaranty on LLC loans" was
        # missed on both LLC loans in the report (3 and 4) -- entirely
        # dependent on the per-module LLM, same gap the rest of this
        # is_llc block already closed for Articles of Organization/EIN.
        # Guideline-grounded (data/guidelines.md's "Personal Guaranty"
        # section): NOT required only when every member signs the Note
        # both personally AND as a member of the entity on the mortgage;
        # otherwise required from all borrowers, with an extra rule for
        # any non-borrower member holding >=50% ownership. That signing
        # arrangement isn't a signal this engine has (it's decided at
        # closing, not on the loan file at this stage), so this is floored
        # as a SOFT-STOP review item rather than a HARD-STOP, with the
        # guideline's own carve-out spelled out in the reason so a reviewer
        # can quickly confirm whether it actually applies.
        docs.append(_doc("Entity Guaranty", "Compliance", "P2", "SOFT-STOP",
             ["Executed by all borrowers (or, if any non-borrower member holds 50% or "
              "greater ownership in the entity, by that member as well)",
              "References the final terms on the loan",
              "Not required if every member instead signs the Note personally AND as a "
              "member of the entity on the mortgage"],
             ["Personal Guaranty is required for LLC-vested loans unless every member "
              "signs the Note both individually and as a member of the entity"],
             guideline_reference=_guideline_citation("Personal Guaranty")))

    if flags.get("has_gift"):
        # Round-4 UAT (30 Nov 2026): "Gift" missed on loans 1 and 2 --
        # _GIFT_DOCS (above) only ever SUPPRESSES a gift-letter request the
        # LLM happened to draft when has_gift is False; nothing ever
        # deterministically floors one when has_gift IS True, so it was
        # entirely dependent on the per-module LLM noticing the gift
        # indicator on its own, which it consistently didn't. Guideline-
        # grounded (data/guidelines.md's "Gift Documentation Requirements"
        # + "Verifying Donor Ability and Transfer of the Gift Funds").
        docs.append(_doc("Gift Letter", "Assets", "P1", "HARD-STOP",
             ["Donor's name, address, phone, and relationship to borrower "
              "(relative, spouse, or domestic partner)",
              "Dollar amount of the gift",
              "Donor's statement that no repayment is expected",
              "Donor is not, and has no affiliation with, the builder, developer, real "
              "estate agent, or any other interested party to the transaction"],
             ["Gift funds detected in the asset documentation -- a signed gift letter is "
              "required per NQMF guidelines"],
             guideline_reference=_guideline_citation("Gift Documentation Requirements")))
        docs.append(_doc("Gift Funds Verification", "Assets", "P1", "SOFT-STOP",
             ["Evidence the funds are in the donor's account, or evidence of transfer "
              "into the borrower's account (donor check + borrower deposit slip, donor "
              "withdrawal slip + borrower deposit slip, donor check to the closing agent, "
              "wire transfer evidence, or a settlement statement showing receipt)"],
             ["Donor ability and transfer of gift funds must be verified per NQMF "
              "guidelines"],
             guideline_reference=_guideline_citation(
                 "Verifying Donor Ability and Transfer of the Gift Funds"
             )))

    if flags.get("is_permanent_resident"):
        # Round-4 UAT (30 Nov 2026, loan 2): "Permanent Resident Card"
        # missed -- entirely dependent on the per-module LLM, which never
        # proposed it. Guideline-grounded (data/guidelines.md's
        # "PERMANENT RESIDENT ALIENS" section): acceptable evidence is an
        # unexpired I-551 Permanent Resident Card (Green Card), a
        # 10-year I-551 that hasn't expired, a 2-year conditional I-551
        # paired with a Form I-751 when expiring within 90 days, or an
        # unexpired foreign passport carrying the specific I-551 stamp.
        docs.append(_doc("Permanent Resident Card", "Cross-Cutting", "P1", "HARD-STOP",
             ["I-551 Permanent Resident Card (Green Card) with no expiration date, OR",
              "I-551 Permanent Resident Card issued for 10 years that has not expired, OR",
              "I-551 Conditional Permanent Resident Card (2-year) accompanied by Form "
              "I-751 requesting removal of conditions when expiring within 90 days of "
              "the 2-year conditional expiration, OR",
              "Unexpired foreign passport bearing an unexpired 'Processed for I-551' "
              "stamp evidencing lawful permanent residence"],
             ["Borrower's citizenship is Permanent Resident Alien -- evidence of lawful "
              "permanent residency is required per NQMF guidelines"],
             guideline_reference=_guideline_citation("PERMANENT RESIDENT ALIENS")))

    if flags.get("appraisal_different_lender"):
        docs.append(_doc("Appraisal Transfer Letter", "Property", "P1", "HARD-STOP",
             ["Transfers the appraisal from the original lender to this lender",
              "Signed by the original appraisal management company or appraiser"],
             ["Appraisal was ordered by a different lender -- a transfer letter is required "
              "before it can be relied upon for this loan"]))
        docs.append(_doc("AIR Certification", "Property", "P1", "HARD-STOP",
             ["Certifies Appraiser Independence Requirements were followed",
              "Covers the original ordering lender's engagement of the appraiser"],
             ["Appraisal Independence Requirements certification is required whenever an "
              "appraisal ordered by a different lender is being reused"]))

    return docs


# ---------------------------------------------------------------------------
# Layer 3: Negative gates (suppress clearly-wrong docs)
# ---------------------------------------------------------------------------

_DSCR_SUPPRESSED = {
    "w2", "w-2", "paystub", "pay stub", "verification of employment",
    "verbal verification of employment", "voe", "form 1040", "form 1040a",
    "form 1040ez", "1040", "profit and loss", "1120 corporate tax return",
    "1065", "tax return", "personal tax return", "business tax return",
    "state tax return", "employment contract", "cpa prepared p&l letter",
    "award letter", "1099",
    # IRS 4506-C authorizes retrieval of tax transcripts — meaningless on a
    # DSCR loan (no borrower income/tax returns are used to qualify at all).
    # mandatory_docs() floors "IRS 4506-C Authorization" unconditionally, and
    # this set was the only thing capable of removing it for DSCR scenarios
    # — its absence here was a confirmed over-ask on a real DSCR UAT loan
    # (engine accuracy report, 17 Nov 2026, PC-02): predicted on 511 with
    # zero requirements (no document in the file, underwriter never asked).
    "irs 4506-c authorization", "4506-c", "4506c",
    # Dashboard over-ask audit (17 Dec 2026, QA batch): initial diagnosis
    # (loan 92010221488, Investor DSCR program) suspected "Bank Statement"
    # itself was a DSCR over-ask, alongside the loan's own Asset Statement
    # Reserves ask. Live E2E verification disproved this: tools/
    # merger_tools.py's own `_DOCTYPE_ALIASES["bank statement"]` entry
    # deliberately folds "Most Recent Asset Statement for Proof Reserves" /
    # "Asset Statement Reserves" INTO the "Bank Statement" canonical
    # bucket on purpose (Round-4 UAT, 30 Nov 2026) -- "Bank Statement"
    # (schema id 502) is documented there as "the base/mandatory-for-all-
    # loans reserves document", not an income document, in this context.
    # Confirmed against all 8 real dashboard-batch loans: the alias merge
    # already collapses these into a single request everywhere (no
    # duplicate ever reaches the final document_requests list), so
    # suppressing "bank statement" here would have wrongly deleted every
    # DSCR loan's legitimate, universal reserves-proof requirement. Left
    # out of this set deliberately -- see docs/overask-batch-dec17-row3-
    # correction.md if written up, otherwise see this comment as the
    # record of why it's absent.
    #
    # "Non QM Bank Statement Analysis Worksheet" IS still suppressed here:
    # unlike "Bank Statement" it has no reserves-proof alias meaning -- it
    # is specifically an income-from-deposits analysis worksheet, which
    # never applies when a loan (DSCR) doesn't use bank-statement income
    # to qualify at all. No real-loan evidence this is currently
    # over-asked on a DSCR loan in our fixture set, but the heuristic is
    # safe (zero legitimate DSCR use case) and matches every other entry's
    # "no borrower income doc is ever legitimate on a DSCR loan" reasoning.
    "non qm bank statement analysis worksheet",
    # NOTE: "Rental Income Calculations Worksheet" is deliberately NOT in
    # this set. Round-5 UAT (2 Dec 2026) showed it's an over-ask on a DSCR
    # *refinance* (loan 4: "no underwriter condition, no such worksheet in
    # the file, not on the Submission Requirements list") but a correct,
    # underwriter-backed prediction on a DSCR *purchase* (loan 2: not
    # flagged wrong at all -- counted under "right"). See
    # _DSCR_REFINANCE_SUPPRESSED below, gated on is_dscr AND is_refinance
    # together, instead of blanket-suppressing it for every DSCR loan.
}

# Suppressed only for DSCR REFINANCE loans specifically (not DSCR purchase —
# see the note on _DSCR_SUPPRESSED above for why these two must stay apart).
_DSCR_REFINANCE_SUPPRESSED = {
    # Round-4/round-5 UAT (30 Nov + 2 Dec 2026, same real DSCR *refinance*
    # loan both rounds): confirmed as a repeat over-ask -- no underwriter
    # condition, no document, not on Submission Requirements, on both
    # rounds. The DSCR ratio is underwriting's own internal work product
    # computed FROM the lease/market-rent schedule (this block's own
    # "Rental Agreement" entry, which stays), not a separate borrower-
    # submitted document.
    "rental income calculations worksheet",
}

# Bank-statement income loans qualify on deposits, not wage/full-doc income —
# suppress the traditional income docs an LLM may over-request.
_BANK_STATEMENT_SUPPRESSED = {
    "w2", "w-2", "paystub", "pay stub", "verification of employment",
    "verbal verification of employment", "voe", "form 1040", "form 1040a",
    "form 1040ez", "1040", "profit and loss", "cpa prepared p&l letter",
    "1120 corporate tax return", "1065", "tax return", "personal tax return",
    "business tax return", "state tax return", "employment contract",
    "award letter", "1099",
    # Same reasoning as _DSCR_SUPPRESSED above — a 12-month-bank-statement
    # borrower isn't qualifying on tax-transcript-verifiable income either.
    # Confirmed over-ask on a real bank-statement UAT loan (engine accuracy
    # report, 17 Nov 2026, PC-02): predicted on 512 with 3 documents linked
    # and zero requirements listed.
    "irs 4506-c authorization", "4506-c", "4506c",
    # Round-5 UAT (2 Dec 2026, real NOO/investment loan qualified on 12-
    # month business bank statements, not DSCR and not rental income):
    # "Current Lease Agreement" and "Rental Income Calculations Worksheet"
    # both confirmed over-asks -- "income is from bank statements, not
    # rent; no lease condition and no lease in the file", "no underwriter
    # condition, no such worksheet in the file, not on the Submission
    # Requirements list". A bank-statement borrower isn't qualifying via
    # the subject property's rental income/DSCR ratio either, regardless
    # of occupancy -- these only belong in the is_dscr block above (or
    # ticket 4274's own Rental Agreement-via-is_noo removal, now gone
    # entirely). "rental agreement" is the pre-display-name canonical key
    # (see tools/shared/normalize.py's apply_output_display_name --
    # "Rental Agreement" -> "Current Lease Agreement" happens AFTER this
    # gate runs).
    "rental agreement", "lease agreement", "lease",
    "rental income calculations worksheet",
}

_PURCHASE_SUPPRESSED = {
    "payoff statement", "request for payoff", "payoff demand",
}

_REFINANCE_SUPPRESSED = {
    "purchase contract", "grant deed", "emd check", "earnest money deposit",
}

# Bank-statement-only docs that must not appear when NO borrower on the
# loan is actually bank-statement qualified — added after a live rerun
# audit (alaska: Full Doc + CPA-prepared-P&L borrower pair) showed the LLM
# hallucinating a "Non QM Bank Statement Analysis Worksheet" on one rerun
# but not another, with no existing gate to catch it (only the reverse
# gate existed: _BANK_STATEMENT_SUPPRESSED removes traditional income docs
# FROM bank-statement scenarios, but nothing removed bank-statement docs
# from non-bank-statement scenarios). Gated on has_any_income_data so we
# never suppress based on absence of data (e.g. DSCR loans, which return
# early from _income_labels without any entries).
_BANK_STATEMENT_ONLY_SUPPRESSED = {
    "bank statement", "non qm bank statement analysis worksheet",
}

# Investment/DSCR-only docs that must not appear on an owner-occupied,
# non-DSCR loan (prevents the classification wobble seen in variance testing).
_INVESTMENT_ONLY_SUPPRESSED = {
    "borrower certification as to business purpose", "business purpose affidavit",
    "rental agreement", "lease agreement", "verification of rent", "vor",
    "rental income calculations worksheet", "dscr documentation", "dscr",
    "market rent schedule", "rent loss insurance",
}

# Data-driven docs that only apply when the corresponding asset flag is set.
_LARGE_DEPOSIT_DOCS = {
    "loe source of large deposits", "source of large deposits",
    "large deposit explanation", "loe large deposits",
    "letter of explanation for large deposits",
}
_GIFT_DOCS = {
    "gift", "gift letter", "gift funds", "gift letter and donor documentation",
    "gift funds documentation", "gift funds verification",
}
# Verification of existing mortgage payment history — only relevant when the
# borrower has an existing mortgage (owns other property, or is refinancing).
_VOM_DOCS = {"verification of mortgage", "vom", "mortgage payment history"}

# Verification of Deposit is an accepted ALTERNATIVE to a real bank/
# retirement/brokerage account statement, not an additional requirement on
# top of it — see _has_asset_statement's module comment (PC-03).
_VOD_DOCS = {"verification of deposit", "vod", "deposit verification"}

# Verification of Rent is an accepted ALTERNATIVE to mortgage-statement
# housing history or a rent-free letter, not an additional requirement on
# top of either -- see has_mortgage_statement_evidence/has_rent_free_letter
# comments above (ticket 4274, PC-03's own "still open" item).
_VOR_DOCS = {"verification of rent", "vor"}

# Current Lease Agreement / Rental Income Calculations Worksheet are an
# accepted ALTERNATIVE to the appraisal's own comparable rent schedule
# (Form 1007/1025) on a purchase -- there is no lease yet pre-closing on a
# new purchase, and the guideline text itself treats the 1007/1025 as
# sufficient on its own when rental income is used to qualify (see
# has_appraisal_rent_schedule's derive_flags comment for the guideline
# citations). Ticket 4274's own evidence (loan 511: DSCR purchase,
# "underwriter used the appraisal rent schedule") is exactly this case.
_RENT_SCHEDULE_SUPPRESSED = {
    "rental agreement", "lease agreement", "rental income calculations worksheet",
}

# A real, submitted lease is NEVER an over-ask -- it should still surface
# and link normally even on a loan where FNMA Form 1007 is also being
# floored/proposed (see apply_deterministic_rules' round-7-follow-up
# sweep below). Narrow substring tokens matching the "rental agreement"
# canonical type's own alias set (tools/merger_tools.py's
# _DOCTYPE_ALIASES["rental agreement"]: lease agreement/lease/rental
# lease/current lease agreement) -- NOT matched against "rental income
# calculations worksheet" (never a real borrower-submitted document, see
# _RENT_SCHEDULE_SUPPRESSED's own comment above), so that one is always
# dropped once Form 1007 is present, evidence or not.
_LEASE_EVIDENCE_TOKENS = ("lease", "rental agreement")


def _has_submitted_lease(ss: dict) -> bool:
    """True when a real lease/rental-agreement document was itself
    submitted -- see _LEASE_EVIDENCE_TOKENS above. Confirmed real case:
    SBIQ-4275 (round5_loan4's genuine "Rental Agreement" manifest
    category), which must keep surfacing and linking even when Form 1007
    is also being asked for -- only a SPECULATIVE lease ask (no real
    document behind it) should be dropped in favor of Form 1007 alone."""
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if any(tok in name or tok in dtype for tok in _LEASE_EVIDENCE_TOKENS):
            return True
    return False

# Title Invoice evidence tokens -- ticket 4274: "Title Invoice predicted on
# all four [UAT loans]; the underwriter asked for it on none." Unlike Deed
# of Trust/Grant Deed/Owner Occupancy Certification (which categorically
# CANNOT exist pre-closing), a Title Invoice conceivably could be issued
# earlier by the title company -- so rather than ban it outright (an
# earlier 10x-consistency audit found it genuinely missing from engine
# output on loans where the underwriter DID expect a Title Fee Sheet/Smart
# Fee per NQMF submission requirements, see mandatory_docs()'s comment),
# this instead stops FLOORING it as an open "needed" ask when nothing in
# the file suggests one actually exists yet -- mirroring the VOD/VOR
# alternative-evidence pattern rather than the Deed of Trust-style
# unconditional ban. If a genuine Title Invoice/Title Fee Sheet IS
# submitted, it's still recognized and credited normally.
# CAVEAT (per the ticket's own "confirm against guidelines before changing
# any rule" instruction): this is a proposal, not a guideline-verified
# rule -- flagging for confirmation against NQMF's actual submission-
# requirements timing (does the title company's invoice legitimately not
# exist until near/at closing on every program, or only on some?) before
# treating this as fully settled.
_TITLE_INVOICE_EVIDENCE_TOKENS = (
    "title invoice", "title fee sheet", "smart fee",
    # Round-6 UAT (7 Dec 2026): "smart fee"/"smart fees" (with a space)
    # never matched real Task Tile data -- 3 of the 4 UAT loans' manifests
    # carry this exact SmartFees document under the single-word category
    # name "SmartFees" (confirmed via each loan's manifest.json), so the
    # substring check silently missed it on every loan except the one
    # (loan 2) that happened to also carry a separately-named "Title
    # Invoice" category. Reported as SBIQ-3967: "Title Fee Sheet or Smart
    # Fee" not asked on loans 1, 3, 4 even though the report is in every
    # file and the loan's own Submission Requirements list marks it done.
    "smartfees",
)


def _has_title_invoice_evidence(ss: dict) -> bool:
    """True when a Title Invoice/Title Fee Sheet-shaped document was
    itself submitted -- see _TITLE_INVOICE_EVIDENCE_TOKENS above."""
    for sdoc in ss.get("_submitted_docs") or []:
        name = str(sdoc.get("name") or "").strip().lower()
        dtype = str(sdoc.get("doc_type") or "").strip().lower()
        if any(tok in name or tok in dtype for tok in _TITLE_INVOICE_EVIDENCE_TOKENS):
            return True
    return False


# Closing-stage documents that CANNOT exist in a pre-closing file by
# definition — the security instrument records AT closing, a grant deed
# records the ownership transfer AT closing, and an owner-occupancy
# certification/affidavit is typically executed alongside them at the
# closing table. mandatory_docs()/conditional_docs() stopped FLOORING
# these unconditionally per the 17 Nov 2026 engine accuracy report
# (PC-01/PC-04), but that alone turned out to be insufficient: a live
# post-fix run (2026-11-23, compiled_inputs/nyarko, a DSCR purchase
# fixture) still predicted BOTH "Deed of Trust" and "Owner Occupancy
# Certification" with status "needed" and zero document_ids -- the
# per-module LLM steps (01-07) independently re-propose them from their
# own guideline reasoning regardless of the floor removal. Gating them
# here, unconditionally, removes them no matter which layer (floor OR
# LLM) produced them -- the only deterministic way to guarantee they
# never surface pre-closing. Revisit if/when the pipeline gains a
# loan-stage signal and these need to surface as closing-stage (not
# pre-closing document-collection) items instead of being dropped
# outright.
_CLOSING_STAGE_SUPPRESSED = {
    "deed of trust", "grant deed", "owner occupancy certification",
}


def _fold_reasons(target: dict, dropped: dict) -> None:
    """Append dropped's own reasons_needed onto target in place (dedup by
    normalized text) so a redundant ask's guideline justification isn't
    silently lost when it's consolidated away, just no longer a second
    open line item. Mirrors apply_deterministic_rules' own _merge_reasons
    helper."""
    current = target.get("reasons_needed")
    if not isinstance(current, list):
        current = list(current) if current else []
        target["reasons_needed"] = current
    seen = {" ".join(str(r).strip().lower().split()) for r in current}
    for r in (dropped.get("reasons_needed") or []):
        norm = " ".join(str(r).strip().lower().split())
        if norm and norm not in seen:
            current.append(r)
            seen.add(norm)


# Dashboard over-ask audit (17 Dec 2026, QA batch of 13 loans): several
# "asked twice" patterns turned out to be two document_requests asking for
# the exact same real-world evidence under two different document_type
# labels, reached via two different deterministic layers that have no
# awareness of each other (e.g. required_documents_json's own
# "asset_statement_reserves" checklist category vs doc_rules.py's own
# "Bank Statement" floor). Unlike the evidence-based gates above (keyed on
# flags derived from _submitted_docs -- i.e. "has this already been
# uploaded"), these consolidate the CANDIDATE ask list itself: even before
# anything is submitted, the second ask is redundant because satisfying
# the first will always satisfy the second too. Each entry maps the
# REDUNDANT type (lowercased) to a tuple of candidate SURVIVING types it
# may fold into, tried in order -- applied only when one of them is also
# present among this loan's own docs (never unconditionally -- if none of
# the survivors are actually being asked for, drop nothing).
_CONSOLIDATE_INTO: dict[str, tuple[str, ...]] = {
    # Row 1: VOD and Bank Statement are satisfied by the same bank
    # statement submission (has_asset_statement, defined above, already
    # proves this once a statement is actually on file).
    "verification of deposit": ("bank statement",),
    "vod": ("bank statement",),
    "deposit verification": ("bank statement",),
    # Row 2: data/canonical_doc_specs.json confirms "business license" and
    # "proof self employment" share the exact same source_headings
    # ("VERIFICATION OF SELF- EMPLOYMENT") -- a business license is one of
    # several alternative ways to satisfy the self-employment-verification
    # ask, not an additional requirement on top of it.
    "business license": ("proof self employment",),
    # Row 8: the deterministic Wage-Earner floor's own "W2 1 Year" (or its
    # "W-2 or 1099 Tax Transcripts" sibling, when "W2 1 Year" itself isn't
    # the one present) already covers what step_02's generic "W2" LLM ask
    # is independently requesting under a less specific label.
    "w2": ("w2 1 year", "w-2 or 1099 tax transcripts"),
}


def apply_negative_gates(docs: list[dict], flags: dict) -> tuple[list[dict], list[str]]:
    """Remove documents that shouldn't exist for this scenario.

    Returns (filtered_docs, removed_type_names).
    """
    removed: list[str] = []
    stage1: list[dict] = []
    for dr in docs:
        dt = (dr.get("document_type") or "").strip().lower()
        drop = False

        if flags["is_dscr"] and dt in _DSCR_SUPPRESSED:
            drop = True
        elif (flags["is_dscr"] and flags["is_refinance"]
              and dt in _DSCR_REFINANCE_SUPPRESSED):
            drop = True
        elif flags["is_bank_statement"] and dt in _BANK_STATEMENT_SUPPRESSED:
            drop = True
        elif flags["is_purchase"] and dt in _PURCHASE_SUPPRESSED:
            drop = True
        elif flags["is_refinance"] and dt in _REFINANCE_SUPPRESSED:
            drop = True
        elif (flags["is_owner_occupied"] and not flags["is_dscr"]
              and dt in _INVESTMENT_ONLY_SUPPRESSED):
            drop = True
        elif (dt in _BANK_STATEMENT_ONLY_SUPPRESSED and flags["has_any_income_data"]
              and not flags["has_bank_statement_income"]):
            drop = True
        elif dt in _LARGE_DEPOSIT_DOCS and not flags["has_large_deposits"]:
            drop = True
        elif dt in _GIFT_DOCS and not flags["has_gift"]:
            drop = True
        elif (dt in _VOM_DOCS and not flags["has_reo"]
              and not flags["is_refinance"]
              and flags.get("current_residence_basis") != "own"):
            drop = True
        elif dt in _VOD_DOCS and flags["has_asset_statement"]:
            drop = True
        elif dt in _VOR_DOCS and (
            flags.get("has_mortgage_statement_evidence")
            or flags.get("has_rent_free_letter")
        ):
            drop = True
        elif (
            dt in _RENT_SCHEDULE_SUPPRESSED and flags["is_purchase"]
            and flags.get("has_appraisal_rent_schedule")
        ):
            drop = True
        # Dashboard over-ask audit (17 Dec 2026): "Current Lease Agreement
        # asked next to Rental Income ('current lease or 1007')" (confirmed
        # real on loan 92300220661: a real Current Lease Agreement was
        # already satisfied, yet FNMA Form 1007 stayed open on the same
        # purchase loan). See _has_lease_evidence's module comment -- same
        # current-lease-OR-1007 alternative-evidence relationship as
        # _RENT_SCHEDULE_SUPPRESSED just above, just the reverse direction
        # (drop 1007 when the lease is the one already on file, instead of
        # dropping the lease when the appraisal has its own rent schedule).
        elif (
            dt in ("fnma form 1007", "fnma form 1025") and flags["is_purchase"]
            and flags.get("has_lease_evidence")
        ):
            drop = True
        elif dt in ("title fee sheet", "title invoice") and not flags.get("has_title_invoice_evidence"):
            drop = True
        # Dashboard over-ask audit (17 Dec 2026, Row 7 re-review): the
        # original fix here was a prompt-only scoping instruction in
        # orchestrator/02_Income.md telling the LLM not to request P&L
        # when the QUALIFYING income type is W2. Live re-verification on
        # loan 92300221791 showed the LLM still generating a "Profit and
        # Loss" ask post-fix, but via a DIFFERENT justification than
        # self-employment ("Supports income stability when tax return is
        # stale") -- the prompt wording didn't cover that path. The
        # eligibility engine's own resolved income entry for this loan is
        # authoritative and unambiguous: borrower_type="Wage Earner",
        # resolved_doc="Full Doc: 12 Mo. (Limited)" -- i.e.
        # is_self_employed_borrower is correctly False (the raw MISMO
        # employer-level self_employed=true flag on this borrower's sole
        # employer -- CEO/Founder, ownership_interest unspecified -- was
        # NOT carried into the qualification determination, confirming
        # it's a non-qualifying fact exactly like the prompt comment
        # above already described). Added as a deterministic backstop
        # (same pattern as every other suppression in this function)
        # since prompt wording alone wasn't reliable here: drop any P&L
        # ask whenever the resolved income type is plain full-doc AND no
        # resolved entry/borrower is actually self-employed. Does not
        # affect the legitimate "S/E Full Doc" supplement case (derive_
        # income_docs' own full-doc + is_self_employed branch, where this
        # flag is True) or any P&L-program loan (income_doc_type ==
        # "p_and_l", untouched by this gate).
        elif (
            dt in ("profit and loss", "cpa prepared p&l letter")
            and flags.get("income_doc_type") == "full_doc"
            and not flags.get("is_self_employed_borrower")
        ):
            drop = True
        elif dt in _CLOSING_STAGE_SUPPRESSED:
            drop = True

        if drop:
            removed.append(dr.get("document_type") or dt)
        else:
            stage1.append(dr)

    # Second pass: consolidate same-evidence duplicates (_CONSOLIDATE_INTO,
    # above) using the stage-1 survivors only -- a redundant type never
    # folds into a survivor that was itself just removed above.
    out, consolidated_removed = _consolidate_duplicates(stage1)
    removed.extend(consolidated_removed)
    return out, removed


def _consolidate_duplicates(docs: list[dict]) -> tuple[list[dict], list[str]]:
    """Fold any document_request in ``docs`` whose document_type is a known
    redundant duplicate (_CONSOLIDATE_INTO) into its surviving co-present
    counterpart, carrying its reasons_needed along (_fold_reasons).

    Pulled out as its own function (17 Dec 2026 dashboard over-ask audit)
    because apply_negative_gates() alone isn't enough: it only ever sees
    the LLM-merged `docs` list at the very start of
    apply_deterministic_rules(), before mandatory_docs()/conditional_docs()/
    derive_income_docs()/eligibility_required_docs()/
    required_documents_floor() have injected their own candidates. Two
    confirmed real-loan over-asks (loan 92300220957: "Business License"
    survived next to "Proof Self Employment"; "Verification of Deposit"
    survived next to "Bank Statement") trace to exactly this gap -- both
    pairs are sourced from two DIFFERENT floor/injection calls that never
    appear together in the single early apply_negative_gates() pass, so the
    fold never had a chance to run. apply_deterministic_rules() now also
    calls this function once more at the very end, after every injection
    source has had its turn, so cross-source duplicates are caught too."""
    removed: list[str] = []
    by_type: dict[str, dict] = {}
    for _dr in docs:
        _k = (_dr.get("document_type") or "").strip().lower()
        if _k and _k not in by_type:
            by_type[_k] = _dr

    out: list[dict] = []
    for dr in docs:
        dt = (dr.get("document_type") or "").strip().lower()
        target = None
        for candidate_key in _CONSOLIDATE_INTO.get(dt, ()):
            candidate = by_type.get(candidate_key)
            if candidate is not None and candidate is not dr:
                target = candidate
                break
        if target is not None:
            _fold_reasons(target, dr)
            removed.append(dr.get("document_type") or dt)
        else:
            out.append(dr)
    return out, removed


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def apply_deterministic_rules(
    merged: list[dict],
    scenario_summary: dict,
    canonical_fn=None,
) -> tuple[list[dict], dict]:
    """Apply the deterministic layers on top of the LLM-merged document list.

    Args:
        merged: LLM-produced (already merged) document requests.
        scenario_summary: the main-pipeline scenario_summary dict.
        canonical_fn: optional callable(name)->canonical name, used to dedup by
            canonical type when injecting the floor.

    Returns (final_docs, stats).
    """
    flags = derive_flags(scenario_summary)

    def canon(name: str) -> str:
        n = (name or "").strip().lower()
        return canonical_fn(n) if canonical_fn else n

    # Start from the LLM output, apply negative gates first so we don't keep
    # clearly-wrong LLM docs.
    docs, removed = apply_negative_gates(list(merged), flags)

    existing = {canon(dr.get("document_type") or "") for dr in docs}
    # Keyed lookup (first match wins) so a duplicate eligibility-engine
    # candidate can MERGE its reasons_needed into the doc that already
    # exists under this canonical type, instead of being silently dropped
    # entirely — see the bypass_negative_gates branch below.
    existing_by_key: dict[str, dict] = {}
    for _dr in docs:
        _k = canon(_dr.get("document_type") or "")
        if _k and _k not in existing_by_key:
            existing_by_key[_k] = _dr

    injected: list[str] = []

    def _merge_reasons(target: dict, new_reasons: list) -> None:
        """Append any of new_reasons not already present (case-insensitive,
        whitespace-normalized) onto target["reasons_needed"] in place."""
        current = target.get("reasons_needed")
        if not isinstance(current, list):
            current = list(current) if current else []
            target["reasons_needed"] = current
        seen = {" ".join(str(r).strip().lower().split()) for r in current}
        if isinstance(new_reasons, list):
            candidates = new_reasons
        elif new_reasons:
            candidates = [new_reasons]
        else:
            candidates = []
        for r in candidates:
            norm = " ".join(str(r).strip().lower().split())
            if norm and norm not in seen:
                current.append(r)
                seen.add(norm)

    def _merge_category_ids(target: dict, new_ids) -> None:
        """Append any of new_ids not already present onto
        target["category_ids"] in place. Used so a required_documents_json
        checklist item's category_ids survive even when its document_type
        canon-matches a doc the LLM (or another deterministic layer) already
        drafted under the same name — otherwise only reasons_needed would
        get merged in and the checklist's own category_ids would be
        silently dropped on the floor."""
        if not new_ids:
            return
        current = target.get("category_ids")
        if not isinstance(current, list):
            current = list(current) if current else []
            target["category_ids"] = current
        seen_ids = {str(c) for c in current}
        for c in new_ids:
            c = str(c)
            if c not in seen_ids:
                current.append(c)
                seen_ids.add(c)

    def _inject(candidates: list[dict], bypass_negative_gates: bool = False) -> None:
        for cand in candidates:
            # Ticket 4274: Title Fee Sheet (formerly labeled "Title
            # Invoice" internally -- renamed to match its real NQMF name,
            # see mandatory_docs()/_eligibility_category_doc_map's own
            # "title invoice" entries) ALWAYS goes through its own
            # evidence check, even on the bypass_negative_gates=True path
            # below -- eligibility_required_docs()'s own "title invoice"
            # category entry (sourced from the eligibility engine's
            # "Minimum Required Documents" check) is the EXACT mechanism
            # responsible for the ticket's reported over-ask (flagged
            # required on every one of the 4 UAT loans; underwriter never
            # asked for it on any) precisely because it used to ride the
            # bypass path unconditionally. This is a narrow, explicit
            # carve-out for this one document type, not a general
            # exception to bypass_negative_gates' own reasoning (which
            # remains correct for every other authoritative eligibility-
            # required doc type).
            #
            # EXCEPTION (14 Dec 2026, run 59ff001e/b15a5c00): this evidence
            # gate does NOT apply to required_documents_floor()'s own
            # candidates. That function's docstring is explicit that every
            # item on the loan's own Submission Requirements checklist
            # (required_documents_json) is "guaranteed to be floor-injected
            # ... regardless of" this run's own guideline reasoning -- a
            # stronger, more specific, per-loan-itemized authoritative
            # signal than eligibility_required_docs()'s generic "minimum
            # required document category" list (the actual source of the
            # confirmed Ticket 4274 over-ask). Live-reproduced: a real run
            # whose checklist marked "Title Fee Sheet or Smart Fee" as
            # pending had the item silently vanish with zero trace in the
            # final 32 conditions, solely because no title-fee-shaped
            # document happened to be in the manifest yet -- exactly the
            # scenario a document REQUEST exists to cover. Marked via the
            # private `_submission_checklist_authoritative` key
            # required_documents_floor() sets on its own candidates only;
            # popped here so it never leaks into the final document
            # request.
            is_submission_checklist_item = cand.pop(
                "_submission_checklist_authoritative", False
            )
            if (
                canon(cand.get("document_type") or "") == "title fee sheet"
                and not flags.get("has_title_invoice_evidence")
                and not is_submission_checklist_item
            ):
                continue
            # Round-5 UAT (2 Dec 2026): a second, narrow carve-out of the
            # same shape. The eligibility engine's "profit and loss"
            # required_doc_category (see _eligibility_category_doc_map
            # above, MC-0521 "Alt Doc Expense Letter or P&L") names a
            # generic alt-doc condition that bundles TWO acceptable
            # alternatives, not a P&L-specific requirement -- confirmed via
            # data/guidelines.md's BUSINESS BANK STATEMENTS (ALT DOC)
            # section, whose 3 calculation options are a flat 50% expense
            # ratio (no extra document at all), a P&L-based ratio, or a
            # third-party Expense Statement/Letter. Unconditionally
            # flooring "Profit and Loss" here for a borrower who actually
            # qualified on 12-month business bank statements was confirmed
            # as a real over-ask ("the underwriter asked for an expense
            # letter, not a P&L") -- derive_income_docs()'s own
            # "bank statement" branch already asks for the right generic
            # analysis document (Non QM Bank Statement Analysis Worksheet)
            # without committing to a specific sub-method, so skip this
            # candidate rather than let it bypass _BANK_STATEMENT_SUPPRESSED
            # (which already lists "profit and loss" for exactly this
            # reason on every other path).
            if (
                canon(cand.get("document_type") or "") == "profit and loss"
                and flags.get("is_bank_statement")
            ):
                continue
            # candidate may itself be gated out — UNLESS bypass_negative_gates
            # is set, which is used for eligibility_required_docs(): those
            # candidates are authoritative, program-specific requirements
            # straight from the eligibility engine's own pass/fail rule
            # evaluation, not generic LLM over-requests, so they shouldn't
            # be silently dropped by the broad heuristic negative gates
            # (e.g. _BANK_STATEMENT_SUPPRESSED normally drops "Profit and
            # Loss" for bank-statement-qualified borrowers as a reasonable
            # general heuristic — but if THIS program's eligibility
            # evaluation explicitly requires P&L anyway, that authoritative
            # signal should win). Confirmed via multi-loan audit
            # (_multi_input_audit.py): niccum/pisa are bank-statement
            # self-employed borrowers whose Profit and Loss requirement was
            # being silently eaten by this exact gate on every run.
            if not bypass_negative_gates:
                gated, _ = apply_negative_gates([cand], flags)
                if not gated:
                    continue
            key = canon(cand.get("document_type") or "")
            if key and key not in existing:
                docs.append(dict(cand, source_module="deterministic"))
                existing.add(key)
                existing_by_key[key] = docs[-1]
                injected.append(cand.get("document_type") or key)
            elif key and bypass_negative_gates:
                # A document under this canonical type was ALREADY drafted
                # (almost always the case for eligibility_required_docs()
                # candidates like Bank Statement / Profit and Loss / Business
                # License on any loan where that income type is actually in
                # play) — so the candidate itself is correctly not injected
                # as a duplicate. But eligibility_required_docs()'s whole
                # point is that these reasons come from the eligibility
                # engine's own authoritative per-program pass/fail
                # evaluation ("Program eligibility requires bank-statement
                # income documentation" for THIS specific qualifying
                # program), not generic guideline text — silently dropping
                # that reasoning just because a doc already existed under
                # this name loses the one signal that made this doc
                # authoritative rather than just LLM-guessed. Merge it into
                # the existing doc's reasons_needed instead (specifications
                # are left alone — those get wholesale-replaced by
                # apply_guideline_canonicalization()'s canonical library
                # right after this runs, so injecting eligibility-specific
                # spec text here would just be discarded anyway).
                target = existing_by_key.get(key)
                if target is not None:
                    _merge_reasons(target, cand.get("reasons_needed"))
                    _merge_category_ids(target, cand.get("category_ids"))

    _inject(mandatory_docs())
    _inject(conditional_docs(flags))
    _inject(derive_income_docs(scenario_summary))
    _inject(eligibility_required_docs(scenario_summary), bypass_negative_gates=True)
    _inject(required_documents_floor(scenario_summary), bypass_negative_gates=True)

    # Round-7 UAT follow-up (10 Dec 2026, live-reproduced on PROD after the
    # first round-7 fix landed, round5_loan2): conditional_docs()'s own
    # is_dscr-block suppression (see its module comment) only stops the
    # DETERMINISTIC FLOOR from double-asking when it floors both documents
    # itself in the same call -- it has no visibility into a per-module LLM
    # (steps 01-07) independently proposing "Current Lease Agreement" (or
    # "Rental Income Calculations Worksheet") from its OWN guideline
    # reading, which enters `docs` via the LLM merge BEFORE this function's
    # first apply_negative_gates pass even runs (and that pass only
    # consults real submitted-document evidence via
    # has_appraisal_rent_schedule, not "will Form 1007 also be asked
    # for"). Confirmed live on round5_loan2 (prod): module 02 proposed
    # "Current Lease Agreement" AND "Rental Income Calculations
    # Worksheet" independently; the deterministic floor's own "FNMA Form
    # 1007" floored separately; neither LLM doc was caught by the
    # evidence-based gate since no appraisal rent-schedule evidence had
    # actually been submitted yet -- the exact same "two asks for one
    # either/or requirement" bug, just arriving via the LLM path instead
    # of the floor-vs-floor collision the first round-7 fix addressed.
    #
    # IMPORTANT carve-out (caught live on round5_loan4 before this landed
    # -- a real regression of SBIQ-4275, which this exact loan's manifest
    # genuinely has a "Rental Agreement" document for): a real, submitted
    # lease is NEVER an over-ask and must keep surfacing/linking even when
    # Form 1007 is also being floored/proposed -- see
    # _has_submitted_lease's docstring. Only a SPECULATIVE lease/worksheet
    # ask with no real document behind it gets dropped in favor of Form
    # 1007 alone; "Rental Income Calculations Worksheet" has no such
    # carve-out (never a real borrower-submitted document, see
    # _RENT_SCHEDULE_SUPPRESSED's own comment).
    if any(canon(dr.get("document_type") or "") == "fnma form 1007" for dr in docs):
        has_real_lease = _has_submitted_lease(scenario_summary)
        kept: list[dict] = []
        for dr in docs:
            dt_canon = canon(dr.get("document_type") or "")
            if dt_canon in _RENT_SCHEDULE_SUPPRESSED and not (
                dt_canon in ("rental agreement", "lease agreement") and has_real_lease
            ):
                removed.append(dr.get("document_type") or "")
            else:
                kept.append(dr)
        docs = kept

    # Final cross-source consolidation pass (17 Dec 2026 dashboard over-ask
    # audit): rerun _consolidate_duplicates() now that every injection
    # source (LLM merge, mandatory_docs, conditional_docs,
    # derive_income_docs, eligibility_required_docs,
    # required_documents_floor) has had its turn -- the one inside
    # apply_negative_gates() above only ever saw the LLM-merged docs at the
    # very start, before any floor had injected its own candidates, so a
    # duplicate pair sourced from two different injection calls (e.g.
    # "Business License" from one floor, "Proof Self Employment" from
    # another) would never have met each other until now. See
    # _consolidate_duplicates()'s own docstring for the confirmed real-loan
    # cases this catches.
    docs, final_consolidated = _consolidate_duplicates(docs)
    removed.extend(final_consolidated)

    stats = {
        "flags": flags,
        "removed": removed,
        "injected": injected,
    }
    return docs, stats


# ---------------------------------------------------------------------------
# Layer 4: Spec canonicalization (Credit Report core specs)
# ---------------------------------------------------------------------------
#
# The per-module LLM steps (01-07) regenerate a Credit Report document's
# `specifications` list from scratch every run, in fresh natural-language
# wording each time — even though the underlying set of *concepts* being
# requested (tri-merge, all-borrowers, scores, tradelines, mortgage
# history, inquiries/public-records/collections, recency, public-record
# search certification, credit-reference verification) is fixed by
# guideline requirements and doesn't actually vary by loan. This produces
# spec-count and spec-wording drift across reruns of the SAME loan file
# (observed via _segoviano_consistency.py: 9/9/11 specs across 3 identical
# reruns, with 3+ distinct phrasings of the same "must show tradelines"
# concept — see plans/... consistency investigation).
#
# mandatory_docs()'s Credit Report floor (Layer 1) can't fix this: it only
# INJECTS the doc when it's entirely missing, and Credit Report is
# virtually always already present from the LLM merge, so the floor's
# fixed specs never actually get used.
#
# canonicalize_credit_report_specs() instead rewrites any spec matching a
# known concept's keyword set into ONE fixed canonical wording (collapsing
# duplicates/splits across the concept), and injects the concept if the
# LLM omitted it entirely this run — while leaving any spec that doesn't
# match a known concept (e.g. a dynamic "credit report already on file,
# dated X" note) untouched, since that carries genuinely loan-specific
# information the canon list can't predict. This does NOT change
# satisfaction logic (run_satisfaction_pass / _llm_check_specs still decide
# satisfied-vs-remaining against the extracted fields) — it only
# stabilizes the *wording and presence* of what's being asked for, so the
# same underlying requirement reads identically every run.
# ---------------------------------------------------------------------------

_CREDIT_REPORT_SPEC_CONCEPTS: list[tuple[str, tuple[str, ...], str]] = [
    (
        "tri_merge",
        ("tri-merge", "tri merge", "three bureaus", "three major bureaus"),
        "Must be a tri-merge or Residential Mortgage Credit Report (RMCR) "
        "from all three bureaus (Experian, TransUnion, Equifax)",
    ),
    (
        "all_borrowers",
        ("all borrowers", "each borrower"),
        "Must include and identify all borrowers on the loan",
    ),
    (
        "credit_scores",
        ("credit score",),
        "Must show credit scores from all three bureaus (representative "
        "score is the middle of three, or the lower of two, per "
        "underwriting guidelines)",
    ),
    (
        "tradelines",
        ("tradeline", "trade line"),
        "Must show complete tradeline details, including payment history "
        "and account status, for all listed accounts",
    ),
    (
        "mortgage_history",
        ("mortgage history", "mortgage account"),
        "Must show mortgage history for the subject property and any "
        "other properties owned, if available",
    ),
    (
        "adverse_items",
        ("inquir", "public record", "collection", "charge-off", "charge off",
         "dispute", "alert"),
        "Must show credit inquiries within the most recent 90 days, plus "
        "any public records, collections, charge-offs, disputes, and "
        "fraud alerts",
    ),
    (
        "recency",
        ("recency", "dated within", "age of documentation"),
        "Must be dated within the allowed recency window per the Age of "
        "Documentation Policy",
    ),
    (
        "public_record_search_certification",
        ("public record search", "cities where borrower", "city where borrower"),
        "Must certify results of public record searches for each city "
        "where the borrower has resided in the last 2 years",
    ),
    (
        "credit_reference_verification",
        ("credit reference",),
        "Must include verification of all credit references provided on "
        "the loan application",
    ),
    (
        "ssn_identification",
        ("social security number", "social security"),
        "Must show a valid Social Security Number for each borrower, "
        "matching the loan application",
    ),
]


def _spec_item_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    return str((item or {}).get("specification", "") or "")


def canonicalize_credit_report_specs(dr: dict) -> None:
    """Rewrite this Credit Report document request's `specifications` list
    in place: collapse any spec(s) matching a known concept's keywords
    into ONE fixed canonical wording, and inject the concept even if it
    was omitted entirely this run (Credit Report core requirements don't
    vary by loan). Specs that don't match any known concept are preserved
    unchanged (and kept after the canonical core) so genuinely dynamic/
    loan-specific notes aren't lost."""
    _canonicalize_specs_with_concepts(dr, _CREDIT_REPORT_SPEC_CONCEPTS, force_inject=True)


# ---------------------------------------------------------------------------
# Layer 4b: Spec canonicalization for the remaining doc types NOT covered by
# the guideline-sourced library (Layer 4c, below)
# ---------------------------------------------------------------------------
#
# This originally covered 15 doc types via REWRITE-ONLY hand-picked concept
# keywords inferred from a handful of observed LLM output samples. As of
# the guideline-sourced rebuild (Layer 4c below — see
# _guideline_spec_extraction.py and data/canonical_doc_specs.json), 12 of
# those 15 are now handled by the stronger, guideline-VERIFIED deterministic
# layer instead (appraisal report, flood hazard determination, hazard
# insurance, irs 4506-c authorization, title commitment, verification of
# mortgage, government id, borrower certification as to business purpose,
# rental agreement, rental income calculations worksheet, owner occupancy
# certification, personal bank statements).
#
# Previously held 3 doc types (UCDP SSR, Payoff Statement, Deed of Trust)
# that had no dedicated data/guidelines.md section (they're closing-
# mechanics/execution documents rather than underwriting-policy topics) and
# so ran in REWRITE-ONLY mode (rewrite what the LLM already generated;
# don't force-inject). That meant any concept the LLM's freeform draft
# didn't happen to mention that run silently never appeared, producing real
# run-to-run content drift (confirmed via 5x reruns: UCDP SSR item count/
# wording varied wildly, 2 to 6 completely different items).
#
# Fixed by migrating this same hand-curated concept content into
# data/canonical_doc_specs.json (all items condition=None/universal, tagged
# "note": "hand-curated: no dedicated guidelines.md section exists...") so
# apply_guideline_canonicalization() now wholesale-replaces these 3 types
# too, same as every other covered type. This dict is now empty; kept (with
# apply_other_doc_spec_canonicalization() below) as a no-op fallback for any
# future doc type discovered to need rewrite-only treatment.
# ---------------------------------------------------------------------------

_OTHER_DOC_SPEC_CONCEPTS: dict[str, list[tuple[str, tuple[str, ...], str]]] = {}


def _canonicalize_specs_with_concepts(
    dr: dict,
    concepts: list[tuple[str, tuple[str, ...], str]],
    force_inject: bool,
) -> None:
    """Shared implementation for both Credit Report (force_inject=True)
    and the 15 other doc types (force_inject=False, rewrite-only — see
    module comment above for why these two modes differ).

    Matches each concept against the ORIGINAL spec text independently
    (rather than removing items as each concept is processed) so that a
    single LLM sentence covering TWO concepts at once (e.g. "Must include
    all pages, addenda, and required photographs...", which mentions both
    "all pages" and "photographs") correctly contributes to BOTH concepts'
    canonical lines instead of only the first one to match in iteration
    order — confirmed via testing against real Appraisal Report specs
    where a sequential remove-as-you-go approach silently dropped one of
    two concepts merged into a single LLM sentence."""
    specs = dr.get("specifications")
    if not isinstance(specs, list):
        specs = []

    original = list(specs)
    lowered = [_spec_item_text(s).lower() for s in original]
    consumed: set[int] = set()
    canonical: list[str] = []

    for _key, keywords, canonical_text in concepts:
        matched_idxs = [i for i, low in enumerate(lowered) if any(kw in low for kw in keywords)]
        if matched_idxs:
            canonical.append(canonical_text)
            consumed.update(matched_idxs)
        elif force_inject:
            canonical.append(canonical_text)

    leftover = [s for i, s in enumerate(original) if i not in consumed]
    dr["specifications"] = canonical + leftover


def apply_credit_report_canonicalization(docs: list[dict], canonical_fn=None) -> int:
    """Apply canonicalize_credit_report_specs() to every Credit Report
    document request in `docs` (mutates in place). Returns the number of
    documents touched."""
    def canon(name: str) -> str:
        n = (name or "").strip().lower()
        return canonical_fn(n) if canonical_fn else n

    touched = 0
    for dr in docs:
        if canon(dr.get("document_type") or "") == "credit report":
            canonicalize_credit_report_specs(dr)
            touched += 1
    return touched


# ---------------------------------------------------------------------------
# Layer 4c: Guideline-sourced deterministic specifications
# ---------------------------------------------------------------------------
#
# Everything above (Layers 4/4b) infers canonical specs by reverse-
# engineering a handful of observed LLM output samples — necessarily
# incomplete, and risky to force-inject broadly since we can't always tell
# which parts of an inferred concept are truly universal vs. loan-specific.
#
# This layer instead goes to the actual source of truth: data/guidelines.md
# (the NQMF Underwriting Guidelines). data/canonical_doc_specs.json is
# built OFFLINE by _guideline_spec_extraction.py, which:
#   1. Pulls the verbatim guideline section(s) for each canonical doc type
#      (tools/guideline_reader.py).
#   2. Runs an extraction prompt against that text 10 times (temperature>0,
#      for attention-coverage robustness — the source text itself is fixed,
#      so this catches items an individual pass might have missed) asking
#      for every specific, individually-checkable requirement, each tagged
#      with a machine-readable "condition" (e.g. "occupancy=NOO",
#      "property_units=5-8", "program=DSCR") or null if universal.
#   3. Synthesizes the 10 runs into one deduplicated master list, verified
#      against the source text.
#
# At runtime, _resolve_condition() below evaluates each item's condition
# against this scenario's flags:
#   - condition is null (universal)              -> always include
#   - condition resolves definitively True/False  -> include/exclude
#   - condition can't be resolved from our flags  -> exclude (safe default
#     for "=" branch-specific content we can't verify applies) UNLESS it's
#     a "!=" exception clause, in which case we default to True (assume the
#     rare exception doesn't apply, keep the otherwise-universal item).
#
# Unlike Layers 4/4b, this REPLACES `specifications` wholesale for covered
# doc types (no keyword-matching against the LLM's freeform text at all) —
# since the content is now guideline-verified rather than sample-inferred,
# there's no need to preserve/merge whatever the LLM happened to generate
# this run. This is what gives these 14 doc types true 100% wording+content
# consistency across reruns of the same loan, and correct (not just
# consistent) branching across different loan types.
# ---------------------------------------------------------------------------

import json as _json
import os as _os
import re as _re

_GUIDELINE_SPECS_PATH = _os.path.join(
    _os.path.dirname(_os.path.dirname(__file__)), "data", "canonical_doc_specs.json"
)
_guideline_specs_cache: dict | None = None


def _load_guideline_specs() -> dict:
    global _guideline_specs_cache
    if _guideline_specs_cache is None:
        try:
            with open(_GUIDELINE_SPECS_PATH, "r", encoding="utf-8") as f:
                _guideline_specs_cache = _json.load(f)
        except (OSError, _json.JSONDecodeError):
            _guideline_specs_cache = {}
    return _guideline_specs_cache


_MASTERLIST_PATH = _os.path.join(
    _os.path.dirname(_os.path.dirname(__file__)), "data", "conditions_masterlist.json"
)
_masterlist_conditions_cache: dict | None = None


def _load_masterlist_conditions() -> dict:
    global _masterlist_conditions_cache
    if _masterlist_conditions_cache is None:
        try:
            with open(_MASTERLIST_PATH, "r", encoding="utf-8") as f:
                data = _json.load(f)
            _masterlist_conditions_cache = {c["id"]: c for c in data.get("conditions", [])}
        except (OSError, _json.JSONDecodeError, KeyError, TypeError):
            _masterlist_conditions_cache = {}
    return _masterlist_conditions_cache


_GUIDELINES_MD_PATH = _os.path.join(
    _os.path.dirname(_os.path.dirname(__file__)), "data", "guidelines.md"
)
_guidelines_page_index_cache: dict[str, int] | None = None

# data/guidelines.md is a markdown conversion of the real PDF underwriting
# guidelines, and the conversion kept the PDF's own page-footer text verbatim
# ("Page **N** of **130**") at a fixed, strictly increasing cadence (one per
# page, 130 total) -- this is what lets us recover a real page number for a
# citation instead of guessing one. Calibrated against the document's own
# table of contents (e.g. "ZERO TOLERANCE – FRAUD .... 11" in the TOC; the
# body's "ZERO TOLERANCE – FRAUD" heading is the first heading AFTER the
# "Page 10 of 130" footer -- confirmed on >10 TOC/body pairs): content
# appearing after a "Page N of 130" footer is on page N+1, not page N (the
# footer marks the END of page N).
_GUIDELINES_PAGE_FOOTER_RE = _re.compile(r"Page \*\*(\d+)\*\* of \*\*\d+\*\*")
# A section heading in the body is rendered as a bold run starting the line
# (optionally after a "- " bullet marker), e.g. "**CREDIT REPORT** " or
# "- **Personal Guaranty** " -- trailing text after the closing ** (seen on
# a few headings, e.g. "**LIMITED TRADELINES**  • Flex Select") and an
# optional trailing colon inside the bold run (e.g. "**ELIGIBLE
# TRADELINES:**") are both tolerated and stripped.
_GUIDELINES_BODY_HEADING_RE = _re.compile(
    r"^\s*(?:[-•]\s*)?\*\*([A-Za-z0-9][A-Za-z0-9 ,.\-–/&()'\u2019]{1,100}?):?\*\*"
)
# The table of contents lists every heading (including ones too minor to get
# their own bold run in the body) as "HEADING .......... PAGE", used as a
# fallback for any heading the body pass above doesn't resolve.
_GUIDELINES_TOC_LINE_RE = _re.compile(
    r"^\|?\s*\*{0,2}([A-Za-z0-9][A-Za-z0-9 ,.\-–/&()'\u2019:]*?)\s*\.{3,}\s*(\d+)\*{0,2}\|?\s*$"
)


def _normalize_guideline_heading(heading: str) -> str:
    """Case- and whitespace-insensitive key for matching a heading string
    as cited in data/canonical_doc_specs.json / doc_rules.py's hardcoded
    citations against however it's actually rendered in guidelines.md's
    body text or table of contents (which sometimes carries doubled
    internal whitespace from the original PDF's own line-wrapping)."""
    return _re.sub(r"\s+", " ", heading.strip().upper()).rstrip(":")


def _load_guidelines_page_index() -> dict[str, int]:
    """Builds (once, cached) a map of every underwriting-guidelines section
    heading this file might cite -> the real PDF page number it's on,
    normalized via _normalize_guideline_heading() for lookup. Body-text
    bold headings are tried first (the heading's own page, where it
    actually starts); the table of contents is the fallback for headings
    with no standalone bold run in the body. Returns {} (not a crash, not
    a fabricated page) if guidelines.md can't be read -- every caller
    treats a missing page number as "cite without one," never a guess."""
    global _guidelines_page_index_cache
    if _guidelines_page_index_cache is not None:
        return _guidelines_page_index_cache
    index: dict[str, int] = {}
    try:
        with open(_GUIDELINES_MD_PATH, "r", encoding="utf-8") as f:
            lines = f.read().split("\n")
    except OSError:
        _guidelines_page_index_cache = index
        return index

    page_markers: list[tuple[int, int]] = []
    for i, line in enumerate(lines):
        m = _GUIDELINES_PAGE_FOOTER_RE.match(line.strip())
        if m:
            page_markers.append((i, int(m.group(1))))

    def _page_for_line(line_idx: int) -> int:
        page = 1
        for marker_idx, marker_num in page_markers:
            if marker_idx < line_idx:
                page = marker_num + 1
            else:
                break
        return page

    # Pass 1: body bold headings (most specific -- the heading's actual page).
    for i, line in enumerate(lines):
        m = _GUIDELINES_BODY_HEADING_RE.match(line)
        if m:
            key = _normalize_guideline_heading(m.group(1))
            index.setdefault(key, _page_for_line(i))

    # Pass 2: table-of-contents dotted-leader lines, for anything pass 1
    # missed (minor sub-headings with no standalone bold run in the body).
    for line in lines:
        m = _GUIDELINES_TOC_LINE_RE.match(line.strip())
        if m:
            key = _normalize_guideline_heading(m.group(1))
            index.setdefault(key, int(m.group(2)))

    _guidelines_page_index_cache = index
    return index


def _guidelines_page_for_heading(heading: str) -> int | None:
    """Real guidelines.md PDF page number for one section heading, or None
    if it can't be confirmed -- never a guess, see _load_guidelines_page_index."""
    if not heading:
        return None
    return _load_guidelines_page_index().get(_normalize_guideline_heading(heading))


def _guideline_citation(*headings: str) -> str:
    """Human-readable "NQM Funding, LLC Underwriting Guidelines: ..."
    citation for one or more data/guidelines.md section headings, each
    suffixed with its real page number (e.g. "CREDIT REPORT (p. 42)") when
    one can be confirmed. A heading with no confirmed page is cited by name
    alone -- an absent page number is always honest, never fabricated.
    Multiple headings are joined with "; ", same convention as the
    pre-existing (pre-page-number) citations this replaces."""
    parts = []
    for h in headings:
        page = _guidelines_page_for_heading(h)
        parts.append(f"{h} (p. {page})" if page else h)
    return "NQM Funding, LLC Underwriting Guidelines: " + "; ".join(parts)


# A handful of masterlist conditions have no `description` text at all, or
# one so short/truncated it reads as a dangling fragment rather than a real
# sentence (the source spreadsheet's `description` column was apparently
# meant to be filled in dynamically per-loan in a few cases, e.g. "For
# years:" with nothing after the colon) -- hand-written, human-readable
# fallbacks for just these. Confirmed as of 7 Dec 2026 (every other
# masterlist id referenced anywhere in this file has a real, complete
# description) by scanning every MC-#### id this file or
# data/canonical_doc_specs.json actually cites for descriptions under 15
# characters.
_MASTERLIST_DESCRIPTION_FALLBACK = {
    "MC-0514": "Personal tax return transcripts for the required tax year(s) must be provided",
    "MC-0627": "A fully executed CA Broker Fee Agreement is required",
    "MC-0628": "A fully executed broker fee/compensation agreement disclosure is required",
    "MC-0629": "A fully executed IL Broker Fee Agreement is required",
    "MC-0678": "A Certificate of Occupancy is required for new construction properties, when required by the municipality",
}


def _masterlist_human_citation(condition_id: str) -> str:
    """Human-readable, frontend-safe citation for one
    data/conditions_masterlist.json condition.

    Deliberately does NOT surface the file path (not a reader-facing
    detail) or the raw `title` field, which is terse internal spreadsheet
    shorthand (e.g. "CORR:  Pricing", "WS-  Closing:  Initial CD Request-
    TO BE COMPLETED BY BROKER") -- instead uses the much more legible
    `description` field, which is the actual plain-English instruction
    text underwriters already see in the loan origination system. Added 7
    Dec 2026 per user request: "please make it human readable ... since
    we are pushing this to the front end it should be good.\""""
    conditions = _load_masterlist_conditions()
    record = conditions.get(condition_id)
    if not record:
        return f"NQM Funding, LLC Submission Requirements, Condition {condition_id}"
    # Hand-written overrides take priority -- these specific ids' raw
    # `description` text is known-bad (empty, or a dangling fragment like
    # "For years:"), not just missing.
    if condition_id in _MASTERLIST_DESCRIPTION_FALLBACK:
        text = _MASTERLIST_DESCRIPTION_FALLBACK[condition_id]
    else:
        text = (record.get("description") or "").strip()
    if not text:
        text = (record.get("title") or "").strip()
    return f"NQM Funding, LLC Submission Requirements, Condition {condition_id}: {text}"


# Condition keys resolvable from our scenario flags. Values are matched by
# substring against the (lowercased, space-normalized) raw condition value,
# since the guideline extraction's value spellings vary
# ("DSCR"/"dscr"/"non-DSCR"/"non_DSCR", "1-4"/"2-4", etc.).
def _resolve_atomic(key: str, raw_value: str) -> Any:
    """Return a callable(flags) -> Optional[bool] resolver for this key, or
    None if the key isn't one we can structurally resolve."""
    key = key.strip().lower()
    val = raw_value.strip().lower()

    if key == "program":
        if "non" in val and "dscr" in val:
            return lambda flags: not flags["is_dscr"]
        if "dscr" in val:
            return lambda flags: flags["is_dscr"]
        # P&L program sub-variants (added for the profit-and-loss guideline
        # coverage extension) — see income_doc_subtype in derive_flags.
        if "p&l" in val and "bank statement" in val:
            return lambda flags: flags.get("income_doc_subtype") == "p_and_l_bank_stmt_combo"
        if "p&l only" in val or "s/e full doc" in val:
            return lambda flags: (
                flags.get("income_doc_type") == "p_and_l"
                and flags.get("income_doc_subtype") != "p_and_l_bank_stmt_combo"
            ) or (flags.get("income_doc_type") == "full_doc" and flags.get("is_self_employed_borrower"))
        if "full documentation" in val or "full doc" in val:
            return lambda flags: flags.get("has_full_doc_income", False)
        return None

    if key == "borrower_type":
        if "foreign" in val:
            return lambda flags: flags.get("is_foreign_national")
        if "itin" in val:
            return lambda flags: flags.get("is_itin")
        if "self" in val:
            return lambda flags: flags.get("is_self_employed_borrower")
        return None

    if key == "income_type":
        if "self_employ" in val or "self-employ" in val:
            return lambda flags: flags.get("is_self_employed_borrower")
        return None

    # Drives "operating or partnership agreement"'s LLC-specific items
    # (see derive_flags' is_llc comment for the gap this closes).
    # "Partnership" has no distinct signal available yet, so it falls
    # through to the "unresolvable -> exclude" default below rather than
    # being guessed from the absence of an LLC flag.
    if key == "entity_type":
        if "llc" in val:
            return lambda flags: flags.get("is_llc", False)
        return None

    # Ticket 4278: data/canonical_doc_specs.json already carries several
    # "channel=Wholesale"/"channel=retail_or_wholesale"/"channel=correspondent"
    # conditions (compliance-agreement/business-rider specs) that were
    # silently unresolvable (no "channel" case existed here at all before
    # this) -- every one of them was being excluded regardless of the
    # loan's actual channel. Wiring this up is a free side-effect fix on
    # top of enabling the new wholesale-gated document floor (see
    # derive_flags' is_wholesale comment).
    if key == "channel":
        if "retail_or_wholesale" in val:
            return lambda flags: flags.get("is_retail", False) or flags.get("is_wholesale", False)
        if "wholesale" in val:
            return lambda flags: flags.get("is_wholesale", False)
        if "retail" in val:
            return lambda flags: flags.get("is_retail", False)
        if "correspondent" in val:
            return lambda flags: flags.get("is_correspondent", False)
        return None

    if key in ("occupancy", "occupancy_status"):
        if "primary" in val:
            return lambda flags: flags["is_owner_occupied"]
        if "invest" in val or "tenant" in val:
            return lambda flags: flags["is_noo"]
        return None

    if key == "loan_purpose":
        wants_purchase = "purchase" in val
        wants_refi = "refinance" in val or "refi" in val or "cash_out" in val or "cash-out" in val
        if wants_purchase and wants_refi:
            return lambda flags: flags["is_purchase"] or flags["is_refinance"]
        if wants_purchase:
            return lambda flags: flags["is_purchase"]
        if wants_refi:
            return lambda flags: flags["is_refinance"]
        return None

    if key == "loan_type":
        if "business_purpose" in val:
            return lambda flags: flags["is_noo"]
        return None

    if key in ("documentation_type", "doc_type"):
        if "full_doc" in val or "full_documentation" in val or "tax_returns_provided" in val:
            return lambda flags: flags.get("income_doc_type") == "full_doc"
        if "bank_statement" in val:
            return lambda flags: flags.get("income_doc_type") == "bank_statement"
        if "no_tax_returns" in val:
            return lambda flags: flags.get("income_doc_type") not in ("full_doc", "unknown")
        if val == "dscr" or "dscr" in val:
            return lambda flags: flags.get("income_doc_type") == "dscr"
        return None

    if key == "property_units":
        if "5-8" in raw_value or "5_8" in val:
            return lambda flags: flags["is_5_8_unit"]
        # "2-4" (multi-unit: duplex/triplex/fourplex) is a DISTINCT bucket
        # from "1-4" (any 1-to-4-unit residential property, i.e. everything
        # that isn't 5-8 units) — both values appear in
        # data/canonical_doc_specs.json (e.g. Appraisal Report's "Small
        # Residential Income Property form" spec is "property_units=2-4").
        # Previously both resolved identically to `not is_5_8_unit`, which
        # incorrectly matched a 1-unit SFR against the 2-4-unit-only
        # requirement — confirmed as an over-ask on all 3 UAT test loans
        # (engine accuracy report, 17 Nov 2026, PC-06: the 2-4-unit
        # appraisal-form requirement stayed open on every single-family
        # loan, since it can never be satisfied by an SFR appraisal).
        # Checked BEFORE "1-4" since "2-4" is the more specific match.
        if "2-4" in raw_value or "2_4" in val:
            return lambda flags: flags["is_multi_unit"]
        if "1-4" in raw_value or "1_4" in val:
            return lambda flags: not flags["is_5_8_unit"]
        # Exact single-unit match (e.g. "property_units=1") — distinct from
        # "1-4" above, which also includes 2-4-unit properties.
        if val.strip() == "1":
            return lambda flags: not flags["is_multi_unit"] and not flags["is_5_8_unit"]
        return None

    if key == "property_type":
        if "condo" in val:
            return lambda flags: flags["is_condo"]
        return None

    # Conditions gating on the DOCUMENT'S OWN primary use case (i.e. the
    # branch is essentially always true whenever this document type is
    # being requested at all, since the reason it's requested already
    # implies the condition) — default to True rather than excluding, since
    # excluding would drop near-universal content and the downstream
    # satisfaction pass will naturally no-op on any genuinely inapplicable
    # item.
    if key in ("flood_insurance_required",):
        # Previously hardcoded to always-True regardless of the loan's
        # actual flood determination — on all 3 real UAT test loans, this
        # left ~10 flood-insurance-specific requirements open on the Flood
        # Hazard Determination condition even when the certificate itself
        # showed the property was NOT in a flood zone (engine accuracy
        # report, 17 Nov 2026, PC-06). Now resolves from derive_flags'
        # "flood_insurance_required" (sourced from the loan XML's own
        # flood determination when present) — still defaults to True
        # (include the spec) when that's unresolved/unknown (None), only
        # excluding when POSITIVELY known False, so a loan file with no
        # flood section at all keeps today's conservative behavior.
        return lambda flags: flags.get("flood_insurance_required") is not False
    if key == "tradeline_requirement":
        if "standard" in val:
            return lambda flags: True
        if "limited" in val:
            return lambda flags: False
        return None

    # Gates a spec on whether the borrower's loan application (URLA/1003)
    # was itself submitted in this manifest -- see _has_loan_application's
    # docstring for why this exists (Credit Report's "credit references on
    # loan application" spec has nothing to check against without it).
    if key in ("loan_application_submitted", "reference_document"):
        return lambda flags: flags.get("has_loan_application", False)

    # Ticket 4277 EMD Check "either-or": "has_emd_evidence=false" gates the
    # "check has not yet cleared" spec OFF once a document showing the
    # deposit actually cleared is on file -- see derive_flags'
    # has_emd_evidence comment. "=true"/"=false" both handled (only
    # "=false" is used in data/canonical_doc_specs.json today, but support
    # both for completeness/symmetry with every other boolean flag here).
    if key == "has_emd_evidence":
        wants_true = val in ("true", "1", "yes")
        return (lambda flags: flags.get("has_emd_evidence", False) is wants_true)

    return None


def _resolve_single_clause(clause: str) -> Any:
    """Parse one atomic 'key OP value' clause. Returns a callable
    (flags) -> Optional[bool], or a constant-None-returning callable if
    unresolvable."""
    m = _re.match(r"^\s*([A-Za-z_][A-Za-z0-9_ ]*?)\s*(!=|=)\s*(.+?)\s*$", clause)
    if not m:
        return lambda flags: None
    key, op, value = m.group(1), m.group(2), m.group(3)
    resolver = _resolve_atomic(key, value)
    if resolver is None:
        # Unresolvable key: for "!=" (exception) clauses, default to True
        # (assume the rare exception doesn't apply); for "=" (branch-
        # specific) clauses, default to None (can't verify, exclude).
        return (lambda flags: True) if op == "!=" else (lambda flags: None)

    if op == "!=":
        return lambda flags: (None if resolver(flags) is None else not resolver(flags))
    return resolver


def _split_top_level(s: str, sep: str) -> list[str]:
    return [p.strip() for p in s.split(sep) if p.strip()]


def _resolve_condition(condition: str | None, flags: dict) -> bool:
    """Return True if this item should be included for the given scenario
    flags, False otherwise. condition=None (universal) always resolves
    True. Unresolvable conditions resolve False (excluded) — see
    _resolve_single_clause for the "!=" exception-clause default-True
    carve-out."""
    if not condition:
        return True
    condition = condition.strip()
    # Numeric-threshold / file-state-dependent operators aren't loan-
    # structure facts we can safely resolve here (they depend on values
    # like an actual DSCR ratio, months of housing history, appraisal age,
    # etc. that live in extracted document data, not scenario flags) —
    # treat any clause set containing one as unresolvable as a whole.
    if any(op in condition for op in (">=", "<=", "<", ">")):
        return False

    and_clauses = _split_top_level(condition, " AND ")
    results: list[Any] = []
    for clause in and_clauses:
        inner = clause[1:-1] if (clause.startswith("(") and clause.endswith(")")) else clause
        # Handle OR-groups whether or not they're wrapped in parens — the
        # newer (w2/paystub/VOE/etc.) extraction batch emits bare
        # "a=1 OR b=2" without parens, unlike the original 14-doc-type batch.
        if " OR " in inner:
            or_clauses = _split_top_level(inner, " OR ")
            sub = [_resolve_single_clause(c)(flags) for c in or_clauses]
            if any(r is True for r in sub):
                results.append(True)
            elif all(r is False for r in sub):
                results.append(False)
            else:
                results.append(None)
        else:
            results.append(_resolve_single_clause(clause)(flags))

    if any(r is None for r in results):
        return False
    return all(results)


_presence_classification_cache: dict[str, str] | None = None

# Human-readable phrasing for each scenario flag, used to translate
# derive_flags()' internal boolean names (e.g. "is_wholesale") into plain
# English for the presence_requirement() clause pushed to the frontend --
# never surface a raw flag/variable name to a reader who isn't an engineer.
_FLAG_HUMAN_LABEL: dict[str, str] = {
    "is_wholesale": "wholesale/TPO (broker or correspondent) transactions",
    "is_retail": "retail-originated transactions",
    "is_correspondent": "correspondent-channel transactions",
    "is_llc": "loans vested in an LLC",
    "is_noo": "non-owner-occupied (investment) properties",
    "is_owner_occupied": "owner-occupied properties",
    "is_purchase": "purchase transactions",
    "is_refinance": "refinance transactions",
    "is_new_construction": "new construction properties",
    "is_condo": "condominium properties",
    "is_multi_unit": "multi-unit properties",
    "is_5_8_unit": "5-8 unit properties",
    "is_dscr": "DSCR (investor cash flow) loans",
    "is_bank_statement": "bank statement income programs",
    "is_self_employed_borrower": "self-employed borrowers",
    "is_foreign_national": "foreign national borrowers",
    "is_permanent_resident": "permanent resident alien borrowers",
    "is_itin": "ITIN borrowers",
    "has_gift": "loans using gift funds",
    "has_reo": "borrowers with other real estate owned",
    "has_asset_statement": "loans with asset statements on file",
    "has_bank_statement_income": "borrowers qualifying with bank statement income",
    "has_wage_or_1099_income": "borrowers with wage or 1099 income",
    "has_full_doc_income": "full documentation income",
    "has_large_deposits": "accounts with large deposits that need to be sourced",
    "has_emd_evidence": "transactions with earnest money deposit evidence on file",
    "has_mortgage_statement_evidence": "borrowers with an existing mortgage on file",
    "has_rent_free_letter": "borrowers living rent-free",
    "has_appraisal_rent_schedule": "appraisals that already include a rent schedule",
    "has_title_invoice_evidence": "files that already have title invoice evidence on file",
    "flood_insurance_required": "properties located in a flood zone",
    "appraisal_different_lender": "appraisals transferred from a different lender",
    "has_any_income_data": "loans with income data on file",
    "has_loan_application": "loans with a loan application on file",
    "current_residence_basis": "the borrower's current residence situation",
}


def _humanize_triggers(triggers: list[str]) -> str:
    """Translate a list of "flag_name=True"/"flag_name=False" internal
    trigger strings into a plain-English scenario description, de-duped
    and order-preserved."""
    phrases: list[str] = []
    for t in triggers:
        flag, _, val = t.partition("=")
        label = _FLAG_HUMAN_LABEL.get(flag, flag.replace("_", " "))
        phrases.append(label if val != "False" else f"anything other than {label}")
    seen: set[str] = set()
    uniq: list[str] = []
    for p in phrases:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return " or ".join(uniq)


def _build_presence_classification() -> dict[str, str]:
    """For every canonical doc_type, classify WHEN it is actually injected
    into a real loan's document_requests -- computed live from the actual
    code paths that produce document_requests (never hand-maintained, so it
    can't silently drift from real pipeline behavior as scenarios change):

      1. mandatory_docs() -- the genuinely unconditional floor, injected on
         every single loan regardless of scenario.
      2. conditional_docs(flags) -- scenario-gated. Classified by flipping
         each boolean scenario flag one at a time off an all-default
         baseline and recording which doc types appear/disappear (a few
         items in conditional_docs() are actually unconditional themselves
         -- present in the all-flags-default baseline -- and get folded
         into the "always required" bucket too, e.g. Appraisal Delivery
         Confirmation).
      3. _eligibility_category_doc_map() -- gated by whether THIS loan's own
         eligibility engine output (eligibility.json) flags a specific
         category as a Minimum Required Document. Not derivable from a
         fixed flag; varies loan-to-loan by qualifying program.
      4. _income_docs_for_entry() -- gated by the borrower's resolved income
         documentation type (bank statement / P&L / 1099 / asset / full-doc
         self-employed / full-doc wage-earner).

    Anything left over has no deterministic positive trigger anywhere in
    this codebase -- it is only ever produced when an LLM module judges it
    relevant to that specific loan's facts (e.g. Business Narrative, Proof
    Self Employment). Added 7 Dec 2026 per user request: "are those always
    present? ... can we append it [to the guideline reference] that it is
    present due to x scenario.\"

    Keys are run through the SAME canonical-name resolution
    (tools.merger_tools._canonical_doc_type) used everywhere else a
    document_type gets grouped/matched -- e.g. mandatory_docs() emits the
    literal string "Government-Issued Photo ID" but data/
    canonical_doc_specs.json's (and every real document_request's) true
    canonical key is "government id"; without resolving through the same
    alias map here too, lookups for any doc type whose _doc()-call literal
    differs from its post-alias canonical key would silently miss and fall
    through to the "no deterministic trigger" default -- wrong for a type
    that actually IS unconditionally required. Imported lazily (not at
    module top-level) since tools.merger_tools imports tools.doc_rules
    functions itself -- see merge_document_requests()'s own local import of
    apply_guideline_canonicalization et al. for the established pattern."""
    from tools.merger_tools import _canonical_doc_type as _canon

    result: dict[str, str] = {}

    always_required_note = (
        "Required for every loan, regardless of scenario \u2014 part of NQM "
        "Funding, LLC's unconditional submission floor."
    )
    for d in mandatory_docs():
        result[_canon(d["document_type"])] = always_required_note

    base_flags = derive_flags({})
    bool_flags = [k for k, v in base_flags.items() if isinstance(v, bool)]

    def _doc_set(flags: dict) -> set[str]:
        return {_canon(d["document_type"]) for d in conditional_docs(flags)}

    baseline = _doc_set(dict(base_flags))
    for key in baseline:
        result.setdefault(key, always_required_note)

    trigger_map: dict[str, list[str]] = {}
    for flag in bool_flags:
        flags = dict(base_flags)
        flags[flag] = not base_flags[flag]
        docs_on = _doc_set(flags)
        for key in docs_on - baseline:
            trigger_map.setdefault(key, []).append(f"{flag}=True")
        for key in baseline - docs_on:
            trigger_map.setdefault(key, []).append(f"{flag}=False")
    for key, triggers in trigger_map.items():
        result.setdefault(key, f"Required only for {_humanize_triggers(triggers)}.")

    for cat_key, doc in _eligibility_category_doc_map().items():
        key = _canon(doc["document_type"])
        result.setdefault(key, (
            f"Required when this loan's eligibility and documentation review "
            f"identifies it as needed for the specific loan program "
            f'(category: "{cat_key.title()}").'
        ))

    income_patterns = [
        ("bank statement income", "bank statement", "wage earner"),
        ("profit & loss (P&L) income", "profit and loss cpa", "self employed"),
        ("1099 income", "1099", "wage earner"),
        ("asset-based qualification", "asset", "wage earner"),
        ("full documentation income for a self-employed borrower", "full documentation", "self employed"),
        ("full documentation income for a wage-earning (W-2) borrower", "full documentation", "wage earner"),
    ]
    for label, resolved_doc, borrower_type in income_patterns:
        for d in _income_docs_for_entry(resolved_doc, borrower_type):
            key = _canon(d["document_type"])
            result.setdefault(key, f"Required when the borrower qualifies using {label}.")

    return result


def _presence_classification() -> dict[str, str]:
    global _presence_classification_cache
    if _presence_classification_cache is None:
        _presence_classification_cache = _build_presence_classification()
    return _presence_classification_cache


_canonical_display_name_cache: dict[str, str] | None = None


def _build_canonical_display_names() -> dict[str, str]:
    """Reverse map: canonical doc_type key -> the properly-cased display
    string actually used for that doc_type's `document_type` field on real
    document_requests (e.g. "emd check" -> "EMD Check", "itin" -> "ITIN",
    "ucdp ssr" -> "UCDP SSR") -- built live from every _doc() call-site
    literal across mandatory_docs()/conditional_docs()/
    _eligibility_category_doc_map()/_income_docs_for_entry() (the same
    introspection approach as _build_presence_classification()), so
    acronym casing is read from the real literal used elsewhere rather
    than hand-guessed with something like str.title() (which would mangle
    "ITIN" into "Itin", "UCDP SSR" into "Ucdp Ssr", "EMD Check" into "Emd
    Check", etc). Falls back to .title() only for a canonical key that
    never appears as a hardcoded _doc() literal -- i.e. purely
    LLM-freeform doc types, none of which have acronym-casing concerns
    (Business Narrative, Balance Sheet, ...). Added 7 Dec 2026 per user
    request: cross_document_checks' cross_references list should use "the
    names that we use for document type so that it is consistent.\""""
    from tools.merger_tools import _canonical_doc_type as _canon

    result: dict[str, str] = {}

    def _record(literal: str) -> None:
        result.setdefault(_canon(literal), literal)

    for d in mandatory_docs():
        _record(d["document_type"])

    base_flags = derive_flags({})
    bool_flags = [k for k, v in base_flags.items() if isinstance(v, bool)]
    flag_combos = [dict(base_flags)]
    for flag in bool_flags:
        flags = dict(base_flags)
        flags[flag] = not base_flags[flag]
        flag_combos.append(flags)
    for flags in flag_combos:
        for d in conditional_docs(flags):
            _record(d["document_type"])

    for doc in _eligibility_category_doc_map().values():
        _record(doc["document_type"])

    income_patterns = [
        ("bank statement", "wage earner"),
        ("profit and loss cpa", "self employed"),
        ("1099", "wage earner"),
        ("asset", "wage earner"),
        ("full documentation", "self employed"),
        ("full documentation", "wage earner"),
    ]
    for resolved_doc, borrower_type in income_patterns:
        for d in _income_docs_for_entry(resolved_doc, borrower_type):
            _record(d["document_type"])

    return result


def _canonical_display_names() -> dict[str, str]:
    global _canonical_display_name_cache
    if _canonical_display_name_cache is None:
        _canonical_display_name_cache = _build_canonical_display_names()
    return _canonical_display_name_cache


def canonical_display_name(doc_type: str) -> str:
    """Properly-cased display name for a canonical doc_type key, matching
    the SAME casing convention real document_requests use for their own
    `document_type` field -- preserves acronyms (ITIN, UCDP, EMD, FNMA,
    EIN, ...) instead of naively Title-casing them.

    Checks, in order: (1) tools.shared.normalize.apply_output_display_name
    -- the handful of deliberate last-mile renames real output already
    applies (e.g. "loan application (1003)" -> "Initial Loan Application
    (1003)", "borrowers authorization" -> "Borrowers Authorization",
    "federal tax id number" -> "Federal EIN"); (2) the live-built reverse
    map above; (3) Python's own .title() as a final fallback. Used
    anywhere a canonical key (e.g. from data/canonical_doc_specs.json's
    `cross_references` lists) needs to read exactly like the document_type
    values it's being compared/displayed alongside."""
    from tools.shared.normalize import apply_output_display_name
    from tools.merger_tools import _canonical_doc_type as _canon

    if not doc_type:
        return doc_type or ""
    key = _canon(doc_type)
    overridden = apply_output_display_name(key)
    if overridden.strip().lower() != key:
        return overridden
    names = _canonical_display_names()
    if key in names:
        return names[key]
    return key.title()


def presence_requirement(doc_type: str) -> str:
    """Short, code-verified clause describing WHEN this canonical doc_type
    is actually required on a real loan (always / scenario-triggered /
    eligibility-engine-gated / income-profile-driven / no deterministic
    trigger at all) -- see _build_presence_classification(). This is
    supplemental to (and appended onto) guideline_source_reference(), which
    only explains WHERE a requirement's specification TEXT came from, not
    WHEN the document itself gets required."""
    from tools.merger_tools import _canonical_doc_type as _canon

    key = _canon(doc_type) if doc_type else ""
    classification = _presence_classification()
    if key in classification:
        return classification[key]
    return (
        "Required only in certain scenarios, based on the specific facts "
        "of this loan file."
    )


def guideline_source_reference(doc_type: str) -> str:
    """Return a human-readable citation of where this canonical doc_type's
    specifications were extracted from, or "" if this doc_type isn't
    covered by the guideline-sourced library, or has no recorded citation
    either way.

    Two citation sources, checked in order:
    1. `source_headings` -- data/guidelines.md section heading(s), when
       this doc_type's requirements are genuinely discussed in NQM
       Funding's own underwriting guidelines text (confirmed by reading
       the actual section, not just a keyword match -- see the 3 Dec 2026
       addendum below for which entries were verified this way).
    2. `source_masterlist_ids` -- data/conditions_masterlist.json MC-####
       entries, for doc types that are standard closing/legal/IRS forms
       genuinely NOT discussed in guidelines.md's own text (e.g. Payoff
       Statement, Form 1040, Balance Sheet, LOE for HOA Dues) but that do
       have a corresponding masterlist condition -- same citation style
       already used for CA Broker Fee Agreement / Initial CD Request /
       FNMA Form 1007's hardcoded guideline_reference values elsewhere in
       this file.

    Deliberately does NOT fall back to a generic/unconfirmed citation when
    neither source has a genuine match (e.g. Prequal Response Form, Title
    Invoice, plain Borrower Authorization) -- fabricating a plausible-
    looking but unverified citation would be worse than an honest "".

    Surfaced into each document_request's `guideline_reference` output
    field (see tools/shared/normalize.py's _CANONICAL_FIELDS -- that field
    already existed, reserved for an LLM-supplied `source_guideline`, but
    was always empty in practice since no per-module prompt actually asks
    for one). Added 2 Dec 2026 per user request: "since we are basing it
    from the guidelines... add additional reference" showing where in the
    guidelines each generated condition came from; extended 3 Dec 2026 per
    user request to cover every doc type the guideline-sourced library
    knows about, not just the ones that happened to have headings already."""
    lib = _load_guideline_specs()
    entry = lib.get(doc_type)
    if not entry:
        return ""
    headings = entry.get("source_headings")
    if headings:
        return _guideline_citation(*headings)
    masterlist_ids = entry.get("source_masterlist_ids")
    if masterlist_ids:
        return "; ".join(_masterlist_human_citation(m["id"]) for m in masterlist_ids)
    return ""


def apply_presence_annotation(docs: list[dict], canonical_fn=None) -> int:
    """Stamp `presence_requirement()`'s clause onto every document
    request's own `presence_requirement` field, mutating in place. Runs
    over ALL documents (not just ones covered by
    data/canonical_doc_specs.json), since presence/trigger classification
    comes from mandatory_docs() / conditional_docs() /
    _eligibility_category_doc_map() / _income_docs_for_entry(),
    independent of whether a guideline-text citation exists for that doc
    type.

    Originally appended as " | Presence: ..." onto the whole-document
    `guideline_reference` field -- moved to its own dedicated field 9 Dec
    2026 when `guideline_reference` was retired in favor of a per-
    REQUIREMENT citation on each entry in `specifications`/
    `satisfied_specifications` (see
    tools.merger_tools.attach_per_spec_guideline_references). Presence
    answers a different question ("when is this document required at
    all") than a guideline citation ("where did this specific requirement
    text come from"), so it never belonged jammed into the same string in
    the first place -- this split just makes that explicit.

    Returns the number of documents annotated. Added 7 Dec 2026 per user
    request: "are those always present? ... can we append it [to the
    guideline reference] that it is present due to x scenario.\""""
    touched = 0
    for dr in docs:
        raw_type = dr.get("document_type") or ""
        if not raw_type:
            continue
        ct = canonical_fn(raw_type.strip().lower()) if canonical_fn else raw_type.strip().lower()
        if not dr.get("presence_requirement"):
            dr["presence_requirement"] = presence_requirement(ct)
            touched += 1
    return touched


_spec_guideline_lookup_cache: dict[str, dict[str, str]] | None = None


def _build_spec_guideline_lookup() -> dict[str, dict[str, str]]:
    """Build {canonical_doc_type: {item_text: guideline_reference}} for
    every item in every data/canonical_doc_specs.json entry -- the per-
    REQUIREMENT citation (not the old per-DOCUMENT one) used throughout
    this module.

    Citation source per item, checked in order:
    1. The item's own `heading` (data/guidelines.md section this specific
       requirement was extracted from -- see tag_headings-style tooling
       that populated this field 9 Dec 2026; previously only tracked in
       aggregate across the whole doc_type, which is exactly the "per
       document instead of per requirement" problem this function fixes).
    2. The doc_type's single `source_masterlist_ids` entry, when present
       (e.g. Form 1040, Payoff Statement) -- these doc_types have no
       guidelines.md heading at all, just one masterlist condition that
       covers every item, so every item gets the SAME citation.
    3. "" when neither source exists (e.g. Title Invoice, Borrowers
       Authorization) -- honest absence, not a fabricated citation.

    Keyed by text (not position) since the same text is carried verbatim
    from guideline_canonical_specs() all the way through
    specifications/satisfied_specifications (this doc_type family
    deliberately never gets LLM-reworded -- see this module's "Layer 5"
    comment above), so a late-stage, source-of-truth lookup by text can
    always recover the right per-item citation even after a spec has been
    moved into satisfied_specifications by a completely different
    function/module."""
    lib = _load_guideline_specs()
    out: dict[str, dict[str, str]] = {}
    for doc_type, entry in lib.items():
        masterlist_ids = entry.get("source_masterlist_ids")
        doc_level_fallback = (
            _masterlist_human_citation(masterlist_ids[0]["id"])
            if masterlist_ids else ""
        )
        per_item: dict[str, str] = {}
        for item in entry.get("items", []):
            text = item.get("text")
            if not text:
                continue
            heading = item.get("heading")
            if heading:
                per_item[text] = _guideline_citation(heading)
            else:
                per_item[text] = doc_level_fallback
        out[doc_type] = per_item
    return out


def _spec_guideline_lookup() -> dict[str, dict[str, str]]:
    global _spec_guideline_lookup_cache
    if _spec_guideline_lookup_cache is None:
        _spec_guideline_lookup_cache = _build_spec_guideline_lookup()
    return _spec_guideline_lookup_cache


def guideline_canonical_specs(doc_type: str, flags: dict) -> list[dict] | None:
    """Return the deterministic, guideline-sourced specifications list for
    this canonical doc_type given the current scenario's flags, or None if
    this doc type isn't covered by the guideline-sourced library (caller
    should leave `specifications` untouched in that case).

    Each item is {"text": ..., "guideline_reference": ...} -- the per-
    REQUIREMENT citation (e.g. "NQM Funding, LLC Underwriting Guidelines:
    DISPUTED ACCOUNTS"), not one blanket citation listing every heading
    the whole document_type touches. Added 9 Dec 2026 per user request:
    "instead of the entire document it's the specifications of that
    document ... we tag the specific header where that condition stemmed
    from" -- previously `specifications` was a flat list[str] and the
    citation lived separately on the document's own `guideline_reference`
    field, aggregating ALL of the doc_type's headings regardless of which
    one actually backed a given spec (see _build_spec_guideline_lookup)."""
    lib = _load_guideline_specs()
    entry = lib.get(doc_type)
    if not entry:
        return None
    lookup = _spec_guideline_lookup().get(doc_type, {})
    out: list[dict] = []
    for item in entry.get("items", []):
        text = item.get("text")
        if not text:
            continue
        if _resolve_condition(item.get("condition"), flags):
            out.append({"text": text, "guideline_reference": lookup.get(text, "")})
    return out


def guideline_grounding_quality(doc_type: str, flags: dict) -> tuple[int, float]:
    """Return (resolved_spec_count, specific_condition_ratio) for the specs
    guideline_canonical_specs() would resolve for this doc_type/scenario --
    the two raw signals used to GRADE how thoroughly grounded a document's
    canonicalized specifications are, rather than treating "is this doc_type
    covered by canonical_doc_specs.json at all" as a flat yes/no:

    - resolved_spec_count: how many specs actually apply to this scenario.
      A doc_type with one thin, generic canonical entry is less thoroughly
      specified than one with a dozen resolved items, even though both are
      equally "grounded" in the binary sense.
    - specific_condition_ratio: of those resolved specs, what fraction were
      gated by a real (non-null) `condition` rather than applying
      unconditionally to every scenario. A higher ratio means more of this
      document's requirement text was specifically tailored to THIS
      scenario's facts (program, occupancy, documentation type, etc.)
      rather than generic boilerplate for the doc_type.

    Returns (0, 0.0) if this doc type isn't covered by the guideline
    library at all -- callers should treat that as "ungrounded", not as a
    low-quality grounded result.
    """
    lib = _load_guideline_specs()
    entry = lib.get(doc_type)
    if not entry:
        return (0, 0.0)
    resolved = 0
    specific = 0
    for item in entry.get("items", []):
        text = item.get("text")
        if not text:
            continue
        if _resolve_condition(item.get("condition"), flags):
            resolved += 1
            if item.get("condition"):
                specific += 1
    ratio = (specific / resolved) if resolved else 0.0
    return (resolved, ratio)


def guideline_cross_reference_map(doc_type: str, flags: dict) -> dict[str, list[str]]:
    """Return {spec_text: [other canonical doc_types]} for every spec on
    this canonical doc_type (resolved against the current scenario's flags,
    same gating as guideline_canonical_specs) that carries a
    `cross_references` flag in data/canonical_doc_specs.json — i.e. specs
    that can only genuinely be verified by comparing THIS document's data
    against another document type's data (e.g. Balance Sheet's "must be
    consistent with the YTD Profit and Loss period" needs the actual P&L
    document's dates, not just the Balance Sheet's own extracted fields).

    Consumed by run_satisfaction_pass (tools/merger_tools.py) to (a) pull in
    the referenced sibling document(s)' extracted_fields as extra evidence
    before running the satisfaction check, and (b) populate each document
    request's `cross_document_checks` output field with a per-spec verdict
    (consistent / inconsistent / missing_sibling_document / needs_review)
    rather than silently leaving the LLM to guess with no actual access to
    the other document's data.

    Returns {} if this doc type isn't covered by the guideline library or
    has no flagged specs — always safe to call unconditionally."""
    lib = _load_guideline_specs()
    entry = lib.get(doc_type)
    if not entry:
        return {}
    out: dict[str, list[str]] = {}
    for item in entry.get("items", []):
        text = item.get("text")
        refs = item.get("cross_references")
        if not text or not refs:
            continue
        if _resolve_condition(item.get("condition"), flags):
            out[text] = list(refs)
    return out


def apply_guideline_canonicalization(
    docs: list[dict], scenario_summary: dict, canonical_fn=None,
) -> tuple[int, list[str]]:
    """Replace `specifications` on every document request whose canonical
    doc_type is covered by data/canonical_doc_specs.json with the
    deterministic, guideline-sourced list resolved against this scenario's
    flags (mutates in place).

    Returns (touched, uncovered) where `touched` is the number of documents
    whose specifications were replaced, and `uncovered` is the sorted list
    of distinct canonical doc_types seen in `docs` that have NO entry in
    data/canonical_doc_specs.json -- i.e. documents that are silently left
    on raw LLM-generated (non-deterministic) specifications. Surfaced in
    merge_document_requests' status message so a canonical-library naming
    gap (e.g. a doc_type rename on one side not mirrored on the other --
    this exact bug let "Prequal Response Form" skip canonicalization
    entirely for an unknown period) gets caught immediately instead of
    silently persisting, the way it did before this return value existed."""
    flags = derive_flags(scenario_summary)

    def canon(name: str) -> str:
        n = (name or "").strip().lower()
        return canonical_fn(n) if canonical_fn else n

    touched = 0
    uncovered: set[str] = set()
    for dr in docs:
        ct = canon(dr.get("document_type") or "")
        specs = guideline_canonical_specs(ct, flags)
        if specs is None:
            if ct:
                uncovered.add(ct)
            continue
        if not specs:
            # Ticket 4277: "Every predicted condition has at least one
            # requirement" -- a scenario can legitimately resolve EVERY
            # conditioned item in a doc_type's canonical entry to False
            # (e.g. Flood Hazard Determination on a non-flood-zone
            # property once every flood_insurance_required=true item is
            # excluded), which previously left `specifications` as an
            # empty list -- a condition with nothing to check, which
            # reads as broken/empty rather than "this document is simply
            # on file and nothing further needs verifying." A single
            # generic fallback item keeps that distinction visible instead
            # of silently emitting zero requirements.
            specs = [{
                "text": (
                    f"{(dr.get('document_type') or 'Document').strip()} must be "
                    "present in the file and consistent with the loan application"
                ),
                "guideline_reference": "",
            }]
        dr["specifications"] = specs
        # NOTE: this used to also stamp a single, whole-document
        # `guideline_reference` here (joining every heading this doc_type
        # touches). That's now replaced by the per-item citations already
        # embedded in `specs` above (see guideline_canonical_specs /
        # _build_spec_guideline_lookup) -- removed 9 Dec 2026 per user
        # request to tag "the specific header where that condition stemmed
        # from" rather than the whole document. See
        # tools.merger_tools.attach_per_spec_guideline_references, which
        # finishes the job for document_requests NOT covered by this
        # library (hardcoded masterlist-literal docs / pure LLM freeform).
        # Internal-only field (never reaches final output — see
        # tools/shared/normalize.py's _CANONICAL_FIELDS projection, which
        # intentionally doesn't preserve underscore-prefixed keys) carrying
        # {spec_text: [other doc_types]} for any spec that needs
        # cross-document verification. Consumed by run_satisfaction_pass.
        cross_ref_map = guideline_cross_reference_map(ct, flags)
        if cross_ref_map:
            dr["_cross_reference_map"] = cross_ref_map
        # Internal-only fields (same non-persistence as _cross_reference_map
        # above) marking that this request's specifications are vetted,
        # guideline-sourced text rather than raw LLM-generated wording --
        # consumed by tools.merger_tools.compute_document_confidence as a
        # confidence signal independent of which module proposed the
        # document: an LLM module can correctly judge that a document
        # applies to this scenario even though the REQUIREMENT TEXT itself
        # is then fully vetted/canonical, not improvised.
        #
        # _guideline_grounded alone is a flat yes/no though -- it doesn't
        # distinguish a doc_type with one thin, generic canonical entry from
        # one with a dozen specs tailored to this exact scenario. So also
        # stamp the raw (spec_count, specific_condition_ratio) pair from
        # guideline_grounding_quality(), which compute_document_confidence
        # uses to grade the grounded base score instead of treating it as
        # one more flat constant.
        dr["_guideline_grounded"] = True
        spec_count, specificity_ratio = guideline_grounding_quality(ct, flags)
        dr["_guideline_spec_count"] = spec_count
        dr["_guideline_specificity_ratio"] = round(specificity_ratio, 3)
        touched += 1
    return touched, sorted(uncovered)


def apply_other_doc_spec_canonicalization(docs: list[dict], canonical_fn=None) -> int:
    """Apply the rewrite-only spec canonicalization (_OTHER_DOC_SPEC_CONCEPTS)
    to every document request in `docs` whose canonical document_type has an
    entry there (mutates in place). Returns the number of documents touched.
    _OTHER_DOC_SPEC_CONCEPTS is currently empty -- the last 3 types that used
    to live there (UCDP SSR, Payoff Statement, Deed of Trust) were migrated
    to the wholesale-replace guideline-sourced path (see module comment
    above and apply_guideline_canonicalization()). Kept as a no-op fallback
    for any future doc type needing rewrite-only treatment."""
    def canon(name: str) -> str:
        n = (name or "").strip().lower()
        return canonical_fn(n) if canonical_fn else n

    touched = 0
    for dr in docs:
        ct = canon(dr.get("document_type") or "")
        concepts = _OTHER_DOC_SPEC_CONCEPTS.get(ct)
        if concepts is None:
            continue
        _canonicalize_specs_with_concepts(dr, concepts, force_inject=False)
        touched += 1
    return touched
