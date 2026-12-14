"""
agent.py — Main orchestrator agent definition.

Entry point referenced by langgraph.json:
    "predicted-conditions": "./agent.py:agent"

Architecture:
- Single ReAct agent loop using LangGraph StateGraph.
- DynamicToolMiddleware: calls tool_resolver(state) before each LLM invocation
  to scope available tools to the current step (60-75% context reduction).
- DynamicPlanMiddleware: injects the current step's plan as a transient
  system message before each LLM invocation (not persisted in history).
- SummarizationMiddleware: compresses completed-step messages into a compact
  summary before each LLM call, keeping only the current step's messages
  in full detail.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import random
import re
import threading
import time
from typing import Annotated, Any, Literal
from typing_extensions import NotRequired

from langchain_anthropic import ChatAnthropic
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt.tool_node import ToolNode
from typing_extensions import TypedDict

from registry import STEP_ORDER
from step_loader import load_system_prompt, resolve_plan_for_step, resolve_tools_for_step
from tools import ALL_TOOLS
from tools.sequential_tool_node import SequentialToolNode

# ---------------------------------------------------------------------------
# Custom reducers
# ---------------------------------------------------------------------------


def _merge_dicts(old: dict | None, new: dict | None) -> dict:
    if old is None:
        old = {}
    if new is None:
        return old
    merged = dict(old)
    for k, v in new.items():
        if k in merged and isinstance(merged[k], dict) and isinstance(v, dict):
            merged[k] = _merge_dicts(merged[k], v)
        else:
            merged[k] = v
    return merged


def _append_list(old: list | None, new: list | None) -> list:
    return (old or []) + (new or [])


def _last_value(old: Any, new: Any) -> Any:  # noqa: ARG001
    return new


# ---------------------------------------------------------------------------
# State schema
# ---------------------------------------------------------------------------


class PredictiveConditionsState(TypedDict, total=False):
    # ---- Input fields ----
    # 2026-12 input split: these used to be ONE either/or field (auto-
    # detected as flat JSON vs. real XML text). Callers now send both, as
    # two separate fields -- see tools.shared.xml_parser.build_loan_profile
    # for the merge contract. loan_file_xml alone still auto-detects real
    # XML text for backward compatibility with callers from before the
    # split.
    loan_file_xml: str                # Formatted/flat loan-data JSON object (FICO, LTV,
                                       # CLTV, DTI/DSCR, loan amount, property value/type,
                                       # occupancy, purpose, channel, citizenship,
                                       # state/county, loan type, Incomes array). Canonical
                                       # source for those fields whenever both inputs are
                                       # present.
    mismo_xml: str                    # Real MISMO XML loan export, when available — richer
                                       # borrower identity, liabilities, declarations, owned
                                       # properties, housing expenses, etc. that the flat
                                       # JSON shape never carries. Optional.
    manifest_json: str                # Raw manifest JSON (document inventory from extraction)
    eligibility_json: str             # Raw eligibility engine output JSON
    current_program: str              # Optional plain string naming the loan's CURRENT,
                                       # already-assigned program (e.g. from the LOS). When
                                       # present, this is the single highest-priority source
                                       # for scenario_summary.program -- it overrides both
                                       # the XML-inferred program and the eligibility
                                       # engine's eligible_programs list (see
                                       # tools.scenario_tools.build_scenario_summary).
                                       # Absent/blank is a graceful no-op.
    required_documents_json: str      # Submission Requirements checklist (program_name,
                                       # program_results_key, documents[]) — the loan's
                                       # minimum_required_documents item, same one the
                                       # Submission Requirements tab renders. Optional —
                                       # absent/empty is a graceful no-op (see
                                       # tools.scenario_tools.parse_required_documents).
    env: str                          # "Test" | "Prod"

    # ---- Message history ----
    messages: Annotated[list[BaseMessage], add_messages]

    # ---- Internal fields ----
    scenario_summary: Annotated[NotRequired[dict], _merge_dicts]
    missing_core_variables: Annotated[NotRequired[list], _append_list]
    contradictions_detected: Annotated[NotRequired[list], _append_list]
    document_inventory: Annotated[NotRequired[list], _append_list]
    doctype_mapping_hints: Annotated[NotRequired[list], _append_list]
    seen_conflicts: Annotated[NotRequired[list], _append_list]
    docs_by_facet: Annotated[NotRequired[dict], _merge_dicts]
    overlays_by_facet: Annotated[NotRequired[dict], _merge_dicts]
    guideline_section_refs: Annotated[NotRequired[dict], _merge_dicts]
    module_outputs: Annotated[NotRequired[dict], _merge_dicts]
    current_step: Annotated[NotRequired[str], _last_value]
    step_reports: Annotated[NotRequired[dict], _merge_dicts]
    final_output: Annotated[NotRequired[dict], _last_value]
    dev_mode: NotRequired[dict]

    # Deterministic failure gate (see tools.scenario_tools.build_scenario_summary):
    # set when NO eligibility_json was provided AND the MISMO XML alone is
    # missing one or more of the 16 bare-minimum eligibility-engine fields.
    # When set, route_after_tools() routes straight to fail_fast_node instead
    # of back to the orchestrator, skipping STEP_01-08 entirely.
    critical_failure: Annotated[NotRequired[dict], _last_value]

    # Stall-recovery counter (see should_continue()/nudge_node()) -- added
    # 2026-11-07 alongside OpenRouter support. Lower reasoning-effort models
    # occasionally stop calling tools mid-workflow (observed on
    # claude-sonnet-5.5 via OpenRouter at "low"/"medium" effort -- the model
    # does the real work correctly, e.g. storing document requests, but then
    # skips the follow-up save_step_report call and emits a plain text
    # reply instead). Rather than hard-failing on the very first stall
    # (previously should_continue()'s only behavior), this counts stalls so
    # should_continue() can route to a cheap one-message nudge first and
    # only raise once the retry budget (_STALL_RETRY_LIMIT) is exhausted.
    stall_retry_count: Annotated[NotRequired[int], _last_value]


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------

_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-4-5")
_SYSTEM_PROMPT = load_system_prompt()

# Extended thinking (Opus) forces temperature=1 at the Anthropic API level —
# it can't be lowered while thinking is enabled. That's the main source of
# spec-wording drift across modules 01-07 on reruns of the SAME input (see
# consistency testing in the predicted-conditions repo history). Non-thinking
# models (Sonnet, etc.) have no such restriction, so give them an explicit,
# low, configurable temperature instead of falling through to the Anthropic
# API's own default of 1.0.
_LLM_TEMPERATURE = os.environ.get("LLM_TEMPERATURE", "0.2")

# Per-request network timeout (seconds) for every LLM client constructed
# below (primary + all fallback tiers). Added 2026-10-06 after a stuck
# STEP_06 run (thread fde51090.../run 4379e698...) blocked for the full
# 8.5-minute AWS Lambda ceiling: the underlying ChatOpenAI().invoke() call
# simply never returned and never raised, so _invoke_with_retry() never even
# got a chance to run (it only reacts to raised exceptions, not hangs), and
# the fallback chain was never engaged. Lambda's hard 900s timeout then
# force-killed the invocation, leaving the run permanently stuck in
# "running" state with no error ever recorded. Setting an explicit timeout
# turns a silent hang into a raised (and therefore retryable/catchable)
# exception well before the Lambda ceiling. Applies to the underlying
# HTTP client in both langchain-openai and langchain-anthropic.
_LLM_TIMEOUT_SECONDS = float(os.environ.get("LLM_TIMEOUT_SECONDS", "90"))

# Primary-provider override — set PRIMARY_PROVIDER=openai (or leave
# ANTHROPIC_API_KEY unset) to run entirely on OpenAI instead of Anthropic.
# Added 2026-10-05 after a revoked/invalid ANTHROPIC_API_KEY hard-failed
# every run with a 401 (not in _RETRYABLE_STATUS below, so the fallback
# chain never even got a chance to kick in) — gives us a clean way to run
# dev/test traffic on OpenAI only without touching the Anthropic client
# construction at all (which errors at import time on a missing key).
# OPENAI_PRIMARY_MODEL defaults to "gpt-5-mini" -- OpenAI's balanced/
# cost-effective tier, the closest analog to claude-sonnet-4-5 (mirrors the
# existing Opus-flagship vs Sonnet-balanced split, vs. "gpt-5" flagship
# which is the closer Opus analog and is already used as the Tier 2
# cross-provider fallback default below).
#
# PRIMARY_PROVIDER=openrouter — added 2026-11-07 after the OPENAI_API_KEY
# override above (from the 2026-10-05 Anthropic outage) was itself
# silently revoked (401 on every call), with no good direct-OpenAI or
# direct-Anthropic key available for dev at the time. OpenRouter is an
# OpenAI-compatible proxy in front of many providers/keys, so routing
# through it (same ChatOpenAI client, different base_url + key) gives a
# third, independent way to reach a model without depending on either
# direct provider key being valid. OPENROUTER_MODEL defaults to
# "anthropic/claude-sonnet-5.5" (the model allowed by the OpenRouter
# workspace's guardrail at the time this was added).
_PRIMARY_PROVIDER = os.environ.get("PRIMARY_PROVIDER", "").strip().lower()
_USE_OPENROUTER_PRIMARY = _PRIMARY_PROVIDER == "openrouter"
_USE_OPENAI_PRIMARY = not _USE_OPENROUTER_PRIMARY and (
    _PRIMARY_PROVIDER == "openai" or (
        not os.environ.get("ANTHROPIC_API_KEY") and _PRIMARY_PROVIDER != "anthropic"
    )
)

if _USE_OPENROUTER_PRIMARY:
    from langchain_openai import ChatOpenAI

    _OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "anthropic/claude-sonnet-5.5")
    # Explicit max_tokens cap (matches the Anthropic/OpenAI primary branches
    # below). Without this, ChatOpenAI leaves max_tokens unset and OpenRouter
    # defaults to the model's theoretical max output (65536 for
    # claude-sonnet-5.5), which can exceed OpenRouter's per-request
    # affordability ceiling and fail with a 402 "requires more credits, or
    # fewer max_tokens" error REGARDLESS of actual remaining account/key
    # balance -- confirmed 2026-11-19 via a live dev run that failed
    # deterministically on every retry with the exact same 402 even though
    # the key had $41 of $50 weekly budget remaining.
    _OPENROUTER_MAX_TOKENS = int(os.environ.get("OPENROUTER_MAX_TOKENS", "16384"))
    _or_primary_kwargs: dict = {
        "model": _OPENROUTER_MODEL,
        "base_url": "https://openrouter.ai/api/v1",
        "api_key": os.environ.get("OPENROUTER_API_KEY"),
        "max_tokens": _OPENROUTER_MAX_TOKENS,
        "max_retries": 0,
        "timeout": _LLM_TIMEOUT_SECONDS,
        "temperature": float(_LLM_TEMPERATURE),
    }
    # claude-sonnet-5.5 has MANDATORY reasoning on OpenRouter, defaulting to
    # effort="high" if unset -- found 2026-11-07 after a full montes test
    # run cost ~$1.40 (completion/reasoning tokens billed at $10/M). Tried
    # dropping straight to "low" for cost, but that caused the orchestrator
    # to stop calling tools mid-workflow on a SEPARATE test case (niccum,
    # STEP_05) and hit the should_continue() hard-failure guard below --
    # i.e. forced tool_choice can't compensate here (Claude rejects forced
    # tool_choice outright for this model; see _PRIMARY_LLM_PROVIDER
    # comment), so under-reasoning is a reliability risk, not just a
    # quality one. The stall-recovery nudge mechanism (should_continue()/
    # nudge_node()) now makes "low" safe/reliable in practice (verified via
    # repeated local test runs on both niccum and montes -- each needed
    # exactly 1 nudge retry and completed successfully, ~$0.5-0.9/run vs.
    # ~$1.1-3.0/run at "high"), so "low" is the default here; the simpler
    # satisfaction-check call in merger_tools.py uses its own "low" default
    # independently.
    #
    # OpenAI-family models routed THROUGH OpenRouter (e.g. OPENROUTER_MODEL=
    # openai/gpt-5.6-luna) are a different case: direct-OpenAI testing on
    # 2026-11-26 found gpt-5.6-luna rejects any non-"none" reasoning_effort
    # combined with function tools on /v1/chat/completions outright (400
    # "Function tools with reasoning_effort are not supported ... set
    # reasoning_effort to 'none'"). OpenRouter proxies this parameter
    # through to the same underlying OpenAI endpoint, so the same
    # restriction is expected to apply there too. Default to "none" for any
    # openai/* OpenRouter model so swapping OPENROUTER_MODEL to an OpenAI
    # model doesn't immediately 400 on every call; Claude-via-OpenRouter
    # keeps its original "low" default. Still fully overridable via the env
    # var either way.
    _or_effort_default = (
        "none" if _OPENROUTER_MODEL.strip().lower().startswith("openai/") else "low"
    )
    _or_effort = os.environ.get("OPENROUTER_REASONING_EFFORT", _or_effort_default)
    if _or_effort:
        _or_primary_kwargs["reasoning_effort"] = _or_effort
    _llm = ChatOpenAI(**_or_primary_kwargs)
    logging.getLogger(__name__).warning(
        "PRIMARY MODEL OVERRIDE: running via OpenRouter model %s instead of "
        "Anthropic %s (PRIMARY_PROVIDER=%r).",
        _OPENROUTER_MODEL, _MODEL, _PRIMARY_PROVIDER,
    )
elif _USE_OPENAI_PRIMARY:
    from langchain_openai import ChatOpenAI

    _OPENAI_PRIMARY_MODEL = os.environ.get(
        "OPENAI_PRIMARY_MODEL", os.environ.get("OPENAI_FALLBACK_MODEL", "gpt-5-mini"),
    )
    _oai_primary_kwargs: dict = {
        "model": _OPENAI_PRIMARY_MODEL,
        "max_retries": 0,
        "timeout": _LLM_TIMEOUT_SECONDS,
    }
    _primary_effort = os.environ.get("OPENAI_REASONING_EFFORT", "medium")
    if _primary_effort:
        _oai_primary_kwargs["reasoning_effort"] = _primary_effort
    _llm = ChatOpenAI(**_oai_primary_kwargs)
    logging.getLogger(__name__).warning(
        "PRIMARY MODEL OVERRIDE: running on OpenAI %s instead of Anthropic "
        "%s (PRIMARY_PROVIDER=%r, ANTHROPIC_API_KEY set=%s).",
        _OPENAI_PRIMARY_MODEL, _MODEL, _PRIMARY_PROVIDER,
        bool(os.environ.get("ANTHROPIC_API_KEY")),
    )
else:
    _llm_kwargs: dict = {
        "model": _MODEL,
        "max_tokens": 16384,
        "max_retries": 0,
        "timeout": _LLM_TIMEOUT_SECONDS,
    }
    if "opus" in _MODEL:
        _llm_kwargs["thinking"] = {"type": "enabled", "budget_tokens": 8192}
    else:
        _llm_kwargs["temperature"] = float(_LLM_TEMPERATURE)

    _llm = ChatAnthropic(**_llm_kwargs)

# OpenRouter uses the OpenAI-compatible ChatOpenAI client under the hood,
# but it is NOT given the "openai" provider label here: _bind() below forces
# tool_choice="required" for provider=="openai" (to keep the orchestrator
# reliably calling a tool each turn), and that OpenAI-shaped forced-choice
# value doesn't translate cleanly through OpenRouter when the underlying
# model is Anthropic — Claude Sonnet 5.5 rejected it outright with "tool_choice:
# type \"tool\" and \"any\" are not supported for this model" (discovered
# 2026-11-07 testing anthropic/claude-sonnet-5.5 via OpenRouter). Giving it
# its own "openrouter" label makes _bind() fall through to plain
# bind_tools(step_tools) (auto tool choice) instead.
#
# BUT that's specifically wrong when the model routed through OpenRouter is
# itself an OpenAI model (e.g. OPENROUTER_MODEL=openai/gpt-5.6-luna, added
# 2026-11-27 to test cheaper-than-Sonnet options) -- it has the EXACT same
# early-self-termination risk documented below for the direct-OpenAI
# "openai" provider branch, since it's the same underlying model family.
# _OPENROUTER_MODEL_IS_OPENAI flags this so _bind() can force tool_choice
# for it too, while still leaving Claude-via-OpenRouter alone.
_OPENROUTER_MODEL_IS_OPENAI = (
    os.environ.get("OPENROUTER_MODEL", "anthropic/claude-sonnet-5.5")
    .strip().lower().startswith("openai/")
)
_PRIMARY_LLM_PROVIDER = (
    "openrouter" if _USE_OPENROUTER_PRIMARY
    else ("openai" if _USE_OPENAI_PRIMARY else "anthropic")
)

# Fallback chain — tried in order when the primary model returns a transient
# overload/rate-limit error. Each entry is (provider, llm). A cross-provider
# fallback (OpenAI) is the most effective during an Anthropic-wide overload,
# since a same-provider model (Sonnet) is often saturated at the same time.
# Trades a possible quality/behavior shift for run completion during an outage.
_fallback_specs: list[tuple[str, Any]] = []

# Tier 1 — Anthropic Sonnet (same provider; cheaper/faster than Opus).
# Set ANTHROPIC_FALLBACK_MODEL="" to disable this tier. Also skipped
# whenever the primary is already running on the OpenAI or OpenRouter
# override above — no point building a second client against the same
# (missing/invalid) Anthropic key when that's precisely why the override
# is active.
_FALLBACK_MODEL = os.environ.get("ANTHROPIC_FALLBACK_MODEL", "claude-sonnet-5-5")
# Claude 5 models reject `temperature` with a 400.
_NO_TEMPERATURE_MODEL = re.compile(r"^claude-(sonnet|opus|haiku|fable)-5")
if (
    _FALLBACK_MODEL
    and _FALLBACK_MODEL != _MODEL
    and not _USE_OPENAI_PRIMARY
    and not _USE_OPENROUTER_PRIMARY
):
    _fallback_kwargs: dict = {
        "model": _FALLBACK_MODEL,
        "max_tokens": 16384,
        "max_retries": 0,
        "timeout": _LLM_TIMEOUT_SECONDS,
    }
    if "opus" in _FALLBACK_MODEL:
        _fallback_kwargs["thinking"] = {"type": "enabled", "budget_tokens": 8192}
    elif not _NO_TEMPERATURE_MODEL.match(_FALLBACK_MODEL):
        _fallback_kwargs["temperature"] = float(_LLM_TEMPERATURE)
    _fallback_specs.append(("anthropic", ChatAnthropic(**_fallback_kwargs)))

# Tier 2 — OpenAI reasoning ("thinking") model for cross-provider resilience.
# Enabled only when OPENAI_API_KEY is set and langchain-openai imports.
# Configure model via OPENAI_FALLBACK_MODEL (default gpt-5) and reasoning depth
# via OPENAI_REASONING_EFFORT (default "medium"; set "" to disable reasoning).
# Skipped under PRIMARY_PROVIDER=openrouter (same reasoning as the Anthropic
# Tier 1 skip above): dev's OpenAI/Anthropic fallback keys have repeatedly
# been stale/invalid while OpenRouter itself has been the one source of
# truth being actively maintained, so a broken "safety net" was making
# otherwise-transient OpenRouter errors (402 in-flight/rate-limit blips)
# fatal instead of recoverable. Pure-OpenRouter now just relies on
# _invoke_with_retry's own backoff/retry loop against the primary.
_OPENAI_FALLBACK_MODEL = os.environ.get("OPENAI_FALLBACK_MODEL", "gpt-5")
if (
    os.environ.get("OPENAI_API_KEY")
    and _OPENAI_FALLBACK_MODEL
    and not _USE_OPENROUTER_PRIMARY
):
    try:
        from langchain_openai import ChatOpenAI

        _oai_kwargs: dict = {
            "model": _OPENAI_FALLBACK_MODEL,
            "max_retries": 0,
            "timeout": _LLM_TIMEOUT_SECONDS,
        }
        _effort = os.environ.get("OPENAI_REASONING_EFFORT", "medium")
        if _effort:
            _oai_kwargs["reasoning_effort"] = _effort
        _fallback_specs.append(("openai", ChatOpenAI(**_oai_kwargs)))
    except Exception as _oai_err:  # noqa: BLE001 — fallback is best-effort
        logging.getLogger(__name__).warning(
            "OpenAI fallback disabled (could not initialise ChatOpenAI): %s",
            _oai_err,
        )

# Retry tuning for transient Anthropic server errors (500/503/529 overload,
# 429 rate limit). Waits use exponential backoff with full jitter, capped at
# LLM_RETRY_MAX_BACKOFF, so a sustained overload is ridden out over a much
# longer total window than a fixed cooldown while staggering concurrent runs.
_RETRY_COOLDOWN_SECONDS = float(os.environ.get("LLM_RETRY_COOLDOWN", "5"))
_RETRY_MAX_BACKOFF = float(os.environ.get("LLM_RETRY_MAX_BACKOFF", "60"))
_MAX_RETRIES = int(os.environ.get("LLM_MAX_RETRIES", "8"))
_RETRYABLE_STATUS = {
    402,  # Added 2026-11-11: OpenRouter returns 402 Payment Required when
          # the workspace runs out of credits mid-run. Unlike a genuinely
          # fatal config error (e.g. the 401-on-revoked-key case described
          # near PRIMARY_PROVIDER above, which is intentionally left OUT of
          # this set so a bad key fails loudly/immediately), running out of
          # budget is an expected, recoverable-via-fallback condition now
          # that the OpenAI Tier 2 fallback (_fallback_specs below) exists
          # specifically to cover it -- treating 402 as retryable makes
          # _invoke_with_retry's existing "primary fails transiently -> try
          # fallback in the same round" path engage automatically instead of
          # the run hard-failing.
    429, 500, 502, 503, 529,
}
_logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Default initial prompt (used when caller sends only data, no messages)
# ---------------------------------------------------------------------------

_DEFAULT_INITIAL_PROMPT = (
    "Execute the FULL Predictive Document Needs workflow from STEP_00 through STEP_09.\n\n"
    "You MUST complete ALL steps in sequence. Do NOT stop after a single step.\n"
    "Do NOT output a summary between steps — just call the tools.\n\n"
    "Step sequence:\n"
    "  STEP_00: parse_loan_file, parse_manifest_documents, parse_eligibility_output, "
    "parse_required_documents, "
    "load_doctype_masterlist, build_scenario_summary, detect_contradictions, route_to_facets\n"
    "  STEP_01: load_guideline_sections, check_overlay_conflicts, "
    "generate_crosscutting_document_requests\n"
    "  STEP_02: load_guideline_sections (income), then generate_income_document_requests\n"
    "  STEP_03: load_guideline_sections (assets), then generate_asset_document_requests\n"
    "  STEP_04: load_guideline_sections (credit), then generate_credit_document_requests\n"
    "  STEP_05: load_guideline_sections (property), then generate_property_document_requests\n"
    "  STEP_06: load_guideline_sections (title), then generate_title_document_requests\n"
    "  STEP_07: load_guideline_sections (compliance), then generate_compliance_document_requests\n"
    "  STEP_08: run_document_merger_pipeline (one call does merge + rank + cross-check + finalize)\n"
    "  STEP_09: get_final_document_requests (to see what needs styling), then "
    "style_document_requests (restyle all document requests into AUS-like display format)\n\n"
    "For STEP_02 through STEP_07: first load the relevant guideline sections, then "
    "reason over the scenario_summary + guidelines to generate document requests.\n"
    "Output document_requests (not conditions). Each document request must include "
    "specifications and reasons_needed.\n\n"
    "COST-EFFICIENCY RULES (follow these to minimize round-trips -- every extra "
    "turn costs real money and time, with no quality benefit):\n"
    "1. Do NOT call get_workflow_status at the start of a step or after save_step_report. "
    "save_step_report's own response already tells you the next step, and the step "
    "sequence above already tells you which tools to call for it -- you already have "
    "everything get_workflow_status would return. Only call it if you are genuinely "
    "unsure of your current state (e.g. right after a stall/nudge recovery).\n"
    "2. For STEP_01 through STEP_07 ONLY: call save_step_report in the SAME turn as "
    "that step's generate_*_document_requests tool call (batch them together into one "
    "tool-calling turn) whenever the generate call's result is already known at that "
    "point -- do not spend a separate turn just to call save_step_report alone. "
    "(This does NOT apply to STEP_08 -- call run_document_merger_pipeline on "
    "its own, THEN save_step_report on the NEXT turn. Batching them together "
    "would make save_step_report read state from before run_document_merger_"
    "pipeline's update was applied, since LangGraph dispatches every tool "
    "call in a turn against the same pre-update snapshot -- it would see an "
    "empty module_outputs['08'] and reject the save every time.)"
)


# ---------------------------------------------------------------------------
# Message summarization
# ---------------------------------------------------------------------------

_STEP_SAVE_REPORT_PATTERN = "Step report saved for "


def _extract_step_from_tool_message(msg: ToolMessage) -> str | None:
    """If a ToolMessage indicates a step genuinely advanced, return the step ID.

    Only matches the exact "Step report saved for STEP_XX. Advancing..."
    format produced by a real (non-regression, non-rejection) advance in
    save_step_report, and only when the extracted token is a canonical
    STEP_ID from STEP_ORDER.

    This used to naively take everything between the prefix and the first
    "." — which broke when save_step_report started returning a *different*
    message for a stale re-affirmation of an already-completed step:
    "Step report saved for STEP_00 (a re-affirmation of an already-completed
    step ...). current_step remains STEP_09 ...". That message also starts
    with the same "Step report saved for " prefix, so the naive parser
    extracted the garbled token "STEP_00 (a re-affirmation ...)" as a fake
    "step advanced away from" boundary. Since that garbled token is (like
    any real step) != current_step, _summarize_completed_steps treated it as
    a valid, ever-more-recent boundary on every restart, repeatedly
    re-anchoring the model's visible context right at the stale STEP_00
    re-affirmation and hiding real STEP_09 progress — causing the agent to
    loop the STEP_00 checklist forever instead of ever reaching STEP_09's
    real work. Observed live on Kashana reruns after deploying the
    current_step regression guard in tools/general.py. Restricting the
    match to a genuine canonical STEP_ID closes this off entirely, whatever
    text save_step_report's message happens to contain afterward.
    """
    content = msg.content if isinstance(msg.content, str) else ""
    if _STEP_SAVE_REPORT_PATTERN not in content:
        return None
    # "Step report saved for STEP_02. Advancing to STEP_03..."
    after = content.split(_STEP_SAVE_REPORT_PATTERN, 1)[1]
    token = after.split(".")[0].strip()
    return token if token in STEP_ORDER else None


def _summarize_completed_steps(
    messages: list[BaseMessage],
    current_step: str | None,
    step_reports: dict,
) -> list[BaseMessage]:
    """
    Compress messages from completed steps into a single summary message.

    Keeps the first HumanMessage (initial instructions) and all messages
    from the current step in full detail. Everything in between gets
    replaced by a compact summary built from step_reports.
    """
    if not messages or not current_step or not step_reports:
        return messages

    # Find the boundary: the last ToolMessage that says
    # "Step report saved for STEP_XX. Advancing to {current_step}."
    boundary_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, ToolMessage):
            step_id = _extract_step_from_tool_message(msg)
            if step_id and step_id != current_step:
                boundary_idx = i
                break

    # If no boundary found or very few messages, no need to summarize
    if boundary_idx < 3:
        return messages

    # Extend the boundary forward to include ALL ToolMessages that belong to
    # the same AIMessage batch as the boundary ToolMessage.  This prevents
    # splitting a batch where one tool_result is at the boundary and sibling
    # tool_results are just after it, which would leave the AIMessage parent
    # with unmatched tool_use blocks when included via the backward scan.
    boundary_tm = messages[boundary_idx]
    if isinstance(boundary_tm, ToolMessage) and hasattr(boundary_tm, "tool_call_id"):
        parent_ids: set[str] = set()
        for i in range(boundary_idx - 1, -1, -1):
            msg = messages[i]
            if isinstance(msg, AIMessage) and msg.tool_calls:
                ids = {tc.get("id", "") for tc in msg.tool_calls}
                if boundary_tm.tool_call_id in ids:
                    parent_ids = ids
                    break
            elif isinstance(msg, ToolMessage):
                continue
            else:
                break
        if parent_ids:
            for i in range(boundary_idx + 1, len(messages)):
                msg = messages[i]
                if isinstance(msg, ToolMessage) and hasattr(msg, "tool_call_id") and msg.tool_call_id in parent_ids:
                    boundary_idx = i
                elif not isinstance(msg, ToolMessage):
                    break

    # Build summary from step_reports
    summary_lines = ["[COMPLETED STEPS SUMMARY]", ""]
    for step_id, report in sorted(step_reports.items()):
        summary_text = report.get("summary", "No summary.")
        if len(summary_text) > 300:
            summary_text = summary_text[:300] + "..."
        summary_lines.append(f"## {step_id}: {summary_text}")

    summary_lines.append("")
    summary = "\n".join(summary_lines)

    first_human = None
    for msg in messages:
        if isinstance(msg, HumanMessage):
            first_human = msg
            break

    current_step_messages = messages[boundary_idx + 1:]

    # Ensure we don't start with orphaned ToolMessages whose corresponding
    # AIMessage (with tool_use) was cut. Walk backward from the boundary to
    # include any AIMessage that owns tool calls consumed by the kept messages.
    needed_tool_call_ids: set[str] = set()
    for msg in current_step_messages:
        if isinstance(msg, ToolMessage) and hasattr(msg, "tool_call_id"):
            needed_tool_call_ids.add(msg.tool_call_id)

    for msg in current_step_messages:
        if isinstance(msg, AIMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                needed_tool_call_ids.discard(tc.get("id", ""))

    prefix_messages: list[BaseMessage] = []
    if needed_tool_call_ids:
        for i in range(boundary_idx, -1, -1):
            msg = messages[i]
            if isinstance(msg, AIMessage) and msg.tool_calls:
                ids_in_msg = {tc.get("id", "") for tc in msg.tool_calls}
                if ids_in_msg & needed_tool_call_ids:
                    prefix_messages.insert(0, msg)
                    # Also collect ALL ToolMessages for this AIMessage's
                    # tool_calls that are on the cut side (before boundary+1),
                    # so every tool_use has a matching tool_result.
                    kept_ids = {
                        m.tool_call_id for m in current_step_messages
                        if isinstance(m, ToolMessage) and hasattr(m, "tool_call_id")
                    }
                    for j in range(i + 1, boundary_idx + 1):
                        m2 = messages[j]
                        if (
                            isinstance(m2, ToolMessage)
                            and hasattr(m2, "tool_call_id")
                            and m2.tool_call_id in ids_in_msg
                            and m2.tool_call_id not in kept_ids
                        ):
                            prefix_messages.append(m2)

                    needed_tool_call_ids -= ids_in_msg
                    if not needed_tool_call_ids:
                        break

    result: list[BaseMessage] = []
    if first_human:
        result.append(first_human)
    result.append(SystemMessage(content=summary))
    result.extend(prefix_messages)
    result.extend(current_step_messages)

    return result


# ---------------------------------------------------------------------------
# LLM invocation with retry + cooldown
# ---------------------------------------------------------------------------


def _retry_delay(attempt: int) -> float:
    """Exponential backoff with full jitter for retry *attempt* (1-based).

    Base doubles each attempt (cooldown * 2**(attempt-1)) and is capped at
    LLM_RETRY_MAX_BACKOFF; the actual sleep is a random value in [0, cap] so
    concurrent runs don't retry in lockstep against an already-overloaded API.
    """
    cap = min(_RETRY_COOLDOWN_SECONDS * (2 ** (attempt - 1)), _RETRY_MAX_BACKOFF)
    return random.uniform(0, cap)


_TRANSIENT_KEYWORDS = (
    "overload", "rate_limit", "ratelimit", "timeout", "connection",
    "serviceunavailable", "service_unavailable", "internalserver",
    "internal_server", "api_error", "apierror",
    # Added 2026-11-11 alongside the OpenAI Tier-2 fallback becoming the
    # OpenRouter credit-exhaustion safety net (see _RETRYABLE_STATUS below
    # for the primary 402 signal) -- backup keyword match in case OpenRouter
    # (or some other gateway) reports running out of balance in the error
    # body/message instead of a clean 402 status code.
    "insufficient_quota", "insufficient quota", "insufficient_credit",
    "insufficient credit", "payment_required", "payment required",
)


def _is_transient_exc(exc: Exception) -> bool:
    """True if *exc* is a transient provider error worth retrying/falling back.

    Works across providers (Anthropic + OpenAI SDKs both expose ``status_code``
    on API errors). We match on THREE signals because no single one is reliable:

    1. HTTP status code — for ordinary non-streaming errors (429/500/502/503/529).
    2. The structured error *body* — CRITICAL for Anthropic mid-stream errors.
       When the provider overloads while streaming, the HTTP response already
       returned 200 OK and an ``error`` SSE event arrives afterwards. The SDK
       then raises a bare ``APIStatusError`` whose ``status_code`` is 200 (from
       the original response), so signal (1) misses it. The real cause lives in
       ``exc.body`` as ``{"error": {"type": "overloaded_error", ...}}``.
    3. The exception class name / message text — for connection/timeout errors
       that carry no status code or body.
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status in _RETRYABLE_STATUS:
        return True

    # Extract the provider error "type" from the structured body, if present.
    err_type = ""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            err_type = str(err.get("type", "")).lower()
        elif body.get("type"):
            err_type = str(body.get("type", "")).lower()

    haystack = f"{err_type} {type(exc).__name__} {exc}".lower()
    return any(k in haystack for k in _TRANSIENT_KEYWORDS)


