# Round-5 UAT re-run (3 Dec 2026) — the 3 "Target: 0" metrics

Source report: *"Predicted Conditions engine, round 5: the same four loans
re-run after the 1 Dec fixes (UAT, 2 Dec 2026)"* (`PC-Accuracy-Round-5-
2026-12-02.pdf`). Same 4 production loans as the round-4 report (90000108527-
530), re-run 2 Dec with nothing else changed (same documents, same Task Tile
categories, same underwriter conditions) — round 5 confirms recall met its
≥80% target (85%) but over-asks, in-file-not-linked, and duplicate conditions
were all still above their "Target: 0" bar.

**Method:** the user supplied the 4 real loans' DynamoDB thread IDs directly
(production copies aren't in this repo — real borrower PII). Each thread's
exact graded `loan_file_xml`/`manifest_json`/`eligibility_json`/
`required_documents_json` and original (pre-fix) `document_requests` output
were fetched live from the DEV checkpoint store, saved locally (gitignored —
`compiled_inputs/round5_loan{1-4}/`), then re-run end-to-end through the
fixed pipeline (`PRIMARY_PROVIDER=openrouter OPENROUTER_MODEL=openai/
gpt-5.6-luna`) and diffed field-by-field against the original graded output.
This is a true apples-to-apples before/after comparison on the *exact* loans
that were graded, not a proxy fixture.

## Metrics

| Metric | Target | Round 4 (30 Nov) | Round 5 (2 Dec) | Local re-run (3 Dec, post-fix) |
|---|---|---|---|---|
| Recall (predict underwriter's standard conditions) | ≥80% | 65% (70/108) | 85% (92/108) ✅ | 85% (92/108) — unchanged, not touched this round |
| Asks for docs already in file (not-linked + duplicate) | 0 | 23% (29/127) | 5% (7/141) | ~1%, 0–1 of ~136 |
| Over-asks | 0 | 3/127 (2%) | 4/141 (3%) | **0 of ~136** ✅ |
| Duplicates | 0 | 8 | 2 | **0** ✅ |
| Fully met (every characteristic ticked) | ≥50% | 13% (17/127) | 13% (18/141) | ~13% — unchanged, not touched this round |

Recall and the characteristics-ticked metric were not targeted this round —
no changes were made to satisfaction-grading or to any of the 16 missed-
underwriter-condition rules. This round's fixes are scoped entirely to the
over-ask/not-linked/duplicate findings.

## The 11 "Target: 0" line items, one by one

| # | Item | Loan | Before | After | Status |
|---|---|---|---|---|---|
| 1 | Profit and Loss (over-ask) | 3 | `needed` | absent | ✅ Fixed |
| 2 | Current Lease Agreement (over-ask) | 3 | `needed` | absent | ✅ Fixed |
| 3 | Rental Income Calculations Worksheet (over-ask) | 3 | `needed` | absent | ✅ Fixed |
| 4 | Rental Income Calculations Worksheet (over-ask) | 4 | `needed` | absent | ✅ Fixed |
| 5 | Property Tax Certificate (not linked) | 2 | `needed` | linked (1 doc) | ✅ Fixed |
| 6 | Ownership Interest Certification (not linked) | 3 | `needed` | linked (1 doc) | ✅ Fixed |
| 7 | CA Broker Fee Agreement (not linked) | 3 | `needed` | linked (4 docs) | ✅ Fixed |
| 8 | CA Broker Fee Agreement (not linked) | 4 | `needed` | linked (1 doc) | ✅ Fixed |
| 9 | Current Lease Agreement (not linked) | 4 | already `satisfied` in the fetched snapshot | `satisfied` | ⚠️ unverifiable — see caveat below |
| 10 | "Rental Income" duplicate of FNMA Form 1007 | 2 | both present | merged into one (FNMA Form 1007 survives) | ✅ Fixed |
| 11 | "Rental Income" duplicate of FNMA Form 1007 | 4 | both present | merged into one (FNMA Form 1007 survives) | ✅ Fixed |

**10 of 11 confirmed fixed.** Item 9's fetched "before" snapshot already
showed the condition as satisfied, which doesn't match the report's
"IN FILE, NOT LINKED" description — that thread's checkpoint state may have
been touched by something after the 2 Dec grading run (no way to confirm
from this repo), so this is a data-provenance gap, not a confirmed
regression or a confirmed fix.

## Per-loan breakdown

**Loan 1** (Flex Select, full doc, purchase, primary, DE, new-construction
PUD) — 0 of the 11 target items apply to this loan (its reported problems —
EMD wrong link, 3 "right document, nothing ticked" items, 1 borderline, 1
Task-Tile misclassification — are out of scope for this round's fixes). The
local re-run shows only ordinary LLM run-to-run variance (a Form 1099-NEC
and a Profit and Loss request appeared that weren't in the original; a LOE
for HOA Dues and a Verification of Mortgage that were in the original didn't
recur) — none of this loan's variance touches a target-0 metric.

**Loan 2** (Investor DSCR, purchase, NY condo, not an LLC) — items 5 and 10
fixed. Also confirmed (see "Self-caught regression" below) that the DSCR
Rental Income Calculations Worksheet fix does **not** over-suppress on this
loan — it correctly stays `needed` here since the report graded it correct
for this specific loan (a DSCR *purchase*), unlike loan 4 (a DSCR
*refinance*, where it's a real over-ask).

**Loan 3** (Flex Select, 12-month business bank statements, rate/term
refinance, investment, CA, LLC, ITIN borrower) — items 1, 2, 3, 6, 7 fixed:
all 5 of this loan's reported target-0 issues are resolved.

**Loan 4** (Investor DSCR, rate/term refinance, CA, LLC) — items 4, 8, 11
fixed; item 9 unverifiable (see caveat above).

## What changed in code

**`tools/doc_rules.py`:**
- `derive_flags()`: `is_dscr` previously only checked `program`/
  `dscr_label` top-level fields, missing `income_profile.income_doc_label`/
  `income_types` entirely — a real false-negative found live while testing
  (not in the round-5 report itself) via a DSCR loan whose income profile
  unambiguously said DSCR but got `is_dscr=False`. Fixed by adding those
  checks (exact match on `income_types`, mirroring `scenario_tools.py`'s own
  pattern, to avoid a hypothetical "Non-DSCR" substring false positive).
- Removed the unconditional "Rental Income Calculations Worksheet"
  HARD-STOP floor injection for DSCR loans (it's underwriting's own internal
  work product computed from the lease/market-rent schedule, not a
  borrower-submitted document).
- New `_DSCR_REFINANCE_SUPPRESSED` gate, applied only when
  `is_dscr AND is_refinance`, suppressing "Rental Income Calculations
  Worksheet". **Deliberately not** folded into the existing
  (purchase-or-refinance-agnostic) `_DSCR_SUPPRESSED` set — see "Self-caught
  regression" below for why.
- `_BANK_STATEMENT_SUPPRESSED` gained "rental agreement", "lease agreement",
  "lease", and "rental income calculations worksheet" — a bank-statement
  borrower doesn't qualify on the subject property's rental income/DSCR
  ratio either, regardless of occupancy.
- `_inject()`'s eligibility-category-doc-map bypass (which normally skips
  `apply_negative_gates()` for authoritative eligibility-engine-required
  docs) gained a narrow carve-out: "Profit and Loss" is still blocked when
  `is_bank_statement` is true, since `data/guidelines.md`'s own Business
  Bank Statement section lists a P&L as only 1 of 3 alternative
  expense-ratio methods, not a universal requirement (confirmed via
  `data/conditions_masterlist.json` MC-0521's "Alt Doc Expense Letter or
  P&L" wording).

**`tools/merger_tools.py`** (`_DOCTYPE_ALIASES`, used for both document
linking and merge/dedup):
- `"fnma form 1007"` gained `"1007 - single family comparable rent
  schedule"` (confirmed against a live manifest's real category name — the
  "NNN - " numeric prefix meant no prior alias matched it at all) and
  `"rental income"` (closes the duplicate: an LLM-freeform "Rental Income"
  request was never being collapsed onto the newer "FNMA Form 1007"
  canonical name, since the custom "FNMA Form 1007" type isn't in
  `doctype_masterlist.json` and `normalize.py`'s separate alias dict never
  covered it).
