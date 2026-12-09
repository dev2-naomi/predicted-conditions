"""
coborrower.py — Per-party document attribution from a single manifest.

Runs as a post-pipeline graph node (after STEP_09). There is no separate
co-borrower input: the parties are auto-detected from the eligibility JSON
(falling back to the loan XML's BORROWER_2), and each manifest document is
fuzzy-matched by its name metadata to a party. Each party then gets the FULL
condition set, satisfied ONLY by the documents assigned to that party:

  1. Resolve parties (primary + optional co-borrower) via ``resolve_parties``.
  2. Assign every submitted document to a party via ``assign_docs_to_parties``
     (unnamed/loan-level docs go to all parties; joint docs go to both).
  3. For each party, take the borrower's canonical required-doc set
     (module_outputs["08"]), restore the full specification list, and re-run the
     SAME satisfaction + status logic against that party's assigned documents.
  4. Rebuild the AUS display block, apply the output display-name rename, and
     tag ``party`` (borrower/coborrower) with ``applicable_parties=[name]``.

All parties' requests live in the single ``final_output.document_requests``
array (the chosen "single array tagged by party" output shape). A single-party
loan keeps today's behavior (everything tagged ``party="borrower"``).
"""

from __future__ import annotations

import copy
import json
import logging
import re
from difflib import SequenceMatcher
from typing import Any

from tools.merger_tools import (
    assign_confidence_scores,
    assign_statuses,
    attach_per_spec_guideline_references,
    enrich_category_ids,
    run_satisfaction_pass,
)
from tools.presentation_tools import _aus_restyle_spec
from tools.shared.normalize import (
    apply_output_display_name,
    normalize_document_structure,
)
from tools.shared.party_scope import is_borrower_specific
from tools.shared.xml_parser import parse_mismo_xml

logger = logging.getLogger(__name__)


def _spec_text(spec: Any) -> str:
    if isinstance(spec, str):
        return spec
    if isinstance(spec, dict):
        return (
            spec.get("text") or spec.get("specification")
            or spec.get("description") or ""
        )
    return str(spec)


def _restore_full_specifications(dr: dict) -> None:
    """Fold satisfied_specifications back into specifications so the co-borrower
    is evaluated against the complete requirement list, not the borrower's
    already-reduced one. Mutates in place."""
    specs = list(dr.get("specifications") or [])
    seen = {_spec_text(s).strip().lower() for s in specs}
    for sat in dr.get("satisfied_specifications") or []:
        text = _spec_text(sat)
        if text and text.strip().lower() not in seen:
            specs.append(text)
            seen.add(text.strip().lower())
    dr["specifications"] = specs
    dr["satisfied_specifications"] = []


def _rebuild_display(dr: dict, borrower_display: dict | None) -> dict:
    """Rebuild the AUS display block for a co-borrower doc.

    Reuses the borrower's styled heading / reason / review notes (same document
    type ⇒ same purpose), but recomputes the satisfied-vs-needed requirement
    split from THIS party's specifications, mirroring presentation_tools.
    """
    display: dict[str, Any] = {}
    if isinstance(borrower_display, dict):
        display = {
            k: copy.deepcopy(v)
            for k, v in borrower_display.items()
            if k in ("reason_for_requirement", "review_notes")
        }

    display["document_heading"] = dr.get("document_type", "")

    styled_sats: list[str] = []
    for item in dr.get("satisfied_specifications") or []:
        if isinstance(item, dict):
            text = item.get("specification", "")
            reason = (item.get("reason") or "").strip()
            ref = (item.get("guideline_reference") or "").strip()
        else:
            text, reason, ref = str(item), "", ""
        if not text:
            continue
        base = _aus_restyle_spec(text).rstrip(".")
        styled = (f"{base} — {reason}" if reason
                  else f"{base} — confirmed by submitted document.")
        if ref:
            styled += f" (Source: {ref})"
        styled_sats.append(styled)
    display["satisfied_requirements"] = styled_sats

    styled_reqs: list[str] = []
    for spec in dr.get("specifications") or []:
        text = _spec_text(spec)
        ref = (spec.get("guideline_reference") or "").strip() if isinstance(spec, dict) else ""
        if text:
            styled = _aus_restyle_spec(text)
            if ref:
                styled = styled.rstrip(".") + f" (Source: {ref})."
            styled_reqs.append(styled)
    display["documentation_requirements"] = styled_reqs

    # Surface when this document is actually required (e.g. "only for
    # wholesale/TPO transactions") as the FIRST entry of
    # documentation_requirements -- same reasoning/placement as
    # presentation_tools.style_document_requests, since the frontend
    # only renders documentation_requirements, not a separate key.
    presence = (dr.get("presence_requirement") or "").strip()
    if presence and (not styled_reqs or styled_reqs[0] != presence):
        display["documentation_requirements"] = [presence] + [
            r for r in styled_reqs if r != presence
        ]

    # Point back to the co-borrower manifest file(s) that satisfied this condition.
    display["document_ids"] = dr.get("document_ids") or []

    return display