def _messages_for_openai(messages: list) -> list:
    """Sanitise Anthropic-shaped history for an OpenAI model.

    Opus emits assistant turns whose ``content`` is a list of blocks that can
    include Anthropic-specific ``thinking``/``redacted_thinking`` items OpenAI
    rejects. Flatten AIMessage content to plain text (dropping thinking blocks)
    while preserving ``tool_calls`` so the ReAct loop keeps working.
    """
    out: list = []
    for m in messages:
        if isinstance(m, AIMessage) and isinstance(m.content, list):
            texts: list[str] = []
            for block in m.content:
                if isinstance(block, dict):
                    if block.get("type") == "text" and block.get("text"):
                        texts.append(block["text"])
                elif isinstance(block, str):
                    texts.append(block)
            new_msg = AIMessage(
                content="\n".join(texts),
                tool_calls=list(getattr(m, "tool_calls", []) or []),
            )
            out.append(new_msg)
        else:
            out.append(m)
    return out


_CACHE_CONTROL = {"type": "ephemeral"}


def _with_cache_breakpoint(message: BaseMessage) -> BaseMessage:
    """Return a copy of ``message`` with an Anthropic prompt-caching
    breakpoint on its last content block (``cache_control: {"type":
    "ephemeral"}``) -- verified 2026-11-07 against OpenRouter for
    claude-sonnet-5.5: a repeat call with an identical cached prefix cut
    that portion's cost ~17x (cache reads bill at $0.10/M vs $2/M normal
    prompt tokens). Only meaningful when routed to a Claude model --
    langchain_openai's _format_message_content passes unrecognized dict
    keys through unchanged for ANY provider (verified by reading its
    source), but only Claude actually honors cache_control; it's a
    harmless no-op extra field everywhere else.
    """
    content = message.content
    if isinstance(content, str):
        if not content:
            return message
        new_content: list = [{"type": "text", "text": content, "cache_control": _CACHE_CONTROL}]
    elif isinstance(content, list) and content:
        new_content = list(content)
        last = new_content[-1]
        if isinstance(last, dict):
            new_content[-1] = {**last, "cache_control": _CACHE_CONTROL}
        else:
            new_content[-1] = {"type": "text", "text": str(last), "cache_control": _CACHE_CONTROL}
    else:
        return message
    return message.model_copy(update={"content": new_content})