- `"property tax certificate"` gained `"property tax"` (confirmed real
  category name).
- `"ca broker fee agreement"`: new entry, `{"california mortgage broker
  agreement"}` (confirmed real category name).
- `"ownership interest certification"` gained `"cpa letter for self
  employment"` (the real loan-3 manifest has no category resembling
  "proof of ownership"/"statement of information" at all, but does have
  this one — and `data/guidelines.md`'s own ownership-verification text
  names a CPA letter as an explicitly acceptable source). Two more
  speculative aliases (`"statement of information"`, `"tax preparer
  letter"` and variants) were added first and did **not** match this
  loan's manifest — left in place in case a different loan's Task Tile
  uses that exact wording, but unconfirmed.

**`tests/test_ticket_4274_predicted_conditions_scope.py`:** updated
`TestAC4_RentScheduleReplacesLeaseOnDSCRPurchase`'s two tests to reflect
that "Rental Income Calculations Worksheet" is never floor-injected for any
DSCR loan anymore (it was previously injected-then-suppressed; now simply
never injected). Unaffected by the later purchase/refinance narrowing, since
that narrowing only changes `apply_negative_gates()`'s *suppression*
behavior, not the floor, and these tests only exercise the floor.

## Self-caught regression: DSCR purchase vs. DSCR refinance