def build_party_document_requests(
    canonical_docs: list[dict],
    borrower_final_docs: list[dict],
    party_submitted_docs: list[dict],
    party_name: str,
    party_tag: str,
    scenario_summary: dict,
    document_inventory: list | None = None,
) -> list[dict]:
    """Produce one party's document_requests (tagged ``party=party_tag``).

    Args:
        canonical_docs: pre-rename ranked docs (module_outputs["08"]); canonical
            names so alias/satisfaction matching works.
        borrower_final_docs: the styled final docs (renamed labels + display),
            used only to reuse heading/reason/review-note styling.
        party_submitted_docs: the subset of parsed manifest documents assigned
            to this party (see ``assign_docs_to_parties``).
        party_name: the party's display name (goes into ``applicable_parties``).
        party_tag: "borrower" or "coborrower".
        scenario_summary: shared scenario (loan facts + eligibility).
        document_inventory: state["document_inventory"] — needed to re-run
            generate_final_output's category_ids enrichment per party (see
            enrich_category_ids's docstring for why this can't just reuse
            borrower_final_docs's already-computed category_ids).
    """
    docs = copy.deepcopy(canonical_docs)
    for dr in docs:
        _restore_full_specifications(dr)
        # Clear any satisfaction stamped against the full manifest so each party
        # is evaluated purely against its own assigned documents.
        dr["document_ids"] = []
        # Stamp party/applicable_parties BEFORE running the satisfaction pass
        # below (not after) — run_satisfaction_pass's per-party-scoped checks
        # (_scope_reference_context_to_parties for name-matching specs,
        # _find_ownership_companion_fields for CPA-letter/ownership specs)
        # both key off dr["applicable_parties"] to know which single borrower
        # a request belongs to. Setting this only in the final loop below
        # (after the satisfaction pass already ran) left it unset/None during
        # the actual check on every multi-party loan, silently no-oping both
        # of those per-party lookups for the exact co-borrower/2-party case
        # they exist to handle.
        dr["party"] = party_tag
        dr["applicable_parties"] = [party_name] if party_name else []

    # Re-evaluate satisfaction + status against this party's assigned documents.
    run_satisfaction_pass(docs, party_submitted_docs, scenario_summary)
    assign_statuses(docs, party_submitted_docs)

    # Re-run the same category_ids enrichment generate_final_output ran on
    # the (whole-manifest) borrower output — on canonical_docs straight from
    # module_outputs["08"], category_ids is usually still unset for anything
    # that relied on that enrichment's fallback/alias resolution (vs. being
    # carried forward from required_documents_json), and borrower_final_docs'
    # already-computed values can't just be copied over since document_ids
    # here is rescoped to only this party's own documents. Must run BEFORE
    # apply_output_display_name below (canonical, not display, names).
    enrich_category_ids(docs, document_inventory or [])

    # Recompute confidence per-party: satisfied_specifications above was just
    # re-evaluated against this party's own submitted documents only, so the
    # score must be recomputed here rather than reused from the whole-
    # manifest borrower_final_docs pass. See assign_confidence_scores's
    # docstring.
    assign_confidence_scores(docs)

    # Same per-requirement guideline-citation conversion
    # generate_final_output runs for the (whole-manifest) borrower pass —
    # must re-run here too since this party's specifications/
    # satisfied_specifications were just independently re-split above
    # against ONLY this party's own documents (_restore_full_specifications
    # at the top of this function folds any already-satisfied spec back in
    # as a bare string, losing whatever dict shape it had, so this can't
    # just be inherited from canonical_docs). Safe to call even if
    # generate_final_output already converted these same dicts upstream —
    # see attach_per_spec_guideline_references' docstring for why it's a
    # no-op on already-structured entries.
    attach_per_spec_guideline_references(docs)

    # Map borrower final display blocks by their (renamed) document_type so we
    # can reuse styling.
    final_display_by_type: dict[str, dict] = {}
    for fd in borrower_final_docs:
        dt = (fd.get("document_type") or "").strip().lower()
        if dt and isinstance(fd.get("display"), dict):
            final_display_by_type[dt] = fd["display"]

    out: list[dict] = []
    for dr in docs:
        dr = normalize_document_structure(dr)
        dr["document_type"] = apply_output_display_name(dr.get("document_type", ""))
        borrower_disp = final_display_by_type.get(
            (dr.get("document_type") or "").strip().lower()
        )
        dr["display"] = _rebuild_display(dr, borrower_disp)
        out.append(dr)

    return out