def _messages_for_openrouter_cached(messages: list) -> list:
    """Add Anthropic prompt-caching breakpoints for the OpenRouter primary
    path (claude-sonnet-5.5 via PRIMARY_PROVIDER=openrouter -- see its
    construction above).

    Two breakpoints (within Anthropic's budget of 4 per request):
    1. The system message (index 0, if present) -- its content (current
       step's plan + running completed-step summary) is stable across the
       handful of orchestrator turns within a single step, so this is a
       cache hit on every turn after the first one in that step.
    2. The LAST message in the (growing, append-only within a step)
       conversation history -- the standard Anthropic "incremental
       caching" trick: each turn's call marks its own last message, so the
       NEXT turn's call (whose history is this call's history + 1-2 newly
       appended messages) gets a cache hit on everything through this
       breakpoint, paying full price only for what's new since.

    Each of agent.py's ~15-20 LLM calls per run currently resends the
    entire growing conversation (system prompt + tool schemas + every
    prior turn) at full price -- this cuts the prompt-token portion of
    that cost substantially on cache hits, though it does NOT reduce the
    mandatory-reasoning/completion-token cost, which is the other major
    (and larger) cost driver for this model.
    """
    if not messages:
        return messages
    out = list(messages)
    is_system_first = isinstance(out[0], SystemMessage)
    if is_system_first:
        out[0] = _with_cache_breakpoint(out[0])
    if len(out) > 1:
        out[-1] = _with_cache_breakpoint(out[-1])
    elif not is_system_first:
        out[0] = _with_cache_breakpoint(out[0])
    return out


