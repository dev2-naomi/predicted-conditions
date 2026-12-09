# Round-6 UAT re-run (7 Dec 2026) — all carded items (SBIQ-4275, 4276, 4277, 3967)

Source report: *"Predicted Conditions engine, round 6: the same four loans
re-run after the 3 Dec fixes (UAT, 7 Dec 2026)"* (`PC-Accuracy-Round-6-
2026-12-07.pdf`). Same 4 production loans as rounds 4/5 (90000108527-530),
re-run 7 Dec with nothing else changed (same documents, same Task Tile
categories, same underwriter conditions) — confirms the 3 Dec fixes held
(over-asks and duplicates now at 0, in-file-not-linked down from 7 to 1,
recall holds at 85%), and surfaces the items addressed below.

**Scope, per explicit user direction:** all carded items together — SBIQ-
4275, SBIQ-4276, SBIQ-4277, SBIQ-3967 — in priority order. The 16 recall
misses (Locked LE, Evidence of Primary Residence, Gift, new-construction
documents, etc.) were explicitly excluded — they're "not carded yet" per
the report itself and are a separate body of work.

**Method:** same as round 5 — `compiled_inputs/round5_loan{1-4}/` (the
real, previously-fetched loan snapshots; gitignored, real PII, not
committed) re-run end-to-end through the fixed pipeline
(`PRIMARY_PROVIDER=openrouter OPENROUTER_MODEL=openai/gpt-5.6-luna`) and
diffed against both the round-6 report's findings and the prior local
baseline.

## Metrics (unchanged by this round's fixes — these are what round 6 itself measured, 2 Dec → 7 Dec)

| Metric | Target | 2 Dec (round 5) | 7 Dec (round 6) |
|---|---|---|---|
| Over-asks | 0 | 4 of 141 (3%) | **0 of 137 (0%)** ✅ |
| Asks for documents already in file | 0 | 7 of 141 (5%) | 1 of 137 (1%) |
| Fully met (every characteristic ticked) | ≥50% | 18 of 141 (13%) | 19 of 137 (14%) |
| Recall (predict underwriter's standard conditions) | ≥80% | 92 of 108 (85%) | 92 of 108 (85%) |

This round's fix work targets the remaining "already in file" miss and the
two wrong-links/missing-condition findings carded as SBIQ-4275/4276/3967,
plus confirms SBIQ-4277's root cause. None of these fixes touch recall or
the over-ask metric (both already at target).

## Items, one by one

| # | Card | Item | Loan | Status |
|---|---|---|---|---|
| 1 | SBIQ-4275 | Current Lease Agreement — in file, not linked | 4 | ✅ Fixed |
| 2 | SBIQ-4276 | Property Tax Certificate — wrong link (AZ property) | 3 | ✅ Fixed |
| 3 | SBIQ-4276 | Ownership Interest Certification — wrong link (CPA/tax-preparer lookup) | 3 | ⛔ Investigated, blocked — no alternate category exists in this loan's manifest for the real document |
| 4 | SBIQ-4276 | EMD wrong link | 1 | ⛔ Investigated, blocked — no dollar amount anywhere in structured input |
| 5 | SBIQ-4276 / SBIQ-4277 | EMD false pass | 2 | ⛔ Investigated, blocked — same data gap |
| 6 | SBIQ-4277 | 16 conditions link the right document, tick 0 characteristics | all 4 | ⛔ Confirmed architecturally blocked (OCR Auditor Agent gap, not fixable in this repo) |
| 7 | SBIQ-3967 | "Title Fee Sheet or Smart Fee" not asked | 1, 3, 4 | ✅ Fixed |
| 8 | SBIQ-3967 | "List of all members along with ownership percentage" — no condition of its own | 4 | ⛔ Investigated: already correctly folded into Operating/Partnership Agreement by design |

**3 of 8 fixed, 1 confirmed-already-working-as-designed, 4 correctly flagged
as blocked** (no code fix possible in this repo without fabricating data
that genuinely isn't present, or guessing at a document category that
genuinely doesn't exist in the manifest) rather than guessed at.

## #1 — SBIQ-4275: Loan 4 Current Lease Agreement (the deep one)

The report's "in file, not linked" finding: loan 4's signed lease is in the
file under Task Tile category "Rental Agreement," but the condition kept
asking for it anyway. This took real digging because the obvious fix
(subject-property address scoping) turned out to be only half the story —
two independent, compounding bugs were silently defeating the same code
path:

1. **`tools/shared/xml_parser.py`'s flat loan-JSON parser never mapped
   "PropertyAddress" at all.** All 4 UAT loans' `loan_file_xml` use a flat
   JSON shape (not real MISMO XML), and that shape genuinely does carry a
   real, correct `"PropertyAddress"` key (confirmed on all 4 loans, e.g.
   loan 4's `"1321 ASTER DR"`) — but `_flat_loan_json_to_profile()` had it
   hardcoded to `None` regardless, with a docstring explicitly (and, it
   turns out, incorrectly) listing "property address" among the fields
   "with no equivalent in this flat shape." Fixed by adding
   `"PropertyAddress": "property_address"` to `_FLAT_JSON_FIELD_MAP` and
   reading `data.get("PropertyAddress")` instead of the hardcoded `None`.

2. **The resulting `None` then became the literal string `"unknown"`,
   which `_filter_to_subject_property` treated as a real, comparable
   address.** `scenario_tools.py`'s `build_scenario_summary` uses
   `"unknown"` project-wide as its sentinel for "field not resolved" (it's
   the default fallback for dozens of fields, not specific to property
   address). But `merger_tools.py`'s property-scoping filter
   (`_filter_to_subject_property`/`_is_subject_property_doc`) only ever
   special-cased a genuinely *empty* subject address as "not known, don't
   filter" — it had no awareness of this sentinel, so `"unknown"` got
   compared token-for-token against the real lease document's real address
   and, obviously, never matched — silently excluding the one document that
   was actually correct. Fixed by normalizing `"unknown"` (case-insensitive)
   to `""` at the top of `_filter_to_subject_property`, which routes it
   through the exact same "address not known → never filter" path that
   already existed for a merely-missing address.

Both bugs had to be fixed together: fixing only #1 without #2 would still
have left `"unknown"`-valued loans vulnerable the next time any
property-scoped doc type has more than one same-category candidate; fixing
only #2 without #1 would have left every flat-JSON loan's subject address
permanently unresolvable in the first place.

This also explains why the problem wasn't caught by the two earlier,
narrower fixes made during this same investigation (both still correct and
still needed, just not sufficient alone):
- `_address_key()`'s old "join every dict value in insertion order" bug,
  which for a `{city, state, zipCode, address1, ...}`-shaped address
  dropped the real street line whenever other keys preceded it — fixed by
  preferring an explicit street-line key (`address1`, `street`, etc.)
  first.
- `_address_key()`'s lack of ordinal-suffix normalization ("44th" vs
  "44"), caught as a self-inflicted regression on loan 2's Property Tax
  Certificate while adding that doc type to the scoped-types set (see #2
  below) — fixed by stripping `st`/`nd`/`rd`/`th` suffixes before
  tokenizing.

Verified end-to-end, live, against the real pipeline (not just the
isolated filtering function): loan 4's `document_requests` now shows
`"Current Lease Agreement"` with `document_ids: ["fe279e6b-..."]` (the real
Rental Agreement document), `status: "satisfied_but_review_required"` —
confirmed this is the actual signed lease, not a coincidental other match.

## #2 — SBIQ-4276: Loan 3 Property Tax Certificate wrong link (Arizona property)

The report found Property Tax Certificate linking both the correct
in-state tax search ("Tax Cert") *and* an out-of-state Arizona tax bill for
a different property the borrower owns. Fixed by adding `"property tax
certificate"` to `_PROPERTY_SCOPED_TYPES` — the same subject-property
address-scoping mechanism already used for Hazard Insurance / Flood Hazard
Determination / Rental Agreement, riding on the same `_address_key`/
`"unknown"`-sentinel fixes above. Verified live: loan 3's Property Tax
Certificate now links only `"Tax Cert"` (`1630c16b-...`), confirmed by ID
lookup against the manifest to be the correct document; the Arizona
document is no longer linked.