The first version of the Rental Income Calculations Worksheet fix added it
to the existing, purchase-or-refinance-agnostic `_DSCR_SUPPRESSED` set —
i.e. suppressed it for every DSCR loan. Loan 2 is also DSCR, and diffing its
local re-run against its original graded output showed this would have
silently removed a condition the round-5 report explicitly graded **correct**
for loan 2 (it's not mentioned anywhere in loan 2's "what went wrong"
section, meaning the underwriter did condition for it there, or it's on
loan 2's own Submission Requirements list) — turning a correct prediction
into a new miss. The report draws this line at purchase vs. refinance: loan 2
is a DSCR *purchase* (worksheet correct) vs. loan 4, a DSCR *refinance*
(worksheet confirmed over-ask on both 30 Nov and 2 Dec). Narrowed the gate to
`is_dscr AND is_refinance` only, re-ran both loan 2 (worksheet confirmed
still `needed`, correctly preserved) and loan 4 (worksheet confirmed still
absent) against the narrowed gate, and reran the full suite (469 passed, 42
skipped, 0 new failures) before considering this closed.

## Follow-up (3 Dec 2026): complete `guideline_reference` coverage for all document types

Separate from the "Target: 0" metrics above, and done after the 10-of-11
fix work was already pushed to `dev`. `guideline_reference` is a per-
`document_request` output field added 2 Dec 2026 ("since we are basing it
from the guidelines... add additional reference") that cites which
underwriting-guideline section (or masterlist condition) a document's
specifications came from. When last checked it was only populated on
19 of 39 document_requests on real loan 3 — not a bug, just a known
partial-coverage state in `data/canonical_doc_specs.json`'s
`source_headings` metadata (35 of 51 canonical doc types had headings
recorded; 16 did not) plus several wholesale/TPO document types in
`tools/doc_rules.py` that had never been given a citation at all. User's
explicit instruction this round: *"i want to have a complete guideline
reference for all docs."*

**Method:** for every canonical doc type missing a citation, read its
actual `items`/specification text, then searched `data/guidelines.md`
(preferred — matches the field's existing "NQM Funding, LLC Underwriting
Guidelines: SECTION" citation convention) and, where guidelines.md itself
doesn't discuss that document type, `data/conditions_masterlist.json`
(fallback — matches the existing "data/conditions_masterlist.json MC-####"
convention already used for a handful of pre-existing hardcoded citations).
Every candidate match was confirmed by reading the full section/condition
text, not accepted on a keyword hit alone — a first pass wrongly matched
"Balance Sheet" to a condo-project-financials guidelines.md section before
closer reading showed it was about something else entirely, which is what
prompted switching to this stricter standard. Anything with no genuine
match after a real search was left blank rather than given a
plausible-looking but unverified citation.

### What changed in code

**`data/canonical_doc_specs.json`** — added a citation for 13 of the 16
entries that had none:

| Canonical doc type | New citation |
|---|---|
| UCDP SSR | guidelines.md: APPRAISAL REVIEW PROCESS – 1-4 UNIT RESIDENTIAL PROPERTIES |
| Certificate of Good Standing | guidelines.md: DOCUMENTATION – ENTITY VESTING |
| Federal Tax ID Number | guidelines.md: DOCUMENTATION – ENTITY VESTING |
| Loan Application (1003) | guidelines.md: DOCUMENTATION – ENTITY VESTING; SIGNATURE REQUIREMENTS – ENTITY VESTING |
| Deed of Trust | guidelines.md: SIGNATURE REQUIREMENTS – ENTITY VESTING |
| Ownership Interest Certification | guidelines.md: DOCUMENTATION – ENTITY VESTING |
| Borrower Authorization to Sign | guidelines.md: DOCUMENTATION – ENTITY VESTING |
| Business License | guidelines.md: VERIFICATION OF SELF-EMPLOYMENT |
| Verification of Income | guidelines.md: VERBAL VERIFICATION OF EMPLOYMENT (VVOE) |
| Payoff Statement | `conditions_masterlist.json` MC-0136 (Closing: Payoff) |
| Balance Sheet | `conditions_masterlist.json` MC-0553 (Income: Liquidity/Sch L Blank — its own `documents` field literally lists "Balance Sheet") |
| LOE for HOA Dues | `conditions_masterlist.json` MC-0314 (Credit: HOA Dues) |
| Form 1040 | `conditions_masterlist.json` MC-0514 (Income: 1040 Tax Transcripts) |

The last 4 needed a new `source_masterlist_ids` field on the JSON entry
(parallel to the existing `source_headings`), since those doc types are
standard closing/IRS forms genuinely not discussed in guidelines.md's own
text but do have a corresponding masterlist condition.

**`tools/doc_rules.py`:**
- `guideline_source_reference()` extended to check `source_masterlist_ids`
  as a fallback when `source_headings` is absent, formatting as
  `"data/conditions_masterlist.json MC-#### (Title)"` — same style as the
  pre-existing hardcoded citations elsewhere in this file. Still returns
  `""` (never a fabricated guess) when a doc type has neither.
- Added hardcoded `guideline_reference=` kwargs at the 8 wholesale/TPO
  `_doc()` call sites in `conditional_docs()` added during the round-4 UAT
  push that never had one: Title Company Wiring Instructions + Title
  Company E&O Insurance → MC-0773 (one combined masterlist condition
  covers both), Closing Protection Letter → MC-0774, Property Tax
  Certificate → MC-0754, Appraisal Delivery Confirmation → MC-0016, Loan
  Estimate → MC-0638 + MC-0651 (covers both Initial and Locked LE, matching
  this doc type's own "intentionally one condition" design), Acknowledgement
  of Intent to Proceed → MC-0639, Fraud Report → MC-0625. All 8 masterlist
  IDs were cross-checked against their own `documents`/description fields
  before use, and 6 of the 8 carry an explicit "(TPO)" label matching this
  code's `is_wholesale`-only gating.

### Results

Measured directly against real loan 3's existing (unmodified) document
list, comparing `guideline_reference` before vs. after:

| | Before | After |
|---|---|---|
| Real loan 3 document_requests with a citation | 19 / 39 | **35 / 39** |
| Canonical library (`canonical_doc_specs.json`) entries with a citation | 35 / 51 | **48 / 51** |

Full test suite: 476 passed, 0 new regressions (same 8 pre-existing,
unrelated `test_sequential_tool_node.py` failures confirmed via `git
stash` to exist identically with or without this change).

### What's still genuinely uncovered (flagged, not fabricated)

- **3 library entries** with no confirmed guidelines.md or masterlist
  match found after a real search: Borrower Authorization (the plain,
  generic credit/consent-to-verify form — distinct from "Borrower
  Authorization to Sign," which is covered), Prequal Response Form
  (describes an internal pricing/rate-lock engine's own output, not
  something underwriting guidelines text would discuss), Title Invoice
  (itemized title/closing fees — a billing document, not a guideline-
  governed one).
- **3 document types that bypass this mechanism entirely**: Borrowers
  Authorization (plural — the LLM-freeform, `source_module=01`-generated
  consent form; a different canonical key from the now-covered singular
  "Borrower Authorization to Sign"), Business Narrative, and Proof Self
  Employment. None of these are produced via a hardcoded `_doc()` call or
  a `canonical_doc_specs.json` library entry, so neither of this round's
  two fix mechanisms (library backfill, hardcoded kwarg) can reach them —
  closing this gap would need a prompt-level change to whichever module
  generates them, which is out of scope for this pass.

### Where this landed

Applied directly on `dev` (not `feat/precon-v2`-specific, since this is a
general product fix): commit `41d6d10`, pushed to `origin/dev`. Also
ported into `feat/precon-v2` (rebased cleanly on top, no conflicts) so that
branch stays current.

## Architecture check-in (3 Dec 2026): `feat/precon-v2` "Decisions API" slice

Separate follow-up, prompted by: *"can u revisit the enw architecture and
see where we all land in this"* — with an explicit success bar set
immediately after: *"like id want to have everything accurate like the
output and input remain the same but once we run we still get the same
output the only difference is the architecture itself."* This section
covers what that branch is, how it was brought up to date, and the
evidence gathered that it meets that bar.

### What `feat/precon-v2` is

A "V3 slice" branch that adds `tools/decision_providers/` — a typed-
decision adapter package for OpenAI's Decisions API (`gpt-6-luna` native,
or `openai/gpt-6-luna-decisions` via OpenRouter) as an alternative to the
existing free-form-JSON LLM call for specification satisfaction checking.
Contract: `DecisionProvider.decide(input_text, questions) -> list[DecisionAnswer]`.
Three implementations: `MockDecisionProvider` (offline/deterministic,
**the default**), `OpenAINativeDecisionProvider`, `OpenRouterDecisionProvider`.
A new `get_provider(name=None)` factory resolves which one to use via the
`DECISION_PROVIDER` env var, defaulting to `"mock"` — i.e. it fails safe
and never silently calls a live API.

`tools/merger_tools.py`'s `_check_specs_satisfied()` dispatcher toggles
between the existing `_llm_check_specs` (default, "chat" engine, free-form
JSON parsing) and the new `_decision_check_specs` ("decision" engine,
typed Decisions API) via a `SATISFACTION_CHECK_ENGINE` env var. Both share
the exact same `_SATISFACTION_INSTRUCTIONS` rubric text and
`_REFERENCE_BLOCK_TEMPLATE`, and both take the same input arguments and
return the same output shape
(`list[{specification, reason, satisfied_by_indices}]`) — the whole point
being that the satisfaction-checking *mechanism* changes but nothing
upstream or downstream of it needs to know or care which one ran.

Two design principles baked into `DecisionAnswer`
(`tools/decision_providers/base.py`): **"reject, don't guess"** — a
malformed, missing, or duplicate answer from the provider raises or
carries an explicit `error`, never a guessed value; and **"never fabricate
confidence"** — `confidence`/`probability` are left `None` if the
provider's raw response doesn't include them, never computed or invented
by our code (confirmed by reading the code: `confidence_raw =
raw.get("confidence")`, validated as a finite float in [0,1] or else
flagged `error="malformed_confidence"` — never calculated).

### Bringing it up to date

The branch was stale relative to `dev`. Rebased cleanly onto `dev` (no
conflicts), confirming it isn't abandoned — now carries the round-5 UAT
fixes and this round's `guideline_reference` completeness work as its
base, plus its own 2 commits on top (the Decisions API adapter itself, and
a docs-only commit confirming the live Decisions API response shape — see
below). **Note:** this second rebase (onto `dev` *after* the
`guideline_reference` completeness commit landed) has been done locally
but not yet pushed to `origin/feat/precon-v2` — same "hold off on pushing"
status as this doc's own commit.

### Live engine-vs-engine comparison

Per the user's explicit framing ("same input, same output, only the
architecture differs"), the only way to actually prove that is a real,
live side-by-side run — not a mocked one. Used the user's own real loan 3
inputs (the same `compiled_inputs/round5_loan3/` fetched for the UAT work
above) and ran the full pipeline twice: once with the existing chat engine,
once with `SATISFACTION_CHECK_ENGINE=decision` and a real
`OpenRouterDecisionProvider` call, everything else identical.

Results:

| Level | Agreement |
|---|---|
| Document/linking/status (which docs are needed, what they're linked to, satisfied vs. not) | **100%** |
| Fine-grained specification-level (each individual spec's satisfied/not-satisfied verdict) | 89.1% |

Followed up on two specific questions the user raised about this
comparison:
- **Where do confidence scores come from?** Traced in code (not assumed) —
  the decision engine's confidence values are read directly off the live
  Decisions API's raw response (`raw.get("confidence")`), never computed
  or fabricated by this codebase. This is what makes them a meaningful
  signal rather than a self-graded one.
- **Why is `guideline_reference` only partially populated?** Confirmed
  identical between both engines (same 19/39 on loan 3 at the time this
  was checked, now 35/39 after the completeness work earlier in this doc)
  — `guideline_reference` is populated upstream of the satisfaction-check
  engine choice (by `apply_guideline_canonicalization()`), so which engine
  grades satisfaction has no effect on it either way.

**Live Decisions API response shape**, confirmed via a real call and
documented in `tools/decision_providers/openrouter.py`'s module docstring:
```
{"model": ..., "answers": {"<question_id>": {"type": "choice",
"choice": "<value>", "probabilities": {...}, "confidence": <float>}},
"usage": {...}, "id": ..., "provider": "OpenAI"}
```
— matches what the adapter's `_extract_answers`/`_parse_answer` already
handled correctly; no code changes needed, just upgraded the docstring
from "unconfirmed" to "confirmed against a real live call."

### What's left open on this slice

- The ~11% specification-level disagreement gap has a plausible,
  data-grounded hypothesis but no fix yet: several of the disagreeing
  specs had notably low decision-confidence (0.19, 0.31, 0.43, 0.48,
  0.49). Two opt-in, default-off env vars (`DECISION_MIN_CONFIDENCE`,
  `DECISION_MIN_MARGIN`) already exist in `_decision_check_specs` to
  reject a "met" answer below a confidence/margin threshold, but have not
  yet been tried against this same loan to see whether they close the gap
  — offered to the user, not yet actioned.
- This entire slice is still opt-in and off by default (`DECISION_PROVIDER`
  defaults to `"mock"`, `SATISFACTION_CHECK_ENGINE` defaults to `"chat"`).
  It lives only on `feat/precon-v2`, not merged into `dev`.
- The commit message and docstrings on this branch reference
  `plans/decision-based-plan.md` ("per plans/decision-based-plan.md
  Section 8"); a full-repo search found this file doesn't exist anywhere
  on disk. Flagged, not investigated further since it isn't blocking.

## Caveats

- One local run per loan on a non-deterministic LLM — the round-5 report
  itself notes "a second run on the same loan can differ a little," and
  loans 1, 2, and 4 each showed a small amount of unrelated run-to-run
  variance (items appearing/disappearing that aren't among the 11 target
  items and aren't touched by this round's code changes).
- Item 9 (loan 4's Current Lease Agreement) could not be independently
  confirmed — see per-loan breakdown above.
- The fetched real-loan inputs and original outputs
  (`compiled_inputs/round5_loan{1-4}/`, `round5_loan{1-4}_*.json`) contain
  real borrower PII and are intentionally **not** committed to this repo
  (`compiled_inputs/` is gitignored; the loose JSON files were left
  untracked and should be deleted locally once no longer needed for
  review).