def _invoke_with_hard_deadline(current: Any, msgs: list, timeout_s: float) -> AIMessage:
    """Invoke ``current.invoke(msgs)`` with a hard wall-clock deadline.

    The client's own ``timeout=_LLM_TIMEOUT_SECONDS`` kwarg (set on every
    ChatAnthropic/ChatOpenAI construction above) is NOT sufficient on its
    own. Observed live in production on 2026-10-07: three concurrent runs
    each hung for 685s, 826s, and >900s (never raised at all) despite every
    client being constructed with that same 90s timeout. The underlying
    SDK's own internal timeout/retry plumbing (e.g. openai-python's ~600s
    default plus its own internal retries, layered independently of
    LangChain's ``max_retries=0``) can silently override or outlast the
    configured per-request value — especially for a slow/trickling response
    where each individual read never technically exceeds the per-operation
    timeout even though the *total* call runs far longer than intended.
    That's a client-timeout-didn't-fire bug, not the retry-budget-exhausted
    scenario the original 2026-10-06 fix (see comment near
    ``_LLM_TIMEOUT_SECONDS`` above) was written for.

    Running the blocking call on a background daemon thread and bounding
    OUR OWN wait with ``queue.get(timeout=...)`` guarantees a hard ceiling
    regardless of what happens inside the HTTP/SDK layer. If the call
    doesn't finish in time we raise ``TimeoutError`` (classified as
    transient by ``_is_transient_exc`` via the "timeout" keyword) so the
    retry/fallback chain in ``_invoke_with_retry`` engages immediately
    instead of silently stalling. The orphaned thread is abandoned
    (``daemon=True`` so it can't block process exit) rather than forcibly
    killed — Python has no safe way to kill a running thread, and the
    hung call will eventually terminate on its own (connection reset,
    provider-side timeout, or the Lambda process exiting at its own
    ceiling) without blocking anything we still care about.
    """
    result_q: queue.Queue = queue.Queue(maxsize=1)

    def _worker() -> None:
        try:
            result_q.put(("ok", current.invoke(msgs)))
        except Exception as e:  # noqa: BLE001 — forwarded to the caller below
            result_q.put(("error", e))

    threading.Thread(target=_worker, daemon=True).start()
    try:
        kind, payload = result_q.get(timeout=timeout_s)
    except queue.Empty:
        raise TimeoutError(
            f"LLM invoke exceeded hard deadline of {timeout_s:.0f}s "
            "(client-level timeout did not fire in time; abandoning this "
            "attempt and treating it as transient)"
        ) from None
    if kind == "error":
        raise payload
    return payload


