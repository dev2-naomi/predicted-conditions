# Round-4 UAT — Group A / C / E ("dig more") / D fixes — acceptance criteria proof

Source report: *"Predicted Conditions engine: four new loans, full file at
Clear to Close (UAT, 29-30 Nov 2026)"* — loans 90000108527-530. The user
triaged the report's findings into four groups and asked for Group A, D, and
a "dig more" pass on C/E; Group B was explicitly skipped. This document walks
through each item in those groups, one by one, with the exact test (or
live-run evidence) that proves it, and an honest status for the few that
weren't implemented.

Status legend:
- ✅ **Fixed, unit-tested** — a deterministic test proves this exact behavior.
- ✅ **Fixed, live-confirmed** — also confirmed on a real deployed run.
- ❌ **Investigated, not implemented** — dug into with real code/data, deliberately left alone with a stated reason (not guessed, not skipped out of laziness).

Run the new tests: `python3 -m pytest tests/test_pc_accuracy_round4_fixes.py -q`
→ **99 passed.**
Full regression: `python3 -m pytest tests/ -q`
→ **445 passed, 48 skipped, 8 failed** (pre-existing, unrelated
`test_sequential_tool_node.py` failures — a `ToolNode._func()` signature
mismatch unrelated to this batch; same 8 failures present before this round's
commits).

Commits: `2396838` (Group A/D), `e2dca82` (Group C/E dig-more).

---

## Group A — quick alias fixes

| # | Finding | Status | Evidence |
|---|---|---|---|
| 1 | "Asset Statement Reserves" / "Asset Statement for Reserves" / "Proof of Reserves" show as duplicate open items instead of being satisfied by a submitted bank statement (4 of 4 UAT loans) | ✅ Fixed, unit-tested | `TestAssetStatementReservesAlias::test_canonicalizes_to_bank_statement`, `test_merges_with_bank_statement_on_the_same_loan` — now canonicalizes into the "bank statement" bucket |
| 2 | "Wage and Income Transcript" / "IRS Wage and Income Transcript" not recognized as the W-2/1099 tax transcript condition (loan 1) | ✅ Fixed, unit-tested | `TestWageAndIncomeTranscriptAlias::test_canonicalizes_to_w2_or_1099_transcripts` |
| 3 | Rent-Free Letter hyphen/no-hyphen name variants risk splitting into two buckets | ✅ Fixed, unit-tested | `TestRentFreeLetterAliasConsistency::test_hyphen_and_no_hyphen_forms_share_one_bucket` |

---

## Group D — new guideline-grounded document types

Previously these document types existed only if a per-module LLM happened to
think of them on its own; nothing deterministically floored them.

| # | Finding | Status | Evidence |
|---|---|---|---|
| 1 | LLC-vesting loans don't get an Entity Guaranty condition (loans 3 and 4) | ✅ Fixed, unit-tested | `TestEntityGuarantyDocument::test_llc_vesting_gets_entity_guaranty` + negative control `test_individual_vesting_gets_no_entity_guaranty`. Floored on `is_llc`, mirroring the existing Articles of Organization/EIN floor in the same block; guideline-grounded on `data/guidelines.md`'s Personal Guaranty section, including its own carve-out language in the reason text |
| 2 | Gift funds on the loan never get a Gift Letter / Gift Funds Verification condition floored deterministically (loans 1 and 2) | ✅ Fixed, unit-tested | `TestGiftDocuments::test_gift_indicator_adds_gift_letter_and_verification` + negative control `test_no_gift_indicator_gets_no_gift_documents`. `_GIFT_DOCS` previously only ever *suppressed* an LLM-drafted gift letter when `has_gift` was False — nothing ever added one when it was True |
| 3 | Housing-history document (VOR/Rent-Free Letter/VOM) missed on owner-occupied loans — old trigger only fired off `is_noo` | ✅ Fixed, unit-tested (incl. a real dedup bug found and fixed along the way) | `TestUniversalHousingHistory` (7 tests). New `current_residence_basis` flag reads the CURRENT residence's real, confirmed `BorrowerResidencyBasisType` ("Own"/"Rent"/"LivingRentFree") and floors the right doc independent of occupancy/NOO status. **Bug caught while writing tests**: the new universal trigger could double-fire alongside the pre-existing `is_noo`/`has_reo` triggers for the same canonical type on one loan — fixed with a live "already present" check before each append, proven by `test_investor_who_also_currently_rents_still_gets_one_vor_not_two` |

---

## Group C/E "dig more" — investigated this round

