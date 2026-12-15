"""
presentation_tools.py — Tools for STEP_09: AUS-Like Presentation Styler.

Two tools:
  1. get_final_document_requests — read-only: surfaces final_output.document_requests
     (document_type/specifications/reasons_needed/satisfied_specifications) so the
     model has something to restyle. Must be called before style_document_requests.
  2. style_document_requests — merge LLM-generated display blocks into final_output
"""

from __future__ import annotations

import json
from difflib import SequenceMatcher
from typing import Any

from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.prebuilt import InjectedState
from langgraph.types import Command
from typing_extensions import Annotated


def _spec_text(spec: Any) -> str:
    """Extract the text content from a spec (string or dict).

    Duplicated from tools.merger_tools._spec_text (same reasoning as
    agent.py/merger_tools.py's duplicated _with_cache_breakpoint: avoids a
    cross-module import purely for a 5-line helper).
    """
    if isinstance(spec, str):
        return spec
    if isinstance(spec, dict):
        return spec.get("text") or spec.get("specification") or spec.get("description") or str(spec)
    return str(spec)


_AUS_VERBS = {
    "must include": "Confirm",
    "must show": "Verify",
    "must be": "Confirm",
    "must provide": "Obtain",
    "must cover": "Confirm",
    "must identify": "Verify",
    "must confirm": "Confirm",
    "must contain": "Verify",
    "must display": "Verify",
}


def _aus_restyle_spec(spec: str) -> str:
    """Restyle a raw specification into AUS-inspired language."""
    s = spec.strip()
    lower = s.lower()
    for prefix, verb in _AUS_VERBS.items():
        if lower.startswith(prefix):
            remainder = s[len(prefix):].strip()
            if remainder and remainder[0].isupper():
                remainder = remainder[0].lower() + remainder[1:]
            styled = f"{verb} {remainder}"
            if not styled.endswith("."):
                styled += "."
            return styled
    if not s.endswith("."):
        s += "."
    return s


def _normalize_key(s: str) -> str:
    return s.strip().lower().replace("-", " ").replace("_", " ")


def _best_match(name: str, candidates: list[str], threshold: float = 0.55) -> str | None:
    """Find the best fuzzy match for *name* among *candidates*."""
    norm = _normalize_key(name)
    best_score, best_candidate = 0.0, None
    for c in candidates:
        score = SequenceMatcher(None, norm, _normalize_key(c)).ratio()
        if score > best_score:
            best_score, best_candidate = score, c
    if best_score >= threshold:
        return best_candidate
    return None