def _invoke_with_retry(llm, messages: list, fallbacks=None, primary_provider: str = "anthropic") -> AIMessage:
    """
    Invoke the LLM with retry logic. On transient server errors (429 rate
    limit, 500/502/503/529 overloaded, connection/timeout), retry up to
    LLM_MAX_RETRIES attempts (default 8) using exponential backoff with full
    jitter, capped at LLM_RETRY_MAX_BACKOFF seconds (default 60).

    *primary_provider* labels the PRIMARY slot for the per-provider message
    transforms below (_messages_for_openai / _messages_for_openrouter_cached)
    -- defaulting to "anthropic" preserves prior behavior for the normal
    case, but callers running under PRIMARY_PROVIDER=openai/openrouter MUST
    pass their actual _PRIMARY_LLM_PROVIDER here. Discovered 2026-11-07 while
    adding OpenRouter prompt caching: this was hardcoded to "anthropic"
    unconditionally before, so neither that transform NOR the pre-existing
    _messages_for_openai sanitization ever actually applied to the primary
    call under an OpenAI/OpenRouter override -- only to fallback slots.

    *fallbacks* is an ordered list of (provider, llm) tuples. Each attempt tries
    the primary first and, on a transient error, immediately tries each fallback
    (e.g. Anthropic Sonnet, then an OpenAI reasoning model) before sleeping.
    This lets a run complete on another model/provider during a sustained
    primary overload rather than failing outright.

    A non-transient error from the PRIMARY propagates immediately (it's a real
    error on well-formed input). Fallback errors are always swallowed so a
    best-effort fallback (e.g. cross-provider format quirks) never kills a run.
    """
    candidates: list[tuple[str, str, Any, bool]] = [("primary", primary_provider, llm, True)]
    for i, (provider, fb_llm) in enumerate(fallbacks or []):
        candidates.append((f"fallback[{i + 1}:{provider}]", provider, fb_llm, False))

    last_exc: Exception | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        for label, provider, current, is_primary in candidates:
            try:
                if provider == "openai":
                    msgs = _messages_for_openai(messages)
                elif provider == "openrouter":
                    msgs = _messages_for_openrouter_cached(messages)
                else:
                    msgs = messages
                return _invoke_with_hard_deadline(current, msgs, _LLM_TIMEOUT_SECONDS)
            except Exception as e:  # noqa: BLE001 — classified below
                last_exc = e
                transient = _is_transient_exc(e)
                if is_primary and not transient:
                    raise
                _logger.warning(
                    "LLM invoke failed on %s (transient=%s, attempt %d/%d): %s",
                    label, transient, attempt, _MAX_RETRIES, e,
                )
        if attempt < _MAX_RETRIES:
            delay = _retry_delay(attempt)
            _logger.warning("All models failed this round; retrying in %.1fs...", delay)
            time.sleep(delay)

    assert last_exc is not None
    raise last_exc