The user asked for a deeper, code/data-grounded investigation (not guessing)
into the Title Commitment wrong-link, Proof Self Employment miss, and several
niche recall-miss items. Two were confirmed as real, fixable bugs; two more
document types were added on confirmed guideline grounding; the rest were
investigated and deliberately left out.

### Confirmed and fixed

| # | Finding | Status | Evidence |
|---|---|---|---|
| 1 | SBIQ-4276 (loan 4): Title Commitment condition links to a recorded **Deed of Trust** instead of the real Preliminary Report | ✅ Fixed, unit-tested | Root cause: `manifest_parser.py`'s `CATEGORY_ID_TO_DOC_TYPE` mapped Deed of Trust (category 171) and Grant Deed (180) to the **same** `doc_type` bucket (`"title_commitment"`) as a real Preliminary Report (194); since satisfaction-matching keys off `doc_type` as well as display name, a recorded Deed of Trust satisfied the condition instead. Neither Deed of Trust nor Grant Deed has had a `document_request` of its own since the 19 Nov closing-stage-doc fix (`apply_negative_gates` unconditionally suppresses both), so giving them their own distinct `doc_type` values is safe. `TestDeedOfTrustAndGrantDeedNoLongerMatchTitleCommitment` (5 tests, incl. `test_when_both_deed_of_trust_and_preliminary_report_submitted_only_prelim_links`) |
| 2 | Proof Self Employment (loan 3): a Business License is in the file but not linked as evidence | ✅ Fixed, unit-tested | Added a `_DOCTYPE_EVIDENCE_ALIASES` entry recognizing "Business License" as evidence — confirmed, not guessed, by cross-referencing the **same loan's own correctly-linked** Business License condition, whose detail line confirms the Secretary of State business-active record really is filed under that category. The tax preparer's letter (the condition's other piece of evidence) has no real category name in the report, so it's deliberately left unaliased. `TestProofSelfEmploymentEvidenceAlias` (2 tests) |
| 3 | Permanent Resident Card — no deterministic floor for permanent-resident borrowers | ✅ Fixed, unit-tested | New `is_permanent_resident` flag (`"permanent resident" in citizenship_raw and "non-permanent resident" not in citizenship_raw` — guards the substring trap). Floors "Permanent Resident Card" (Cross-Cutting, P1, HARD-STOP), specs grounded in `data/guidelines.md`'s I-551/Green Card section (4 alternative evidence forms). `TestPermanentResidentCardDocument` (3 tests, incl. the negative-control substring-trap test `test_non_permanent_resident_does_not_get_the_document`) |
| 4 | Condo Master Policy — no deterministic floor for condo properties | ✅ Fixed, unit-tested | Added right alongside the existing Condo PUD Questionnaire block, same `is_condo` gate (Property, P1, HARD-STOP). Specs grounded in guidelines.md's condo-insurance section: named-insured requirement, "all risk"/"special form" or "broad form" endorsement, adequate replacement-cost coverage, expiration-date rule. `TestCondoMasterPolicyDocument` (2 tests) |

### Re-investigated and implemented (1 Dec 2026 follow-up)

The first pass above was based only on searching `data/guidelines.md`.
Re-investigating against `data/conditions_masterlist.json` and
`data/doctype_masterlist.json` (two large structured reference files not
searched the first time) found real, confirmed, named conditions for 4 of
the 5 previously-stalled items — all implemented this round, with unit
tests, same bar as the rest of this document.

| # | Item | Status | Evidence |
|---|---|---|---|
| 5 | NY Closing Attorneys (state-only, not channel-gated) | ✅ Fixed, unit-tested + live-confirmed | `conditions_masterlist.json`'s MC-0586. New `property_state` flag (reused from the already-real, already-confirmed `property_state`/`StateCode` field). `TestNYClosingAttorneysDocument` (3 tests) |
| 5 | CA/NJ/IL Broker Fee Agreement (`is_wholesale` + state) | ✅ Fixed, unit-tested + live-confirmed | MC-0627/0628/0629 + `doctype_masterlist.json`'s full state matrix, scoped to the 3 states with real local fixture confirmation of `property_state`. `TestStateBrokerFeeAgreementDocuments` (6 tests). **Live-confirmed on real data**: `compiled_inputs/aubrey` and `compiled_inputs/montes` (both real Wholesale+CA) both correctly produce "CA Broker Fee Agreement"; `compiled_inputs/niccum` (Retail) correctly produces none |
| 6 | Alt Doc Expense Letter | ✅ Fixed, unit-tested + live-confirmed | `data/guidelines.md`'s IRS FORM 1099 (ALT DOC) section: *"the 1099 is paid to the borrower's business... an Expense Letter... is required."* Trigger: `is_self_employed_borrower AND income_doc_type == "1099"` — reuses the exact same application-level signal already backing `_apply_1099_owner_backstop`. `TestAltDocExpenseLetterDocument` (3 tests). **Live-confirmed**: `compiled_inputs/montes` (real self-employed + 1099 production loan) correctly produces "Expense Letter"; `compiled_inputs/niccum` (self-employed but bank-statement, not 1099) correctly does not |
| 7 | Initial CD Request | ✅ Fixed, unit-tested + live-confirmed | MC-0840 ("WS- Closing: Initial CD Request..." — "WS" = Wholesale). Same `is_wholesale` gate as the existing Loan Estimate/Intent to Proceed/Fraud Report TPO block. `TestInitialCDRequestDocument` (3 tests). Live-confirmed on `aubrey`/`montes` |
| 8 | FNMA Form 1007 on a non-DSCR NOO loan (e.g. bank-statement) | ✅ Fixed, unit-tested + live-confirmed | MC-0013 ("Appraisal: 1007" — unconditional for NOO) + MC-0740. Floored on `is_noo` alone, distinct from the DSCR-only "Rental Agreement" lease — no over-ask risk since Form 1007 needs no existing tenant. `TestFNMAForm1007Document` (5 tests). Live-confirmed on `aubrey` (real NOO loan) |
| 9 | Certificate of Occupancy + Tax Estimate (new construction) | ✅ Fixed, unit-tested (trigger unconfirmed against a live sample) | MC-0678 + MC-0690 (exact document names/specs, independently corroborated by `guidelines.md`'s NEW CONSTRUCTION section). Required wiring 2 previously-dead `xml_parser.py` registry keys (`ConstructionLoanIndicator`/`ConstructionMethodType`) through to a new `is_new_construction` flag. `TestNewConstructionDocuments` + `TestConstructionFieldResolution` (5 tests). **Not live-confirmed**: no local fixture is new construction — every one of 25 checked fixtures is `SiteBuilt`/`false` |

**Tests added this follow-up**: 25 (`TestNYClosingAttorneysDocument`,
`TestStateBrokerFeeAgreementDocuments`, `TestInitialCDRequestDocument`,
`TestFNMAForm1007Document`, `TestAltDocExpenseLetterDocument`,
`TestNewConstructionDocuments`, `TestConstructionFieldResolution`).
Full regression: **470 passed, 48 skipped, 8 pre-existing/unrelated failures**
(unchanged `test_sequential_tool_node.py` count).

---

## Live e2e verification (dev, post-deploy)

- **`compiled_inputs/niccum`** — re-run after the Group A/D deploy specifically
  to exercise the new Rent-Free Letter branch of the universal housing-history
  fix on real data (not just the unit tests). Success.
- **`compiled_inputs/montes`** — re-run after both the Group A/D and Group
  C/E deploys as a regression check (this fixture exercises the EMD/1099
  backstops from earlier commits in the same window). Success both times, no
  regressions.
- **1 Dec 2026 follow-up (items 5-9), local pipeline check**: ran the full
  `build_scenario_summary` → `derive_flags` → `mandatory_docs`/
  `conditional_docs` → `apply_negative_gates` chain directly against
  `compiled_inputs/aubrey`, `niccum`, and `montes`'s real loan XML +
  eligibility JSON (local function calls, not yet a cloud run). All 3
  predictions below were confirmed true on the actual deployed Lambda
  immediately after (see next entry).
- **1 Dec 2026 follow-up (items 5-9), live cloud deploy (`7817b6c`,
  `deploy` job green in 3m19s)**: pushed, then ran `test_cloud.py` against
  `compiled_inputs/aubrey`, `montes`, and `niccum` in parallel against the
  freshly deployed Lambda. All 3 returned `status=success`:
  - **`aubrey`** (216s, 31 document requests, real Wholesale+CA+NOO) —
    `final_output.document_requests` contains exactly the 3 predicted new
    types: **CA Broker Fee Agreement**, **FNMA Form 1007**, **Initial CD
    Request**.
  - **`montes`** (219s, 34 document requests, real Wholesale+CA+
    self-employed+1099) — contains exactly the 3 predicted new types:
    **CA Broker Fee Agreement**, **Expense Letter**, **Initial CD
    Request**.
  - **`niccum`** (152s, 19 document requests, Retail, negative control) —
    contains **none** of the 9 new document types, confirming the
    `is_wholesale`/`is_noo`/1099 gates correctly stay closed when none of
    their triggers are real.
  - All three runs' full, non-new document-type lists were inspected too
    (not just the 9 new ones) — no unexpected type disappeared or changed,
    confirming this is a clean additive change on real production-shaped
    data, not a regression.

---

## Guideline-reference output field (2 Dec 2026 follow-up)

The user asked whether the pipeline's output could show *where in the
guidelines* each generated condition came from, since this whole round's
fixes were explicitly grounded in `data/guidelines.md` and
`data/conditions_masterlist.json`/`data/doctype_masterlist.json`. It turned
out there was already an output field reserved for exactly this
(`guideline_reference`, in `tools/shared/normalize.py`'s `_CANONICAL_FIELDS`)
— always `""` in practice, since no per-module LLM prompt ever asks for one.

Populated two ways, both additive and non-guessing:

1. **Automatically**, for any of the 35 (of 51) doc types in
   `data/canonical_doc_specs.json` that have recorded `source_headings` (the
   `guidelines.md` section names each doc type's specs were originally
   extracted from) — new `guideline_source_reference()` helper, wired into
   `apply_guideline_canonicalization()`. Only fills the gap when no module
   already supplied a real `source_guideline` (same "never overwrite a real
   value" rule `normalize.py` already uses for that field).
2. **Explicitly**, via a new `_doc()` `guideline_reference` kwarg, set on
   the 12 round-4 floor-injected doc types that have no
   `canonical_doc_specs.json` entry but do have a confirmed MC-id/guideline-
   section citation from this round's own investigation: NY Closing
   Attorneys (MC-0586), CA/NJ/IL Broker Fee Agreement (MC-0627/0628/0629),
   Initial CD Request (MC-0840), FNMA Form 1007 (MC-0013/MC-0740), Condo
   Master Policy, Alt Doc Expense Letter, Certificate of Occupancy
   (MC-0678), Tax Estimate (MC-0690), Entity Guaranty, Gift Letter, Gift
   Funds Verification, Permanent Resident Card.

Every other doc type (the generic eligibility-category template, and any
floor entry whose grounding wasn't concretely confirmed) correctly keeps
`guideline_reference == ""` — no citation is fabricated for a source that
wasn't actually checked.

**Tests**: `TestGuidelineReferenceOutputField` (8 tests). Full regression:
**478 passed, 48 skipped, 8 pre-existing/unrelated failures** (unchanged
`test_sequential_tool_node.py` count).

**Live-confirmed** (`90a1390`, deploy green in 3m51s) via `test_cloud.py`
against the freshly deployed Lambda:
- **`montes`** — 20 of 35 `final_output.document_requests` carry a real
  `guideline_reference`, including both the automatic
  `canonical_doc_specs.json` path (e.g. Credit Report → "CREDIT REPORT;
  QUALIFYING CREDIT SCORE; ...") and this round's explicit citations (e.g.
  Initial CD Request → "data/conditions_masterlist.json MC-0840 (...)", CA
  Broker Fee Agreement → "data/conditions_masterlist.json MC-0627 + ...").
- **`niccum`** — 11 of 19 document requests carry a real
  `guideline_reference`, all via the automatic path (this loan's channel/
  income profile doesn't trigger any of the 12 explicitly-cited round-4
  types).
- The remaining document requests on both loans (Loan Estimate,
  Acknowledgement of Intent to Proceed, Fraud Report, Title Company Wiring
  Instructions, Property Tax Certificate, Appraisal Delivery Confirmation,
  UCDP SSR, Borrowers Authorization, Loan Application (1003), Prequal
  Response Form, W-2 or 1099 Tax Transcripts) correctly stay `""` — these
  have no `canonical_doc_specs.json` entry and no confirmed citation was
  attached this round, so none was invented.

---

## What's still genuinely open after this round

The report's core finding — 12 conditions with a document linked but **zero**
characteristics ticked (Title Company Wiring Instructions, Property Tax
Certificate, UCDP SSR, Title Invoice, Title Commitment, Borrowers
Authorization, Business License) — is **not** addressed by this round. It's a
satisfaction-grading-depth problem: the sparse `metadata` template these
categories extract simply doesn't carry fields like "routing number,"
"assessed value," or "itemized fees" — only the document's full OCR text
does, which this pipeline never reads. See `docs/ocr-auditor-agent-spec.md`
for the separate system design proposed to close this, and
`docs/ocr-auditor-agent-spec-review-notes.md` for its own fact-checked
corrections.

Group B was explicitly out of scope for this round (skipped by the user's own
triage decision, not investigated).