def _fold_party_into_display(dr: dict) -> None:
    """Surface the ``party`` tag (and the root-level ``document_ids``) inside
    ``display`` so the frontend — which renders only ``display`` — always has
    both, regardless of whether STEP_09's style_document_requests actually ran
    for this document. Mutates in place.

    style_document_requests (tools/presentation_tools.py) is the tool that
    normally copies document_ids into display, but it only runs when STEP_09
    executes and styles that specific document_type. On a run that ends at
    STEP_08 (e.g. the orchestrator stops before STEP_09 — observed live on a
    single-borrower thread), display never gets that copy and is left as the
    bare ``{"party": ...}`` placeholder with no document_ids at all, even
    though the root-level ``document_ids`` field is already populated. Since
    this function runs unconditionally for every document request on every
    run (the single choke point before final_output is returned), re-syncing
    document_ids here too guarantees the invariant holds either way.
    """
    display = dr.get("display")
    if not isinstance(display, dict):
        display = {}
        dr["display"] = display
    display["party"] = dr.get("party", "borrower")
    display["document_ids"] = dr.get("document_ids") or []
    # Same unconditional re-sync as above, for the same reason: on a run
    # that ends at STEP_08 (no style_document_requests call), documentation_
    # requirements never gets built at all, so presence_requirement would
    # otherwise be lost entirely even though the root-level field is already
    # populated. Fold it in as the first entry, same placement the normal
    # styling paths use, rather than a separate display key.
    presence = (dr.get("presence_requirement") or "").strip()
    if presence:
        doc_reqs = display.get("documentation_requirements")
        if not isinstance(doc_reqs, list):
            doc_reqs = []
        if not doc_reqs or doc_reqs[0] != presence:
            display["documentation_requirements"] = [presence] + [
                r for r in doc_reqs if r != presence
            ]


# ---------------------------------------------------------------------------
# Party resolution (eligibility -> loan XML BORROWER_2)
# ---------------------------------------------------------------------------


