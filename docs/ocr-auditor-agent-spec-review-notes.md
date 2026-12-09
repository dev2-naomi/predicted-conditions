# Review notes: `ocr-auditor-agent-spec.md` round-4 pass

What changed in `docs/ocr-auditor-agent-spec.md` during review of the
round-4-evidence update, why, and how each change was verified against the
actual `predicted-conditions` repo state (both `main` and the
`fix/pc-accuracy-round4-uat` branch). Kept as a separate file so the spec
itself stays a clean, forward-looking design doc rather than a running
diff log.

---

## 1. `NON_ENTITY_META_KEYS` undercounted (minor)

**Was:** "it strips `vision_check`, `exceptions`, `confidence`, and
`total_pages` before anything reaches the satisfaction-checking LLM."

**Fixed to:** strips 8 keys — `category`, `confidence`, `exceptions`,
`group_index`, `group_name`, `object_name`, `total_pages`, `vision_check`.

**Why:** `tools/shared/manifest_parser.py`'s actual `NON_ENTITY_META_KEYS`
frozenset has 8 entries, not 4. The original 4-key list happened to still
match the one example JSON shown in the doc (because `category` /
`group_index` / `group_name` / `object_name` weren't present in that
particular sample's displayed snippet either), but it understated what the
pipeline actually strips.

## 2. Bucket claim was flat wrong (significant — affects the design itself)

**Was:** "bucket observed as `tasktile-staging` in every sample checked,"
stated as fact in the OCR retrieval mechanism section and baked into the
architecture diagram and the "biggest open dependency" framing.

**Fixed to:** of the 17 locally cached `compiled_inputs/*/manifest.json`
samples that carry `artifacts`, 12 use `tasktile-staging` and 5 (`montes`,
`niccum`, `nyarko`, `nyarko_reeval`, `weingarten`) use `tasktile-dev`.

**Why it matters:** this isn't cosmetic — a design that hardcodes one
bucket name would break on ~30% of the very samples the spec cites as
evidence. The retrieval code now needs to read `source.bucket` per
artifact, and the "cross-account IAM role" open question needs to cover
both buckets, not one.

**Verified by:** reading `source.bucket` out of every artifact in all 17
samples directly, not just trusting the doc's claim.

## 3. Artifacts-presence sample set was incomplete (significant — changes a stated conclusion)

**Was:** 17 has / 12 missing `artifacts`, described as "roughly 40% of real
cases."

**Fixed to:** 17 has / **18** missing, "roughly half" (~51%).

**Why:** 6 more `compiled_inputs/*` directories (`ask_thread_7bfcc48c`,
`ask_thread_afb04b7c`, `ask_thread_e7fe38d8`, `kashana`,
`kelly_goldberg_verify`, `kelly_goldberg_verify2`) have the exact same
real, `documents`-only Tasktile manifest shape as the 12 already counted in
the "missing" column, and also have zero `artifacts` — they just weren't
included. (`minimal_test` is correctly excluded either way — it's a
synthetic fixture with an unrelated schema, no `documents` key at all.)
The claim "checking every locally cached sample" wasn't accurate until this
was fixed; the corrected number also makes the open risk worse, not better.

## 4. `docs/pc-accuracy-uat-status.md` citation pointed at a file that didn't back it up (significant)

**Was:** "see the `predicted-conditions` repo's
`docs/pc-accuracy-uat-status.md` ... for the full detail" on round-4
findings.

**Problem:** that file (a) didn't exist on `main` at all — it only existed
on the unmerged `fix/pc-accuracy-round4-uat` branch — and (b) even on that
branch, its content stopped at a "24 Nov 2026 addendum"; it had never been
updated with the actual round-4 (30 Nov) findings the spec was citing it
for.

**Fixed by (not a text edit to the spec):** added a new "30 Nov 2026
addendum — Round-4 UAT" section to `docs/pc-accuracy-uat-status.md` itself
(on the branch, now on `dev`), summarizing the 6 round-4 commits
(`8e9dea1`..`e2dca82`): 3 category-mapping gaps, 7 duplicate-name aliases,
the Rental Agreement over-ask fix, 3 new TPO-disclosure conditions, the EMD
Check amount cross-check, the Form 1099-NEC ownership backstop, 2 confirmed
linking bugs, and 2 new guideline-grounded doc types. The citation in
`ocr-auditor-agent-spec.md` is unchanged text — it's now simply true.

## 5. Two table rows cited code that only existed on an unmerged branch (significant)

**Problem:** the "Second confirmed case" table's "Characteristics this
pipeline currently asks for (`tools/doc_rules.py`)" column cited exact
characteristic text for "Title Company Wiring Instructions" and "Property
Tax Certificate" — verified verbatim-correct, but **only** against
`tools/doc_rules.py` on the `fix/pc-accuracy-round4-uat` branch. Neither
document type existed anywhere in `main`'s `tools/doc_rules.py`. (The other
5 rows — UCDP SSR, Title Invoice, Title Commitment, Borrowers
Authorization, Business License — were already on `main`, pre-dating
round-4.)

**Fixed by (not a text edit to the spec):** opened
[PR #1](https://github.com/dev2-naomi/predicted-conditions/pull/1)
promoting `dev` → `main` with the 6 round-4 commits, so once merged,
`main`'s `tools/doc_rules.py` will have both document types and the
citation holds for all 7 rows without needing branch caveats in the spec
text itself.

## 6. Minor diagram inconsistency

The mermaid architecture diagram hardcoded `S3[("S3 bucket
tasktile-staging")]` — updated to `S3[("S3 (tasktile-staging or
tasktile-dev)")]` to match fix #2.

---

## What was *not* changed

Everything else checked out on verification and needed no fix:

- TOC anchors all resolve to real headings.
- No remaining relative cross-repo markdown links — the "swap links for
  text references" pass was done correctly (only same-doc `#anchor` links
  remain in the TOC).
- The Sahay case numbers (22 unsatisfied / 2 satisfied specs, `total_pages:
  40`, `vision_check: "passed"`, every `exceptions` flag `false`) match
  `compiled_inputs/sahay/manifest.json` and `final_output.json` exactly.
- The `montes_10x` claim ("32 documents, 32 `type: "ocr"` artifacts, a
  clean 1:1 mapping by `document_id`") is exactly correct.
- `tools/shared/manifest_parser.py`, `data/canonical_doc_specs.json`,
  `infra/stacks/predicted_conditions_stack.py`, and the two
  `compiled_inputs/*` paths cited in the Input data contract section all
  exist on `main` as described.

## Follow-up actions taken alongside the text fixes

1. Committed both doc changes (`ocr-auditor-agent-spec.md` +
   `pc-accuracy-uat-status.md` addendum) on `fix/pc-accuracy-round4-uat`
   (commit `0d90aa8`).
2. Pushed to `origin/dev` (fast-forward; `docs/**` isn't in the deploy
   workflow's path filter, so this did not trigger a redeploy).
3. Opened [PR #1](https://github.com/dev2-naomi/predicted-conditions/pull/1)
   (`dev` → `main`) for review rather than pushing to `main` directly.
4. Ran a live end-to-end smoke test (`test_cloud.py compiled_inputs/montes`)
   against the deployed `PredictedConditionsStack-Dev` Lambda — status
   `success` in 203s, 31 document requests, with the round-4 fixes visibly
   working (new doc types present; EMD Check and Form 1099-NEC showing the
   expected backstop behavior rather than a blind pass).