## #7 — SBIQ-3967: "Title Fee Sheet or Smart Fee" not asked (loans 1, 3, 4)

The real Task Tile category name for this document across 3 of the 4
loans' manifests is the single word `"SmartFees"` (no space) — never
matched by the existing `"smart fee"` substring token. This mechanism has
**two independent halves** that both needed the fix, confirmed the hard
way (fixing only the first looked right in isolation but the live re-run
still showed the condition unlinked):

- `tools/doc_rules.py`'s `_TITLE_INVOICE_EVIDENCE_TOKENS` (substring match
  — controls whether the condition is suppressed as already-satisfied):
  added `"smartfees"`.
- `tools/merger_tools.py`'s `_DOCTYPE_ALIASES["title invoice"]` (exact
  membership match — controls whether a submitted document actually links
  as the satisfying `document_id`): added `"smartfees"`.

Verified live on all three affected loans: Title Invoice now shows
`document_ids` populated (e.g. loan 1: `['17816343-...']`, loan 4:
`['aabe1a73-...']`) with `status: "satisfied_but_review_required"`.

## Investigated and correctly flagged as blocked (not guessed)

- **Loan 3 Ownership Interest Certification wrong link.** The report says
  the correct documents (a CPA/tax-preparer letter confirming 100%
  ownership, and the LLC's Statement of Information) are in the file.
  Direct inspection of loan 3's real manifest found no Task Tile category
  resembling either of those — the only self-employment/CPA-adjacent
  category present is `"CPA letter for Self Employment"`, which is what's
  already linked (incorrectly, per the report) and was already tried/
  confirmed in the round-5 fix pass. There is no alternate real category
  name to redirect this alias to without guessing one that doesn't exist
  in this loan's data.
- **Loan 1 EMD wrong link / Loan 2 EMD false pass.** Confirmed via direct
  inspection that no earnest-money dollar amount exists anywhere in either
  loan's structured inputs: `loan_file_xml` is the flat-JSON shape (not
  real MISMO XML) with no `PURCHASE_CREDIT`/earnest-money field; the
  submitted "EMD Docs"/"EMD Check" manifest categories' own metadata
  templates carry no amount field either; `eligibility.json` only has
  boolean presence flags. The existing deterministic earnest-money
  cross-check (added round 4, built for real MISMO XML) is simply
  inapplicable to this flat-JSON input shape — a data-availability gap,
  not a logic bug fixable here.