# ---------------------------------------------------------------------------
# Graph nodes
# ---------------------------------------------------------------------------


def orchestrator_node(state: PredictiveConditionsState) -> dict:
    """
    Main ReAct node.

    Before invoking the LLM:
    1. Summarize completed-step messages (SummarizationMiddleware).
    2. Resolve tools for the current step (DynamicToolMiddleware).
    3. Inject the current step's plan as a transient system message
       (DynamicPlanMiddleware).
    """
    # Dynamic tool binding.
    #
    # OpenAI's reasoning models (gpt-5 family, incl. gpt-5-mini/5/5.1/5.2 —
    # confirmed across all of them in dev testing) have a much stronger
    # tendency than Claude to self-terminate early: their internal reasoning
    # "convinces" them the task is done and they emit a plain-text reply
    # with no tool_calls instead of continuing, even when the system/human
    # prompt explicitly says "you MUST complete ALL steps, do NOT stop
    # early". Prompt wording alone does not fix this for OpenAI models.
    #
    # The real fix is structural: force tool_choice="required" on OpenAI
    # models (langchain_openai supports this; langchain_anthropic does not
    # take the same value, and Claude doesn't need it) for as long as
    # final_output.document_requests hasn't been populated yet -- i.e. the
    # workflow is NOT genuinely finished. Once generate_final_output (the
    # STEP_09 tool) has actually run and populated final_output, we stop
    # forcing so the model can emit its natural closing text reply and let
    # should_continue() route to party_split as designed.
    final_output = state.get("final_output") or {}
    _workflow_incomplete = not final_output.get("document_requests")

    def _bind(llm, provider: str):
        _force_tool_choice = provider == "openai" or (
            provider == "openrouter" and _OPENROUTER_MODEL_IS_OPENAI
        )
        if _workflow_incomplete and _force_tool_choice:
            return llm.bind_tools(step_tools, tool_choice="required")
        return llm.bind_tools(step_tools)

    step_tools = resolve_tools_for_step(state)
    llm_with_tools = _bind(_llm, _PRIMARY_LLM_PROVIDER)
    fallbacks_with_tools = [
        (provider, _bind(fb_llm, provider))
        for provider, fb_llm in _fallback_specs
    ]

    # Build message list with summarization
    messages: list[BaseMessage] = list(state.get("messages", []))
    current_step = state.get("current_step") or "STEP_00"
    step_reports = state.get("step_reports", {})

    # Auto-inject initial instructions if caller sent no HumanMessage
    has_human = any(isinstance(m, HumanMessage) for m in messages)
    if not has_human:
        messages = [HumanMessage(content=_DEFAULT_INITIAL_PROMPT)] + messages

    # Compress completed steps into a summary
    messages = _summarize_completed_steps(messages, current_step, step_reports)

    # Build the system prefix: plan + summary are merged into a single
    # SystemMessage to satisfy Anthropic's constraint against multiple
    # non-consecutive system messages.
    plan = resolve_plan_for_step(state)
    system_parts: list[str] = []
    if plan:
        system_parts.append(f"[CURRENT STEP PLAN]\n\n{plan}")

    # Extract any SystemMessage we inserted for the summary and merge it
    # into the system prefix so there's only one SystemMessage at the front.
    non_system: list[BaseMessage] = []
    for msg in messages:
        if isinstance(msg, SystemMessage):
            system_parts.append(msg.content if isinstance(msg.content, str) else str(msg.content))
        else:
            non_system.append(msg)

    if system_parts:
        injected = [SystemMessage(content="\n\n---\n\n".join(system_parts))] + non_system
    elif not non_system:
        injected = [SystemMessage(content=_SYSTEM_PROMPT)]
    else:
        injected = non_system

    response: AIMessage = _invoke_with_retry(
        llm_with_tools, injected, fallbacks=fallbacks_with_tools,
        primary_provider=_PRIMARY_LLM_PROVIDER,
    )
    return {"messages": [response]}


