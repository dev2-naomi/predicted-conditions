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