@tool
def get_final_document_requests(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Read-only: return the finalized document_requests produced by STEP_08
    (final_output.document_requests) -- document_type, the still-outstanding
    specifications, reasons_needed, and satisfied_specifications for each.

    Call this FIRST in STEP_09, before style_document_requests. There is
    otherwise no way to see this data: it lives only in internal graph
    state, not in any prior tool's visible output, so style_document_requests
    cannot be called with real content without reading this first (added
    2026-11-13 after confirming every run previously reached STEP_09 with no
    way to discover the real document_type strings/specs, causing the model
    to call style_document_requests with an empty styled_displays list,
    1-2 wasted recovery turns trying other tools first, and a permanently
    unstyled 0/N output -- see the STEP_09 plan's step 1, "Read
    final_output.document_requests from state", which assumed this was
    already visible).

    Does not modify final_output -- purely a read.
    """
    s = state or {}
    document_requests = (s.get("final_output") or {}).get("document_requests") or []
    if not document_requests:
        return Command(update={"messages": [ToolMessage(
            "No document_requests found in final_output -- STEP_08 may not "
            "have completed yet (call get_workflow_status to check).",
            tool_call_id=tool_call_id,
        )]})

    payload = []
    for dr in document_requests:
        if not isinstance(dr, dict):
            continue
        satisfied = []
        for item in dr.get("satisfied_specifications") or []:
            if isinstance(item, dict):
                satisfied.append({
                    "specification": item.get("specification", ""),
                    "reason": item.get("reason", ""),
                })
            else:
                satisfied.append({"specification": str(item), "reason": ""})
        payload.append({
            "document_type": dr.get("document_type", ""),
            # Only the STILL-outstanding specs -- satisfied ones are listed
            # separately below and must NOT be re-introduced into
            # documentation_requirements (see the STEP_09 plan's rule #4).
            "specifications": [_spec_text(sp) for sp in dr.get("specifications") or []],
            "reasons_needed": [str(r) for r in dr.get("reasons_needed") or []],
            "satisfied_specifications": satisfied,
        })

    content = (
        f"{len(payload)} document_requests to style (exact document_type "
        "strings below -- copy them verbatim into style_document_requests, "
        "do not paraphrase):\n" + json.dumps(payload, indent=2)
    )
    return Command(update={"messages": [ToolMessage(content, tool_call_id=tool_call_id)]})


@tool
def style_document_requests(
    styled_displays: list[dict],
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Attach AUS-styled display blocks to the final output document requests.
    This tool merges incrementally — call it multiple times for batches and
    previously attached display blocks are preserved.

    Args:
        styled_displays: A list of objects, each with:
            - document_type: str matching an existing document_request
            - display: dict with document_heading, documentation_requirements,
              reason_for_requirement, review_notes, satisfied_requirements
              (document_ids is stamped in automatically after merging, a
              presence_requirement sentence is auto-prepended as the first
              entry of documentation_requirements, and a single `reasoning`
              string -- one short plain-language paragraph explaining why
              whatever's still open on this document remains open -- is
              carried in automatically when one was generated -- don't
              bother generating any of those three yourself)
    """
    s = state or {}
    final_output: dict = dict(s.get("final_output") or {})
    doc_requests: list[dict] = list(final_output.get("document_requests", []))

    # Build exact-match lookup first
    display_map: dict[str, dict] = {}
    for entry in styled_displays:
        dt = (entry.get("document_type") or "").strip()
        display = entry.get("display")
        if dt and isinstance(display, dict):
            display_map[dt.lower()] = display

    # Collect existing document_type names for fuzzy fallback
    doc_type_names = [(dr.get("document_type") or "").strip() for dr in doc_requests]

    matched = 0
    unmatched: list[str] = []
    for dr in doc_requests:
        dt = (dr.get("document_type") or "").strip().lower()
        if dt in display_map:
            dr["display"] = display_map[dt]
            matched += 1
        elif not dr.get("display") or not dr["display"].get("document_heading"):
            # Don't overwrite an existing valid display from a previous batch
            dr.setdefault("display", {})

    # Fuzzy-match any leftover display entries that didn't match exactly
    matched_keys = {(dr.get("document_type") or "").strip().lower() for dr in doc_requests if dr.get("display") and dr["display"].get("document_heading")}
    for entry in styled_displays:
        dt = (entry.get("document_type") or "").strip()
        if dt.lower() in matched_keys:
            continue
        display = entry.get("display")
        if not dt or not isinstance(display, dict):
            continue
        candidate = _best_match(dt, doc_type_names)
        if candidate and candidate.lower() not in matched_keys:
            for dr in doc_requests:
                if (dr.get("document_type") or "").strip().lower() == candidate.lower():
                    dr["display"] = display
                    matched += 1
                    matched_keys.add(candidate.lower())
                    break
        else:
            unmatched.append(dt)

    for dr in doc_requests:
        display = dr.get("display")
        if not isinstance(display, dict):
            continue

        # --- Fix heading: must match the canonical document_type exactly ---
        # Only apply when display has real content (LLM actually styled it).
        canonical_dt = (dr.get("document_type") or "").strip()
        if canonical_dt and display.get("document_heading"):
            display["document_heading"] = canonical_dt

        # --- Surface the manifest document UUID(s) that satisfied this
        # condition so the frontend can deep-link to the exact uploaded file. ---
        display["document_ids"] = dr.get("document_ids") or []

        # --- Surface the single document-level reasoning covering this
        # document's full requirements picture -- what's already confirmed
        # AND what's still open/why -- as one short, plain-language
        # paragraph from tools.merger_tools._llm_summarize_document_requirements
        # (added 14 Dec 2026, revised same-day twice per explicit
        # correction: first "it should be one reasoning object ... one
        # paragraph explaining it for all" rather than a separate
        # reasoning per requirement, then "make it actually summary of all
        # inner requirements unsatisfied or not" rather than only
        # discussing the gaps).
        # Carried straight from the raw document_request rather than
        # regenerated here, for the same "ground truth, not freeform LLM
        # restyling" reason this whole block exists. Omitted entirely when
        # the document has no open specs (fully satisfied) or generation
        # was never attempted.
        open_specs_reasoning = (dr.get("reasoning") or "").strip()
        if open_specs_reasoning:
            display["reasoning"] = open_specs_reasoning

        # --- Authoritative split: derive the two requirement lists directly
        # from the raw specifications / satisfied_specifications produced by
        # cross_check_satisfaction. This is the single source of truth for
        # what is satisfied vs still-needed, so the display can never
        # misclassify a satisfied requirement as still-needed (or omit a
        # genuinely unsatisfied one), which the LLM's independent styling did. ---
        sat_specs = dr.get("satisfied_specifications") or []
        raw_specs = dr.get("specifications") or []

        if sat_specs or raw_specs:
            # Satisfied requirements — carry the actual satisfaction reason
            # (e.g. the name/DOB cross-check against the 1003), plus the
            # per-requirement guideline citation when one is known (see
            # tools.merger_tools.attach_per_spec_guideline_references —
            # added 9 Dec 2026 so the frontend sees exactly which
            # guidelines.md heading/masterlist condition backs THIS one
            # requirement, not a blanket list of every heading the whole
            # document could ever cite).
            styled_sats = []
            for item in sat_specs:
                if isinstance(item, dict):
                    text = item.get("specification", "")
                    reason = (item.get("reason") or "").strip()
                    ref = (item.get("guideline_reference") or "").strip()
                else:
                    text = str(item)
                    reason, ref = "", ""
                if not text:
                    continue
                base = _aus_restyle_spec(text).rstrip(".")
                if reason:
                    styled = f"{base} — {reason}"
                else:
                    styled = f"{base} — confirmed by submitted document."
                if ref:
                    styled += f" (Source: {ref})"
                styled_sats.append(styled)
            display["satisfied_requirements"] = styled_sats

            # Documentation requirements — only the still-unsatisfied specs,
            # as plain styled strings. (The explanation of why they remain
            # open lives on display["reasoning"] above -- one combined
            # paragraph per document, not a per-requirement field -- so
            # these entries don't need to carry anything beyond their text.)
            styled_reqs = []
            for spec in raw_specs:
                if isinstance(spec, dict):
                    text = (
                        spec.get("text") or spec.get("specification")
                        or spec.get("description") or ""
                    )
                    ref = (spec.get("guideline_reference") or "").strip()
                else:
                    text, ref = str(spec), ""
                if text:
                    styled = _aus_restyle_spec(text)
                    if ref:
                        styled = styled.rstrip(".") + f" (Source: {ref})."
                    styled_reqs.append(styled)
            display["documentation_requirements"] = styled_reqs

        # --- Surface when this document is actually required (e.g. "only
        # for wholesale/TPO transactions") as the FIRST entry of
        # documentation_requirements -- see tools.doc_rules.
        # presence_requirement(). Folded directly into this array (rather
        # than a separate display["presence_requirement"] key) per request
        # since the frontend only renders documentation_requirements (added
        # 9 Dec 2026). ---
        presence = (dr.get("presence_requirement") or "").strip()
        if presence:
            doc_reqs = display.get("documentation_requirements")
            if not isinstance(doc_reqs, list):
                doc_reqs = []
            if not doc_reqs or doc_reqs[0] != presence:
                display["documentation_requirements"] = [presence] + [
                    r for r in doc_reqs if r != presence
                ]

    final_output["document_requests"] = doc_requests
    styled_total = sum(1 for dr in doc_requests if dr.get("display") and dr["display"].get("document_heading"))

    parts = [f"Styled {matched} document requests in this batch ({styled_total}/{len(doc_requests)} total have display blocks)."]
    if unmatched:
        parts.append(f"Unmatched display entries (no document_request found): {unmatched}")
        remaining = [
            dr.get("document_type") for dr in doc_requests
            if not dr.get("display") or not dr["display"].get("document_heading")
        ]
        if remaining:
            parts.append(f"Documents still needing display blocks: {remaining}")
    msg = " ".join(parts)

    return Command(update={
        "final_output": final_output,
        "messages": [ToolMessage(msg, tool_call_id=tool_call_id)],
    })