def tool_node_factory(tools: list) -> ToolNode:
    """Create a ToolNode with all tools (tool_resolver scoping happens at LLM layer).

    Uses SequentialToolNode (see tools/sequential_tool_node.py), not the
    stock ToolNode, so that a multi-tool-call batch with inter-tool
    dependencies (e.g. build_scenario_summary depending on parse_loan_file's
    output) is executed correctly regardless of whether the orchestrator LLM
    happens to batch them into the same turn.
    """
    return SequentialToolNode(tools)


# Max number of cheap reminder nudges should_continue() will issue (across
# the WHOLE run, not per-stall) before giving up and raising for real. Kept
# small and deliberately simple (a flat run-wide budget, not per-step) --
# the observed stalls are rare, isolated lapses, not a pattern that needs
# elaborate per-step tracking. Configurable for tuning without a code change.
_STALL_RETRY_LIMIT = int(os.environ.get("STALL_RETRY_LIMIT", "2"))

_NUDGE_MESSAGE = (
    "You stopped without calling a tool, but the workflow is not finished "
    "yet (no final_output.document_requests). Please continue: call "
    "get_workflow_status if you're unsure what's next, then proceed with "
    "the current step's tools."
)


def should_continue(state: PredictiveConditionsState) -> Literal["tools", "party_split", "nudge"]:
    """Route: if the last message has tool calls, execute them; otherwise run
    the per-party attribution post-pass before ending."""
    messages = state.get("messages", [])
    if not messages:
        return "party_split"
    last = messages[-1]
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools"
    # The model responded without calling a tool. Normally this means the
    # workflow genuinely finished (STEP_09 ran, final_output.document_requests
    # is populated). If final_output is still empty, the model stopped
    # PREMATURELY mid-workflow -- observed live on a real rerun: execution
    # got through module_outputs 01-04 (current_step stuck at "STEP_01") and
    # then the orchestrator emitted a plain text reply instead of the next
    # tool call, so this routed straight to party_split -> END with an empty
    # final_output, yet execute_background_run still recorded the run as
    # "success" (graph.invoke() returned without raising). Rather than
    # silently completing with a garbage/empty result, raise here so the run
    # is correctly recorded as an error (retriable/investigable) instead of a
    # false "success" that callers have no way to distinguish from a real,
    # complete, empty-document-set result.
    #
    # 2026-11-07: before raising, give the model a cheap chance to recover.
    # Observed stalls (on claude-sonnet-5.5 via OpenRouter at low/medium
    # reasoning effort) look like one-off lapses -- e.g. it correctly stores
    # a step's document requests via the right tool call, then simply skips
    # the follow-up save_step_report call instead of being genuinely
    # confused about the task. A single reminder message is enough to get
    # it back on track in that case, at the cost of one extra cheap LLM call
    # -- far cheaper than forcing a high reasoning-effort tier for the
    # entire run just to avoid rare stalls. route_to_nudge() below is only
    # reached _STALL_RETRY_LIMIT times total per run before this still
    # raises for real, so a model that's genuinely stuck (not just lapsed)
    # still fails loudly rather than looping forever.
    final_output = state.get("final_output") or {}
    if not final_output.get("document_requests"):
        if state.get("stall_retry_count", 0) < _STALL_RETRY_LIMIT:
            return "nudge"
        current_step = state.get("current_step", "unknown")
        raise RuntimeError(
            "Orchestrator stopped calling tools before completing the workflow "
            f"(current_step={current_step!r}, final_output.document_requests "
            f"empty) after {_STALL_RETRY_LIMIT} nudge retr"
            f"{'y' if _STALL_RETRY_LIMIT == 1 else 'ies'}. Treating this as a "
            "failed run rather than a false 'success' with an incomplete result."
        )
    return "party_split"