def _norm_name(name: str) -> str:
    """Normalize a person name for fuzzy comparison: lowercase, drop commas and
    punctuation (so "Matthew,O'Malley" and "MATTHEW OMALLEY" collapse to the
    same token string), collapse whitespace."""
    s = (name or "").lower().replace(",", " ")
    s = re.sub(r"[^a-z0-9 ]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _name_matches(a: str, b: str, threshold: float = 0.82) -> bool:
    """True when two names plausibly refer to the same person.

    Handles case/punctuation differences (via normalization), whole-string
    similarity (SequenceMatcher ratio), and full first+last token overlap.
    A single shared token (e.g. only a shared last name) is NOT enough.
    """
    na, nb = _norm_name(a), _norm_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if SequenceMatcher(None, na, nb).ratio() >= threshold:
        return True
    shared = set(na.split()) & set(nb.split())
    return len(shared) >= 2


def _load_eligibility(state: dict) -> dict:
    raw = state.get("eligibility_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
    return {}


def _find_key(obj: Any, key: str) -> Any:
    """Depth-first search for the first scalar value under *key* anywhere in a
    nested dict/list structure."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key and not isinstance(v, (dict, list)):
                return v
        for v in obj.values():
            found = _find_key(v, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key(item, key)
            if found is not None:
                return found
    return None


def _elig_name(elig: dict, first_key: str, last_key: str) -> str | None:
    first = _find_key(elig, first_key)
    last = _find_key(elig, last_key)
    name = " ".join(str(x).strip() for x in (first, last) if x and str(x).strip())
    return name or None


def _xml_borrower_names(state: dict) -> list[str]:
    # 2026-12 input split: mismo_xml is the dedicated real-MISMO-XML field
    # now; loan_file_xml is routinely the flat/formatted JSON shape (which
    # never carries borrower names) going forward. Still fall back to
    # loan_file_xml for callers from before the split that may still send
    # raw XML there.
    raw = state.get("mismo_xml") or state.get("loan_file_xml") or ""
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        profile = parse_mismo_xml(raw)
        return [n for n in (profile.get("borrower_names") or []) if n]
    except Exception as e:  # noqa: BLE001 — never break the pass on XML issues
        logger.warning("Loan XML borrower-name parse failed: %s", e)
        return []


# Manifest metadata keys that carry a structured, ordered list of borrower
# entries (index 0 = primary, index 1+ = co-borrower(s)) — seen on the URLA
# 1003 and the Prequal Response Form respectively. Checked in this order on
# every manifest document; the first one found wins.
_MANIFEST_BORROWER_LIST_KEYS = ("new1003Borrowers", "borrowers")
_BLANK_NAME_PLACEHOLDERS = {"", "[blank]", "unknown", "n/a"}


def _manifest_borrower_name(entry: dict) -> str:
    name_obj = entry.get("name") if isinstance(entry.get("name"), dict) else entry
    if not isinstance(name_obj, dict):
        return ""
    first = str(name_obj.get("firstName") or name_obj.get("first_name") or "").strip()
    last = str(name_obj.get("lastName") or name_obj.get("last_name") or "").strip()
    if first.lower() in _BLANK_NAME_PLACEHOLDERS:
        first = ""
    if last.lower() in _BLANK_NAME_PLACEHOLDERS:
        last = ""
    return " ".join(p for p in (first, last) if p)


def _manifest_borrower_names(state: dict) -> list[str]:
    """Extracts borrower names directly from manifest documents' own
    structured fields, when present (e.g. the URLA 1003's
    ``new1003Borrowers`` array, or the Prequal Response Form's ``borrowers``
    array) — index 0 is the primary borrower, index 1+ are co-borrower(s).

    This is by far the most reliably *present* party-identity source (nearly
    every loan has a URLA 1003 or Prequal form, regardless of loan_file_xml
    format or whether eligibility_json was supplied), but is checked last in
    resolve_parties() since the other sources are more explicitly
    authoritative when present. It exists specifically to cover loans whose
    loan_file_xml is the flat-JSON shape (which never carries borrower names
    by design — see _flat_loan_json_to_profile) and which don't separately
    supply eligibility_json either; without this fallback such loans report
    zero resolved parties and every borrower-specific document silently
    collapses into one undifferentiated "borrower" entry.
    """
    raw = state.get("manifest_json")
    if isinstance(raw, str) and raw.strip():
        try:
            manifest = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
    elif isinstance(raw, dict):
        manifest = raw
    else:
        return []
    if not isinstance(manifest, dict):
        return []

    for doc in manifest.get("documents") or []:
        if not isinstance(doc, dict):
            continue
        metadata = doc.get("metadata")
        if not isinstance(metadata, dict):
            continue
        for key in _MANIFEST_BORROWER_LIST_KEYS:
            entries = metadata.get(key)
            if not isinstance(entries, list) or not entries:
                continue
            names = [
                _manifest_borrower_name(e) for e in entries if isinstance(e, dict)
            ]
            names = [n for n in names if n]
            if names:
                return names
    return []


def resolve_parties(state: dict) -> list[dict]:
    """Resolve the loan's parties as [{"name","role","tag"}].

    Identity order:
      - primary: scenario_summary.borrowers[primary] -> eligibility
        borrower_first/last_name -> loan XML BORROWER_1 -> manifest
        documents' own structured borrower array (index 0).
      - co-borrower: scenario_summary.borrowers[co-borrower] -> eligibility
        CoBorrowerFirstName/LastName -> loan XML BORROWER_2 -> manifest
        documents' own structured borrower array (index 1).

    The manifest-derived source is checked last (see
    ``_manifest_borrower_names``) — it's a fallback for when none of the
    more explicit sources carry any identity data at all, not a
    replacement for them.

    Returns a single primary when no distinct co-borrower is found.
    """
    ss = state.get("scenario_summary", {}) or {}
    primary: str | None = None
    co: str | None = None
    for b in ss.get("borrowers") or []:
        name = (b.get("name") or "").strip()
        if not name or name.lower() == "unknown":
            continue
        role = (b.get("role") or "").lower()
        if "co" in role:
            co = co or name
        elif not primary:
            primary = name

    elig = _load_eligibility(state)
    if not primary:
        primary = (
            _elig_name(elig, "borrower_first_name", "borrower_last_name")
            or _elig_name(elig, "BorrowerFirstName", "BorrowerLastName")
        )
    if not co:
        co = (
            _elig_name(elig, "CoBorrowerFirstName", "CoBorrowerLastName")
            or _elig_name(elig, "co_borrower_first_name", "co_borrower_last_name")
        )

    if not primary or not co:
        xml_names = _xml_borrower_names(state)
        if not primary and xml_names:
            primary = xml_names[0]
        if not co and len(xml_names) > 1:
            co = xml_names[1]

    if not primary or not co:
        manifest_names = _manifest_borrower_names(state)
        if not primary and manifest_names:
            primary = manifest_names[0]
        if not co and len(manifest_names) > 1:
            co = manifest_names[1]

    parties: list[dict] = []
    if primary:
        parties.append({"name": primary, "role": "primary", "tag": "borrower"})
    if co and _norm_name(co) != _norm_name(primary or ""):
        parties.append({"name": co, "role": "co-borrower", "tag": "coborrower"})
    return parties


# ---------------------------------------------------------------------------
# Document -> party assignment (fuzzy name matching)
# ---------------------------------------------------------------------------


def _doc_party_names(doc: dict) -> list[str]:
    """Pull the person name(s) recorded on a parsed manifest document.

    Different document types nest the person's name under different keys
    depending on the extraction schema — e.g. ``customer`` for income docs,
    ``owner`` for IDs (driver's license), ``applicant1``/``applicant2`` for
    multi-borrower credit reports, plain ``borrowers``/entries for others.
    Rather than hardcode every schema (and silently miss the next one — this
    is exactly how a driver's license's ``owner`` name went undetected and
    the document fell back to "assign to ALL parties", satisfying the
    co-borrower's photo-ID requirement with the primary borrower's license),
    recursively scan extracted_fields for any dict carrying a real
    (non-placeholder) firstName+lastName pair, wherever it's nested.

    Placeholder entries (e.g. a credit report's ``alerts[].applicant`` stub
    with every field ``null``) are naturally skipped since firstName/lastName
    aren't non-empty strings there.
    """
    ef = doc.get("extracted_fields", {}) or {}
    names: list[str] = []

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            first = obj.get("firstName")
            last = obj.get("lastName")
            if isinstance(first, str) and isinstance(last, str) and first.strip() and last.strip():
                middle = obj.get("middleName") or ""
                parts = [first.strip(), str(middle).strip(), last.strip()]
                nm = " ".join(p for p in parts if p)
                if nm:
                    names.append(nm)
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(ef)

    # A couple of schemas store the name as a single already-joined field
    # rather than firstName/lastName parts.
    cust = ef.get("customer")
    if isinstance(cust, str) and cust.strip():
        names.append(cust.strip())
    for b in ef.get("borrowers") or []:
        if isinstance(b, str) and b.strip():
            names.append(b.strip())

    return names


def assign_docs_to_parties(
    submitted_docs: list[dict],
    parties: list[dict],
) -> dict[str, list[dict]]:
    """Assign each submitted document to one or more parties by fuzzy name match.

    Rules:
      - A document naming a party goes to that party (or both, if it names both).
      - A document with NO name (loan-level, e.g. appraisal/title) goes to ALL
        parties, so each party's loan-level conditions can be satisfied.
      - A document that names someone but matches no known party also goes to
        ALL parties (we cannot disambiguate, so we do not drop it).
    """
    names = [p["name"] for p in parties]
    result: dict[str, list[dict]] = {n: [] for n in names}

    for doc in submitted_docs:
        doc_names = _doc_party_names(doc)
        if not doc_names:
            for n in names:
                result[n].append(doc)
            continue

        matched = {
            pn for dn in doc_names for pn in names if _name_matches(dn, pn)
        }
        if not matched:
            matched = set(names)
        for pn in matched:
            result[pn].append(doc)

    return result


def apply_coborrower_pass(state: dict) -> dict:
    """Post-pipeline pass. Auto-detects the loan's parties and builds a full
    condition set per party, each satisfied only by that party's documents.

    Loan-level (non-borrower-specific) document types — appraisal, title,
    hazard insurance, wire transfer, etc., per data/document_party_scope.json
    — are NOT split per party: one shared document covers every party on the
    loan, so duplicating it under both ``party="borrower"`` and
    ``party="coborrower"`` would just be two identical copies. Those get
    ``party=None`` / ``applicable_parties=None`` instead, straight from the
    already-computed (whole-submitted-doc-set) borrower_final entry. Only
    borrower-specific types (IDs, tax docs, paystubs, etc.) get the per-party
    split below.

    Single-party loans keep today's behavior for borrower-specific docs (all
    tagged ``party="borrower"``); shared docs are still ``party=None`` even
    then, since "not tied to a specific person" doesn't depend on how many
    people are on the loan. Returns a state update dict ({} when there is
    nothing to do). Never raises — on any error it falls back to the
    borrower output.
    """
    final_output = dict(state.get("final_output") or {})
    borrower_final = list(final_output.get("document_requests") or [])
    if not borrower_final:
        return {}

    scenario_summary = state.get("scenario_summary", {}) or {}
    canonical = (
        state.get("module_outputs", {})
        .get("08", {})
        .get("ranked_document_requests", [])
    )
    submitted_docs = scenario_summary.get("_submitted_docs", []) or []

    # Loan-level docs: one shared copy, already satisfied against the full
    # submitted-doc set, not attributed to any one party.
    shared_docs: list[dict] = []
    borrower_specific_final: list[dict] = []
    for dr in borrower_final:
        dr = dict(dr)
        if is_borrower_specific(dr.get("document_type", "")):
            borrower_specific_final.append(dr)
        else:
            dr["party"] = None
            dr["applicable_parties"] = None
            shared_docs.append(dr)

    try:
        parties = resolve_parties(state)
    except Exception as e:  # noqa: BLE001 — never break borrower output
        logger.warning("Party resolution failed: %s", e)
        parties = []

    if len(parties) < 2 or not canonical:
        # Single-party loan (or no canonical set to rebuild from): tag the
        # existing borrower-specific set and, when known, stamp the
        # primary's name. Shared docs stay party=None regardless.
        primary_name = parties[0]["name"] if parties else ""
        for dr in borrower_specific_final:
            # Force (not setdefault) to "borrower": on a single-party loan
            # this is the only correct value regardless of what an earlier
            # per-module LLM step may have already stamped here (observed to
            # sometimes be the borrower's literal full name instead of the
            # "borrower"/"coborrower" tag — non-deterministic LLM wording,
            # not a real per-party distinction on a single-borrower loan).
            dr["party"] = "borrower"
            if primary_name and not dr.get("applicable_parties"):
                dr["applicable_parties"] = [primary_name]
        combined = shared_docs + borrower_specific_final
    else:
        canonical_borrower_specific = [
            dr for dr in canonical
            if is_borrower_specific(dr.get("document_type", ""))
        ]
        assignments = assign_docs_to_parties(submitted_docs, parties)
        document_inventory = state.get("document_inventory", [])
        per_party: list[dict] = []
        for party in parties:
            party_docs = assignments.get(party["name"], [])
            try:
                per_party.extend(
                    build_party_document_requests(
                        canonical_borrower_specific, borrower_specific_final,
                        party_docs, party["name"], party["tag"], scenario_summary,
                        document_inventory,
                    )
                )
            except Exception as e:  # noqa: BLE001 — never break borrower output
                logger.warning(
                    "Party document build failed for %s: %s", party.get("name"), e
                )
        if not per_party and borrower_specific_final:
            # Fall back to the untouched borrower-specific set on total failure.
            # Force (see comment above) rather than setdefault.
            for dr in borrower_specific_final:
                dr["party"] = "borrower"
            per_party = borrower_specific_final
        combined = shared_docs + per_party

    # Surface the party tag inside `display` (the frontend renders only display).
    for dr in combined:
        _fold_party_into_display(dr)

    final_output["document_requests"] = combined

    # Refresh stats, adding a per-party breakdown ("shared" for loan-level docs).
    stats = dict(final_output.get("stats") or {})
    by_party: dict[str, int] = {}
    for dr in combined:
        p = dr.get("party") or "shared"
        by_party[p] = by_party.get(p, 0) + 1
    stats["total_document_requests"] = len(combined)
    stats["by_party"] = by_party
    final_output["stats"] = stats

    return {"final_output": final_output}