- **SBIQ-4277 (16 conditions, 0 characteristics ticked).** Confirmed as
  the already-documented OCR Auditor Agent architectural limitation (see
  `docs/ocr-auditor-agent-spec.md`): Task Tile's `manifest.json`
  `documents[].metadata` is a sparse, fixed-size extraction template per
  category, so facts like "routing number," "itemized fees," or
  "signed/dated" simply aren't present in the structured data this
  pipeline consumes. Only raw OCR text access (a separate, unbuilt system)
  could resolve this — not a code bug fixable in `predicted-conditions`.
- **Loan 4 LLC member list.** Confirmed via direct inspection of loan 4's
  output that this is already correctly handled: the "Operating Or
  Partnership Agreement" condition's `category_ids` already include both
  `'2159'` (Operating Agreement) and `'5002'` (member list), and
  `reasons_needed` explicitly includes the "list of all members"
  submission-requirements text. This is an earlier, deliberate product
  decision to fold the member list into the Operating Agreement rather
  than show it as a separate condition — working as designed; the UAT
  report's framing likely reflects a review-methodology gap (not
  recognizing a merged condition as covering a separately-worded checklist
  item), not an engine bug.

## What changed in code

**`tools/shared/xml_parser.py`:**
- `_FLAT_JSON_FIELD_MAP` gained `"PropertyAddress": "property_address"`.
- `_flat_loan_json_to_profile()`'s metadata dict now reads
  `data.get("PropertyAddress")` instead of a hardcoded `None`; its
  docstring corrected to no longer claim property address has "no
  equivalent in this flat shape."