def nudge_node(state: PredictiveConditionsState) -> dict:
    """Cheap stall-recovery step: append a reminder HumanMessage and bump the
    retry counter, then loop back to the orchestrator. See should_continue()
    for when/why this is reached."""
    count = state.get("stall_retry_count", 0) + 1
    logging.getLogger(__name__).warning(
        "Orchestrator stalled without finishing the workflow (current_step=%r) "
        "-- sending nudge retry %d/%d.",
        state.get("current_step", "unknown"), count, _STALL_RETRY_LIMIT,
    )
    return {
        "messages": [HumanMessage(content=_NUDGE_MESSAGE)],
        "stall_retry_count": count,
    }


def party_split_node(state: PredictiveConditionsState) -> dict:
    """Post-pipeline node: auto-detect borrower/co-borrower from the eligibility
    JSON (falling back to the loan XML), fuzzy-assign each manifest document to a
    party, and build a full condition set per party in final_output."""
    from tools.coborrower import apply_coborrower_pass

    return apply_coborrower_pass(dict(state))


def route_after_tools(state: PredictiveConditionsState) -> Literal["orchestrator", "fail_fast"]:
    """After every tool-execution batch, check whether build_scenario_summary
    (STEP_00) just flagged a critical_failure (no eligibility_json provided
    AND the MISMO XML alone is missing bare-minimum eligibility fields).

    If so, route straight to fail_fast_node instead of back to the
    orchestrator -- a deterministic short-circuit that skips STEP_01-08
    entirely, rather than relying on the orchestrator LLM to notice an
    advisory message and choose to stop on its own.
    """
    if state.get("critical_failure"):
        return "fail_fast"
    return "orchestrator"


def fail_fast_node(state: PredictiveConditionsState) -> dict:
    """Deterministic terminal node for the critical_failure short-circuit.

    Emits a clean, empty-document-requests final_output carrying the failure
    reason, instead of letting STEP_01-08 run guideline reasoning against a
    loan file known to be missing fundamental inputs (FICO, income doc type,
    etc. -- see tools.scenario_tools.build_scenario_summary).
    """
    cf = state.get("critical_failure") or {}
    scenario_summary = state.get("scenario_summary", {}) or {}

    final_output = {
        "scenario_summary": scenario_summary,
        "seen_conflicts": state.get("seen_conflicts", []),
        "document_requests": [],
        "stats": {
            "total_document_requests": 0,
            "status": "failed",
            "failure_reason": cf.get("reason", "unknown"),
            "missing_fields": cf.get("missing_fields", []),
        },
        "error": cf.get(
            "message",
            "Run failed: critical eligibility fields missing and no "
            "eligibility_json was provided.",
        ),
    }

    return {
        "final_output": final_output,
        "current_step": "FAILED",
        "messages": [AIMessage(
            content="Run stopped before document generation: " + cf.get(
                "message", "critical fields missing.",
            )
        )],
    }


# ---------------------------------------------------------------------------
# Graph construction
# ---------------------------------------------------------------------------

_tool_node = SequentialToolNode(ALL_TOOLS)

_builder = StateGraph(PredictiveConditionsState)
_builder.add_node("orchestrator", orchestrator_node)
_builder.add_node("tools", _tool_node)
_builder.add_node("party_split", party_split_node)
_builder.add_node("fail_fast", fail_fast_node)
_builder.add_node("nudge", nudge_node)

_builder.set_entry_point("orchestrator")
_builder.add_conditional_edges(
    "orchestrator",
    should_continue,
    {"tools": "tools", "party_split": "party_split", "nudge": "nudge"},
)
_builder.add_edge("nudge", "orchestrator")
_builder.add_conditional_edges(
    "tools",
    route_after_tools,
    {"orchestrator": "orchestrator", "fail_fast": "fail_fast"},
)
_builder.add_edge("party_split", END)
_builder.add_edge("fail_fast", END)


def build_agent(checkpointer: Any | None = None):
    """Compile the graph, optionally with a checkpointer.

    ``langgraph dev`` / LangGraph Platform manage persistence themselves and
    never call this directly (they use the module-level ``agent`` below,
    compiled without an explicit checkpointer). The AWS Lambda shim
    (api/registry.py) calls this per-request with a DynamoDB-backed
    checkpointer so /threads/{id}/state and multi-turn resumption work the
    same way there as they do under LangGraph Platform.
    """
    return _builder.compile(checkpointer=checkpointer).with_config({"recursion_limit": 150})


agent = build_agent()
