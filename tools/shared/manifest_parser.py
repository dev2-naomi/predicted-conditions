"""
manifest_parser.py — Transforms a Tasktile manifest JSON into the
submitted_documents_json format expected by the pipeline's
parse_submitted_documents tool.

De-duplication strategy:
  - Group documents by (category_id, group_name, specific_document_type,
    person_signature). Documents with the same category AND group_name AND
    specific type AND identified person represent the same physical document
    extracted in multiple processing passes.
      * ``specific_document_type`` (from ``metadata.specificDocumentType``
        when present) matters because the upstream classifier can assign the
        SAME category_id and group_name to genuinely different documents —
        e.g. an original "Residential Lease Agreement" and its later
        "Addendum to Renew Lease Agreement" both land in category "Rental
        Agreement", group "1". Without this extra key, one would silently be
        discarded as a duplicate of the other, even though an addendum only
        supplements the original and can't satisfy specs that require the
        original agreement itself (parties' signatures, original lease term,
        etc.).
      * ``person_signature`` (from ``metadata.owner``/``customer``, see
        ``_person_signature``) matters because the upstream classifier can
        ALSO assign the SAME category_id and group_name to two entirely
        different people's documents — e.g. the borrower's and co-borrower's
        driver's licenses both land in category "Drivers License", group
        "1". Without this extra key, one license would silently be
        discarded as a "duplicate" of the other even though they belong to
        different people, leaving one party's Photo ID requirement
        permanently unsatisfiable (no document ever reaches the
        satisfaction/party-matching stage for them). A bucket is only split
        by person when it contains 2+ *distinct real* names — a bucket with
        just one real name (even if some re-extraction passes of that same
        document have a blank/placeholder owner) is NOT split, so repeated
        extraction attempts of a single person's document still collapse to
        the latest one as before. Docs with no identifiable single-person
        name (loan-level docs like appraisal or title) get an empty
        signature, preserving prior dedup behavior.
      * ``blob_id`` is added for categories where each uploaded file is its
        own document (see ``_ONE_DOCUMENT_PER_FILE_CATEGORIES``).
  - Within each group, keep the document whose indexing task has the
    latest end_time (most recent / most accurate extraction).
  - Across groups within the same category, keep all entries — they
    represent distinct physical documents (e.g., two different paystubs
    for different pay periods, an original lease and its addendum, or each
    borrower's own driver's license).

Output format per document:
  {
      "doc_id": "117",               # str(category_id)
      "name":   "Credit Report",     # category_name
      "doc_type": "credit_report",   # from CATEGORY_ID_TO_DOC_TYPE
      "extracted_fields": { ... },   # entity metadata from indexing
      "flags": [],
  }
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Union


# ---------------------------------------------------------------------------
# Keys in doc.metadata that are housekeeping / not extracted entity data
# ---------------------------------------------------------------------------

NON_ENTITY_META_KEYS: frozenset[str] = frozenset({
    "category",
    "confidence",
    "exceptions",
    "group_index",
    "group_name",
    "object_name",
    "total_pages",
    "vision_check",
})


# ---------------------------------------------------------------------------
# Authoritative category_id → doc_type mapping
# Bypasses the fuzzy name-matching in _map_doc_name_to_type() entirely.
# Categories not listed here fall back to "other".
# ---------------------------------------------------------------------------

CATEGORY_ID_TO_DOC_TYPE: dict[int, str] = {
    # Income
    16:   "paystub",
    363:  "income_worksheet",
    436:  "VOE",
    449:  "VOR",
    2103: "1099",

    # Assets / Bank
    502:  "bank_statement",
    827:  "bank_statement",  # Other Asset (brokerage/investment/trust account
                             # statements -- confirmed via real payload:
                             # shows institution, owner, account number,
                             # balance, same evidence shape as a bank
                             # statement; routing it here gets it into the
                             # "assets" facet and lets it satisfy Bank
                             # Statement / Asset document requests instead
                             # of silently falling into "other")
    1080: "emd",
    210:  "other",          # Wire Transfer

    # Credit
    117:  "credit_report",
    119:  "credit_report",  # Credit Supplement
    324:  "other",          # DU Underwriting Findings

    # Property / Appraisal
    162:  "appraisal",
    957:  "appraisal",      # Appraisal Update
    1472: "appraisal",      # Appraisal Review
    468:  "appraisal",      # Automated Valuation Model (AVM)
    687:  "other",          # UCDP SSR
    683:  "other",          # Disaster Search Results
    356:  "other",          # Zip Code Lookup
    1479: "insurance",      # Property Insurance
    1481: "tax_record",     # Property Tax
    538:  "insurance",      # Flood Certification
    1800: "insurance",      # Flood Hazard Determination
    993:  "other",          # Replacement Cost Estimate

    # Title / Closing
    # Round-4 UAT (30 Nov 2026, loan 4): 171 and 180 previously also mapped
    # to "title_commitment" -- this made every submitted Deed of Trust /
    # Grant Deed count as valid evidence for the Title Commitment
    # document_request (tools/merger_tools.py's satisfaction-matching keys
    # off doc_type, not just the display name), since both documents
    # legitimately carry the shared "title_commitment" string. On a
    # Clear-to-Close file (where the Deed of Trust has been recorded) this
    # let the engine link the Deed of Trust/Grant Deed instead of the real
    # preliminary title report(s), which were left unlinked (SBIQ-4276).
    # Deed of Trust and Grant Deed have had no document_request of their
    # own since the 19 Nov closing-stage-doc fix (they're unconditionally
    # suppressed by doc_rules.py's apply_negative_gates -- see
    # tests/test_closing_stage_doc_suppression.py), so there is no
    # legitimate reason for either to satisfy ANY current document_request;
    # giving them their own doc_type values (rather than "other", which
    # would risk them silently matching a different request via some
    # future "other"-keyed alias) makes that explicit.
    171:  "deed_of_trust",     # Deed of Trust
    180:  "grant_deed",        # Grant Deed
    194:  "title_commitment",  # Preliminary Report
    1484: "mortgage_note",      # Mortgage Note
    1508: "other",              # Other Title Related Documentation
    200:  "purchase_contract",
    169:  "purchase_contract",  # Counteroffer
    819:  "closing_disclosure",
    165:  "other",              # Closing Costs
    166:  "other",              # Closing Instructions
    167:  "other",              # Closing Protection Letter
    369:  "other",              # Escrow Instructions
    523:  "other",              # Escrow Fee Sheet
    507:  "other",              # Wiring Instructions
    556:  "other",              # MERS
    245:  "other",              # Fees Worksheet
    312:  "other",              # Amortization Schedule
    140:  "mortgage_statement",

    # Compliance / Identity / Loan App
    349:  "loan_application",   # URLA 1003
    351:  "other",              # Transmittal Summary 1008
    323:  "ID",                 # Drivers License
    280:  "affidavit",          # Signature Affidavit (NOT ID)
    1106: "affidavit",          # Affidavit of Occupancy
    390:  "compliance_notice",  # Owner Occupancy Certification
    237:  "compliance_notice",  # Borrowers Authorization
    1849: "compliance_notice",  # SSA 89
    2100: "compliance_notice",  # IRS 4506-C
    1096: "compliance_notice",  # Compliance Report
    352:  "other",              # Underwriting Decision
    1118: "fraud_report",       # Fraud Report -- see Loan Estimate comment above
    2105: "other",              # Exception Request Form
    2176: "other",              # CTC Checklist
    363:  "other",              # Income Calculations Worksheet

    # HOA / Condo
    # (no condo questionnaire in this manifest)

    # Admin / disclosures — all "other" so they route to crosscutting
    # but do not create noise in substantive facets
    28:   "other",    # Email Trail
    38:   "other",    # Fax Cover Sheet
    33:   "other",    # Appraisal Invoice
    34:   "other",    # Appraisal Payment
    231:  "other",    # Affiliated Business Arrangement Disclosure
    241:  "other",    # Disclosure Notices
    242:  "other",    # ECOA
    244:  "other",    # Fair Lending Notice
    254:  "other",    # Initial Escrow Account Disclosure
    275:  "other",    # Privacy Policy Disclosure
    277:  "other",    # Right to Receive Appraisal
    279:  "other",    # Servicing Disclosure
    283:  "other",    # Tax Request W9
    339:  "other",    # Lock Confirmation
    348:  "other",    # Shipment Label
    387:  "other",    # Loan Info LOE
    458:  "other",    # Credit Invoice
    473:  "other",    # Appraisal Valuation Acknowledgement
    521:  "other",    # Settlement Service Provider List
    575:  "other",    # Waiver — Three Day Appraisal
    593:  "other",    # Hazard Insurance Disclosure
    686:  "other",    # Misc Invoices
    809:  "other",    # Other Disclosures
    830:  "other",    # Other Loan Info
    866:  "other",    # Per Diem Interest Charge Disclosure
    877:  "other",    # Anti Coercion Statement
    905:  "other",    # Machine Copies Notice
    # Round-4 UAT (30 Nov 2026): Loan Estimate, Acknowledgement of Intent
    # to Proceed, and Fraud Report (below, category 1118) were in every
    # one of the 4 test loans' real files but had no dedicated doc_type
    # (all fell into the generic "other" bucket, which no document
    # request's alias set could ever specifically target) -- confirmed as
    # the root cause of 16 of the report's 38 missed underwriter
    # conditions. See tools/doc_rules.py's new is_wholesale-gated "Loan
    # Estimate" / "Acknowledgement of Intent to Proceed" / "Fraud Report"
    # conditions, and tools/merger_tools.py's matching new
    # _DOCTYPE_ALIASES entries.
    984:  "loan_estimate",           # Loan Estimate
    1019: "other",    # Acknowledgement of Receipt of Loan Estimate
    1020: "other",    # Homeownership Counseling Org List ack
    1021: "other",    # Appraisal Report for Lenders Use Disclosure
    1022: "other",    # Loan Impound Disclosure
    1025: "other",    # Mortgage Fraud FBI notice
    1026: "other",    # Notice of Furnishing Negative Information
    1027: "other",    # Voluntary Info for Gov Monitoring
    1028: "intent_to_proceed",  # Acknowledgement of Intent to Proceed
    1029: "other",    # Title Insurance Notice
    1038: "other",    # Homeownership Counseling Org List
    1081: "other",    # Fair Credit Report Act Disclosure
    1088: "other",    # NMLS
    1099: "other",    # Your Home Loan Toolkit
    1107: "other",    # Disbursement Instructions
    1108: "other",    # First Payment Letter
    1110: "other",    # Data Entry Proof Sheet
    1111: "other",    # Hazard Insurance Endorsement Letter
    1113: "other",    # Tax Record Information Sheet
    1114: "other",    # Printer Settings Document
    1115: "other",    # Privacy Policy VT and CA
    1124: "other",    # CA Statement of Interest Addendum
    1125: "other",    # CA Mortgage Broker Agreement
    1127: "other",    # CA Addendum to Loan Application
    1461: "other",    # Credit Score Disclosure
    1463: "other",    # CA Notice to Home Loan Applicant
    1473: "other",    # Insurance for E&O
    1475: "other",    # CA Finance Lenders Law Statement
    1509: "other",    # Other Appraisal Related Documentation
    1531: "other",    # Notice of Right to Copy of Appraisal
    1753: "other",    # CA Hazard Insurance Disclosure
    1754: "other",    # CA Notice Right to Receive Appraisal
    1766: "other",    # Patriot Act Information Disclosure
    1768: "other",    # Consent to Receive Calls/Texts
    1796: "other",    # Compliance Agreement
    1864: "other",    # CA Impound Account Statement
    1961: "other",    # Receipt of Your Home Loan Toolkit
    1986: "other",    # CA Lock In Agreement
    2012: "other",    # CA Importance of Owner Title Insurance
    2050: "other",    # Correction Agreement Limited POA
    2083: "other",    # Wire Fraud Warning
    2098: "other",    # Transaction History
    2140: "other",    # ECOA Notice
    2142: "other",    # Certified Report Delivery Confirmation
    2144: "other",    # Acknowledgement of Receipt of Closing Disclosure
    2148: "other",    # Automatic Payment Authorization
    2164: "other",    # Supplemental Consumer Information Form 1103
    2165: "other",    # Prequal Response Form
    2170: "other",    # Ability to Repay Notice
    2177: "other",    # Notice to Borrowers About Language
    2185: "other",    # LOE for HOA Dues
    2312: "other",    # Attention Closing Agents
}


# Categories where separately uploaded files are always separate documents.
# One income worksheet is prepared per bank account, but the metadata is just
# the borrower's name and group_name "1" on every one, so the dedup below saw
# three accounts' worksheets as one document re-extracted three times and kept
# only one (thread d1a03814, 30 Dec 2026). Keyed on blob_id, which is per
# uploaded file: re-extractions of the same file still collapse.
_ONE_DOCUMENT_PER_FILE_CATEGORIES: frozenset[int] = frozenset({
    363,  # Income Calculations Worksheet
})


def _file_signature(category_id: object, doc: dict) -> str:
    """Extra dedup key for _ONE_DOCUMENT_PER_FILE_CATEGORIES, else ""."""
    if str(category_id) not in {str(c) for c in _ONE_DOCUMENT_PER_FILE_CATEGORIES}:
        return ""
    return str(doc.get("blob_id") or doc.get("id") or "")


def _build_task_index(tasks: list[dict]) -> dict[str, int]:
    """
    Returns {document_id: latest_indexing_end_time_ms} for all docs
    that have at least one completed indexing task.
    Falls back to any task end_time if no indexing task exists.
    """
    indexing: dict[str, int] = {}
    fallback: dict[str, int] = {}

    for task in tasks:
        doc_id = task.get("document_id")
        if not doc_id:
            continue
        end_time_raw = task.get("end_time")
        if not end_time_raw:
            continue
        try:
            end_time = int(end_time_raw)
        except (ValueError, TypeError):
            continue

        if task.get("type") == "indexing":
            if end_time > indexing.get(doc_id, 0):
                indexing[doc_id] = end_time
        else:
            if end_time > fallback.get(doc_id, 0):
                fallback[doc_id] = end_time

    # Merge: indexing wins; use fallback only when no indexing task found
    result = dict(fallback)
    result.update(indexing)
    return result


def _extract_entity_fields(metadata: dict) -> dict:
    """Strip housekeeping keys from metadata, return remaining entity data."""
    return {k: v for k, v in metadata.items() if k not in NON_ENTITY_META_KEYS}


def _person_signature(metadata: dict) -> str:
    """Extract a normalized single-person signature from a doc's metadata, to
    disambiguate two different people's documents that happen to land in the
    same (category_id, group_name) bucket — e.g. each borrower's own driver's
    license, both classified as category "Drivers License", group "1".

    Checks the common single-owner keys first (``owner`` for IDs, ``customer``
    for income docs), falling back to a bare firstName/lastName pair directly
    on metadata. Returns "" when no identifiable single-person name is found
    (loan-level/joint docs like appraisals or title reports keep the prior
    dedup behavior — grouped by category/group only, no person split).
    """

    def _name_from(obj: object) -> str | None:
        if not isinstance(obj, dict):
            return None
        first = obj.get("firstName")
        last = obj.get("lastName")
        if (
            isinstance(first, str) and isinstance(last, str)
            and first.strip() and last.strip()
            and not _is_placeholder_name(first) and not _is_placeholder_name(last)
        ):
            return f"{first.strip()} {last.strip()}"
        return None

    # "owner"/"customer" first (most common for IDs/income docs); "name"/
    # "fullName" added as additional single-string fallbacks — a Passport's
    # extraction doesn't always populate "owner" the way a Driver's License
    # does, which could otherwise leave two different borrowers' passports
    # unsplit (both falling back to the generic "no identifiable person"
    # bucket and colliding on the latest-indexed one) — confirmed as a real
    # gap on a 2-borrower UAT test loan (engine accuracy report, 17 Nov
    # 2026, PC-10). Purely additive: only adds a way to DETECT a name,
    # never removes any existing match.
    for key in ("owner", "customer", "name", "fullName"):
        val = metadata.get(key)
        if isinstance(val, dict):
            nm = _name_from(val)
            if nm:
                return _normalize_person_name(nm)
        elif isinstance(val, str) and val.strip() and not _is_placeholder_name(val):
            return _normalize_person_name(val)

    nm = _name_from(metadata)
    if nm:
        return _normalize_person_name(nm)

    return ""


_PLACEHOLDER_NAME_TOKENS = frozenset({
    "blank", "n a", "na", "none", "null", "unknown", "unavailable",
    "notavailable", "notprovided", "redacted", "illegible",
})


def _is_placeholder_name(raw: str) -> bool:
    """True when a name field is a placeholder rather than a real extracted
    name — e.g. "[BLANK]", "N/A", "UNKNOWN" — which a failed/partial
    extraction pass may emit instead of leaving the field empty. Treating
    these as a real (distinct) person would wrongly keep a bad extraction
    pass alongside the good one for the same physical document instead of
    deduping them together.
    """
    s = "".join(c if c.isalnum() else " " for c in raw.lower())
    s = " ".join(s.split()).replace(" ", "")
    return s in _PLACEHOLDER_NAME_TOKENS


def _normalize_person_name(name: str) -> str:
    """Lowercase, replace commas/punctuation with spaces, collapse whitespace.

    Handles OCR/extraction quirks like "NICOLE,LEIGH" (comma-joined
    first+middle name) so the same person's name normalizes consistently
    across re-extractions, while still differing from an unrelated person's
    name.
    """
    s = name.lower()
    s = "".join(c if c.isalnum() else " " for c in s)
    return " ".join(s.split())


def _parse_date(val: object) -> date | None:
    """Parse a YYYY-MM-DD string into a date, returning None on failure."""
    if not val or not isinstance(val, str):
        return None
    try:
        return date.fromisoformat(val.strip())
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 1003 / URLA multi-borrower merge
# ---------------------------------------------------------------------------
#
# A joint 1003/URLA has a "new1003Borrowers" list with an entry per borrower.
# Tasktile can produce SEVERAL raw manifest entries for what is logically the
# same application (different jobs/blobs — e.g. an 11-page and a 12-page
# revision, each itself re-processed) — and critically, any given extraction
# pass tends to fully capture only ONE borrower's identity/employer/income
# fields (DOB, SSN, employer name, ...), leaving the other borrower's entry
# in that pass blank. The generic (category_id, group_name, specific_type,
# person_signature) dedup above can't tell these apart (a joint 1003's
# metadata has no single owner/customer name for _person_signature to key
# on), so it collapses them all down to one arbitrary "winner" — silently
# discarding whichever passes captured the OTHER borrower's data.
#
# _merge_1003_documents fixes this by merging every borrower entry (matched
# by normalized name) across all raw entries in the bucket, keeping the most
# complete version of each borrower's data regardless of which raw entry it
# came from, so the final combined document has both borrowers' full data.


def _is_multi_borrower_1003(metadata: dict) -> bool:
    """True when this doc's metadata carries a joint 1003 "new1003Borrowers"
    list with 2 or more borrower entries."""
    borrowers = metadata.get("new1003Borrowers")
    return isinstance(borrowers, list) and len(borrowers) >= 2


def _1003_borrower_name_key(b: dict) -> str:
    """Normalized name key for a single new1003Borrowers entry."""
    nm = b.get("name") if isinstance(b.get("name"), dict) else {}
    parts = [nm.get("firstName"), nm.get("middleName"), nm.get("lastName")]
    full = " ".join(str(p).strip() for p in parts if p and str(p).strip())
    return _normalize_person_name(full) if full else ""


def _1003_borrower_completeness(b: dict) -> int:
    """Rough completeness score for one borrower entry — counts truthy leaf
    values anywhere in the (nested) dict. Used to decide which of several
    extraction passes has this borrower's REAL data filled in, versus a pass
    where this borrower was left as an (almost) empty stub.
    """
    def _count(obj: object) -> int:
        if isinstance(obj, dict):
            return sum(_count(v) for v in obj.values())
        if isinstance(obj, list):
            return sum(_count(v) for v in obj)
        return 1 if obj not in (None, "", [], {}) else 0

    return _count(b)


def _merge_1003_borrower_lists(borrower_lists: list[list[dict]]) -> list[dict]:
    """Merge several new1003Borrowers lists (one per raw manifest entry for
    the same joint application) into a single list with the most complete
    version of EACH named borrower, regardless of which raw entry it came
    from. Preserves first-seen borrower order.
    """
    best: dict[str, dict] = {}
    best_score: dict[str, int] = {}
    order: list[str] = []

    for blist in borrower_lists:
        for b in blist:
            if not isinstance(b, dict):
                continue
            key = _1003_borrower_name_key(b)
            if not key:
                continue
            score = _1003_borrower_completeness(b)
            if key not in best or score > best_score[key]:
                best[key] = b
                best_score[key] = score
            if key not in order:
                order.append(key)

    return [best[k] for k in order]


def _is_signed(metadata: dict) -> bool:
    """True when this document's metadata shows evidence of being a signed
    copy — a flat ``signed`` flag, or any borrower entry (``borrowers``/
    ``new1003Borrowers``) carrying a non-empty ``dateSigned``.

    Used by _doc_rank below to prefer a signed copy over an unsigned one
    when several copies of the same form (1003, 4506-C, Borrowers
    Authorization, ...) land in the same dedup bucket — previously dedup
    picked whichever copy had the latest INDEXING timestamp with no regard
    for signed status at all, which could (and on real UAT test loans,
    did) keep an unsigned copy over a signed one in the same file (engine
    accuracy report, 17 Nov 2026, PC-08).
    """
    if metadata.get("signed") is True:
        return True
    for key in ("borrowers", "new1003Borrowers"):
        entries = metadata.get(key)
        if isinstance(entries, list):
            for b in entries:
                if isinstance(b, dict) and b.get("dateSigned"):
                    return True
    return False



# Candidate metadata keys carrying a document's own content date (as
# opposed to `ts`, which is Task Tile's upload/indexing order) -- checked
# in order, first parseable value wins. Covers the doc types ticket 4276
# calls out by name (payoff statement, bank statement) plus common
# variants for others; kept broad since no local fixture happens to carry
# every one of these doc types to confirm every exact key against.
_DOC_RANK_DATE_KEYS = (
    "statementPeriodTo", "periodEndDate", "statementDate", "payoffDate",
    "quoteDate", "goodThroughDate", "effectiveDate", "issueDate",
    "documentDate", "date",
)


def _doc_content_date(metadata: dict) -> date | None:
    """Best-effort extraction of a submitted document's OWN content date
    (statement period end, payoff quote date, policy effective date,
    etc.) from its metadata -- see _DOC_RANK_DATE_KEYS."""
    for key in _DOC_RANK_DATE_KEYS:
        d = _parse_date(metadata.get(key))
        if d is not None:
            return d
    return None


def _doc_rank(metadata: dict, ts: int) -> tuple:
    """Ordering key used to pick which copy wins within a dedup bucket:
    prefer a signed copy over an unsigned one; among same-signed-status
    copies, prefer the NEWER one by the document's own content date (not
    Task Tile's upload order) when a parseable date exists on the
    metadata; use extraction confidence as the tiebreaker when dates are
    equal or unavailable; and fall back to the indexing timestamp as the
    final tiebreaker.

    Ticket 4276 ("Link the Right Copy of Each Document") states this
    ordering explicitly: "Duplicates: use the newer copy; same date →
    higher Task Tile confidence." Dates missing entirely on both sides
    (common for scanned/less-structured doc types) falls straight through
    to the confidence+timestamp comparison PC-08 already covered -- this
    is a strict refinement, not a replacement, of that fix: a missing
    content date on both candidates compares as date-equal (via the
    `date.min` floor below), so confidence still decides exactly as
    before. Compared via plain tuple ordering, so signed always beats
    unsigned regardless of date/confidence/timestamp.
    """
    try:
        confidence = float(metadata.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    content_date = _doc_content_date(metadata) or date.min
    return (1 if _is_signed(metadata) else 0, content_date, confidence, ts)


def _merge_1003_documents(entries: list[dict]) -> dict:
    """Merge a bucket of raw manifest documents that all represent the same
    joint 1003/URLA application into ONE synthetic document whose
    ``new1003Borrowers`` has the most complete data for every borrower,
    pooled across all the raw entries.

    If *entries* has only one item, it's returned unchanged (with
    ``_all_document_ids`` set to just its own id) — no merge needed.
    """
    if len(entries) == 1:
        doc = entries[0]
        return {**doc, "_all_document_ids": [doc.get("id", "")] if doc.get("id") else []}

    # Prefer the most-complete entry as the metadata "base" (page count is a
    # reasonable proxy for a more complete/recent revision of the form).
    def _entry_score(doc: dict) -> tuple:
        meta = doc.get("metadata") or {}
        pages = meta.get("total_pages") or 0
        borrowers = meta.get("new1003Borrowers") or []
        total_completeness = sum(_1003_borrower_completeness(b) for b in borrowers if isinstance(b, dict))
        return (pages, total_completeness)

    base = max(entries, key=_entry_score)

    borrower_lists = [
        (doc.get("metadata") or {}).get("new1003Borrowers") or []
        for doc in entries
    ]
    merged_borrowers = _merge_1003_borrower_lists(borrower_lists)

    merged_metadata = dict(base.get("metadata") or {})
    merged_metadata["new1003Borrowers"] = merged_borrowers

    merged_doc = dict(base)
    merged_doc["metadata"] = merged_metadata
    merged_doc["_all_document_ids"] = [doc.get("id", "") for doc in entries if doc.get("id")]

    return merged_doc


# Ticket 4276 ("Link the Right Copy of Each Document") acceptance criterion:
# "Paystubs with a gap in 30 days -> 30-day requirement open." A merged
# period can SPAN >= target_days (earliest-to-latest) while still having a
# real hole in the middle where no paystub exists at all (e.g. a stub for
# Jan 1-15 and another for Feb 10-24 span 55 days end-to-end but miss
# Jan 16 - Feb 9 entirely) -- _merge_paystubs' pre-4276 behavior only
# checked the overall span, not contiguity between consecutive periods, so
# a gap like that was invisible. Any silence longer than this threshold
# between one selected period's end and the next one's start counts as a
# genuine missing-coverage gap, not just normal pay-period boundary noise
# (paydays landing a few days after the prior period's end date are common
# and not a real gap).
_PAYSTUB_GAP_THRESHOLD_DAYS = 3


def _merge_paystubs(
    paystub_entries: list[dict],
    target_days: int = 30,
) -> list[dict]:
    """
    Combine consecutive paystub entries so that the merged period spans
    at least `target_days`.

    Strategy:
    - Parse payStubPeriodFrom / payStubPeriodTo from each entry's
      extracted_fields.
    - Sort entries chronologically (most recent last).
    - Walk backwards from the most recent stub, accumulating entries
      until the combined span (earliest_from → latest_to) >= target_days
      OR all available stubs are consumed.
    - Merge the selected entries into a single output entry:
        * payStubPeriodFrom  — earliest date in the window
        * payStubPeriodTo    — latest date in the window
        * current_total      — sum of all per-period gross amounts
        * YTD                — from the most recent stub (highest value)
        * hours_total        — sum of hoursWorked across the window
        * pay_periods        — list of individual period summaries (for
                               traceability)
        * coverage_gaps      — list of {gap_start, gap_end, gap_days} for
                               any real hole between consecutive selected
                               periods (ticket 4276) -- empty when the
                               window is genuinely contiguous. See
                               _SATISFACTION_INSTRUCTIONS' PERIOD-COVERAGE
                               guidance (tools/merger_tools.py) for how
                               this is used to keep the 30-day requirement
                               open and name the missing dates instead of
                               being fooled by a span that merely LOOKS
                               wide enough.
        * all other fields   — taken from the most recent stub
    - Entries that have no parseable dates are returned unchanged.

    The function handles any pay frequency: weekly, bi-weekly,
    semi-monthly, monthly, etc.
    """
    # Separate entries with parseable periods from those without
    dated: list[tuple[date, date, dict]] = []
    undated: list[dict] = []

    for entry in paystub_entries:
        fields = entry.get("extracted_fields", {})
        from_dt = _parse_date(fields.get("payStubPeriodFrom"))
        to_dt = _parse_date(fields.get("payStubPeriodTo"))
        if from_dt and to_dt:
            dated.append((from_dt, to_dt, entry))
        else:
            undated.append(entry)

    if not dated:
        return undated

    # Sort chronologically by period start, then end
    dated.sort(key=lambda x: (x[0], x[1]))

    # Walk backwards from most-recent, accumulating until >= target_days
    selected: list[tuple[date, date, dict]] = []
    for item in reversed(dated):
        selected.append(item)
        earliest = min(x[0] for x in selected)
        latest = max(x[1] for x in selected)
        if (latest - earliest).days + 1 >= target_days:
            break

    # If we have only one stub and it doesn't cover target_days,
    # include all available stubs regardless
    if len(selected) < len(dated):
        earliest = min(x[0] for x in selected)
        latest = max(x[1] for x in selected)
        if (latest - earliest).days + 1 < target_days:
            selected = dated[:]  # use all

    # Re-sort selected oldest→newest so we aggregate correctly
    selected.sort(key=lambda x: (x[0], x[1]))

    # Most-recent stub supplies the "header" fields
    _, _, most_recent_entry = selected[-1]
    most_recent_fields = most_recent_entry.get("extracted_fields", {})

    # Aggregate numeric fields
    current_total = 0.0
    hours_total = 0.0
    ytd = 0.0
    pay_periods: list[dict] = []

    for from_dt, to_dt, entry in selected:
        fields = entry.get("extracted_fields", {})
        try:
            current_total += float(fields.get("current") or 0)
        except (TypeError, ValueError):
            pass
        try:
            hours_total += float(fields.get("hoursWorked") or 0)
        except (TypeError, ValueError):
            pass
        try:
            candidate_ytd = float(fields.get("YTD") or 0)
            if candidate_ytd > ytd:
                ytd = candidate_ytd
        except (TypeError, ValueError):
            pass
        pay_periods.append({
            "from": from_dt.isoformat(),
            "to": to_dt.isoformat(),
            "current": fields.get("current"),
            "hoursWorked": fields.get("hoursWorked"),
        })

    earliest_from = selected[0][0]
    latest_to = selected[-1][1]
    span_days = (latest_to - earliest_from).days + 1

    # Ticket 4276: detect real coverage gaps between consecutive selected
    # periods (not just whether the overall span is wide enough) -- see
    # _PAYSTUB_GAP_THRESHOLD_DAYS and the docstring above.
    coverage_gaps: list[dict] = []
    for (_, prev_to, _), (next_from, _, _) in zip(selected, selected[1:]):
        gap_days = (next_from - prev_to).days - 1
        if gap_days > _PAYSTUB_GAP_THRESHOLD_DAYS:
            coverage_gaps.append({
                "gap_start": (prev_to + timedelta(days=1)).isoformat(),
                "gap_end": (next_from - timedelta(days=1)).isoformat(),
                "gap_days": gap_days,
            })

    # Build merged extracted_fields on top of the most-recent stub's fields
    merged_fields = dict(most_recent_fields)
    merged_fields.update({
        "payStubPeriodFrom": earliest_from.isoformat(),
        "payStubPeriodTo": latest_to.isoformat(),
        "periodSpanDays": span_days,
        "current_total": current_total,
        "hours_total": hours_total,
        "YTD": ytd if ytd else most_recent_fields.get("YTD"),
        "pay_periods": pay_periods,
        "coverage_gaps": coverage_gaps,
        "has_coverage_gap": bool(coverage_gaps),
    })

    merged_entry = dict(most_recent_entry)
    merged_entry["extracted_fields"] = merged_fields
    # A merged paystub represents several physical documents; keep every
    # contributing UUID so a condition satisfied by it points to all of them.
    merged_ids = [e.get("document_id") for _, _, e in selected if e.get("document_id")]
    if merged_ids:
        merged_entry["document_ids"] = merged_ids
    if coverage_gaps:
        gap_desc = "; ".join(
            f"missing {g['gap_start']} to {g['gap_end']}" for g in coverage_gaps
        )
        merged_entry["name"] = (
            f"Paystub ({earliest_from.isoformat()} – {latest_to.isoformat()}, "
            f"{len(selected)} period{'s' if len(selected) != 1 else ''}, "
            f"{span_days} days — COVERAGE GAP: {gap_desc})"
        )
    else:
        merged_entry["name"] = (
            f"Paystub ({earliest_from.isoformat()} – {latest_to.isoformat()}, "
            f"{len(selected)} period{'s' if len(selected) != 1 else ''}, "
            f"{span_days} days)"
        )

    # Return the single merged entry plus any undated stubs
    return [merged_entry] + undated


# Ticket 4276 ACs 3/4: "Needs 12 months bank statements, all 12 in file ->
# all 12 linked, requirement met" / "one month missing -> requirement
# open, names the missing month." Unlike paystubs (_merge_paystubs above),
# bank statements must stay as SEPARATE entries -- AC3 explicitly says
# "all 12 linked", i.e. each physical statement keeps its own
# document_id/link, not one merged summary row. What was previously
# missing is any DETERMINISTIC signal about whether a set of statements
# for the same account is actually continuous: the satisfaction LLM had
# to do its own date math across however many raw statement entries exist
# in the file, with no pre-computed gap data to lean on (unlike paystubs,
# which get `coverage_gaps` for free via the merge above).
#
# data/canonical_doc_specs.json's "bank statement" entry: "12 or 24
# complete months must be from the same account" / "Statements must be
# consecutive" -- confirms grouping by account number (not merging
# different accounts together) is the right key, same spirit as
# _merge_paystubs grouping by the implicit single-employee period series.
#
# Real field names (statementPeriodFrom/statementPeriodTo/accounts[].
# accountNumber) confirmed against actual Tasktile extractions in
# compiled_inputs/{montes,niccum,nyarko}/manifest.json -- not guessed.
_BANK_STATEMENT_GAP_THRESHOLD_DAYS = 5  # statement cycles are monthly, not
# biweekly like paystubs (_PAYSTUB_GAP_THRESHOLD_DAYS=3) -- a few days'
# slack between one statement's cycle-end and the next one's cycle-start
# is normal billing-cycle noise, not a real missing-coverage gap.


def _bank_statement_account_number(fields: dict) -> str:
    """Best-effort account number for grouping bank statement entries that
    belong to the SAME account -- see _annotate_bank_statement_coverage.
    Falls back to "" (its own ungrouped bucket) when no account number is
    extracted, same "don't guess, don't crash" posture as every other
    best-effort helper in this module."""
    accounts = fields.get("accounts")
    if isinstance(accounts, list):
        for acct in accounts:
            if isinstance(acct, dict) and acct.get("accountNumber"):
                return str(acct["accountNumber"]).strip()
    return ""


def _annotate_bank_statement_coverage(entries: list[dict]) -> None:
    """Mutates each Bank Statement entry's extracted_fields in place to add
    a deterministic `_coverage_summary` (plus `_coverage_gaps` and
    `_coverage_span_days`) describing the continuous date range and any
    real gaps among every OTHER bank statement entry sharing the same
    account number. Entries are NOT merged or removed -- each keeps its
    own document_id so it still links individually (AC3's "all 12
    linked"); this only attaches pre-computed date-math so the
    satisfaction LLM doesn't have to recompute it itself across however
    many raw statement entries are in the file, and so a real gap gets
    named with exact dates (AC4) instead of being missed because the
    overall earliest-to-latest span merely LOOKS wide enough (the same
    false-"span is enough" failure mode _merge_paystubs' coverage_gaps
    fix already caught for paystubs).

    Entries with no parseable statementPeriodFrom/To, or no identifiable
    account number, are left untouched (grouped into their own "" bucket
    below, which still gets a summary for however many of them share no
    account number at all -- better than silently skipping them)."""
    by_account: dict[str, list[tuple[date, date, dict]]] = {}
    for entry in entries:
        fields = entry.get("extracted_fields") or {}
        from_dt = _parse_date(fields.get("statementPeriodFrom"))
        to_dt = _parse_date(fields.get("statementPeriodTo"))
        if from_dt is None or to_dt is None:
            continue
        acct_no = _bank_statement_account_number(fields)
        by_account.setdefault(acct_no, []).append((from_dt, to_dt, entry))

    for acct_no, dated in by_account.items():
        dated.sort(key=lambda x: (x[0], x[1]))

        coverage_gaps: list[dict] = []
        for (_, prev_to, _), (next_from, _, _) in zip(dated, dated[1:]):
            gap_days = (next_from - prev_to).days - 1
            if gap_days > _BANK_STATEMENT_GAP_THRESHOLD_DAYS:
                coverage_gaps.append({
                    "gap_start": (prev_to + timedelta(days=1)).isoformat(),
                    "gap_end": (next_from - timedelta(days=1)).isoformat(),
                    "gap_days": gap_days,
                })

        earliest = dated[0][0]
        latest = dated[-1][1]
        span_days = (latest - earliest).days + 1
        acct_label = f"account ending {acct_no[-4:]}" if acct_no else "this account"

        if coverage_gaps:
            gap_desc = "; ".join(
                f"missing {g['gap_start']} to {g['gap_end']}" for g in coverage_gaps
            )
            summary = (
                f"{len(dated)} statement(s) for {acct_label} span "
                f"{earliest.isoformat()} to {latest.isoformat()} ({span_days} days) "
                f"but have a COVERAGE GAP: {gap_desc}."
            )
        else:
            summary = (
                f"{len(dated)} statement(s) for {acct_label} provide continuous "
                f"coverage from {earliest.isoformat()} to {latest.isoformat()} "
                f"({span_days} days), no gaps."
            )

        for _, _, entry in dated:
            fields = dict(entry.get("extracted_fields") or {})
            fields["_coverage_summary"] = summary
            fields["_coverage_gaps"] = coverage_gaps
            fields["_coverage_span_days"] = span_days
            fields["has_coverage_gap"] = bool(coverage_gaps)
            entry["extracted_fields"] = fields


def parse_manifest(manifest_path: Union[str, Path]) -> list[dict]:
    """
    Parse a Tasktile manifest JSON file and return a submitted_documents list
    compatible with the pipeline's parse_submitted_documents tool.
    """
    manifest_path = Path(manifest_path)
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)
    return _parse_manifest_dict(manifest)


def parse_manifest_from_string(raw_json: str) -> list[dict]:
    """
    Parse a raw manifest JSON string (for cloud callers that pass the
    manifest as a state field instead of a file path).
    """
    manifest = json.loads(raw_json)
    return _parse_manifest_dict(manifest)


def _parse_manifest_dict(manifest: dict) -> list[dict]:
    """
    Core manifest parsing logic. Accepts an already-parsed dict.

    Each entry in the returned list:
        {
            "doc_id":          str,   # str(category_id)
            "name":            str,   # category_name
            "doc_type":        str,   # from CATEGORY_ID_TO_DOC_TYPE
            "extracted_fields": dict, # entity metadata from indexing
            "flags":           list,  # always [] (no flag data in manifest)
        }

    De-duplication: for each (category_id, group_name) pair, the doc with
    the latest indexing task end_time is kept.  Distinct group_names within
    the same category represent separate physical documents (e.g., two
    different paystubs) and are both included.
    """

    tasks: list[dict] = manifest.get("job", {}).get("tasks", [])
    documents: list[dict] = manifest.get("documents", [])

    task_index = _build_task_index(tasks)

    # Pre-pass: merge joint-1003/URLA entries (see _merge_1003_documents) so
    # that whichever borrower's data an extraction pass captured never gets
    # silently discarded — each (category_id, group_name, specific_type)
    # bucket of multi-borrower-1003 raw entries becomes ONE synthetic entry
    # carrying the most complete data for BOTH borrowers, before the general
    # single-person dedup below (which can't tell these apart on its own).
    _1003_buckets: dict[tuple, list[dict]] = {}
    _1003_doc_ids: set[str] = set()
    for doc in documents:
        cat = doc.get("category") or {}
        category_id = cat.get("category_id")
        metadata = doc.get("metadata") or {}
        if category_id is None or not _is_multi_borrower_1003(metadata):
            continue
        group_name = str(metadata.get("group_name", ""))
        specific_type = str(metadata.get("specificDocumentType") or "").strip().lower()
        bucket_key = (category_id, group_name, specific_type)
        _1003_buckets.setdefault(bucket_key, []).append(doc)
        if doc.get("id"):
            _1003_doc_ids.add(doc["id"])

    if _1003_buckets:
        documents = [d for d in documents if d.get("id") not in _1003_doc_ids]
        for entries in _1003_buckets.values():
            merged = _merge_1003_documents(entries)
            documents.append(merged)

    # Group documents by (category_id, group_name, specific_document_type).
    # The specific-type component keeps distinct sub-types (e.g. an original
    # lease vs. a renewal addendum, both category "Rental Agreement") from
    # being collapsed together just because a classifier happened to tag
    # them with the same group_name — see the module docstring.

    # Pass 1: for each (category_id, group_name, specific_type) bucket,
    # collect the set of distinct REAL (non-empty, non-placeholder) person
    # signatures seen. Only split a bucket by person when it genuinely
    # contains 2+ different people's documents (e.g. borrower's + co-
    # borrower's driver's license, both category "Drivers License" group
    # "1"). A bucket with just ONE real name — even if some entries in it
    # have a blank/placeholder name because that extraction pass failed to
    # read it — is NOT split; those are re-extractions of the SAME physical
    # document and should still collapse to the latest one, as before.
    base_key_names: dict[tuple, set[str]] = {}
    for doc in documents:
        cat = doc.get("category") or {}
        category_id = cat.get("category_id")
        if category_id is None:
            continue
        metadata = doc.get("metadata") or {}
        group_name = str(metadata.get("group_name", ""))
        specific_type = str(metadata.get("specificDocumentType") or "").strip().lower()
        person_sig = _person_signature(metadata)
        if person_sig:
            base_key = (category_id, group_name, specific_type)
            base_key_names.setdefault(base_key, set()).add(person_sig)

    # Pass 2: build the actual dedup groups. key → (doc dict, latest_ts)
    groups: dict[tuple, tuple[dict, int]] = {}

    for doc in documents:
        cat = doc.get("category") or {}
        category_id = cat.get("category_id")
        if category_id is None:
            continue

        metadata = doc.get("metadata") or {}
        group_name = str(metadata.get("group_name", ""))
        specific_type = str(metadata.get("specificDocumentType") or "").strip().lower()
        base_key = (category_id, group_name, specific_type)
        person_sig = _person_signature(metadata) if len(base_key_names.get(base_key, ())) >= 2 else ""

        key = (category_id, group_name, specific_type, person_sig, _file_signature(category_id, doc))
        doc_id = doc.get("id", "")
        ts = task_index.get(doc_id, 0)
        rank = _doc_rank(metadata, ts)

        existing = groups.get(key)
        if existing is None or rank > existing[1]:
            groups[key] = (doc, rank)

    # Build output — one entry per unique (category_id, group_name, specific_type)
    # Collect paystubs separately so they can be merged into a 30-day window.
    # Collect bank statements separately too so they can be annotated with
    # deterministic coverage-gap data (see _annotate_bank_statement_coverage)
    # -- unlike paystubs, these stay as separate entries in `result`, just
    # each gets the summary attached.
    result: list[dict] = []
    paystub_entries: list[dict] = []
    bank_statement_entries: list[dict] = []

    for (category_id, *_rest), (doc, _ts) in sorted(groups.items(), key=lambda x: x[0]):
        cat = doc.get("category") or {}
        category_name = cat.get("category_name", "unknown")
        metadata = doc.get("metadata") or {}

        doc_type = CATEGORY_ID_TO_DOC_TYPE.get(category_id, "other")
        extracted = _extract_entity_fields(metadata)

        # Physical document identity (the manifest's per-file UUID + blob id).
        # `doc_id` is the CATEGORY id (e.g. "349" = URLA 1003); `document_id`
        # is the unique uploaded-file UUID used to point a satisfied condition
        # back to the exact document that satisfied it. When this entry came
        # from _merge_1003_documents (multiple raw files merged into one
        # logical application), `_all_document_ids` carries every physical
        # file's id so the condition still points back to all of them.
        document_id = doc.get("id", "") or ""
        blob_id = doc.get("blob_id", "") or ""
        all_ids = doc.get("_all_document_ids")
        document_ids = list(all_ids) if all_ids else ([document_id] if document_id else [])

        entry = {
            "doc_id": str(category_id),
            "document_id": document_id,
            "document_ids": document_ids,
            "blob_id": blob_id,
            "name": category_name,
            "doc_type": doc_type,
            "extracted_fields": extracted,
            "flags": [],
        }

        if doc_type == "paystub":
            paystub_entries.append(entry)
        elif doc_type == "bank_statement":
            bank_statement_entries.append(entry)
            result.append(entry)
        else:
            result.append(entry)

    # Merge paystubs into a combined 30-day window entry
    if paystub_entries:
        result.extend(_merge_paystubs(paystub_entries, target_days=30))

    # Annotate (not merge) bank statements with deterministic per-account
    # coverage-gap data -- see _annotate_bank_statement_coverage. Mutates
    # the entries already appended to `result` above in place.
    if bank_statement_entries:
        _annotate_bank_statement_coverage(bank_statement_entries)

    return result


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Transform a Tasktile manifest JSON into submitted_documents_json format."
    )
    parser.add_argument("manifest", help="Path to the manifest JSON file")
    parser.add_argument(
        "--output", "-o", default="-",
        help="Output file path (default: stdout)"
    )
    parser.add_argument(
        "--pretty", action="store_true", default=True,
        help="Pretty-print JSON output (default: true)"
    )
    args = parser.parse_args()

    docs = parse_manifest(args.manifest)
    indent = 2 if args.pretty else None
    out_json = json.dumps(docs, indent=indent, default=str)

    if args.output == "-":
        sys.stdout.write(out_json + "\n")
    else:
        Path(args.output).write_text(out_json + "\n", encoding="utf-8")
        print(f"Wrote {len(docs)} documents to {args.output}", file=sys.stderr)