**`tools/merger_tools.py`:**
- `_filter_to_subject_property()`: normalizes a subject address of
  `"unknown"` (case-insensitive) to `""` before comparison, so it hits the
  existing "address not known → don't filter" path instead of being
  compared as a real address.
- `_PROPERTY_SCOPED_TYPES` gained `"property tax certificate"`.
- `_ADDRESS_DICT_STREET_KEYS` + rewritten `_address_key()`: prefers an
  explicit street-line dict key (`address1`, `street`, `fullAddress`,
  etc.) over the old "join every dict value in insertion order" fallback;
  also strips ordinal suffixes (`st`/`nd`/`rd`/`th`) from numeric tokens
  before truncating to 3 tokens.
- `_DOCTYPE_ALIASES["title invoice"]` gained `"smartfees"`.

**`tools/doc_rules.py`:**
- `_TITLE_INVOICE_EVIDENCE_TOKENS` gained `"smartfees"`.

**`tests/test_pc_accuracy_round6_fixes.py`** (new): 14 unit tests covering
the flat-JSON `PropertyAddress` mapping, the `"unknown"`-sentinel
normalization, the `_address_key` dict-flattening/ordinal fixes, the
Property Tax Certificate scoping, and the SmartFees alias — both in
isolation and (for the sentinel fix) confirming it doesn't disable real
filtering when the subject address genuinely is known and genuinely
doesn't match.

## Verification

- Full test suite: **513 passed, 49 skipped, 12 failed** (same 12
  pre-existing, unrelated failures as before this round's changes — 4×
  `test_critical_failure_gate.py` DE-loan XML-only gate tests + 8×
  `test_sequential_tool_node.py`, both caused by an unrelated langgraph
  version mismatch, confirmed identical with and without this round's
  changes). 14 new tests, 0 regressions.
- Live end-to-end re-run of all 4 real UAT loans
  (`compiled_inputs/round5_loan{1-4}/`) with every fix combined:
  - Loan 1: Title Invoice linked; Hazard Insurance/Flood Hazard
    Determination unaffected (still correctly linked).
  - Loan 2: Title Invoice linked (2 docs); Property Tax Certificate still
    correctly linked (confirms the ordinal-suffix fix didn't regress);
    Hazard Insurance/Flood Hazard Determination unaffected.
  - Loan 3: Title Invoice linked; Property Tax Certificate now linked only
    to the correct "Tax Cert" document (confirmed by ID, not the Arizona
    one); Hazard Insurance/Flood Hazard Determination unaffected.
  - Loan 4: Title Invoice linked; **Current Lease Agreement now linked**
    to the real Rental Agreement document; Hazard Insurance/Flood Hazard
    Determination unaffected.

## Caveats

- One local run per loan on a non-deterministic LLM — same caveat as every
  prior round's write-up.
- `compiled_inputs/round5_loan{1-4}/` and the `round5_loan{1-4}_*.json`
  output/state files contain real borrower PII and are intentionally
  **not** committed (`compiled_inputs/` is gitignored; loose JSON files
  were left untracked).
- The `"unknown"`-sentinel fix in `_filter_to_subject_property` is a
  defense-in-depth safety net as well as the direct fix for this round's
  bug: `scenario_tools.py` uses `"unknown"` as its universal fallback for
  dozens of unrelated fields, so any future property-scoped doc type could
  have hit the same failure mode via a different upstream data gap. This
  fix makes the filter robust to that sentinel regardless of which
  upstream field eventually stops resolving it.
