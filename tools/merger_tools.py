"""
merger_tools.py — Tools for STEP_08: Merger, De-Duper, Ranker (v2 Document-Centric).

Four tools:
  1. merge_document_requests      — collect & merge doc requests from modules 01-07
  2. rank_document_requests       — sort by severity/priority/category and assign status
  3. cross_check_satisfaction     — compare specs against submitted doc contents
  4. generate_final_output        — assemble the final output JSON with stats
"""

from __future__ import annotations

import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.prebuilt import InjectedState
from langgraph.types import Command
from typing_extensions import Annotated

from tools.shared.normalize import (
    apply_output_display_name,
    normalize_all,
    normalize_document_structure,
)
# Reused by _apply_bank_statement_coverage_backstop below — the SAME
# best-effort account-number extraction _annotate_bank_statement_coverage
# itself uses, so "same account" means exactly what that function already
# grouped entries by, not a second, possibly-divergent definition.
from tools.shared.manifest_parser import _bank_statement_account_number


# ---------------------------------------------------------------------------
# Document-type alias map
# ---------------------------------------------------------------------------
# Three maps control how the engine matches requested documents against the
# manifest:
#
# _DOCTYPE_BLANKET_ALIASES — functionally equivalent documents.  When a
#   blanket alias matches, ALL specs are marked satisfied (the submitted doc
#   is a different document that fully covers the requirement).
#
# _DOCTYPE_ALIASES — naming variants of the SAME document (e.g. "VOE" is
#   just a shorthand for "Verification of Employment" — there's only ever
#   one real document). When a name variant matches, the normal
#   extracted-fields check still runs so only specs actually confirmed by
#   extracted data are satisfied. IMPORTANT: this map is ALSO reversed into
#   _ALIAS_TO_CANONICAL (below) and used to compute merge keys for document
#   REQUESTS themselves (_canonical_doc_type/_merge_key) — so an entry here
#   doesn't just help evidence-matching, it also collapses any two document
#   requests sharing a variant into ONE. Only put names here that really are
#   the same document under a different label.
#
# _DOCTYPE_EVIDENCE_ALIASES — evidence-only cross-references: "a submitted
#   document classified as X also counts as evidence for canonical type Y",
#   WITHOUT collapsing the two into one document request. Use this (not
#   _DOCTYPE_ALIASES) whenever Y is a genuinely distinct, separately-
#   tracked document type from X (e.g. the generic eligibility-engine
#   "Asset" catch-all recognizing a Bank Statement or Investment Account
#   Statement as valid evidence, without merging those three into a single
#   request — see the "asset" entry below for the bug this fixes).

# Round-7 UAT (10 Dec 2026, live-reproduced on dev+prod, loans 2/3/4): this
# dict used to map "borrower certification as to business purpose" ->
# {"borrowers authorization"}, inherited unchanged from the very first
# alias map added 5 Jun 2026 (commit 3dded6a, before the blanket/variant/
# evidence-only maps were even split into three). A generic FCRA-style
# "Borrowers Authorization" (signed authorization for the lender to verify
# credit/employment/income/asset info — see its own canonical_doc_specs.json
# entry) has ZERO content overlap with the DSCR-specific "Borrower
# Certification as to Business Purpose" (a signed cash-out/business-purpose
# certification — see data/guidelines.md's "WRITTEN EXPLANATIONS FOR
# DEROGATORY CREDIT"/cash-out-refinance section). Treating it as a BLANKET
# match satisfied every spec on the condition with zero real evidence,
# confirmed live on round5_loan2/3/4. The legitimate, narrower alias for
# this canonical type ("borrower certifications and disclosure" — a real
# name variant of the SAME document, added 30 Sep 2026, commit 67fbbc8)
# already lives in _DOCTYPE_ALIASES below and is unaffected by this
# removal. No replacement blanket alias is warranted: "Borrowers
# Authorization" simply isn't equivalent evidence for this condition.
_DOCTYPE_BLANKET_ALIASES: dict[str, set[str]] = {}

_DOCTYPE_EVIDENCE_ALIASES: dict[str, set[str]] = {
    # Generic eligibility-engine-flagged "Asset" document_type (distinct
    # from the mandatory-floor "Bank Statement" and standalone "Investment
    # Account Statement" docs) -- same real-world evidence (account
    # statement showing balance/ownership), just a broader catch-all
    # category name. These names are OTHER REAL canonical document types
    # in their own right, so they live here (evidence-only) rather than in
    # _DOCTYPE_ALIASES: putting them there previously caused "Bank
    # Statement" (and "Investment Account Statement") document REQUESTS to
    # silently collapse into "Asset" via _ALIAS_TO_CANONICAL's merge-key
    # reuse of that same map -- confirmed via real payload (Kelly/Goldberg
    # thread 328a7ced...): a borrower's "Bank Statement" floor doc
    # vanished entirely (merged into "Asset", losing its own 6 specs) the
    # moment this fix originally went into _DOCTYPE_ALIASES instead of
    # here. This dict is consumed ONLY by _get_aliases() for satisfaction-
    # matching, never by _ALIAS_TO_CANONICAL, so Asset/Bank
    # Statement/Investment Account Statement now cross-recognize each
    # other's evidence while remaining three separate, independently
    # tracked document requests.
    "asset": {
        "bank statement", "bank_statement",
        "investment account statement", "brokerage statement",
    },
    # Round-4 UAT (30 Nov 2026, loan 3): "Proof Self Employment" (an
    # LLM-originated condition name, not yet in any canonical dict) was
    # "in the file, not linked" -- the report names its evidence as "a tax
    # preparer's letter confirms self-employment since 2023, and a
    # Secretary of State record shows the business active." The Secretary
    # of State record's real Task Tile category is confirmed (not
    # guessed) from the SAME loan's own correctly-linked "Business
    # License" condition, whose detail line says the engine "linked the
    # Secretary of State registration of the borrower's business, showing
    # it active" -- i.e. that record's real category IS "Business
    # License". The tax preparer's letter's own real category is not named
    # in the report (unlike this one), so it is deliberately left
    # unaliased here rather than guessed.
    "proof self employment": {
        "business license",
    },
}

_DOCTYPE_ALIASES: dict[str, set[str]] = {
    "loan application (1003)": {
        "urla 1003", "urla", "1003", "loan application", "loan_application",
        "uniform residential loan application",
        "initial loan application (1003)", "initial loan application",
        "final loan application (1003)", "final loan application",
    },
    "bank statement": {
        # "Bank Statement" (schema.txt id 502) is the eligibility engine's
        # own official document name — confirmed directly against
        # schema.txt, not inferred. "Personal Bank Statements" and
        # "Business Bank Statements" are just Neo4j display-name variants
        # that both normalize to this one schema name, so this is the
        # canonical key (renamed from "personal bank statements").
        "personal bank statements", "business bank statements",
        # Eligibility-engine's own DOCUMENT_NAME_TO_SCHEMA normalizes this
        # to "Bank Statement" (schema id 502) — the base/mandatory-for-all-
        # loans reserves document, distinct from the Asset-Utilization-
        # specific "Asset Statements (3 Mo)" (schema id 2208, -> "asset").
        # Confirmed against eligibility-engine repo source, not just the
        # payload output.
        "most recent asset statement for proof reserves",
        # Round-4 UAT (30 Nov 2026, 4 of 4 loans): "Asset Statement
        # Reserves" is a separate eligibility-sourced condition name for
        # the exact same evidence as "Bank Statement" -- bank statements
        # in the file were linking only to the "Bank Statement" condition,
        # leaving "Asset Statement Reserves" open even though it's the
        # identical requirement under a different display name. Folding
        # it into this same canonical bucket both lets a submitted bank
        # statement satisfy it AND lets the existing duplicate-canonical-
        # type collapse (ticket 4274 AC7) merge the two into one request.
        "asset statement reserves", "asset statement for reserves",
        "proof of reserves",
        # Manifest category_id 827 ("Other Asset") -- brokerage/investment/
        # trust account statements that carry the same evidence shape as a
        # bank statement (institution, owner, account number, balance) but
        # get a distinct category_name from the indexer. Confirmed via real
        # payload (Kelly/Goldberg thread 328a7ced...): two "Other Asset"
        # documents (Morgan Stanley, Bank of America trust accounts) were
        # present in the file but never matched Bank Statement/Asset
        # requests because "other asset" wasn't in this alias set.
        "other asset",
        # Round-4 UAT: "Bank Statements 12" (loan 3) duplicated the linked
        # "Bank Statement" condition -- same 19-statement bundle, a second
        # LLM-phrased name with no alias entry to collapse it.
        "bank statements 12",
    },
    # Generic eligibility-engine-flagged "Asset" document_type (distinct
    # from the mandatory-floor "Bank Statement" doc above) -- only genuinely
    # generic/non-canonical evidence-category names go here (names that
    # aren't ALSO some other real, separately-tracked document type). Cross-
    # type evidence recognition ("a Bank Statement or Investment Account
    # Statement also counts as Asset evidence") lives in
    # _DOCTYPE_EVIDENCE_ALIASES instead — see that dict's docstring for why
    # putting those two here previously caused Bank Statement requests to
    # silently merge into Asset instead of just being recognized as
    # evidence for it.
    "asset": {
        "other asset", "asset statement", "proof of assets",
    },
    "hazard insurance": {
        "homeowners insurance", "property insurance", "insurance binder",
    },
    "government-issued photo id": {
        "drivers license", "passport", "photo id", "identification",
        # Round-4 UAT (30 Nov 2026): "Valid Id" (loan 3) duplicated the
        # linked "Government-Issued Photo ID" condition -- same ID
        # document, different LLM-phrased name.
        "valid id", "photo identification",
    },
    "irs 4506-c authorization": {
        "4506-c", "4506c", "irs form 4506-c", "tax transcript authorization",
        # Task Tile's own category name for the production 4506-C copy the
        # underwriter actually used was "4506-C IVES" (the IVES-participant
        # variant of the same IRS form), not any of the names above — the
        # document was correctly in the file but never matched (engine
        # accuracy report, ticket 4275, PC-07 follow-up: "In file, not
        # recognised" on loan 513).
        "4506-c ives",
    },
    "purchase contract": {
        "sales contract", "purchase agreement", "contract of sale",
    },
    "rental agreement": {
        "lease agreement", "lease", "rental lease", "current lease agreement",
    },
    "appraisal report": {
        "appraisal report (urar)", "appraisal",
    },
    "credit report": {
        "tri-merge credit report", "credit report (rmcr)",
    },
    "verification of employment": {
        "voe", "verbal verification of employment",
        # Task Tile's own category name for a production Verification of
        # Employment report was "Verification of Income", not any of the
        # names above — the document was correctly in the file but never
        # matched (engine accuracy report, 17 Nov 2026, PC-07: "In file,
        # not recognised" on loan 510).
        "verification of income",
    },
    "verification of mortgage": {
        "vom", "mortgage verification",
    },
    "verification of deposit": {
        "vod", "deposit verification",
    },
    "verification of rent": {
        "vor", "rent verification",
    },
    "rental income calculations worksheet": {
        "dscr calculation worksheet", "dscr documentation",
        # Eligibility-engine category names for the same underlying rental
        # income analysis, just split by transaction type — confirmed via
        # real eligibility.json scan: both fold into the same guideline
        # cluster ("LONG TERM RENTALS – DSCR SUPREME AND INVESTOR DSCR"
        # etc.), there's no separate purchase-vs-refinance document.
        "rental income ltr sfr purchase", "rental income ltr sfr refinance",
    },
    "flood hazard determination": {
        "flood certification", "flood determination",
    },
    "owner occupancy certification": {
        "occupancy affidavit", "occupancy certification",
    },
    "title commitment": {
        "title report", "preliminary title report",
    },
    "prequal response form": {
        # Renamed from "loannex product & pricing results" to match the
        # eligibility engine's OWN current schema name (schema.txt id 2165)
        # for this document — confirmed via the engine's own commit fixing
        # this exact naming: "The canonical schema.txt name for the LoanNex
        # document (id 2165) is 'Prequal Response Form', not 'Loan Pricing'
        # (id 1989, a different document)." "Loan Pricing" is intentionally
        # NOT an alias here anymore — per that same commit it's a distinct
        # document we don't currently handle.
        "loannex product & pricing results",
        "loannex product and pricing results", "loannex results",
        "product and pricing results", "product & pricing results",
        "pricing results", "rate lock confirmation", "lock confirmation",
        "interest rate lock in agreement", "interest rate lock agreement",
        "rate lock agreement", "new york interest rate lock in agreement",
        "ca lock in agreement", "california lock in agreement",
        "loan pricing worksheet", "completed submission form",
        "submission form",
    },
    # Added alongside the 10x-consistency-audit round-2 canonical-spec
    # extension (data/canonical_doc_specs.json's 23 newly-standardized doc
    # types) — Form 1099-NEC is the specific IRS form used for the same
    # "1099 income" ALT-DOC qualification concept as the generic "1099"
    # doc type, so it merges into that same canonical bucket instead of
    # getting its own (near-duplicate) entry. "Consolidated 1099" is
    # intentionally NOT merged here — in practice it's the brokerage/
    # investment 1099 statement (1099-DIV/INT/B) used for asset
    # documentation, a different concept with its own canonical entry.
    "1099": {
        "1099-nec", "form 1099-nec", "1099 income", "1099 form",
    },
    "asset depletion worksheet": {
        "asset utilization worksheet", "asset depletion calculation",
        "asset utilization calculation",
        # Task Tile's own category name for the production asset-depletion
        # worksheet was plain "Asset Worksheet", not any of the names
        # above — the document was correctly in the file but never matched
        # (engine accuracy report, ticket 4275, PC-07 follow-up: "In file,
        # not recognised" on loan 513).
        "asset worksheet",
    },
    "investment account statement": {
        "brokerage statement", "investment statement", "brokerage account statement",
        # Manifest category_id 827 ("Other Asset") -- see the "bank
        # statement" entry above for the same reasoning; a brokerage
        # statement (e.g. Morgan Stanley) is just as likely to land in this
        # generic indexer bucket as a bank statement is.
        "other asset",
    },
    "trust documents": {
        "trust agreement", "living trust", "revocable trust documents",
        "trust certification", "inter vivos trust",
    },
    "loe for hoa dues": {
        "hoa dues letter", "letter of explanation for hoa dues", "hoa loe",
        "hoa letter of explanation",
    },
    "income loe": {
        "letter of explanation for income", "income letter of explanation",
        "income explanation letter",
    },
    "federal tax id number": {
        "ein letter", "ein confirmation", "federal tax id", "tax id number",
        "employer identification number",
        # Round-4 UAT (30 Nov 2026) found "Ein" and "Federal EIN" as two
        # SEPARATE conditions on the same loan (loans 3 and 4), both
        # pointing at the same EIN letter -- bare "ein" and "federal ein"
        # were never in this alias set, so an LLM module proposing
        # document_type "Ein" or "Federal EIN" literally (rather than the
        # canonical "Federal Tax ID Number") never collapsed into this
        # bucket at merge time, producing a duplicate condition under a
        # different name for the same document.
        "ein", "federal ein",
    },
    # Round-4 UAT: "W2 2 Years" (loan 1) duplicated the linked "W2"
    # condition -- same document, different LLM-phrased name, with no
    # alias entry at all to collapse them at merge time.
    "w2": {
        "w2 2 years", "w-2 2 years", "w2s", "form w-2",
    },
    # Round-4 UAT: "Paystubs 30 Days" (loan 1) duplicated the linked
    # "Paystub" condition -- same gap as "w2" above.
    "paystub": {
        "paystubs 30 days", "paystubs", "pay stubs", "pay stub",
    },
    # Round-4 UAT: "Itin Approval Letter" (loan 3) duplicated the linked
    # "ITIN" condition -- same gap as "w2"/"paystub" above.
    "itin": {
        "itin approval letter", "itin letter", "cp-565", "cp565",
    },
    # Round-4 UAT: "Proof Ownership" (loan 3) duplicated the linked
    # "Ownership Interest Certification" condition -- the tax preparer's
    # letter/Statement of Information confirming 100% ownership is the
    # SAME evidence either name would ask for.
    "ownership interest certification": {
        "proof ownership", "proof of ownership", "ownership certification",
        # Round-5 UAT (2 Dec 2026, loan 3, LLC borrower): "a tax preparer's
        # letter confirms 100% ownership, and the LLC's Statement of
        # Information lists the borrower as manager" -- the report doesn't
        # quote a literal Task Tile category name for this one (unlike the
        # CA broker/property-tax/rental-agreement findings below), so these
        # are best-effort plausible real-world labels for the two documents
        # it names, not confirmed exact strings.
        "statement of information", "llc statement of information",
        "tax preparer letter", "tax preparer's letter",
        # Checked against the real loan 3 manifest directly (2 Dec 2026):
        # no category named anything like "proof of ownership"/"statement
        # of information" exists there at all, but "CPA letter for Self
        # Employment" does -- and data/guidelines.md's own ownership-
        # verification text ("Ownership percentage must be documented via
        # Licensed tax preparer, CPA letter, Operating Agreement, or
        # equivalent") names a CPA letter as an explicitly acceptable
        # source, matching the report's "a tax preparer's letter confirms
        # 100% ownership" description closely enough to be worth aliasing.
        "cpa letter for self employment",
    },
    # Round-5 UAT (2 Dec 2026, loans 3 and 4): confirmed real Task Tile
    # category name ("the signed California mortgage brokerage agreement
    # ... is in the file (Task Tile 'California Mortgage Broker
    # Agreement')") -- this doc type is brand new (added round-4 UAT, 30
    # Nov 2026, dig-more item 5) and had no alias entry at all yet, unlike
    # every other title/compliance document.
    "ca broker fee agreement": {
        "california mortgage broker agreement",
    },
    "certificate of good standing": {
        "good standing certificate", "certificate of status",
    },
    # "LLC Member List" used to be its own canonical document — folded into
    # "Operating Or Partnership Agreement" (per user request) since the
    # Operating Agreement already must list owners/ownership percentages
    # and managing members (see data/canonical_doc_specs.json's "operating
    # or partnership agreement" entry) — keeping both was redundant. Any of
    # these aliases (including the real eligibility-engine category name,
    # "llc member list") now collapse onto the Operating Agreement instead
    # of creating a second document.
    "operating or partnership agreement": {
        "operating agreement", "llc member list", "member list",
        "llc members", "list of llc members", "partnership agreement",
    },
    # Per data/guidelines.md: evidence of authority to sign on behalf of
    # the entity "can be validated through the Operating Agreement or
    # Certificate of Authorization. If not available, a Borrowing
    # Certificate is required" — so any of these three satisfy the
    # "Borrower Authorization to Sign" request, not just a document
    # literally labeled that way.
    "borrower authorization to sign": {
        "authorization to sign", "signing authority", "signing authorization",
        "certificate of authorization", "borrowing certificate",
        "llc borrowing certificate",
    },
    "form 1040": {
        "1040", "personal tax return", "individual tax return", "irs form 1040",
    },
    "balance sheet": {
        "business balance sheet", "company balance sheet",
    },
    "emd check": {
        "earnest money deposit check", "emd", "earnest money check",
        # Task Tile's own category name for the production earnest-money
        # evidence (account activity showing the deposit cleared) was
        # "Transaction History", not any of the names above — the document
        # was correctly in the file but never matched (engine accuracy
        # report, 17 Nov 2026, PC-07: "In file, not recognised" on loan 510).
        "transaction history",
    },
    # Task Tile's own category name for the production income-calculation
    # worksheets on a bank-statement loan was "Income Calculations
    # Worksheet" — this canonical type had NO alias entry at all, so the
    # documents were correctly in the file but never matched (engine
    # accuracy report, 17 Nov 2026, PC-07: "In file, not recognised" on
    # loan 512).
    "non qm bank statement analysis worksheet": {
        "income calculations worksheet", "bank statement analysis worksheet",
        "income calculation worksheet",
    },
    # Eligibility-engine's category name for the same signed cash-out /
    # business-purpose certification form covered by "Borrower Certification
    # of Business Purpose" in the guideline (see the "WRITTEN EXPLANATIONS
    # FOR DEROGATORY CREDIT" / cash-out-refinance section) — confirmed via
    # real eligibility.json scan, no separate "certifications and
    # disclosure" document exists in the guideline.
    "borrower certification as to business purpose": {
        "borrower certifications and disclosure",
    },
    # Ticket 4278 ("Add the Documents Almost Every Loan Needs") — these 7
    # document types are brand new to the engine, so no real Task Tile
    # category name has been confirmed against production data yet
    # (unlike PC-07/ticket 4275's aliases, which were all confirmed via
    # real UAT loan manifests). Common-sense industry-standard synonyms
    # only, so "already in file -> linked" (ticket 4278's final acceptance
    # criterion) works for the most likely real-world labels.
    "title company wiring instructions": {
        "wiring instructions", "wire instructions", "wire transfer instructions",
    },
    "title company e&o insurance": {
        "e&o insurance", "errors and omissions insurance", "eo insurance",
        "title company e&o",
        # Round-4 UAT (30 Nov 2026) confirmed the REAL Task Tile category
        # name against actual UAT manifests (4 of 4 loans, "in the file,
        # not linked"): "Insurance for E&O" (and its indexer-rendered
        # variant "Insurance for Error and Omissions") -- category_id 1473
        # in tools/shared/manifest_parser.py's CATEGORY_ID_TO_DOC_TYPE.
        # None of the guessed aliases above matched it.
        "insurance for e&o", "insurance for error and omissions",
    },
    "closing protection letter": {
        "cpl", "insured closing letter", "icl",
    },
    "property tax certificate": {
        "tax certificate", "property tax cert", "tax cert", "tax certification",
        # Round-5 UAT (2 Dec 2026): confirmed real Task Tile category name
        # ("the city property tax bills ... are in the file (Task Tile
        # 'Property Tax')") -- none of the guessed aliases above matched
        # the bare category name.
        "property tax",
    },
    "appraisal delivery confirmation": {
        "appraisal delivery", "proof of appraisal delivery",
        "appraisal receipt confirmation", "evidence of appraisal delivery",
        # Round-4 UAT (30 Nov 2026) confirmed the REAL Task Tile category
        # name against actual UAT manifests (4 of 4 loans, "in the file,
        # not linked"): "Certified Report Delivery Confirmation" --
        # category_id 2142 in tools/shared/manifest_parser.py's
        # CATEGORY_ID_TO_DOC_TYPE. None of the guessed aliases above
        # matched it.
        "certified report delivery confirmation",
        # Category 1531 (Notice of Right to Copy of Appraisal) and
        # category 1033 (Acknowledgement of Receipt of Appraisal Report)
        # also satisfy Appraisal Delivery Confirmation (e.g. Jaime Pressly).
        "notice of right to copy of appraisal",
        "acknowledgement of receipt of appraisal report",
        "acknowledgment of receipt of appraisal report",
    },
    # Round-4 UAT: this canonical type had NO alias entry at all (unlike
    # every other title document). The real Task Tile category name for
    # the Smart Fees title fee report is "Title Fee Sheet"/"Smart Fee"
    # (the NQMF submission-requirements checklist's own names, see
    # tools/shared/normalize.py's request-side alias of the same names) --
    # confirmed "in the file, not linked" on 4 of 4 UAT loans, the single
    # most repeated finding in the whole report.
    # Renamed from the internal-only "title invoice" to this canonical
    # type's real NQMF name (14 Dec 2026) -- "title invoice" was never a
    # real Task Tile or submission-requirements term, just this codebase's
    # original guess before "Title Fee Sheet"/"Smart Fee" were confirmed
    # against real data (see mandatory_docs()'s comment in doc_rules.py).
    # Kept as an alias below so anything still extracted/labeled "Title
    # Invoice" by an older path still canonicalizes correctly.
    "title fee sheet": {
        "title invoice", "smart fee", "smartfee", "title fee",
        # Round-6 UAT (9 Dec 2026): the real Task Tile category name on 3
        # of 4 UAT loans is the single-word, plural "SmartFees" -- this is
        # an exact-match alias set (unlike doc_rules.py's
        # _TITLE_INVOICE_EVIDENCE_TOKENS substring check, which "smart fee"
        # already covered via a trailing-s prefix match), so the exact
        # string is needed here too or the evidence check passes but the
        # document itself never actually gets linked to the condition.
        "smartfees",
    },
    "w-2 or 1099 tax transcripts": {
        "tax transcripts", "irs tax transcripts", "w2 transcripts",
        "1099 transcripts", "w-2 transcripts",
        # Round-4 UAT (30 Nov 2026, loan 1): "the IRS wage and income
        # transcripts for 2024 and 2025... are in the file" -- the IRS's
        # own standard term for this exact document, not previously
        # aliased.
        "wage and income transcript", "wage and income transcripts",
        "irs wage and income transcript",
    },
    # Round-4 UAT (30 Nov 2026): new universal housing-history document
    # type (see tools/doc_rules.py's _current_residence_basis), hyphen/
    # no-hyphen variants folded into one canonical bucket so matching
    # doesn't silently split across "rent-free letter" vs "rent free
    # letter" depending on which way a given caller spells it.
    "rent-free letter": {
        "rent free letter", "letter of rent free", "letter of rent-free",
        "rent-free letter from property owner",
    },
    # Round-4 UAT (30 Nov 2026) dig-more item 8 -- no real Task Tile
    # category name is confirmed for this doc type (the report's finding
    # was that it's MISSING, not mislinked), so these are the plausible
    # real-world name variants of the same NQMF-guideline-named form
    # (data/conditions_masterlist.json's MC-0013 "Appraisal: 1007"),
    # following the same "best-effort against plausible names" convention
    # as the rest of this dict.
    "fnma form 1007": {
        "form 1007", "1007", "fnma 1007", "comparable rent schedule",
        "single family comparable rent schedule", "fnma form 1025",
        "form 1025",
        # Round-5 UAT (2 Dec 2026): confirmed real Task Tile category name
        # via a live local manifest ("1007 - Single Family Comparable Rent
        # Schedule", category_id 957) -- the "NNN - " numeric prefix means
        # none of the guessed aliases above ever matched it exactly.
        "1007 - single family comparable rent schedule",
        # Round-5 UAT: loans 2 and 4 each asked for the same 1007 rent
        # schedule TWICE -- once as the new "FNMA Form 1007" floor above,
        # once as an LLM-freeform "Rental Income" that survived
        # normalize_document_type unchanged (no masterlist/alias match for
        # that exact phrase). Aliased here so both collapse into one
        # condition via _canonical_doc_type's merge-key dedup instead of
        # duplicating.
        "rental income",
    },
    "articles of organization": {
        "certificate of organization", "certificate of formation",
    },
    "appraisal transfer letter": {
        "transfer letter", "appraisal transfer",
    },
    "air certification": {
        "air cert", "appraiser independence certification",
    },
    # Round-4 UAT (30 Nov 2026): new broker/TPO-disclosure conditions
    # (tools/doc_rules.py's is_wholesale-gated block) -- real Task Tile
    # category names, confirmed against tools/shared/manifest_parser.py's
    # CATEGORY_ID_TO_DOC_TYPE (category_ids 984/1028/1118).
    "loan estimate": {
        "loan_estimate", "initial loan estimate", "initial le",
        "locked loan estimate", "locked le", "le",
    },
    "acknowledgement of intent to proceed": {
        "intent_to_proceed", "intent to proceed", "acknowledgement of intent",
    },
    "fraud report": {
        "fraud_report", "fraud report (tpo)",
    },
}


def _get_aliases(doc_type: str) -> set[str]:
    """Return all names (including the original) that count as the same doc.

    Round-4 UAT fix (30 Nov 2026): a document_request's `document_type`
    field can survive merge/dedup as ANY one of a family's synonym
    spellings ("Ein" or "Federal EIN", not necessarily the canonical
    "Federal Tax Id Number" dict key) -- _merge_two/
    _collapse_duplicate_canonical_types keep whichever raw name was
    FIRST-seen, not a canonicalized form. Previously, looking this
    function up by a non-canonical synonym key only ever returned that
    one bare word -- the rest of the family's real-world aliases (e.g.
    "ein letter", "employer identification number") were silently
    unreachable unless the literal canonical dict key happened to be
    what survived the merge. Now also resolves `doc_type` through
    `_canonical_doc_type()` and unions in whatever that canonical key's
    own alias set carries, so the full family of names is always
    reachable regardless of which synonym happened to win.
    """
    key = doc_type.strip().lower()
    aliases = {key, key.replace(" ", "_"), key.replace("_", " ")}
    canon_key = _canonical_doc_type(doc_type)
    lookup_keys = {key, canon_key} if canon_key else {key}
    if canon_key and canon_key != key:
        aliases.update({canon_key, canon_key.replace(" ", "_"), canon_key.replace("_", " ")})
    for lookup_key in lookup_keys:
        for alias_map in (_DOCTYPE_ALIASES, _DOCTYPE_BLANKET_ALIASES, _DOCTYPE_EVIDENCE_ALIASES):
            for mapped in alias_map.get(lookup_key, set()):
                m = mapped.strip().lower()
                aliases.update({m, m.replace(" ", "_"), m.replace("_", " ")})
    return aliases


def _is_blanket_alias(doc_type: str, sdoc_name: str) -> bool:
    """Return True if the match is a blanket alias (satisfy all specs)."""
    key = doc_type.strip().lower()
    blanket_names = _DOCTYPE_BLANKET_ALIASES.get(key, set())
    return sdoc_name.strip().lower() in blanket_names


# ---------------------------------------------------------------------------
# Ranking helpers
# ---------------------------------------------------------------------------

_SEVERITY_RANK = {"HARD-STOP": 0, "SOFT-STOP": 1}
_PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_CATEGORY_RANK = {
    "Program Eligibility": 0, "Cross-Cutting": 0,
    "Compliance": 1, "Credit": 2, "Income": 3,
    "Assets": 4, "Property": 5, "Appraisal": 5,
    "Title": 6, "Closing": 6, "Other": 7,
}


def _severity_val(s: str) -> int:
    return _SEVERITY_RANK.get(s, 1)


def _priority_val(p: str) -> int:
    return _PRIORITY_RANK.get(p, 3)


def _category_val(c: str) -> int:
    return _CATEGORY_RANK.get(c, 7)


def _sort_key(dr: dict) -> tuple:
    return (
        _severity_val(dr.get("severity", "SOFT-STOP")),
        _priority_val(dr.get("priority", "P3")),
        _category_val(dr.get("document_category", "Other")),
    )


# ---------------------------------------------------------------------------
# Merge-key helpers
# ---------------------------------------------------------------------------

_CANONICAL_NAMES: dict[str, str] = {
    # NOTE: these 3 used to route to a standalone "lease agreement" name
    # that has no entry in data/canonical_doc_specs.json (a dead end that
    # silently skipped apply_guideline_canonicalization() and let the LLM's
    # freeform specs through unchecked). "Lease Agreement" and "Rental
    # Agreement" are the same real-world document -- _DOCTYPE_ALIASES
    # already folds plain "lease" into "rental agreement" too, so route
    # these there instead to actually get the deterministic spec library.
    "executed lease agreement": "rental agreement",
    "executed lease": "rental agreement",
    "lease": "rental agreement",
    "rent loss insurance evidence": "rent loss insurance",
    "evidence of rent loss insurance": "rent loss insurance",
    "hazard insurance declaration page": "hazard insurance",
    "hazard insurance": "hazard insurance",
    "property insurance": "hazard insurance",
    "property insurance / hazard insurance": "hazard insurance",
    # Same dead-end problem as lease agreement above: "flood determination"
    # has no canonical_doc_specs.json entry, but "Flood Determination" and
    # "Flood Hazard Determination" are the same document (the alias group
    # below even lists "flood determination" as a raw variant of the
    # covered name) -- route these 3 raw forms straight to the covered name.
    "flood determination / flood certificate": "flood hazard determination",
    "flood certificate": "flood hazard determination",
    "flood cert": "flood hazard determination",
    "mortgage payment history": "mortgage payment history",
    "verification of mortgage": "verification of mortgage",
    "verification of mortgage (vom)": "verification of mortgage",
    "vom": "verification of mortgage",
    "verification of rent": "verification of rent",
    "verification of rent (vor)": "verification of rent",
    "vor": "verification of rent",
    "primary residence verification": "primary residence verification",
    "proof of primary residence ownership": "primary residence verification",
    "proof of primary residence": "primary residence verification",
    "rent loss insurance": "rent loss insurance",
    "rent loss insurance evidence": "rent loss insurance",
    "government-issued photo id": "government id",
    "government id": "government id",
    "drivers license": "government id",
    "passport": "government id",
    # Same dead-end problem: these 2 raw forms used to fall through to the
    # uncovered "government-issued photo id" name instead of the covered
    # "government id" name (which every other variant in this group
    # already resolves to).
    "photo id": "government id",
    "identification": "government id",
    # Round-4 UAT (30 Nov 2026): "Valid Id" (loan 3) duplicated the
    # linked "Government-Issued Photo ID" condition -- same dead-end
    # problem as "photo id"/"identification" above, same fix.
    "valid id": "government id",
    "photo identification": "government id",
    # 2026-10-13: canonical key flipped from singular to plural. Originally
    # both forms collapsed onto the singular "borrower authorization"
    # because, at the time, doc_rules.py's mandatory_docs() floor doc used
    # that singular wording and normalize.py's masterlist canonicalization
    # independently renamed LLM-generated docs to the plural — without a
    # shared canonical key, those two sources produced two separate,
    # undeduped documents in the final output instead of one.
    #
    # doc_rules.py's floor doc now uses the plural "Borrowers Authorization"
    # (matching data/doctype_masterlist.json's curated entry, id 237), so
    # the canonical key is flipped to match. This also fixes category_ids
    # resolution for the (common) case where an LLM module independently
    # drafts its own singular-worded request from guideline/checklist text
    # and wins the merge before the floor doc is even injected — that
    # singular-raw-text request now canonicalizes to the SAME plural key
    # the masterlist name-lookup fallback actually has an entry for, so it
    # resolves to 237 instead of silently coming up empty. (Live-verified
    # gap: a real dev rerun had this exact LLM-drafted-singular case end up
    # with correct category_ids ONLY because its required_documents_json
    # checklist item happened to already carry category_ids=["237"] of its
    # own — a loan without that checklist coverage would have gotten zero.)
    "borrower authorization form": "borrowers authorization",
    "borrower authorization": "borrowers authorization",
    "borrowers authorization": "borrowers authorization",
    # Same dead-end problem: these 3 raw forms used to fall through to the
    # uncovered standalone "occupancy certification" name instead of the
    # covered "owner occupancy certification" name (the alias group below
    # already lists bare "occupancy certification" as a variant of it).
    "occupancy certification / investor certification": "owner occupancy certification",
    "occupancy certification": "owner occupancy certification",
    "investor certification": "owner occupancy certification",
}


# Reverse map built from _DOCTYPE_ALIASES so that naming variants
# (e.g. "verbal verification of employment" → "verification of employment",
# "flood certification" → "flood hazard determination") collapse to the same
# merge key.  This is the single source of truth for "same document, different
# name" and prevents the run-to-run naming drift seen in variance testing.
_ALIAS_TO_CANONICAL: dict[str, str] = {}
for _canon, _variants in _DOCTYPE_ALIASES.items():
    for _v in _variants:
        _ALIAS_TO_CANONICAL[_v.strip().lower()] = _canon


def _canonical_doc_type(name: str) -> str:
    key = name.strip().lower()
    # 1) explicit canonical-name overrides
    if key in _CANONICAL_NAMES:
        return _CANONICAL_NAMES[key]
    # 2) alias-variant → canonical document type
    if key in _ALIAS_TO_CANONICAL:
        return _ALIAS_TO_CANONICAL[key]
    return key


_DOCTYPE_ID_BY_NAME: dict[str, str] | None = None


def _doctype_id_by_name() -> dict[str, str]:
    """
    Lazily load data/doctype_masterlist.json into a {lowercase document_type:
    doctype_id} lookup. This is the 3rd (last-resort) source for
    document_requests.category_ids: after (a) doc-extraction matches and (b)
    required_documents_json checklist ids have both been applied, any
    document_request still missing category_ids gets one final shot at
    resolving an id by matching its own document_type name directly against
    the masterlist -- covering requests the LLM drafted deterministically
    (e.g. from doc_rules.py floors) that were never satisfied by an actual
    uploaded file and weren't present on the borrower's checklist either.

    This intentionally reads the full masterlist (not just the NQM-relevant
    subset cached on scenario_summary["_doctype_masterlist"] by
    load_doctype_masterlist), since it must work even when that tool wasn't
    called this run, and loads once per process via a module-level cache.
    """
    global _DOCTYPE_ID_BY_NAME
    if _DOCTYPE_ID_BY_NAME is None:
        from pathlib import Path

        _DOCTYPE_ID_BY_NAME = {}
        masterlist_path = Path(__file__).parent.parent / "data" / "doctype_masterlist.json"
        if masterlist_path.exists():
            import json as _json

            with open(masterlist_path, encoding="utf-8") as f:
                all_types = _json.load(f)
            for t in all_types:
                doctype_id = t.get("doctype_id")
                document_type = (t.get("document_type") or "").strip().lower()
                if doctype_id is not None and document_type:
                    _DOCTYPE_ID_BY_NAME.setdefault(document_type, str(doctype_id))
    return _DOCTYPE_ID_BY_NAME


# Explicitly-curated "always also include this id" list, separate from (and
# deliberately NOT derived from) _DOCTYPE_ALIASES/_get_aliases(). Those alias
# groups mix true "same document, different name" variants (safe to merge)
# with pure satisfaction/evidence aliases that represent genuinely DIFFERENT
# real documents (e.g. "Prequal Response Form"'s aliases include several
# state-specific rate-lock disclosures -- merging THEIR ids in would be
# wrong), so blanket-merging every alias's id was rejected as unsafe. This
# dict is a small, hand-reviewed allowlist instead: canonical document_type
# -> extra name variant(s) whose masterlist id should always ride along,
# because we've deliberately decided they're the same requirement.
#
# "LLC Member List" is a real, distinct eligibility-engine checklist
# category (see tools.doc_rules's "llc member list" entry), but per an
# earlier product decision its content (owners/ownership %, managing member)
# is folded into "Operating Or Partnership Agreement" rather than shown as
# its own document -- so its id should surface as an extra category_id on
# the Operating Agreement request instead of being dropped. NOTE: as of
# 2026-10-13 neither "Borrower Authorization to Sign" nor "LLC Member List"
# exist yet in data/doctype_masterlist.json / eligibility-engine's
# schema.txt (proposed ids 5001/5002) -- this entry is a no-op (by_name
# lookup returns None) until the masterlist is updated to include it.
_ALWAYS_MERGE_ALIAS_NAMES: dict[str, set[str]] = {
    "operating or partnership agreement": {"llc member list"},
}


def _merge_key(dr: dict) -> str:
    """Compute a merge key from canonical document_type + document_context fields."""
    raw_type = dr.get("document_type") or dr.get("document_name") or ""
    doc_type = _canonical_doc_type(raw_type)
    ctx = dr.get("document_context")
    if isinstance(ctx, dict):
        ctx_parts = []
        for field in ("borrower", "employer", "account", "property", "business", "tax_year"):
            val = ctx.get(field)
            if val:
                ctx_parts.append(f"{field}={str(val).strip().lower()}")
        ctx_str = "|".join(ctx_parts) if ctx_parts else ""
    else:
        ctx_str = (str(ctx) if ctx else "").strip().lower()
    return f"{doc_type}|{ctx_str}"


# ---------------------------------------------------------------------------
# Collection helpers
# ---------------------------------------------------------------------------

def _as_list(val: Any) -> list:
    if val is None:
        return []
    if isinstance(val, list):
        return val
    if isinstance(val, dict):
        return [val]
    if isinstance(val, str):
        return [val] if val else []
    return [val]


def _union_strings(a: list, b: list) -> list:
    """Union two lists, deduplicating by string representation."""
    seen: set[str] = set()
    result: list = []
    for item in a + b:
        key = str(item)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _union_by_field(a: list, b: list, field: str) -> list:
    """Union two lists of dicts, deduplicating by a key field."""
    a = [x if isinstance(x, dict) else {"value": x} for x in _as_list(a)]
    b = [x if isinstance(x, dict) else {"value": x} for x in _as_list(b)]
    seen: set[str] = set()
    result: list[dict] = []
    for item in a + b:
        k = str(item.get(field, item))
        if k not in seen:
            seen.add(k)
            result.append(item)
    return result


def _union_specs(a: list, b: list) -> list:
    """Union specifications, deduplicating by spec_id or text similarity."""
    seen_ids: set[str] = set()
    seen_text: set[str] = set()
    result: list = []
    for spec in _as_list(a) + _as_list(b):
        if isinstance(spec, dict):
            sid = spec.get("spec_id", "")
            if sid and sid in seen_ids:
                continue
            text_key = (spec.get("text") or spec.get("description") or "").strip().lower()
            if text_key and text_key in seen_text:
                continue
            if sid:
                seen_ids.add(sid)
            if text_key:
                seen_text.add(text_key)
            result.append(spec)
        else:
            key = str(spec).strip().lower()
            if key and key not in seen_text:
                seen_text.add(key)
                result.append(spec)
    return result


def _union_reasons(a: list, b: list) -> list:
    """Union reasons_needed, deduplicating by reason_id or text."""
    seen_ids: set[str] = set()
    seen_text: set[str] = set()
    result: list = []
    for reason in _as_list(a) + _as_list(b):
        if isinstance(reason, dict):
            rid = reason.get("reason_id", "")
            if rid and rid in seen_ids:
                continue
            text_key = (reason.get("text") or reason.get("reason") or "").strip().lower()
            if text_key and text_key in seen_text:
                continue
            if rid:
                seen_ids.add(rid)
            if text_key:
                seen_text.add(text_key)
            result.append(reason)
        else:
            key = str(reason).strip().lower()
            if key and key not in seen_text:
                seen_text.add(key)
                result.append(reason)
    return result


def _higher_severity(a: str, b: str) -> str:
    return a if _severity_val(a) <= _severity_val(b) else b


def _higher_priority(a: str, b: str) -> str:
    return a if _priority_val(a) <= _priority_val(b) else b


def _merge_two(base: dict, other: dict) -> dict:
    """Merge two document requests that share the same merge key."""
    merged = dict(base)

    merged["severity"] = _higher_severity(
        base.get("severity", "SOFT-STOP"),
        other.get("severity", "SOFT-STOP"),
    )
    merged["priority"] = _higher_priority(
        base.get("priority", "P3"),
        other.get("priority", "P3"),
    )

    merged["specifications"] = _union_specs(
        base.get("specifications", []),
        other.get("specifications", []),
    )
    merged["reasons_needed"] = _union_reasons(
        base.get("reasons_needed", []),
        other.get("reasons_needed", []),
    )
    merged["evidence_found"] = _union_strings(
        _as_list(base.get("evidence_found", [])),
        _as_list(other.get("evidence_found", [])),
    )
    merged["tags"] = _union_strings(
        _as_list(base.get("tags", [])),
        _as_list(other.get("tags", [])),
    )
    merged["guideline_trace"] = _union_by_field(
        base.get("guideline_trace", []),
        other.get("guideline_trace", []),
        "section",
    )
    merged["overlay_trace"] = _union_by_field(
        base.get("overlay_trace", []),
        other.get("overlay_trace", []),
        "overlay_id",
    )

    return merged


def _collapse_duplicate_canonical_types(docs: list[dict]) -> list[dict]:
    """Collapse any remaining document_requests that share the same
    canonical document_type into one, merging their content via
    _merge_two.

    Ticket 4274 acceptance criterion ("no condition name appears twice" on
    a two-borrower, large file) and "what's asked" item ("one condition
    per document per run"). _merge_key (see module comment above
    merge_document_requests) already groups same document_type +
    document_context together, but when the SAME real-world document need
    gets proposed by multiple per-module LLM steps with inconsistently
    populated document_context (one proposal carries
    {"borrower": "Jane Doe"}, another for the identical need leaves
    document_context empty/absent), they land in two different
    merge-key groups and both survive to the final output under the same
    display name with different (sometimes contradictory) content --
    exactly the 17 Nov 2026 accuracy report's loan-512 symptom ("34
    conditions, 13 repeated another by name with a different result").

    This runs AFTER the document_context-aware merge above, as a second,
    coarser pass keyed on canonical document_type ALONE -- deliberately
    discarding context-based differentiation for same-type duplicates,
    consistent with how every other multi-copy scenario in this codebase
    is represented (one document_request carrying multiple document_ids /
    a merged period range, e.g. ticket 4276's paystub/bank-statement
    merge and government-ID-per-borrower handling), not multiple
    document_request rows for the same canonical type. The one sanctioned
    exception -- one row per PARTY for borrower-specific types on a
    multi-borrower loan -- is applied later, in tools/coborrower.py's
    per-party split, which runs after this and re-derives its own rows
    from the (now deduped) canonical set; it is not affected by this
    collapse.

    Order-preserving: the first occurrence's position in the output list
    is kept; later duplicates are merged into it in encounter order.
    """
    out: list[dict] = []
    index_by_canon: dict[str, int] = {}
    for dr in docs:
        raw_type = dr.get("document_type") or dr.get("document_name") or ""
        canon = _canonical_doc_type(raw_type)
        if not canon:
            out.append(dr)
            continue
        if canon in index_by_canon:
            i = index_by_canon[canon]
            base = out[i]
            merged_corrob = sorted(
                set(base.get("_corroborating_modules") or [])
                | set(dr.get("_corroborating_modules") or [])
            )
            out[i] = _merge_two(base, dr)
            out[i]["_corroborating_modules"] = merged_corrob
        else:
            index_by_canon[canon] = len(out)
            out.append(dr)
    return out


# ---------------------------------------------------------------------------
# Image/document-quality specs are never spawned at all.
#
# There is no automated way to check "is this scan legible", "is this
# photocopy clear", or "is the photograph clearly identifiable as the
# borrower" — the extraction pipeline only produces OCR'd text fields
# (name, DOB, license #, amounts, dates, etc.), never anything about scan
# clarity, image resolution, or whether a face is visible/matches the
# borrower. A spec like this can never be satisfied or meaningfully left
# "needs review" from data alone, so instead of generating it and forcing
# it to sit open forever (or guessing at satisfaction from unrelated text
# fields), it's stripped out of every document request's specifications at
# merge time, for every document type — not just Photo ID.
# ---------------------------------------------------------------------------
_IMAGE_QUALITY_SPEC_PATTERNS = (
    "legible",
    "legibly",
    "clear photo",
    "clear image",
    "clear scan",
    "clear copy",
    "clear copies",
    "clearly identifiable",
    "clearly readable",
    "readable copy",
    "readable scan",
    "good quality scan",
    "good quality image",
    "good quality copy",
    "identifiable photograph",
    "identifiable information",
    "identifiable as borrower",
    "identifiable as the borrower",
    "photograph clearly",
    "photo clearly",
    "photo identifiable",
    "photo match",
    "photo matches",
    "quality scan",
    "quality copy",
    "quality image",
)


def _is_image_quality_spec(text: str) -> bool:
    """True for specs about scan/image/photo clarity — see module-level
    comment above for why these are filtered out entirely rather than
    checked for satisfaction."""
    low = (text or "").lower()
    return any(pat in low for pat in _IMAGE_QUALITY_SPEC_PATTERNS)


def _strip_image_quality_specs(document_requests: list[dict]) -> int:
    """Remove image/scan/photo-quality specs from every request's
    specifications list in place. Returns the number of specs removed."""
    removed = 0
    for dr in document_requests:
        specs = _as_list(dr.get("specifications", []))
        kept = [s for s in specs if not _is_image_quality_spec(_spec_text(s))]
        removed += len(specs) - len(kept)
        dr["specifications"] = kept
    return removed


# ---------------------------------------------------------------------------
# Deterministic document rules live in tools/doc_rules.py and are applied
# inside merge_document_requests via apply_deterministic_rules().
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@tool
def merge_document_requests(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Collect document_requests from all modules (01-07), merge requests that
    refer to the same real-world document need (same document_type + context),
    aggregate specifications and reasons, and store the merged list.
    """
    s = state or {}
    module_outputs: dict = s.get("module_outputs", {})

    all_requests: list[dict] = []
    source_counts: dict[str, int] = {}

    _MODULE_CATEGORY = {
        "01": "Cross-Cutting", "02": "Income", "03": "Assets",
        "04": "Credit", "05": "Property", "06": "Title", "07": "Compliance",
    }

    for mod_key in ["01", "02", "03", "04", "05", "06", "07"]:
        mod = module_outputs.get(mod_key, {})
        raw_requests = _as_list(mod.get("document_requests", []))
        requests = normalize_all(raw_requests, default_category=_MODULE_CATEGORY.get(mod_key, "Other"))
        source_counts[mod_key] = len(requests)
        for dr in requests:
            dr.setdefault("source_module", mod_key)
        all_requests.extend(requests)

    groups: dict[str, dict] = {}
    # Tracks which distinct source_module values proposed each merge-key
    # group -- an independent-corroboration confidence signal consumed by
    # tools.merger_tools.compute_document_confidence (see
    # _CONFIDENCE_CORROBORATION_BONUS): two separate modules reasoning over
    # different scenario facts/guideline sections and both independently
    # proposing the same document is stronger evidence it's genuinely
    # needed than any single module's unilateral call.
    corroborating_modules: dict[str, set[str]] = {}
    for dr in all_requests:
        key = _merge_key(dr)
        corroborating_modules.setdefault(key, set()).add(dr.get("source_module") or "")
        if key in groups:
            groups[key] = _merge_two(groups[key], dr)
        else:
            groups[key] = dict(dr)

    for key, dr in groups.items():
        dr["_corroborating_modules"] = sorted(corroborating_modules.get(key, set()))

    merged = list(groups.values())
    # Ticket 4274 ("no condition name appears twice" / "one condition per
    # document per run" -- the 17 Nov accuracy report's loan 512: 34
    # conditions, 13 repeating another by name with a different result).
    # _merge_key above already groups same document_type + document_context
    # together, but when document_context is populated inconsistently
    # across the 7 per-module LLM proposals for what's really the SAME
    # real-world document need (e.g. one module tags
    # document_context={"borrower": "..."} and another leaves it empty for
    # the identical request), two separate groups survive under the same
    # canonical document_type with genuinely different content. This final
    # pass collapses any such remaining same-canonical-type duplicates into
    # one, BEFORE the deterministic floor/gates run -- see
    # _collapse_duplicate_canonical_types' docstring.
    merged = _collapse_duplicate_canonical_types(merged)
    llm_count = len(merged)

    # ------------------------------------------------------------------
    # Deterministic reconciliation (LLM proposes, rules dispose).
    # Applies: negative gates → mandatory floor → conditional docs →
    # derived income docs, deduping by canonical document type.
    # ------------------------------------------------------------------
    from tools.doc_rules import (
        apply_deterministic_rules,
        apply_guideline_canonicalization,
        apply_other_doc_spec_canonicalization,
        apply_presence_annotation,
    )

    scenario_summary = s.get("scenario_summary", {})
    merged, det_stats = apply_deterministic_rules(
        merged, scenario_summary, canonical_fn=_canonical_doc_type,
    )
    injected_count = len(det_stats.get("injected", []))
    removed_count = len(det_stats.get("removed", []))

    # Replace `specifications` wholesale with the deterministic list for
    # every doc type covered by data/canonical_doc_specs.json (24 types as
    # of the 10x-consistency-audit follow-up round: the original 14
    # guideline-text-extracted types, 7 more added to close a full-doc/W2
    # coverage gap — W2, Paystub, Verification of Employment, Profit &
    # Loss, Purchase Contract, Grant Deed, Verification of Deposit — plus
    # 3 hand-curated closing-mechanics types that have no dedicated
    # guidelines.md section to extract from — UCDP SSR, Payoff Statement,
    # Deed of Trust, migrated here from the old rewrite-only path since
    # their concept content was already curated, just never force-injected)
    # — see doc_rules.py Layer 4c module comment. Grounded in either the
    # actual NQMF Underwriting Guidelines text (extracted 10x per doc type
    # + synthesized — _guideline_spec_extraction.py) or, for the 3
    # hand-curated types, pre-existing vetted concept content, so it's safe
    # to fully replace (not just rewrite-match) what the LLM generated:
    # same wording AND same (correct, flag-branched) content on every
    # rerun.
    canonicalized_count, uncovered_doc_types = apply_guideline_canonicalization(
        merged, scenario_summary, canonical_fn=_canonical_doc_type,
    )
    # Rewrite-only fallback for any doc type NOT covered by the guideline-
    # sourced library above. Currently a no-op (empty
    # doc_rules._OTHER_DOC_SPEC_CONCEPTS) — kept for any future gap.
    other_canonicalized_count = apply_other_doc_spec_canonicalization(
        merged, canonical_fn=_canonical_doc_type,
    )

    # Strip image/scan/photo-quality specs from every request — see the
    # module-level comment above _strip_image_quality_specs for why these
    # are never worth generating in the first place (no automated way to
    # verify legibility/clarity/photo-identity from extracted data alone).
    stripped_quality_specs = _strip_image_quality_specs(merged)

    # Stamp a `presence_requirement` field on every document explaining
    # WHEN it's actually required (always / scenario-triggered /
    # eligibility-engine-gated / income-profile-driven / no deterministic
    # trigger at all). Runs over every document regardless of canonical-
    # library coverage. Added 7 Dec 2026 per user request; moved off the
    # shared guideline_reference field onto its own dedicated field 9 Dec
    # 2026 once guideline_reference itself became per-specification (see
    # attach_per_spec_guideline_references below).
    presence_annotated_count = apply_presence_annotation(merged, canonical_fn=_canonical_doc_type)

    sources_summary = ", ".join(
        f"{k}: {v}" for k, v in source_counts.items() if v > 0
    )
    msg = (
        f"Collected {len(all_requests)} document requests from modules "
        f"({sources_summary}) → {llm_count} after merging by "
        f"document_type + context (de-duped {len(all_requests) - llm_count})."
    )
    if removed_count:
        msg += f" Removed {removed_count} doc(s) via negative gates ({', '.join(det_stats['removed'])})."
    if injected_count:
        msg += f" Injected {injected_count} deterministic doc(s) ({', '.join(det_stats['injected'])})."
    if canonicalized_count:
        msg += f" Applied guideline-sourced deterministic specs to {canonicalized_count} document request(s)."
    if uncovered_doc_types:
        msg += (
            f" NOTE: {len(uncovered_doc_types)} doc type(s) have NO entry in "
            f"data/canonical_doc_specs.json and are left on raw LLM-generated "
            f"(non-deterministic) specifications: {', '.join(uncovered_doc_types)}."
        )
    if other_canonicalized_count:
        msg += f" Canonicalized specs on {other_canonicalized_count} other document request(s)."
    if stripped_quality_specs:
        msg += (
            f" Stripped {stripped_quality_specs} image/scan/photo-quality "
            f"spec(s) (no automated way to verify legibility/clarity)."
        )
    if presence_annotated_count:
        msg += (
            f" Appended a presence/trigger clause to guideline_reference on "
            f"{presence_annotated_count} document request(s)."
        )
    msg += f" Final set: {len(merged)} documents."

    return Command(update={
        "module_outputs": {
            "08": {"merged_document_requests": merged},
        },
        "messages": [ToolMessage(msg, tool_call_id=tool_call_id)],
    })


def _build_inventory_types(inventory: list[dict]) -> set[str]:
    """Normalise document_inventory rows into a lowercase name lookup set.

    Inventory rows use detected_document_type / category / doc_type / name;
    canonical doc requests use "Credit Report" style names.  Both sides are
    normalised to lowercase (with space/underscore variants) so they match.
    """
    inventory_types: set[str] = set()
    for doc in inventory:
        for key in ("detected_document_type", "document_type", "doc_type", "name", "label", "category"):
            raw = (doc.get(key) or "").strip().lower()
            if raw:
                inventory_types.add(raw)
                inventory_types.add(raw.replace(" ", "_"))
                inventory_types.add(raw.replace("_", " "))
    return inventory_types


def assign_statuses(document_requests: list[dict], inventory: list[dict]) -> None:
    """Set each request's status to 'satisfied_but_review_required' when a
    matching document exists in *inventory*, else 'needed'. Mutates in place.

    Reused by rank_document_requests (borrower) and the co-borrower pass so
    both parties compute status against their own manifest inventory.
    """
    inventory_types = _build_inventory_types(inventory)
    for dr in document_requests:
        doc_type_lower = (dr.get("document_type") or "").strip().lower()
        all_names = _get_aliases(doc_type_lower) if doc_type_lower else set()
        if all_names & inventory_types:
            dr["status"] = "satisfied_but_review_required"
        else:
            dr["status"] = "needed"


# ---------------------------------------------------------------------------
# Confidence scoring
#
# Deterministic (no extra LLM call) per-document confidence, 0.0-1.0.
# "Confidence" here means: how confident the pipeline is that (a) this
# document requirement genuinely applies to this loan and (b) its
# satisfied/needed status assessment is correct -- it is NOT a prediction of
# whether the borrower will actually produce the document. Chosen over an
# LLM-self-reported score because (1) it needs zero new LLM calls/latency,
# (2) it's fully explainable/debuggable from fields already on the dict,
# and (3) it avoids the well-known tendency of LLM-reported confidence
# values to cluster unreliably high (e.g. everything 0.85-0.95) absent
# careful, hard-to-maintain calibration across the 7+ separate prompts that
# can create a document_request.
# ---------------------------------------------------------------------------

# Base score by provenance: how much interpretive/LLM judgment went into
# deciding this document applies at all, vs. a fixed, guideline-backed rule.
_CONFIDENCE_BASE_BY_SOURCE: dict[str, float] = {
    # doc_rules.py's canonical_doc_specs.json-driven rules engine, and
    # required_documents_json checklist-floor items: a fixed rule/table
    # decided this applies, not an LLM reading guideline text and judging
    # relevance -- least interpretive risk.
    "deterministic": 0.95,
    # STEP_01 cross-cutting module: largely boilerplate compliance/ID/
    # authorization documents that apply to nearly every loan regardless of
    # scenario specifics -- low interpretive risk even though an LLM drafted
    # the request.
    "01": 0.90,
}
# Any other numeric step module ("02"-"07"): an LLM reasoned over guideline
# text plus scenario-specific facts (income type, property, credit, title,
# etc.) to decide this document applies -- genuine interpretive judgment
# went into the requirement itself. Split into two tiers rather than one
# flat value, using a signal already computed upstream and otherwise
# discarded: whether doc_rules.apply_guideline_canonicalization replaced
# this request's `specifications` with vetted, guideline-sourced text
# (dr["_guideline_grounded"], set there) rather than leaving the LLM's own
# generated wording in place. Either way the LLM still had to decide this
# document type applies to THIS scenario, but when the requirement TEXT
# itself is separately vetted/canonical (not improvised), there's
# meaningfully less room for the request to be substantively wrong, even
# if the applicability call could still be mistaken.
#
# "Grounded" is graded, not flat, within [_CONFIDENCE_BASE_LLM_GROUNDED_MIN,
# _CONFIDENCE_BASE_LLM_GROUNDED_MAX] -- see _grounded_llm_base() -- using two
# more signals doc_rules.apply_guideline_canonicalization also stamps:
# dr["_guideline_spec_count"] (how many canonical specs actually resolved
# for this scenario -- a thin, generic canonical entry is less thoroughly
# specified than one with a dozen resolved items) and
# dr["_guideline_specificity_ratio"] (what fraction of those were gated by
# a real, scenario-specific condition rather than applying unconditionally
# -- more of this document's requirement text was actually tailored to THIS
# scenario's facts, not generic boilerplate for the doc_type).
_CONFIDENCE_BASE_LLM_GROUNDED_MIN = 0.80
_CONFIDENCE_BASE_LLM_GROUNDED_MAX = 0.90
# Resolved spec count at/above which thoroughness is considered "maxed
# out" for grading purposes -- chosen from observed canonical_doc_specs.json
# entries, which commonly range from 1-2 items (thin) to 15-30+ (thorough,
# e.g. Hazard Insurance, Non-QM Bank Statement Analysis Worksheet).
_GROUNDING_SPEC_COUNT_SATURATION = 10
_CONFIDENCE_BASE_LLM_UNGROUNDED = 0.65
# Missing/unrecognized source_module -- conservative fallback.
_CONFIDENCE_BASE_UNKNOWN = 0.60

# Bonus when >=2 distinct modules independently proposed this same document
# before merging (dr["_corroborating_modules"], set by
# merge_document_requests) -- two separate reasoning passes over different
# scenario facts/guideline sections landing on the same document
# independently is stronger evidence it's genuinely needed than any single
# module's unilateral call. Only meaningful for LLM-authored requests (a
# "deterministic" or "01" request's base score already reflects low
# interpretive risk regardless of how many modules also happened to ask for
# it), so this is only applied in the LLM-tier branch below.
_CONFIDENCE_CORROBORATION_BONUS = 0.05
_CONFIDENCE_CORROBORATION_MIN_MODULES = 2

# Maximum boost applied on top of the base score when every evaluated spec
# was confirmed satisfied against a real submitted document this run (see
# compute_document_confidence) -- scaled down proportionally when only some
# specs are satisfied, and not applied at all when none are (zero satisfied
# specs is the normal "not yet submitted" state, not evidence of anything
# wrong with the requirement).
_CONFIDENCE_EVIDENCE_WEIGHT = 0.15
# Flat bump when this request was actually matched to an uploaded document
# this run (document_ids non-empty) -- direct evidence the requirement is
# real and correctly identified, not a pure prediction of what might be
# needed. Still the ONLY signal used when exactly one document matched (see
# _multi_document_match_adjustment) -- there's nothing to corroborate/
# attribute against with just one document.
_CONFIDENCE_DOCUMENT_MATCH_BONUS = 0.05
# When MULTIPLE documents matched this same document_type (e.g. two Hazard
# Insurance declarations) and run_satisfaction_pass's per-spec attribution
# (_attribute_satisfied_specs) shows a satisfied spec was backed by more
# than one of them, that's independent corroboration -- stronger evidence
# than either document alone. Scales from 0 (every satisfied spec backed by
# exactly 1 document -- same as the flat bonus, no corroboration) up to this
# max (every satisfied spec backed by 2+ documents on average) on top of
# the base _CONFIDENCE_DOCUMENT_MATCH_BONUS below.
_CONFIDENCE_MULTI_DOC_CORROBORATION_BONUS = 0.05
# Counterweight to the above: a matched document that never backs ANY
# satisfied spec (per the same attribution) contributed nothing verifiable
# -- a signal the alias/type match itself may be spurious, not something to
# credit the same as a document that actually proved something. Scaled by
# the fraction of matched documents that ended up unused.
_CONFIDENCE_MULTI_DOC_UNUSED_PENALTY = 0.05

# Adjustment from dr["cross_document_checks"] (set by cross_check_satisfaction
# from tools.doc_rules.guideline_cross_reference_map's per-spec cross-
# reference requirements -- e.g. Balance Sheet's "must be consistent with
# the YTD Profit and Loss period" can only genuinely be confirmed by
# comparing THIS document's data against another document type's data).
# Unlike the plain satisfied_specifications evidence boost above (which is
# deliberately boost-only because zero satisfied specs just means "not
# submitted yet"), a cross-document check that actually ran against a real
# sibling document and came back anything other than "consistent" IS
# genuine negative evidence -- the sibling document exists and either
# doesn't line up ("inconsistent") or couldn't be automatically confirmed
# to line up ("needs_review"), unlike simply not having evidence yet. This
# is the first penalty-capable signal in the formula for exactly that
# reason: it's evidence-based, not absence-based.
#
# "missing_sibling_document" (the referenced document type was never even
# submitted this run, so there was nothing to check against) gets NO
# adjustment either way -- same absence-of-evidence reasoning as zero
# satisfied_specifications.
#
# Weights are per-check-status ratios (status_count / total_checks on this
# document), not flat per-document bonuses/penalties, so a document with
# many cross-reference specs isn't swung to the max by a single check.
_CONFIDENCE_CROSS_DOC_CONSISTENT_WEIGHT = 0.05
_CONFIDENCE_CROSS_DOC_NEEDS_REVIEW_PENALTY = 0.10
# "inconsistent" isn't produced by cross_check_satisfaction today (see its
# docstring), but is a documented possible status (tools/shared/normalize.py
# _CANONICAL_FIELDS' cross_document_checks comment) for future confirmed-
# mismatch detection -- handled here defensively so this formula doesn't
# need to change again once that lands. Weighted more heavily than
# "needs_review" since it represents a CONFIRMED mismatch, not merely an
# unconfirmed one.
_CONFIDENCE_CROSS_DOC_INCONSISTENT_PENALTY = 0.20


def _grounded_llm_base(dr: dict) -> float:
    """Graded base score for a guideline-grounded LLM-authored request
    (``dr["_guideline_grounded"]`` is truthy), within
    [_CONFIDENCE_BASE_LLM_GROUNDED_MIN, _CONFIDENCE_BASE_LLM_GROUNDED_MAX].

    Blends two signals doc_rules.apply_guideline_canonicalization stamps
    alongside ``_guideline_grounded`` (equal weight, averaged 0-1 each):

    - thoroughness: ``_guideline_spec_count`` scaled by
      ``_GROUNDING_SPEC_COUNT_SATURATION`` -- a doc_type with many resolved
      canonical specs for this scenario is more thoroughly specified than
      one with just one or two.
    - specificity: ``_guideline_specificity_ratio`` as-is (already 0-1) --
      what fraction of those specs were gated by a real, scenario-specific
      condition rather than applying unconditionally to every scenario.

    Falls back to the midpoint of the grounded range if either field is
    missing (e.g. a hand-built dict, or state captured before this grading
    was added) -- same intent as the old flat 0.85 constant, just as a
    graceful degradation rather than the normal path.
    """
    spec_count = dr.get("_guideline_spec_count")
    specificity_ratio = dr.get("_guideline_specificity_ratio")
    if spec_count is None or specificity_ratio is None:
        return (_CONFIDENCE_BASE_LLM_GROUNDED_MIN + _CONFIDENCE_BASE_LLM_GROUNDED_MAX) / 2

    thoroughness = min(spec_count / _GROUNDING_SPEC_COUNT_SATURATION, 1.0)
    quality = (thoroughness + specificity_ratio) / 2
    span = _CONFIDENCE_BASE_LLM_GROUNDED_MAX - _CONFIDENCE_BASE_LLM_GROUNDED_MIN
    return _CONFIDENCE_BASE_LLM_GROUNDED_MIN + quality * span


def _cross_document_adjustment(dr: dict) -> float:
    """Net confidence adjustment (can be negative) from this document's
    ``cross_document_checks`` (see ``_CONFIDENCE_CROSS_DOC_*`` constants for
    the reasoning). Returns 0.0 if there are no cross-document checks on
    this document at all -- most documents never have any (only specs with
    a ``cross_references`` flag in canonical_doc_specs.json get checked).

    Each check's status contributes a ratio-weighted term
    (status_count / total_checks), so a single flagged spec on a document
    with many cross-reference specs doesn't swing the result to the max
    bonus/penalty on its own.
    """
    checks = dr.get("cross_document_checks") or []
    if not checks:
        return 0.0

    total = len(checks)
    consistent = sum(1 for c in checks if c.get("status") == "consistent")
    needs_review = sum(1 for c in checks if c.get("status") == "needs_review")
    inconsistent = sum(1 for c in checks if c.get("status") == "inconsistent")

    return (
        (consistent / total) * _CONFIDENCE_CROSS_DOC_CONSISTENT_WEIGHT
        - (needs_review / total) * _CONFIDENCE_CROSS_DOC_NEEDS_REVIEW_PENALTY
        - (inconsistent / total) * _CONFIDENCE_CROSS_DOC_INCONSISTENT_PENALTY
    )


def _multi_document_match_adjustment(dr: dict) -> float:
    """Replaces the flat ``_CONFIDENCE_DOCUMENT_MATCH_BONUS`` with a graded
    signal when MULTIPLE physical documents matched this document_type
    (e.g. two Hazard Insurance declarations, two W-2s) -- built from the
    per-spec document attribution run_satisfaction_pass's
    ``_attribute_satisfied_specs`` stamps onto each
    ``satisfied_specifications`` entry (``satisfied_by_document_ids``).

    A flat "document_ids is non-empty" bonus can't distinguish a match
    where every submitted document independently helped confirm the
    requirement from one where half the "matched" documents were actually
    irrelevant (a bad alias hit that happened to satisfy nothing). This
    does, in two directions:

    - Corroboration (bonus): specs confirmed by MORE than one of the
      matched documents are stronger evidence than specs confirmed by only
      one -- e.g. two Hazard Insurance docs A and B where A alone backs
      spec "a", B alone backs spec "c"/"d", and BOTH back spec "b" together
      corroborate "b" specifically. Scaled by how far the average number of
      documents-per-satisfied-spec is above 1.0 (no corroboration at all).
    - Utilization (penalty): a matched document that never backs ANY
      satisfied spec contributed nothing verifiable to this request --
      scaled by the fraction of matched documents left unused.

    Falls back to the plain flat bonus when only one document matched
    (nothing to corroborate/attribute against), or when multiple documents
    matched but none of the satisfied specs carry usable attribution (e.g.
    zero satisfied specs, or a run that predates this feature) -- same
    "we know *a* match exists" signal as before, just not graded further.
    """
    doc_ids = dr.get("document_ids") or []
    if len(doc_ids) <= 1:
        return _CONFIDENCE_DOCUMENT_MATCH_BONUS if doc_ids else 0.0

    satisfied = dr.get("satisfied_specifications") or []
    attributed = [
        s for s in satisfied
        if isinstance(s.get("satisfied_by_document_ids"), list) and s["satisfied_by_document_ids"]
    ]
    if not attributed:
        return _CONFIDENCE_DOCUMENT_MATCH_BONUS

    avg_docs_per_spec = sum(len(s["satisfied_by_document_ids"]) for s in attributed) / len(attributed)
    corroboration_ratio = max(min(avg_docs_per_spec - 1.0, 1.0), 0.0)
    corroboration_component = corroboration_ratio * _CONFIDENCE_MULTI_DOC_CORROBORATION_BONUS

    contributing_ids: set[str] = set()
    for s in attributed:
        contributing_ids.update(s["satisfied_by_document_ids"])
    unused_count = sum(1 for d in doc_ids if d not in contributing_ids)
    utilization_penalty = (unused_count / len(doc_ids)) * _CONFIDENCE_MULTI_DOC_UNUSED_PENALTY

    return _CONFIDENCE_DOCUMENT_MATCH_BONUS + corroboration_component - utilization_penalty


def compute_document_confidence(dr: dict) -> float:
    """Deterministic confidence score (0.0-1.0) for a single document_request.

    1. Start from a base score keyed by ``source_module``:
       - ``"deterministic"`` / ``"01"``: fixed value from
         ``_CONFIDENCE_BASE_BY_SOURCE`` (low interpretive risk regardless of
         anything else).
       - any other truthy ``source_module`` ("02"-"07", an LLM-authored
         request): if ``dr["_guideline_grounded"]`` is set (specifications
         were replaced with vetted, guideline-sourced text -- see
         ``doc_rules.apply_guideline_canonicalization``), a GRADED score
         from ``_grounded_llm_base()`` reflecting how thoroughly/
         specifically that canonical coverage applies to this scenario;
         else the flat ``_CONFIDENCE_BASE_LLM_UNGROUNDED`` (nothing to
         grade against -- the doc_type isn't in the canonical library at
         all). Then, if ``dr["_corroborating_modules"]`` (set by
         ``merge_document_requests``) has >= 2 distinct entries, add
         ``_CONFIDENCE_CORROBORATION_BONUS`` -- independent agreement across
         modules is evidence the applicability call itself is more likely
         correct.
       - missing/falsy: ``_CONFIDENCE_BASE_UNKNOWN``.
    2. If at least one specification was actually confirmed satisfied
       against a real submitted document this run, boost the base score
       toward the ceiling by up to ``_CONFIDENCE_EVIDENCE_WEIGHT``,
       proportional to ``len(satisfied_specifications) / total_evaluated``
       -- real confirming evidence makes us MORE sure this requirement is
       correct. Deliberately one-directional (boost only, never a penalty):
       a document with zero satisfied specs is the normal, expected state
       for anything the borrower simply hasn't submitted yet, which says
       nothing about whether the requirement itself is correct -- it must
       stay at its base score, not be read as "uncertain".
    3. Add/subtract ``_cross_document_adjustment(dr)`` based on
       ``cross_document_checks`` (see its docstring and the
       ``_CONFIDENCE_CROSS_DOC_*`` constants). THIS CAN BE NEGATIVE -- unlike
       step 2, a cross-document check that actually ran against a real
       sibling document and came back "needs_review" or "inconsistent" is
       genuine negative evidence, not merely an absence of evidence, so
       it's the one place this formula allows a penalty.
    4. Add ``_multi_document_match_adjustment(dr)`` (see its docstring) --
       the flat ``_CONFIDENCE_DOCUMENT_MATCH_BONUS`` when 0 or 1 document
       matched this request, or a graded corroboration/utilization signal
       built from per-spec document attribution when multiple documents
       matched.
    5. Clamp to [0.05, 0.99] -- never exactly 0 or 1, so downstream
       consumers always read this as "high/low confidence" rather than a
       hard guarantee in either direction.

    NOTE: ``_guideline_grounded``, ``_guideline_spec_count``,
    ``_guideline_specificity_ratio``, and ``_corroborating_modules`` are all
    internal-only fields (never reach final output -- dropped by
    tools.shared.normalize.normalize_document_structure's field allow-list
    like every other underscore-prefixed key). Callers MUST run this
    (via assign_confidence_scores) BEFORE normalize_document_structure, or
    these signals will already be gone. See generate_final_output and
    coborrower.build_party_document_requests for the correct call order.
    ``cross_document_checks`` itself is NOT internal-only (it's a real
    output field, in _CANONICAL_FIELDS), so step 3 above works regardless
    of call order.
    """
    source_module = dr.get("source_module") or ""
    base = _CONFIDENCE_BASE_BY_SOURCE.get(source_module)
    if base is None:
        if source_module:
            base = (
                _grounded_llm_base(dr)
                if dr.get("_guideline_grounded")
                else _CONFIDENCE_BASE_LLM_UNGROUNDED
            )
            if len(dr.get("_corroborating_modules") or []) >= _CONFIDENCE_CORROBORATION_MIN_MODULES:
                base += _CONFIDENCE_CORROBORATION_BONUS
        else:
            base = _CONFIDENCE_BASE_UNKNOWN

    specs = dr.get("specifications") or []
    satisfied = dr.get("satisfied_specifications") or []
    score = base
    if satisfied:
        total_evaluated = len(specs) + len(satisfied)
        satisfied_ratio = len(satisfied) / total_evaluated
        score = base + satisfied_ratio * _CONFIDENCE_EVIDENCE_WEIGHT

    score += _cross_document_adjustment(dr)
    score += _multi_document_match_adjustment(dr)

    return round(min(0.99, max(0.05, score)), 2)


def assign_confidence_scores(document_requests: list[dict]) -> None:
    """Set ``confidence`` on every document request via
    ``compute_document_confidence``. Mutates in place.

    Call this AFTER satisfaction checking (``run_satisfaction_pass``) and
    status assignment (``assign_statuses``) have both run against the
    correct document set for the current scope -- generate_final_output
    calls it for the whole-manifest output, and
    coborrower.build_party_document_requests calls it again per party,
    since satisfied_specifications (and therefore the score) legitimately
    differs once each party is scored against only its own submitted
    documents.
    """
    for dr in document_requests:
        dr["confidence"] = compute_document_confidence(dr)


@tool
def rank_document_requests(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Rank the merged document requests by severity (HARD-STOP first),
    priority (P0 first), then category order. Assign a status to each
    based on whether the document already exists in document_inventory.
    """
    s = state or {}
    mo = s.get("module_outputs", {})
    merged: list[dict] = _as_list(mo.get("08", {}).get("merged_document_requests", []))

    # Assign status (needed vs already-submitted) from document_inventory.
    inventory: list[dict] = _as_list(s.get("document_inventory", []))
    assign_statuses(merged, inventory)

    ranked = sorted(merged, key=_sort_key)

    status_counts: dict[str, int] = {}
    for dr in ranked:
        st = dr.get("status", "unknown")
        status_counts[st] = status_counts.get(st, 0) + 1

    status_summary = ", ".join(f"{k}: {v}" for k, v in status_counts.items())
    msg = (
        f"Ranked {len(ranked)} document requests. "
        f"Status breakdown: {status_summary}."
    )

    return Command(update={
        # "rank_done" is an explicit completion marker (distinct from the
        # "ranked_document_requests" data key, which cross_check_satisfaction
        # also writes to) consumed by step_loader._gate_step_08_tools to
        # decide which STEP_08 tool to expose next — see that function's
        # module comment for the race condition this closes.
        "module_outputs": {"08": {"ranked_document_requests": ranked, "rank_done": True}},
        "messages": [ToolMessage(msg, tool_call_id=tool_call_id)],
    })


# ---------------------------------------------------------------------------
# Satisfaction cross-check helpers
# ---------------------------------------------------------------------------

_SPEC_FIELD_MAP: dict[str, list[str]] = {
    "purchase price": ["purchasePrice", "purchase_price", "salesPrice", "sales_price"],
    "fully executed": ["signed", "dateSigned", "date_signed"],
    "all signatures": ["signed", "dateSigned", "date_signed"],
    "property address": ["propertyAddress", "property_address", "fullAddress", "address1"],
    "subject property": ["propertyAddress", "property_address", "fullAddress", "address1"],
    "parties": ["buyers", "sellers", "borrowers", "applicants"],
    "buyer": ["buyers", "borrowers"],
    "seller": ["sellers"],
    "earnest money": ["earnestMoney", "emd_amount", "earnest_money"],
    "closing date": ["closingDate", "closing_date", "settlement_date"],
    "addenda": ["addenda", "amendments", "counter_offers"],
    # Credit report fields — names below match the real Tasktile Credit
    # Report (category_id 117) extraction schema (verified against actual
    # manifests), not the previously-guessed snake_case/mixed names that
    # never appear in real data (e.g. "charge_offs", "credit_scores",
    # "bureaus" as a top-level key).
    "credit score": ["scores", "credit_scores", "fico", "FicoScore", "creditScore"],
    "all borrowers": ["borrower_name", "borrowers", "applicants"],
    # Bureau names live nested inside each scores[] entry (scores[i].sourceName
    # = "TRANSUNION"/"EXPERIAN"/"EQUIFAX"), not as a top-level field, so this
    # can only confirm "some score data is present" rather than "all three
    # bureaus specifically" — best available signal without adding nested
    # traversal to _check_spec_satisfied.
    "tri-merge": ["scores", "bureaus", "experian", "transunion", "equifax"],
    "three bureaus": ["scores", "bureaus", "experian", "transunion", "equifax"],
    "tradeline": ["creditTradeLines", "tradeSummary", "tradelines", "trade_lines"],
    "payment history": ["mortgageSummary", "creditTradeLines", "tradelines", "payment_history", "mortgage_history"],
    "public record": ["publicRecords", "public_records"],
    "inquiries": ["inquiries", "credit_inquiries"],
    "disputes": ["disputes", "disputed_accounts"],
    "collections": ["collectionAccounts", "derogatoryAccounts", "derogatorySummary", "collections", "charge_offs"],
    "charge-off": ["derogatoryAccounts", "collectionAccounts", "derogatorySummary"],
    "derogatory": ["derogatoryAccounts", "derogatorySummary", "collectionAccounts"],
    "mortgage history": ["mortgageSummary", "mortgage_history", "housing_history"],
    "social security": ["ssn", "socialSecurityNumber", "social_security"],
    "vested": ["vested_parties", "vesting", "grantee"],
    "legal description": ["legal_description", "legalDescription"],
    "effective date": ["effective_date", "effectiveDate"],
    "insurer": ["insurer", "title_company", "underwriter"],
    "title insurer": ["insurer", "title_company", "underwriter"],
    # NOTE: title-context "liens" (recorded against the property, e.g. a
    # Preliminary Title Report/Grant Deed) has no dedicated field in the
    # samples seen — "exceptions" here refers to the doc-QC flags block,
    # which manifest_parser.py strips out of extracted_fields entirely
    # (see NON_ENTITY_META_KEYS), so it can never actually match; kept only
    # as a harmless placeholder until a real title-exceptions field is seen.
    "liens": ["liens", "encumbrances", "exceptions", "publicRecords"],
    "judgments": ["publicRecords", "judgments", "liens", "tax_liens"],
    "bankruptc": ["publicRecords"],
    "foreclosure": ["publicRecords"],
    "chain of title": ["chain_of_title", "title_history"],
    "borrower signature": ["signed", "dateSigned", "borrower_signed"],
    "borrower name": ["borrower_name", "borrowers", "buyers"],
    "appraised value": ["appraised_value", "appraisedValue", "marketValue"],
    "property type": ["property_type", "propertyType"],
    "comparable": ["comparables", "comparable_sales"],
    "flood zone": ["flood_zone", "floodZone"],
    "employer": ["employer", "employer_name", "company"],
    "pay period": ["pay_period", "payPeriod"],
    "tax year": ["tax_year", "taxYear"],
    "account": ["account_number", "institution", "bank"],
    "account holder": ["account_holder", "accountHolder"],
    "deposit": ["deposits", "deposit_amount"],
}


# Documents whose name signals they're a supplement to a primary agreement
# rather than the agreement itself — e.g. "Addendum to Renew Lease
# Agreement" is a renewal rider, not the "Residential Lease Agreement" it
# renews. Both commonly get classified under the SAME generic name/doc_type
# ("Rental Agreement") by the upstream manifest classifier — the only place
# the distinction survives is metadata.specificDocumentType, which
# tools/shared/manifest_parser.py passes through into extracted_fields (see
# its NON_ENTITY_META_KEYS). So this check also inspects extracted_fields,
# not just name/doc_type. This keyword check lets _find_submitted_doc
# prefer the primary document when both are present in the manifest.
_ADDENDUM_LIKE_KEYWORDS = (
    "addendum", "amendment", "rider", "renewal", "extension",
    "counteroffer", "counter offer", "counter-offer",
)


def _is_addendum_like(*texts: str) -> bool:
    return any(kw in t.lower() for t in texts if t for kw in _ADDENDUM_LIKE_KEYWORDS)


def _split_primary_fallback_docs(
    doc_type_canonical: str,
    submitted_docs: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Same matching/alias logic as _find_all_submitted_docs, but returns the
    primary and fallback (addendum-like) buckets separately instead of
    collapsing them, so callers can tell whether a match is a genuine
    primary document or only an addendum/amendment/counter-offer standing
    in for one — needed to avoid reporting a document_request as
    "satisfied_but_review_required" on the strength of a counter-offer
    alone (see run_satisfaction_pass's status-downgrade logic below).
    """
    all_names = _get_aliases(doc_type_canonical)

    primary: list[dict] = []
    fallback: list[dict] = []
    for sdoc in submitted_docs:
        name = (sdoc.get("name") or "").strip().lower()
        dtype = (sdoc.get("doc_type") or "").strip().lower()
        sdoc_names = {name, dtype, name.replace(" ", "_"), dtype.replace("_", " ")}
        if not (all_names & sdoc_names):
            continue
        specific_type = str((sdoc.get("extracted_fields") or {}).get("specificDocumentType") or "")
        if _is_addendum_like(name, dtype, specific_type):
            fallback.append(sdoc)
            continue
        primary.append(sdoc)

    return primary, fallback


def _find_all_submitted_docs(
    doc_type_canonical: str,
    submitted_docs: list[dict],
) -> list[dict]:
    """Find ALL submitted docs matching the canonical document_type (not just
    the first), including alias lookups from _DOCTYPE_ALIASES.

    A spec can require evidence that spans multiple physical documents of
    the same type — e.g. "most recent 2 years W-2 forms" when two separate
    W2 files (one per tax year) were submitted, or multiple paystubs that
    weren't pre-merged into a single coverage window. Returning every match
    (instead of just one) lets the satisfaction check reason over the full
    set instead of silently only ever seeing one year/period.

    Same addendum precedence rule as before: addendum/amendment/rider/
    renewal-like matches are excluded unless they're the only candidates
    (a full agreement should win over an addendum when both exist).
    """
    primary, fallback = _split_primary_fallback_docs(doc_type_canonical, submitted_docs)
    return primary or fallback


def _find_submitted_doc(
    doc_type_canonical: str,
    submitted_docs: list[dict],
) -> dict | None:
    """Find a single representative submitted doc matching the canonical
    document_type. Kept for callers that only need one match (e.g. pulling
    identity fields off the 1003) — see _find_all_submitted_docs for the
    multi-document-aware version used by the satisfaction pass.
    """
    matches = _find_all_submitted_docs(doc_type_canonical, submitted_docs)
    return matches[0] if matches else None


def _submitted_doc_ids(sdoc: dict) -> list[str]:
    """Return the physical document UUID(s) for a matched submitted doc.

    Prefers ``document_ids`` (a merged doc — e.g. combined paystubs — spans
    several files); falls back to a single ``document_id``/``id``.
    """
    ids = sdoc.get("document_ids")
    if isinstance(ids, list) and ids:
        return [str(i) for i in ids if i]
    one = sdoc.get("document_id") or sdoc.get("id")
    return [str(one)] if one else []


def _spec_text(spec: Any) -> str:
    """Extract the text content from a spec (string or dict)."""
    if isinstance(spec, str):
        return spec
    if isinstance(spec, dict):
        return spec.get("text") or spec.get("specification") or spec.get("description") or str(spec)
    return str(spec)


# ---------------------------------------------------------------------------
# Deterministic guard against hallucinated subject-property addresses
# ---------------------------------------------------------------------------
#
# Some module prompts (e.g. Flood Hazard Determination / Verification of
# Mortgage in module 04) occasionally invent a specific, plausible-looking
# but entirely fabricated property address/city when generating spec text,
# instead of grounding on the loan's actual scenario_summary.property —
# observed on real reruns of the SAME input producing a fake street address
# ("16533 Rayen St, North Hills, CA 91343") that doesn't exist anywhere in
# the loan file, while scenario_summary.property.address stayed correct the
# whole time. Prompt wording can't reliably prevent this (same class of
# problem as the tradeline/mortgage-history backstop above), so this scrubs
# every spec/reason string against the authoritative address after the fact
# and rewrites anything that doesn't match, rather than trusting free-text
# generation to always get a specific factual detail right.
_STREET_SUFFIX_ALT = (
    r"street|st|avenue|ave|road|rd|drive|dr|court|ct|lane|ln|boulevard|blvd|"
    r"way|place|pl|circle|cir|terrace|ter|highway|hwy|parkway|pkwy|loop|"
    r"trail|trl"
)
# A full street address: house number + street name/suffix, optionally
# followed by a city and/or "ST #####" state+zip. Suffix alternation is
# word-bounded on both sides — without it, short abbreviations like "st"/
# "rd"/"ter"/"way" match as substrings inside ordinary words ("statements",
# "greater", "highway"), which would otherwise mangle unrelated specs.
_FULL_ADDRESS_RE = re.compile(
    r"\d+\s+[A-Za-z0-9.\-' ]+?\s+\b(?:" + _STREET_SUFFIX_ALT + r")\b\.?,?"
    r"(?:\s+[A-Za-z .\-]+,)?(?:\s+[A-Z]{2}\s*\d{5}(?:-\d{4})?)?",
    re.IGNORECASE,
)
# A bare "(City, ST)" parenthetical, e.g. "(North Hills, CA)".
_CITY_STATE_PAREN_RE = re.compile(r"\(\s*([A-Za-z .\-]+?)\s*,\s*([A-Z]{2})\s*\)")


def _normalize_addr_token(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def _scrub_spec_text_address(text: str, correct_line: str, correct_city: str) -> str:
    """Replace any full street-address-like substring, or any "(City, ST)"
    parenthetical, in `text` that doesn't match the loan's actual subject
    property with the correct address/city. Specs that already reference
    the correct address, or reference no address at all, are returned
    unchanged."""
    if not text:
        return text
    result = text
    if correct_line:
        correct_norm = _normalize_addr_token(correct_line)

        def _replace_full(m: "re.Match[str]") -> str:
            matched_norm = _normalize_addr_token(m.group(0))
            # Loose containment: if the correct address's own normalized
            # token appears inside the match (or vice versa for a partial
            # quote), it's the real address — leave it alone. Otherwise this
            # is a fabricated address masquerading as this property's.
            if correct_norm[:12] and (
                correct_norm[:12] in matched_norm or matched_norm[:12] in correct_norm
            ):
                return m.group(0)
            return correct_line

        result = _FULL_ADDRESS_RE.sub(_replace_full, result)
    if correct_city:
        def _replace_city(m: "re.Match[str]") -> str:
            city, state = m.group(1), m.group(2)
            if city.strip().lower() == correct_city.strip().lower():
                return m.group(0)
            return f"({correct_city}, {state})"

        result = _CITY_STATE_PAREN_RE.sub(_replace_city, result)
    return result


def _scrub_item_address(item: Any, correct_line: str, correct_city: str) -> tuple[Any, bool]:
    """Apply _scrub_spec_text_address to a spec/reason item (string or
    dict). Returns (possibly-new item, changed?)."""
    if isinstance(item, str):
        new = _scrub_spec_text_address(item, correct_line, correct_city)
        return new, new != item
    if isinstance(item, dict):
        for key in ("text", "specification", "description"):
            val = item.get(key)
            if isinstance(val, str):
                new = _scrub_spec_text_address(val, correct_line, correct_city)
                if new != val:
                    item = dict(item)
                    item[key] = new
                    return item, True
                return item, False
    return item, False


def _scrub_hallucinated_addresses(
    document_requests: list[dict],
    scenario_summary: dict,
) -> int:
    """Deterministically correct any fabricated subject-property address
    that slipped into generated spec/reason text, across every document
    request's specifications/satisfied_specifications/reasons_needed.
    Mutates document_requests in place. Returns the number of strings
    rewritten."""
    prop = (scenario_summary or {}).get("property") or {}
    address = (prop.get("address") or "").strip()
    city = (prop.get("city") or "").strip()
    state = (prop.get("state") or "").strip()
    zip_code = (prop.get("zip") or "").strip()
    if not address and not city:
        return 0
    state_zip = " ".join(p for p in (state, zip_code) if p)
    correct_line = ", ".join(p for p in (address, city, state_zip) if p)

    rewritten = 0
    for dr in document_requests:
        for list_key in ("specifications", "reasons_needed"):
            items = _as_list(dr.get(list_key, []))
            if not items:
                continue
            new_items = []
            changed_any = False
            for item in items:
                new_item, changed = _scrub_item_address(item, correct_line, city)
                new_items.append(new_item)
                if changed:
                    changed_any = True
                    rewritten += 1
            if changed_any:
                dr[list_key] = new_items

        satisfied = _as_list(dr.get("satisfied_specifications", []))
        if not satisfied:
            continue
        new_satisfied = []
        changed_any = False
        for entry in satisfied:
            new_entry, changed = _scrub_item_address(entry, correct_line, city)
            new_satisfied.append(new_entry)
            if changed:
                changed_any = True
                rewritten += 1
        if changed_any:
            dr["satisfied_specifications"] = new_satisfied

    return rewritten


def _has_real_data(val: Any) -> bool:
    """Return True if val contains actual extracted evidence, not just an
    empty/placeholder shell.

    Tasktile extractors often emit a list with one stub item (every leaf
    value null) when a report section is detected but nothing inside it
    could be parsed — e.g. a Credit Report's "publicRecords":
    [{"name": null, "status": null, "statusDate": null, "publicRecordType":
    null}]. A naive `val not in (None, "", [])` check treats that as
    "present" (it's a non-empty list) even though there's zero real
    evidence — that's a false positive, not a satisfied spec.
    """
    if val is None or val == "" or val == []:
        return False
    if isinstance(val, dict):
        return any(_has_real_data(v) for v in val.values())
    if isinstance(val, list):
        return any(_has_real_data(item) for item in val)
    return True


def _is_all_null(val: Any) -> bool:
    """True if val is None/"" , or a dict/list composed entirely (recursively)
    of None/"" leaves. Used by _is_confirmed_none_found below — distinct from
    _has_real_data's "is this a stub" check because it must also match a bare
    None/"" leaf, not just container shells."""
    if val is None or val == "":
        return True
    if isinstance(val, dict):
        return all(_is_all_null(v) for v in val.values())
    if isinstance(val, list):
        return all(_is_all_null(item) for item in val)
    return False


# Adverse-item list fields where a present-but-all-null entry is a legitimate
# "this section was evaluated and there is nothing to report" signal, not an
# extraction failure — e.g. a clean borrower's Credit Report genuinely has no
# public records or collection accounts, and the Tasktile extractor still
# emits one placeholder object (every leaf null) for the section rather than
# an empty list. Deliberately scoped to fields where "confirmed none" is a
# real, common, valid outcome — NOT applied broadly to every field, since for
# something like a credit score a null value means the extraction failed
# (every borrower has a score), not that the score has been confirmed absent.
#
# mortgageSummary/creditTradeLines are included here on the assumption that
# extraction is trustworthy: a null-stub entry is treated as "confirmed no
# mortgage tradelines / no itemized tradeline detail to report" rather than
# an extraction gap, even though (unlike public records) a real credit score
# technically implies at least some underlying tradeline data exists. This
# is a deliberate simplification — see tools/merger_tools.py history/PR
# discussion for the tradeoff if that assumption ever needs revisiting.
#
# NOTE: inquiries/credit_inquiries are deliberately EXCLUDED here. Unlike
# public records/collections/derogatory (an open-ended "were there ever
# any" question), inquiry specs are recency-qualified ("within the most
# recent 90 days") — a null-stub inquiries entry has no dates in it, so on
# its own it cannot confirm there were no inquiries IN THAT WINDOW
# specifically (vs. the extractor simply failing to parse a real inquiry).
# Instead, the satisfaction prompt (_SATISFACTION_INSTRUCTIONS below) satisfies
# inquiry specs off the credit report's `reportIssued` date — the same
# evidence used for "must be dated within allowable recency window" — since
# a recently-issued report's inquiry section reliably reflects the most
# recent 90 days regardless of whether it's populated or empty.
_CONFIRMED_NONE_FIELDS = {
    "publicrecords", "public_records", "collectionaccounts", "collections",
    "derogatoryaccounts", "derogatorysummary", "charge_offs", "disputes",
    "disputed_accounts", "mortgagesummary", "mortgage_history", "housing_history",
    # "credittradelines"/"trade_lines"/"tradelines" intentionally removed —
    # see _apply_tradeline_mortgage_backstop's docstring (same rationale
    # applies here): every real credit report has at least some tradeline
    # data, so an empty/null-stub tradelines field means extraction likely
    # failed, not that the report is confirmed clean. Treating it as
    # "confirmed none" was a false positive (engine accuracy report, 17 Nov
    # 2026, PC-12).
}


def _is_confirmed_none_found(fname: str, val: Any) -> bool:
    """True when val is EITHER a bare empty list/dict, OR a non-empty
    list/dict for one of the known adverse-item fields where every leaf
    value inside it is null/empty — i.e. the document explicitly reports
    zero items of that type, which SATISFIES a spec asking to "identify"/
    "show" those items (a confirmed clean result answers the question just
    as validly as a populated list would), rather than being treated as
    missing/unusable data. Different extractions emit either shape (bare
    [] vs. a null-stub placeholder entry) for the same real-world outcome,
    so both must be recognized identically — only a field that's entirely
    ABSENT (the key doesn't exist at all) is treated as missing.
    """
    if fname.lower() not in _CONFIRMED_NONE_FIELDS:
        return False
    if val is None or val == "":
        return False
    if val == [] or val == {}:
        return True
    return _is_all_null(val)


def _check_spec_satisfied(
    spec: Any,
    extracted_fields: dict,
) -> str | None:
    """If the spec is satisfied by extracted_fields, return a reason string.
    Returns None if not satisfied."""
    text_lower = _spec_text(spec).lower()
    ef_keys_lower = {k.lower() for k in extracted_fields}

    for keyword, field_names in _SPEC_FIELD_MAP.items():
        if keyword not in text_lower:
            continue
        for fname in field_names:
            if fname.lower() in ef_keys_lower:
                val = None
                for real_key in extracted_fields:
                    if real_key.lower() == fname.lower():
                        val = extracted_fields[real_key]
                        break
                if _has_real_data(val):
                    return (
                        f"Dropped — submitted document contains {fname} "
                        f"field confirming this requirement is present"
                    )
                if _is_confirmed_none_found(fname, val):
                    return (
                        f"Dropped — submitted document's {fname} field is present "
                        f"with empty data, confirming none found and satisfying "
                        f"this requirement with a clean result"
                    )
    return None


# ---------------------------------------------------------------------------
# LLM-based spec satisfaction check
# ---------------------------------------------------------------------------

_CACHE_CONTROL = {"type": "ephemeral"}


def _with_cache_breakpoint(message):
    """Return a copy of *message* with an Anthropic prompt-caching breakpoint
    on its last content block (``cache_control: {"type": "ephemeral"}``).

    Added 2026-11-12, mirroring the identical helper already proven in
    agent.py's main orchestrator (~43% cost reduction there -- see its
    docstring for the full rationale/measurement). This is a SEPARATE copy
    rather than an import from agent.py to avoid a circular import (agent.py
    imports ALL_TOOLS, which pulls in this module). Applied to
    _llm_check_specs below, whose static ~6,000-token instructional prompt
    (_SATISFACTION_INSTRUCTIONS) was previously being resent at FULL PRICE
    on every single call -- and this function runs once PER document_request
    (20-30+ times in a typical run, x2 for the co-borrower pass), making it
    the single largest untouched source of repeated-boilerplate cost in the
    pipeline. Harmless no-op for the gpt-5-mini/OpenAI branch (unrecognized
    dict key passed through unchanged, not honored) -- only the Claude
    branches (direct Anthropic and OpenRouter->Claude) actually cache it.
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


# Static rubric/instructions for _llm_check_specs -- IDENTICAL on every call,
# every run (no .format() placeholders at all). Split out from the per-call
# variable content (doc type, extracted fields, reference block, specs) in
# _SATISFACTION_VARIABLE_TEMPLATE below specifically so it can be sent as its
# own SystemMessage with a cache_control breakpoint -- see
# _with_cache_breakpoint's docstring above for why this matters.
_SATISFACTION_INSTRUCTIONS = """\
You are a mortgage document reviewer. A borrower has submitted a mortgage-related
document (its type is given below, under "Document Type").
Below are the extracted fields from that document, and a list of specifications that
the document must satisfy.

For each specification, determine if the extracted fields provide evidence that the
requirement is met. A spec is "satisfied" if the extracted data confirms the requirement
is present — even partially. Be reasonably lenient: if the document type matches and
relevant fields exist (even with limited data), the requirement to OBTAIN/PROVIDE
the document itself is satisfied.

Apply this leniency DELIBERATELY, not just by default, on Appraisal Report, Flood
Hazard Determination, and Title Commitment specifically (ticket 4277): these three
document types have repeatedly ended up with almost every one of their specs left
unsatisfied even when a real, data-rich copy of the document was submitted and
linked — do not let the sheer number or legalistic phrasing of their specs push you
toward leaving them unsatisfied by default. Before marking any of their specs
unsatisfied, actively look across ALL of the extracted fields you were given (not
just an exact-name field match) for data that plainly answers it — e.g. an address
field anywhere in the extraction can satisfy a "property address must be shown"
spec, a value/amount field can satisfy a "must state the appraised value"/"must
state the loan amount" spec, a names/parties field can satisfy a "must name the
insured/borrower" spec, a dates field can satisfy an "effective/issue date" spec —
even if the field's own key name doesn't literally match the spec's wording. Only
leave a spec on one of these three document types unsatisfied when you genuinely
cannot find ANY field, under any reasonable reading of the extraction, that speaks
to it.

However, do NOT mark a spec as satisfied if:
- The relevant extracted field is completely MISSING/absent from the extracted fields
- There is genuinely no evidence in the fields for that requirement

EXCEPTION — confirmed-clean adverse-item fields: for fields like publicRecords,
collectionAccounts, derogatoryAccounts/derogatorySummary, disputes,
mortgageSummary, and creditTradeLines, EITHER a bare empty list/array (e.g. [])
OR a present entry (or entries) where every value is null/empty are treated the
SAME WAY — as "confirmed clean," NOT as a missing field. Different credit
report extractions emit one or the other shape for the exact same real-world
outcome (no items of that type found), so both must be handled identically.
This means the credit report explicitly evaluated that section and found
NOTHING to report (e.g. a borrower with no bankruptcies/judgments/liens/
foreclosures, no collections/charge-offs, no existing mortgage tradelines, or
no tradeline/payment-history detail beyond what the report captured). That IS
a satisfying answer for specs like "must show public records including
bankruptcies, judgments, liens, foreclosures", "must identify any collections,
charge-offs, or derogatory accounts", "must certify public record searches
for each city where the borrower resided in the last 2 years", "must show
mortgage history for subject property and any other owned properties", or
"must include complete tradeline details showing payment history" — mark
these satisfied with a reason like "Confirmed clean — the field is present
with empty data, indicating none were found on this credit report." This
applies even when the spec's wording asks for a per-city/per-jurisdiction
breakdown of the search, or a per-property mortgage breakdown — do NOT
require a separate address-history/city-by-city or per-property field to
confirm that; an empty/null-stub field on its own is sufficient, since the
report's corresponding section inherently covers the search/history
regardless of which cities or properties it spans. You MUST use the exact
phrase "empty data" in the reason text for this case — do NOT use the words
"null", "null entries", or "no entries" instead. Only treat it as unsatisfied
if the field is entirely absent from the extracted fields (the key itself
doesn't exist at all — not present as an empty list, not present as a
null-stub entry, just missing outright).

Concretely, a `publicRecords` field shaped like
`[{"name": null, "status": null, "statusDate": null, "publicRecordType": null}]`
(a single list entry where every value is null) IS the confirmed-clean case
described above, not a partial or incomplete field — do not withhold
satisfaction on this exact shape just because the spec's wording asks for a
per-city search, a certification, or any other specific framing; the
null-stub entry itself is the confirmation that the search ran and found
nothing.

INELIGIBLE-TRADELINE specs (e.g. "Credit lines on which the borrower is not
obligated to make payments on are ineligible tradelines"): use each entry's
`ecoa` field inside `creditTradeLines` (standard codes: "B"=Borrower,
"C"=Co-Borrower, "J"=Joint, "U"=Undesignated, "A"=Authorized User,
"P"=Participant, "S"=Co-signer, "M"=Maker). A tradeline is "ineligible"
under this spec ONLY when its `ecoa` is "A" (Authorized User) or "P"
(Participant) — the two codes that mean the borrower has no payment
obligation on that account. If every tradeline's `ecoa` is "B", "C", "J",
"S", or "M" (the borrower, or someone equally obligated, is on the hook for
all of them), there are no ineligible tradelines for this spec to flag at
all — mark it satisfied with a reason like "All N tradelines show ECOA code
B (Borrower) or another obligated code, so none are ineligible under this
spec." If one or more tradelines DO show "A"/"P", only mark satisfied if the
extracted fields also show that account excluded from qualifying
calculations; otherwise leave unsatisfied. If the `creditTradeLines` field
is itself absent entirely, leave this spec unsatisfied — there's no basis to
confirm either way.

IMPORTANT — credit INQUIRIES specs (e.g. "must show inquiries within the most
recent 90 days") do NOT use the confirmed-clean/empty-data exception above.
Do NOT rely on the `inquiries`/`credit_inquiries` array's own contents to
satisfy these — a present-but-null inquiries entry has no dates in it, so it
cannot on its own confirm there were no inquiries specifically within that
window. Instead, use the credit report's `reportIssued` date (the SAME field
used to satisfy "must be dated within allowable recency window per Age of
Documentation Policy") as the basis: if `reportIssued` is present and recent
enough to satisfy that recency spec, that same recency is sufficient evidence
that the report's inquiry section reflects the most recent 90 days as of the
report date — mark the inquiries spec satisfied too, with a reason like
"Report issued on the reportIssued date is within the most recent 90 days,
so the inquiries section (whether populated or empty) reflects that window"
(include the actual issue date value in your reason text), using "empty
data" instead of "null"/"no entries" if the inquiries array itself has no
real entries. If `reportIssued` is missing entirely, or the report is
stale/outside the recency policy window, leave the inquiries spec
unsatisfied — there is no basis to confirm the 90-day window either way.

BUSINESS PURPOSE / OCCUPANCY CERTIFICATION specs — on a "Borrower
Certification as to Business Purpose" (or equivalently named Business
Purpose & Occupancy Affidavit) document: a spec declaring "the property is,
or will be, for commercial business or investment purpose only" and a
SEPARATE-SOUNDING spec requiring "the property must not and cannot be
occupied by a borrower, any member of the borrower's LLC, or any family
member" are two halves of the exact same attestation — every genuine
document of this type exists specifically to make BOTH statements together,
they are not independently true or false on a real submission. If the
extracted fields confirm the document is present, correctly categorized as
this document type, and signed by the borrower, treat both specs the SAME
way (both satisfied, each with its own reason citing the signature and
document-type match) — do not apply leniency to one phrasing and strictness
to the other just because one spec's wording more literally echoes "sign to
declare" language.

DOCUMENT-TYPE/FORM specs — e.g. "Acceptable forms: Driver's License, Passport,
State ID, Military ID": the extracted fields object may include a
`_submittedDocumentCategory` key giving the CLASSIFIED form of the document
the borrower actually submitted (e.g. "Drivers License", "US Passport",
"State ID Card", "Military ID"), separate from the general document TYPE
being requested (e.g. "Government-Issued Photo ID"). Use this key ONLY to
confirm which acceptable form was submitted — match it against the spec's
list of acceptable forms leniently (ignore apostrophes/spacing/case, e.g.
"Drivers License" satisfies "Driver's License"; "State Identification Card"
satisfies "State ID"). Mark the spec satisfied with a reason like "Submitted
document is classified as a Drivers License, which is an acceptable form of
government-issued photo ID." If `_submittedDocumentCategory` is absent, or it
names a form NOT on the spec's acceptable list, leave the spec unsatisfied.

NAME-MATCHING specs — e.g. "Must display full legal name matching loan
application", "name matches the loan application", or any spec comparing a
person's name on the submitted document against a borrower's name (whether
from the reference data below or from the document's own extracted fields):
apply the SAME leniency consistently for every borrower/party, not just some
of them. In particular:
- A middle name spelled out in full on one side and abbreviated to a single
  initial on the other are a MATCH as long as that initial is the first
  letter of the full middle name (e.g. "MERYL ROSE GOLDBERG" matches "Meryl R
  Goldberg"; "MICHAEL JOHN KELLY" matches "Michael J Kelly"). Do not require
  the middle name to be spelled out identically, or require an initial to be
  spelled out, on either side.
- A missing middle name/initial on one side when the other side has one is
  still a match on first + last name alone (the middle name is not required
  to be present at all for the spec to be satisfied).
- Minor formatting differences (case, punctuation, suffixes like Jr./Sr./III,
  extra whitespace) never count as a mismatch.
- Only treat it as a genuine mismatch when the FIRST or LAST name itself is
  substantively different (not just abbreviated/absent) from every
  borrower/party the spec could reasonably refer to.
Apply this identically regardless of whether the person being checked is the
primary borrower, a co-borrower, or any other party — the same name-match
leniency must produce the same outcome for equivalent abbreviation patterns
across all borrowers on the same file.

CREDIT REFERENCES specs — e.g. "Must include verification of all credit
references on loan application": the credit report itself has no field that
says "these are all the borrower's declared creditors" — that list only
exists on the loan application. When reference data is provided, it may
include `loan_facts.liability_holders_on_application` — the creditor/holder
names (e.g. "ROCKET MTG", "ONITY MORTGAGE CORPORA") the borrower declared as
liabilities on their loan application. Cross-check those names against the
credit report's OWN tradeline lender names (e.g. `creditTradeLines[].lender.
name`, or any per-account creditor-name field actually present in the
extracted fields) — fuzzy-match leniently (abbreviations, punctuation,
suffixes like "CORP"/"INC"/"NA" don't need to match exactly; "ROCKET MTG"
satisfies "Rocket Mortgage"). Mark satisfied ONLY if the credit report's own
tradeline data actually contains real (non-null) lender names that you can
compare against — AND ALL declared liability holders (M of M, 100%) are
found among them — with a reason like "Credit references verified — all M
declared liability holders (e.g. Rocket Mortgage, Onity Mortgage) are
confirmed present on the report's own tradelines." A partial or majority
match (e.g. 3 of 4, or 5 of 6) is NOT sufficient: if even ONE declared
liability holder on the loan application is missing from the credit report's
tradelines, leave the spec UNSATISFIED. If the credit report's tradeline
fields are null/empty/placeholder-only (no real lender names extracted at
all), there is nothing to compare against — leave the spec unsatisfied; do
NOT apply the confirmed-clean/empty-data exception here, since this spec
asks you to VERIFY specific named references are present, not to confirm an
adverse-item section is empty. Likewise leave it unsatisfied if
`liability_holders_on_application` isn't provided at all.

FLOOD ZONE / SFHA specs — e.g. "Flood insurance is required when property is
located in a Special Flood Hazard Area (SFHA), Coastal Barrier System
(CBRS), or Otherwise Protected Area (OPA)" or "Appraisal report must
accurately reflect the flood zone": Flood Certification / Flood Hazard
Determination extracted metadata typically does NOT include a flood-zone or
SFHA indicator field. NEVER assume or infer that the property is "not in a
Special Flood Hazard Area" merely because no flood zone or SFHA value appears
in the metadata. If the expected flood-zone / SFHA / CBRS / OPA determination
value is not explicitly present in the extracted fields, default to marking
the spec UNSATISFIED so downstream OCR review can inspect the document.

BUSINESS-OWNERSHIP / CPA LETTER specs — e.g. "Ownership must be documented
via CPA letter, Operating Agreement, or equivalent", "Must verify borrower
has minimum 25% ownership of business", or "Balance must be multiplied by
borrower ownership percentage unless letter provided from other owners
granting full access": a self-employed borrower's business bank statement
extracted fields never carry an ownership-percentage field themselves — that
gets documented on a SEPARATE physical document (a CPA letter or Operating
Agreement) submitted alongside the bank statement, and it may be included
here as an additional entry in the extracted fields (identifiable by its
`_submittedDocumentCategory` label naming a CPA letter, Operating Agreement,
or similar) — see `_names_in_fields`/`_find_ownership_companion_fields`,
which already scoped/matched that companion document to this SAME borrower
before it ever reached you, so its mere PRESENCE here is the confirmation
you need:
- If such a companion document is present: mark "Ownership must be
  documented via CPA letter, Operating Agreement, or equivalent" satisfied
  with a reason like "Ownership documented via the submitted CPA letter for
  this borrower." Also mark "Must verify borrower has minimum 25%
  ownership of business" satisfied — the CPA letter/Operating Agreement IS
  the guideline-accepted way to verify ownership, even when it doesn't state
  an exact percentage figure; do not require a numeric percentage field to
  exist. Also mark "Balance must be multiplied by borrower ownership
  percentage unless letter provided from other owners granting full access"
  satisfied — the presence of this letter fulfills the "unless a letter is
  provided" branch, so no percentage multiplication is required.
- The SAME companion document also satisfies EVERY spec asking the
  statement to show the account in the borrower's own name/ownership when
  the account holder is actually a business name — regardless of exact
  wording. This covers "must show account holder name matching borrower or
  business name", "must show borrower name as account holder", "must show
  account ownership in borrower name", "must show clear account ownership by
  borrower", and any other phrasing of "the account must be shown as
  belonging to the borrower." Do NOT treat these as distinct unresolved
  requirements just because the bank statement itself displays a business
  name instead of the borrower's personal name — a business bank account
  showing the BUSINESS as account holder is normal and expected; the
  companion ownership document is precisely what closes the gap between
  "business name on the statement" and "this business belongs to the
  borrower." Mark ALL such specs satisfied once the companion document
  confirms the connection — most strongly when it explicitly states the
  borrower's name, the business name, and an ownership stake (e.g. "Mr.
  Pisa owns 100% of Westchester Jewelry Inc."), but even a companion
  document that only lists the borrower as a signatory/preparer-client
  without stating a percentage is still sufficient (see the "minimum 25%
  ownership" handling above — presence of the letter itself is the accepted
  verification path). Use a reason like "Account holder 'WESTCHESTER JEWELRY
  INC' is the borrower's own business per the submitted CPA letter, which
  states William Pisa owns 100% of Westchester Jewelry Inc — satisfies the
  requirement to show the account in the borrower's name/ownership."
- If no such companion document is present among the extracted fields, leave
  all of these specs unsatisfied — there is no evidence path without it.
- Apply every rule above IDENTICALLY for the primary borrower and for a
  co-borrower — do not satisfy "must show borrower name as account holder"
  for one party's copy of this bank statement request while leaving an
  equivalent-meaning spec (e.g. "must show account holder name matching
  borrower or business entity") unsatisfied for the other party's copy of
  the SAME requirement, or vice versa. If a companion ownership document
  covers both borrowers (e.g. a joint CPA letter naming both spouses), mark
  ALL of this spec family satisfied for BOTH parties' bank statement
  requests, not just one.

ASSIGNMENT-OF-CONTRACT specs — e.g. "Must confirm no assignment of contract
unless to borrower's own entity": there is no dedicated "assignment" field on
a purchase-contract extraction, so do NOT look for one. Instead, reuse the
SAME buyer-identity comparison you would use for a "buyer name matches the
loan application" spec (see the reference data below, when provided): if the
contract's buyer name(s) match the borrower(s) in the reference data, that
itself proves no assignment to a third party occurred — mark this spec
satisfied with a reason like "Buyer of record (<name>) matches the borrower
on the loan application; no assignment to a third party is evidenced." Only
leave it unsatisfied if the contract's buyer name does NOT match the borrower
AND there is no reference/extracted data confirming the buyer is an entity
actually owned by that borrower — do not guess entity ownership from name
similarity alone (e.g. a company name merely containing the borrower's
surname is not sufficient evidence of ownership; that needs manual review via
separate entity documentation). If no reference data is provided at all for
this check, leave the spec unsatisfied rather than guessing.

1099 INCOME specs — the following apply specifically to a 1099 income
document request:
- "1099 income documentation is limited to individual borrowers... who are
  not the business owner of the entity issuing the 1099" and "Self-employed
  borrowers who are business owners paying their own earnings via a 1099 are
  not eligible to use this income documentation type": there is no
  companion-document ownership check wired up for 1099s (unlike the
  BUSINESS-OWNERSHIP/CPA-LETTER handling above, which only applies to bank
  statements). Do NOT attempt to infer or guess whether the borrower owns
  the issuing/payer entity — there is no reliable evidence path for that
  from the 1099 form alone. Treat these two specs as satisfied by the mere
  presence of a valid, readable 1099 form for this borrower, with a reason
  like "Valid Form 1099 present for this borrower; this document type's
  eligibility is a program-level determination made upstream, not something
  the submitted 1099 form itself can independently confirm or refute."
- "If the most recent 1099 is more than 90 days from the Note Date, one of
  the following must be provided: evidence of year-to-date earnings...":
  the loan file in this pipeline is a pre-closing/underwriting snapshot and
  never carries a literal, signed Note Date (the Note is signed at closing,
  after this stage) — `loan_facts` will never contain a `note_date` field
  as such. HOWEVER, as of 15 Dec 2026, `loan_facts.closing_date` (when
  present) IS a real, scheduled ClosingDate from the loan's own MISMO
  export — the Note is dated at closing, so this is an acceptable stand-in
  for the 90-day comparison; do the math against it. Do NOT substitute any
  OTHER date (application-signed date, received date, `closing_date_
  estimated`, etc.) as a stand-in for the Note Date — only `loan_facts.
  closing_date` specifically is authorized for this. Default this spec to
  unsatisfied/needs-review unless EITHER (a) `loan_facts.closing_date` is
  present and the 90-day math against it passes, or (b) the borrower
  separately submitted one of the listed YTD-evidence documents (YTD bank
  statements, employer YTD wage printout, or a Verification of Employment
  with YTD income) among the extracted fields — evaluate against THAT
  companion document if present, otherwise leave unsatisfied with a reason
  noting the Note Date isn't determinable at this stage of the file.
- "Must match the income source and amount reported on the loan
  application": when reference data is provided, `loan_facts.
  income_sources_on_application` is the 1003-declared income breakdown — a
  list of `{{employer, self_employed, monthly_amount, income_type}}` entries
  built from the loan file's own CURRENT_INCOME_ITEM/EMPLOYER data. Compare
  the 1099's payer name against each entry's `employer` (same fuzzy-match
  leniency as NAME-MATCHING specs above — abbreviations/punctuation
  differences don't count as a mismatch), AND compare the 1099's reported
  compensation amount against that matched entry's `monthly_amount` (a 1099
  is an ANNUAL total, so compare against `monthly_amount * 12` — allow
  reasonable variance rather than requiring an exact match, since 1099
  income legitimately fluctuates year to year and the 1003 figure is
  typically an averaged/projected monthly amount). Mark satisfied only when
  BOTH the source name and the amount are reasonably consistent, with a
  reason citing both the matched employer/payer and the compared amounts
  (e.g. "Payer 'Astrya Global' matches the 1003-declared income source; 1099
  compensation of $40,020 is consistent with the declared $33,347/mo
  ($400,164/yr)."). If `income_sources_on_application` is not provided, or
  no entry's employer name plausibly matches the 1099's payer, fall back to
  name-only matching against the borrower/application identity (as before)
  and note in the reason that the dollar amount could not be cross-checked
  because no income breakdown was available — do not mark it satisfied on
  amount grounds you cannot actually support.

MISPLACED BANK-STATEMENT specs — occasionally a bank-statement-worded spec
(e.g. "Must provide 12 consecutive months of business bank statements from
the same account", "Must reflect the most recent months available with the
most recent statement within 90 days of Note Date") ends up attached to a
document request whose document type is something else entirely — most
commonly Purchase Contract — due to an upstream merge/classification
mistake. You can recognize this case: the spec talks about bank statements,
deposits, account balances, or transaction history, but the extracted fields
you were given are clearly for a DIFFERENT document (e.g. a purchase
contract's buyer/seller/price/closing-date fields). When this happens, look
for an ADDITIONAL entry among the extracted fields whose
`_submittedDocumentCategory` names a Bank Statement — see
`_find_bank_statement_companion_fields`, which already pulled in every
submitted Bank Statement for exactly this situation — and evaluate the
bank-statement-worded spec against THAT companion's fields, never against
the purchase contract's (or other host document's) own fields. Apply the
same evidence standard you'd use for a real Bank Statement request (e.g. a
statement period covering the required date range satisfies "12 consecutive
months" style specs; do not require the companion to be a perfect match if
the guideline's evidence bar is otherwise met). If NO Bank Statement
companion is present among the extracted fields, leave the spec unsatisfied
— there is no evidence path without it, and do not use the host document's
own fields (e.g. purchase price, closing date) as a substitute, since they
have no bearing on a bank-statement requirement.

PERIOD-COVERAGE specs (ticket 4276) — specs that require a CONTINUOUS span of
time to be covered by multiple documents of the same type (e.g. "Most recent
30 days of paystubs must be provided", "12 consecutive months of bank
statements must be provided"):
- A merged Paystub entry's extracted fields may carry `pay_periods` (a list
  of each contributing stub's own {from, to} dates) and `coverage_gaps` (a
  list of {gap_start, gap_end, gap_days} entries already computed
  deterministically from those same dates — see
  tools.shared.manifest_parser._merge_paystubs). If `coverage_gaps` is
  present and non-empty, the 30-day/period-coverage spec is NOT satisfied
  regardless of the merged entry's overall from/to span — a span that LOOKS
  like it covers 30+ days can still have a real gap in the middle where no
  paystub exists. Leave the spec unsatisfied and, in your overall reasoning
  for this document, name the specific missing date range (e.g. "missing
  coverage from 2026-01-16 to 2026-02-09") rather than a generic "incomplete"
  note — do not invent a different spec for this; the existing spec simply
  stays in the unsatisfied/open set.
- For bank-statement period specs ("12 consecutive months", "most recent N
  months"), each separate submitted Bank Statement's own extracted fields
  now carry a deterministic `_coverage_summary` string (plus
  `_coverage_gaps`/`has_coverage_gap`) already computed from that
  statement's real statementPeriodFrom/To against every OTHER statement
  sharing the same account number — see
  tools.shared.manifest_parser._annotate_bank_statement_coverage. Use
  `_coverage_summary`/`_coverage_gaps` directly rather than recomputing the
  date math yourself: if `has_coverage_gap` is true on the statements you
  were given, the spec is NOT satisfied — quote the exact missing date
  range straight from `_coverage_gaps` (e.g. "missing coverage from
  2026-03-01 to 2026-03-14") in your reasoning. If `has_coverage_gap` is
  false, the statements you have ARE continuous over the span
  `_coverage_summary` states — still confirm that span is long enough for
  the specific spec's own number of required months (12 vs 24, etc.;
  `_coverage_summary`/`_coverage_gaps` only answer "is it continuous", not
  "is it enough") before marking satisfied. If a statement lacks
  `_coverage_summary` entirely (no parseable period or no account number
  was extracted), fall back to the manual date comparison described
  above for that statement only.

PREQUAL RESPONSE FORM (LoanNex Product & Pricing Results) specs — e.g. "LoanNex product and pricing
results matching the loan program, rate, and price reflected in the loan
file", or "If LoanNex results are unavailable, the completed Submission Form
... must be included instead": this is an EITHER/OR requirement, not two
separate documents — satisfy it if EITHER piece of evidence is present:
- A LoanNex export itself (fields naming the product/program, rate, and
  price), OR the manually completed Submission Form (Program, Loan Amount,
  Interest Rate, etc. — the same fields, just hand-entered instead of
  system-generated), OR
- A Rate Lock Confirmation / Interest Rate Lock In Agreement (any state
  variant, e.g. "Lock Confirmation", "New York Interest Rate Lock In
  Agreement", "CA Lock In Agreement") — a locked loan's lock confirmation IS
  the priced/locked terms this spec is asking to confirm (look for fields
  like lockRate/noteRateInterestRate, lockAmount, lockTerm, lockLender,
  lockExpirationDate — their presence alone, even without an exact program-
  name match, is sufficient; do not require every field to be populated).
Mark satisfied with a reason naming which of the two evidence types was
found and the key terms it confirms (e.g. "Lock Confirmation shows a
6.749% rate locked for a 30-year term with NQM Funding, expiring
2026-07-15 — confirms the priced/locked terms for this loan."). If NONE of
these are present among the extracted fields, leave the spec unsatisfied —
per NQMF submission requirements this is required for every transaction
regardless of loan purpose or program, and going without a real LoanNex
export, a manually completed Submission Form, or a signed lock confirmation
means the requirement genuinely wasn't met yet.

CONDITIONAL specs — some specs are phrased as an if/then condition, e.g. "If
garnishments or loan deductions are reflected, additional documentation is
required to determine DTI impact" (or any similarly worded "if X is present/
reflected, Y is required" pattern). These are satisfied whenever the
triggering condition (X) does NOT appear anywhere in the extracted fields
(e.g. no garnishment, wage-attachment, or loan-deduction line item present on
a paystub) — the condition simply doesn't apply, so there is nothing further
to obtain. Mark these satisfied with a reason like "Not applicable — no
garnishments or loan deductions are reflected on this paystub, so no
additional DTI documentation is required." Only leave such a spec unsatisfied
if the triggering condition DOES appear in the extracted fields (e.g. a
garnishment/deduction line item IS present) and the required follow-up
documentation isn't otherwise evidenced.

Specs about image/document QUALITY — "must be legible", "clear photo",
"readable", "identifiable information", "good quality scan", etc. — do not
have a dedicated extracted field, but they ARE satisfied by indirect
evidence: if the extracted fields contain real, specific identifying data
(e.g. a full name, ID/license number, date of birth, expiration date,
address) rather than being mostly empty or garbled, that successful
extraction is itself proof the source image was legible and clear enough
to read. Mark such a spec satisfied in that case, with a reason like
"Legible — extracted fields (name, DOB, license #, expiration) were
successfully read from the submitted image." Only leave it unsatisfied if
the extracted fields are sparse, empty, or clearly placeholder/garbled.

## Response Format
Return a JSON array of objects for ONLY the satisfied specs:
[
  {{"specification": "<exact spec text>", "reason": "<brief reason why satisfied>", "satisfied_by": [<0-based index/indices>]}}
]

"satisfied_by" is ONLY meaningful when the Extracted Fields below is a JSON
ARRAY (multiple separate documents) rather than a single object — list every
0-based index (position in that array) of a document that contributes
evidence for this specification. If a single document at index 2 fully
confirms the spec on its own, use [2]. If it genuinely takes two documents
together, use both, e.g. [0, 1]. If the Extracted Fields below is a single
object (not an array), omit "satisfied_by" entirely (or leave it empty).

If none are satisfied, return an empty array: []
Return ONLY valid JSON, no other text.
"""

# Per-call variable content for _llm_check_specs (doc type, extracted fields,
# reference block, specs) -- everything that actually changes between calls,
# kept deliberately separate from _SATISFACTION_INSTRUCTIONS above so the
# static rubric can be cached while only this small part is sent fresh/
# uncached each time.
_SATISFACTION_VARIABLE_TEMPLATE = """\
## Document Type
{doc_type}

## Extracted Fields
{extracted_fields_json}
{reference_block}
## Specifications to Check
{specs_json}
"""


_REFERENCE_BLOCK_TEMPLATE = """
## Reference Data (authoritative loan facts — from the loan application and the
## eligibility-locked loan file)
This block contains the authoritative borrower identity and loan facts for this
file (e.g. borrower names, SSN, DOB, loan amount, LTV, occupancy, loan purpose,
program, note rate, FICO, DTI, closing date, and subject property).

Use this ONLY to verify cross-document CONSISTENCY requirements — specs that ask
whether a value on the submitted document matches the loan (for example "name
matches the loan application", "matches employer on application" — compare the
submitted document's employer to that SAME borrower's employers_on_application
list, "property address matches the subject property", "loan amount matches",
"named insured matches the borrower").

Rules:
- Do NOT use this reference to satisfy a specification that requires the submitted
  document itself to CONTAIN data. The submitted document's own extracted fields
  are the only evidence that a value is present.
- Only apply a reference fact when a specification actually asks for that kind of
  cross-check. Ignore reference facts that are irrelevant to the spec.
- If the submitted document's value CONFLICTS with this reference (for example a
  different legal name, address, employer, or loan amount), OR the reference data
  needed for the comparison is MISSING/empty (e.g. this borrower has no employer
  listed on the application), that specification is NOT satisfied — DO NOT include
  it in the output array at all, even to note the discrepancy. A spec you are
  reporting as mismatched, unmatched, or "not listed" is by definition not
  satisfied and must be OMITTED from the response, never added to it with a
  discrepancy explanation as the reason.
- `closing_date`, when present, is a REAL, scheduled closing date taken
  directly from the loan's own MISMO export (not a projection). The Note is
  dated at closing, so you MAY use this as a stand-in for "Note Date" on
  document-freshness specs (e.g. "appraisal dated within 365 days of Note
  Date", "1099 within 90 days of Note Date", "dated within 30 days of
  closing") — do the day-count math against this value.
- `closing_date_estimated`, when present (instead of `closing_date` — only
  one of the two is ever given), is a PROJECTION, not an actual closing or
  Note date — the loan has not closed yet at this stage of the file and no
  real ClosingDate was available. Do NOT use it for precise day-count math
  on document-freshness specs. Those specs require the loan's actual closing
  date, which does not exist yet — treat them as needs-review rather than
  computing a hard pass/fail against this estimate.
{reference_json}
"""


_MISMATCH_REASON_PATTERNS = (
    "does not match",
    "doesn't match",
    "do not match",
    "don't match",
    "does not correspond",
    "is a mismatch",
    "is mismatched",
    "not the same as",
    "not a match",
    "no match found",
    "not consistent with",
    "inconsistent with",
    "differs from",
    "different from the",
    "not satisfied",
    "isn't satisfied",
    "is unsatisfied",
    "not met",
    "unmatched",
    "not listed",
    "conflicts with",
)


def _reason_indicates_mismatch(reason: str) -> bool:
    """Defense-in-depth guard for `_llm_check_specs`.

    The satisfaction prompt explicitly instructs the model to OMIT a spec
    from the output array entirely when the submitted document's value
    conflicts with the reference data (see `_REFERENCE_BLOCK_TEMPLATE`) —
    never to include it with a discrepancy explanation. Models occasionally
    ignore that instruction and still emit the spec as "satisfied" while the
    reason text itself plainly describes a mismatch/discrepancy (e.g. "the
    property address ... does not match the subject property ... this
    specification is not satisfied"). Catch that self-contradiction here so
    a single non-compliant LLM response can't wrongly mark a spec satisfied
    — e.g. letting a Counteroffer with a different property address stay
    "connected" to a Purchase Contract requirement it doesn't actually meet.
    """
    if not reason:
        return False
    low = reason.lower()
    return any(pat in low for pat in _MISMATCH_REASON_PATTERNS)


def _summarize_fields(fields: dict) -> dict:
    """Truncate long lists/dicts in an extracted_fields dict for prompt size."""
    summary: dict = {}
    for k, v in fields.items():
        if isinstance(v, list) and len(v) > 5:
            summary[k] = v[:5] + [f"... ({len(v)} items total)"]
        elif isinstance(v, dict) and len(str(v)) > 500:
            summary[k] = {dk: dv for i, (dk, dv) in enumerate(v.items()) if i < 10}
        else:
            summary[k] = v
    return summary


def _label_fields_with_doc_category(fields: dict, category_label: str) -> dict:
    """Return a shallow-copied fields dict annotated with the submitted
    document's classified category name (e.g. "Drivers License", "US
    Passport") under ``_submittedDocumentCategory``.

    The manifest-classification layer (``parse_manifest_from_string``)
    already knows exactly what KIND of physical document was submitted —
    that's how it matched the document_type/alias in the first place — but
    that classification is otherwise dropped before reaching the LLM
    satisfaction check, which only ever sees the document's own
    extracted_fields (its CONTENT, not its classified TYPE). That leaves no
    way to confirm specs like "Acceptable forms: Driver's License, Passport,
    State ID, Military ID" even when the classification unambiguously
    answers it. Injecting the label here (only for the LLM-check path, never
    for the deterministic 1003 completeness check) closes that gap without
    touching the underlying extracted_fields schema.
    """
    if not category_label or not isinstance(fields, dict):
        return fields
    labeled = dict(fields)
    labeled["_submittedDocumentCategory"] = category_label
    return labeled


def _borrower_matches_party(borrower_name: str, party_name: str) -> bool:
    """Fuzzy first+last name match between a `loan_application_borrowers`
    reference entry's name and an `applicable_parties` display name for the
    same person (both ultimately derive from the same underlying borrower
    identity, but aren't guaranteed to be spelled identically — e.g. a
    middle initial present on one side only)."""
    a = _norm_text(borrower_name).split()
    b = _norm_text(party_name).split()
    if not a or not b:
        return False
    if a[-1] != b[-1]:  # last name must match
        return False
    return a[0] == b[0] or a[0].startswith(b[0]) or b[0].startswith(a[0])


def _scope_reference_context_to_parties(
    reference_context: dict | None,
    applicable_parties: Any,
) -> dict | None:
    """Narrow `loan_application_borrowers` in *reference_context* down to
    just the borrower(s) a specific document request actually applies to.

    The 1003 (URLA) lists EVERY borrower on the loan in one document, so
    `_build_reference_context` always returns the full borrower list — the
    SAME list gets passed to every document request's satisfaction check,
    regardless of which single party (borrower vs. coborrower) that request
    is actually for (see `applicable_parties`, stamped per-party in
    `coborrower.py`). Without scoping, a per-party document like a
    coborrower's Government-Issued Photo ID gets checked for a "name matches
    the loan application" spec against BOTH borrowers' names at once, which
    lets an LLM cross-match/report the WRONG borrower's name in its reason
    (e.g. surfacing the primary borrower's name on a coborrower's own ID).
    Scoping to only the borrower(s) this request is tagged for removes that
    ambiguity — the model can only compare against the one name that's
    actually relevant.

    Falls back to the unscoped reference_context when `applicable_parties`
    is empty/absent (loan-level, non-borrower-specific documents — e.g.
    appraisal, title — legitimately have no single party and may need to
    match against any borrower), or when none of the reference borrowers
    fuzzy-match any applicable party (safer to keep the full identity
    reference than to drop it entirely on a name-matching miss).
    """
    if not reference_context or not applicable_parties:
        return reference_context
    borrowers = reference_context.get("loan_application_borrowers")
    if not borrowers:
        return reference_context
    parties = [p for p in _as_list(applicable_parties) if isinstance(p, str) and p.strip()]
    if not parties:
        return reference_context
    scoped = [
        b for b in borrowers
        if isinstance(b, dict)
        and any(_borrower_matches_party(b.get("name", ""), p) for p in parties)
    ]
    if not scoped:
        return reference_context
    new_ctx = dict(reference_context)
    new_ctx["loan_application_borrowers"] = scoped
    return new_ctx


def _normalize_spec_match_key(text: str) -> str:
    """Whitespace/case/punctuation-insensitive key for matching an LLM-
    returned "specification" string back to one of the actual input spec
    strings it was given (see _reconcile_satisfied_specs for why this is
    needed)."""
    import re

    t = (text or "").strip().lower()
    t = re.sub(r"\s+", " ", t)
    t = t.rstrip(".")
    return t


def _reconcile_satisfied_specs(raw_items: list[dict], specs_text: list[str]) -> list[dict]:
    """Coerce each LLM-returned satisfied item's "specification" text back
    to the EXACT original input spec string it corresponds to, dropping any
    item that doesn't correspond to a real input spec at all.

    The satisfaction-check prompt instructs the model to copy the spec text
    verbatim ("<exact spec text>"), but claude-haiku-4-5 doesn't always
    comply — observed via 10x consistency testing to occasionally (a)
    lightly paraphrase a spec ("monthly payment..." -> "the monthly
    payment..."), (b) merge two related specs into one new combined
    sentence, or (c) for the credit-report "confirmed clean" case
    specifically, put the REASON-style text ("Confirmed clean — the X field
    is present with empty data...") into the "specification" field instead
    of the actual spec text. Downstream, run_satisfaction_pass() removes
    satisfied items from `specifications` by EXACT string match against
    this returned "specification" text — so any of the above caused the
    real original spec to silently stay in `specifications` (never
    removed) while the model's own (different) text got added to
    `satisfied_specifications`, producing a "bonus" extra item on top of
    the deterministic canonical list every rerun a mismatch happened to
    occur (confirmed via 5x/10x reruns: credit report union size varying
    28 -> 29/30 across ~9% of borrower/coborrower instances).

    Fixed here by matching each returned item back to the closest actual
    input spec (exact after normalization, else a high-confidence fuzzy
    match) and overwriting "specification" with that spec's ORIGINAL exact
    text before it's ever compared downstream. Items with no real
    corresponding input spec (case (c) above, or genuine hallucination) are
    dropped entirely rather than passed through as a phantom extra item.
    """
    import difflib

    norm_to_original: dict[str, str] = {}
    for s in specs_text:
        norm_to_original.setdefault(_normalize_spec_match_key(s), s)
    norm_keys = list(norm_to_original.keys())

    reconciled: list[dict] = []
    seen_originals: set[str] = set()
    for item in raw_items:
        returned_text = item.get("specification") or ""
        norm = _normalize_spec_match_key(returned_text)
        original = norm_to_original.get(norm)
        if original is None and norm_keys:
            close = difflib.get_close_matches(norm, norm_keys, n=1, cutoff=0.85)
            if close:
                original = norm_to_original[close[0]]
        if original is None:
            # Doesn't correspond to any real input spec (hallucinated,
            # merged, or a reason-text/specification-text field swap) --
            # drop rather than let it become a phantom extra item.
            continue
        if original in seen_originals:
            continue
        seen_originals.add(original)
        reconciled.append({
            "specification": original,
            "reason": item.get("reason", ""),
            "satisfied_by_indices": item.get("satisfied_by_indices", []),
        })
    return reconciled


def _build_satisfaction_llm_client(timeout_s: float):
    """Build the LLM client used for per-document-request rubric-style
    checks (satisfaction checking, open-spec reasoning). Extracted from
    _llm_check_specs (14 Dec 2026) so the open-spec-reasoning feature can
    share the exact same PRIMARY_PROVIDER/model-selection logic without
    duplicating it -- see the comments on each branch below for why each
    override exists; they're unchanged from the original single-caller
    version, just no longer inlined.

    Same PRIMARY_PROVIDER override as agent.py's main orchestrator LLM
    (see agent.py _USE_OPENAI_PRIMARY) -- without this, this satisfaction
    checker silently fell back to ChatAnthropic even when the orchestrator
    itself had been switched to OpenAI (e.g. because ANTHROPIC_API_KEY is
    invalid/missing), making every call here raise and get swallowed by
    the caller's except block. The caller (run_satisfaction_pass) then
    treats EVERY spec as "not yet satisfied" -- not a crash, but a silent
    correctness regression: conditions already met by submitted documents
    keep showing up as still-needed. Discovered 2026-10-05 when
    Anthropic's key was invalid during dev testing on an OpenAI-primary
    override.

    PRIMARY_PROVIDER=openrouter mirrors agent.py's _USE_OPENROUTER_PRIMARY
    (added 2026-11-07). Without this branch, an openrouter override hit
    the `else` (direct ChatAnthropic) branch below whenever
    ANTHROPIC_API_KEY happened to be *set but invalid* -- the
    `not os.environ.get("ANTHROPIC_API_KEY")` check only catches a
    missing/empty key, not an invalid one, so this call quietly 401'd for
    every single document request (swallowed by the caller's except) even
    though the main orchestrator was successfully running via OpenRouter.
    """
    import os

    _primary_provider = os.environ.get("PRIMARY_PROVIDER", "").strip().lower()
    _use_openrouter = _primary_provider == "openrouter"
    _use_openai = not _use_openrouter and (
        _primary_provider == "openai" or (
            not os.environ.get("ANTHROPIC_API_KEY") and _primary_provider != "anthropic"
        )
    )

    if _use_openrouter:
        from langchain_openai import ChatOpenAI

        # No cheap Haiku-class model was available under the OpenRouter
        # workspace guardrail active as of 2026-11-07 (only
        # anthropic/claude-sonnet-5.5 was unblocked) -- reuse the main
        # OPENROUTER_MODEL rather than hardcoding a model ID that may be
        # blocked. Revisit once a cheaper tier is allowlisted.
        model = os.environ.get("OPENROUTER_MODEL", "anthropic/claude-sonnet-5.5")
        or_kwargs: dict = {
            "model": model,
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": os.environ.get("OPENROUTER_API_KEY"),
            # Explicit cap -- same bug class as agent.py's primary
            # OpenRouter client (see OPENROUTER_MAX_TOKENS comment
            # there): leaving max_tokens unset here defaults to the
            # model's theoretical max (65536), which can trip
            # OpenRouter's per-request affordability check with a 402
            # once enough of the weekly budget is spent, even though
            # this call's actual output (a small JSON list) never needs
            # anywhere near that. Confirmed 2026-11-19.
            "max_tokens": 4096,
            "max_retries": 2,
            "timeout": timeout_s,
        }
        # Same mandatory-reasoning cost issue as agent.py's primary LLM
        # (see its OPENROUTER_REASONING_EFFORT comment) -- this call runs
        # once per document request (x2 for co-borrower), so an unset
        # "high" default here is a major per-run cost multiplier. Unlike
        # the main orchestrator, this task is a bounded rubric
        # application (not open-ended multi-step tool orchestration), so
        # it's lower-risk to run at "low" effort -- deliberately a
        # SEPARATE env var from the main OPENROUTER_REASONING_EFFORT
        # (mirrors the existing OPENAI_REASONING_EFFORT vs.
        # SATISFACTION_CHECK_OPENAI_REASONING_EFFORT split above) so
        # tuning one doesn't silently affect the other.
        or_effort = os.environ.get("SATISFACTION_CHECK_OPENROUTER_REASONING_EFFORT", "low")
        if or_effort:
            or_kwargs["reasoning_effort"] = or_effort
        return ChatOpenAI(**or_kwargs)
    elif _use_openai:
        from langchain_openai import ChatOpenAI

        model = os.environ.get("SATISFACTION_CHECK_OPENAI_MODEL", "gpt-5-mini")
        oai_kwargs: dict = {"model": model, "max_retries": 2, "timeout": timeout_s}
        # "minimal" (not "low") -- this check's job is applying an
        # explicit, already-fully-written rubric to extracted field data,
        # not open-ended reasoning from scratch. Lowered 2026-10-07 after
        # finding this per-document call (run once per document request,
        # x2 for co-borrower) was a major contributor to total run time --
        # see agent.py's hard-deadline fix changelog for the full
        # investigation. Reversible via this env var alone if accuracy
        # regresses; no code change needed.
        effort = os.environ.get("SATISFACTION_CHECK_OPENAI_REASONING_EFFORT", "minimal")
        if effort:
            oai_kwargs["reasoning_effort"] = effort
        return ChatOpenAI(**oai_kwargs)
    else:
        from langchain_anthropic import ChatAnthropic

        model = os.environ.get("SATISFACTION_CHECK_MODEL", "claude-haiku-4-5")
        return ChatAnthropic(model=model, max_tokens=4096, max_retries=2, timeout=timeout_s)


def _invoke_with_hard_deadline(llm, prompt: list, timeout_s: float, label: str):
    """Invoke *llm* with *prompt*, enforcing a hard wall-clock deadline via
    a background thread. Extracted from _llm_check_specs (14 Dec 2026) for
    reuse by the open-spec-reasoning feature.

    Unlike agent.py's main orchestrator LLM, these per-document-request
    calls previously had NO such bound at all -- same unbounded-hang risk
    class as the bug fixed in agent.py (2026-10-07), just in this file
    instead. run_satisfaction_pass calls this once PER document request
    (x2 for the co-borrower pass), so a single hung call here blocks the
    entire satisfaction stage with no recovery. timeout= kwarg alone isn't
    fully trustworthy (see agent.py's _invoke_with_hard_deadline docstring
    -- the underlying SDK's own internal timeout/retry plumbing can
    silently outlast it), so this also bounds the call with our own
    wall-clock deadline via a background thread, exactly like agent.py's
    fix.
    """
    import queue
    import threading

    _result_q: queue.Queue = queue.Queue(maxsize=1)

    def _worker() -> None:
        try:
            _result_q.put(("ok", llm.invoke(prompt)))
        except Exception as _e:  # noqa: BLE001 — forwarded below
            _result_q.put(("error", _e))

    threading.Thread(target=_worker, daemon=True).start()
    try:
        _kind, _payload = _result_q.get(timeout=timeout_s)
    except queue.Empty:
        raise TimeoutError(
            f"Call exceeded hard deadline of {timeout_s:.0f}s for {label!r}"
        ) from None
    if _kind == "error":
        raise _payload
    return _payload


def _llm_check_specs(
    doc_type: str,
    specifications: list,
    extracted_fields: dict | list[dict],
    reference_context: dict | None = None,
) -> list[dict]:
    """Use an LLM to determine which specs are satisfied by extracted fields.

    ``extracted_fields`` is normally a single document's field dict, but when
    multiple physical documents of the same type were submitted (e.g. two W-2
    forms for two different tax years, or several unmerged paystubs), pass a
    *list* of field dicts — one per document — instead. The model is told to
    treat the array as one collective submission set, so a spec that spans
    several documents (e.g. "most recent 2 years") can be satisfied by the
    array as a whole even though no single document covers it alone.

    When ``reference_context`` is provided (authoritative borrower identity from
    the loan application), the model may use it to verify cross-document
    consistency specs — but not to satisfy specs on its own.
    """
    import json
    import logging
    import os

    specs_text = [_spec_text(s) for s in _as_list(specifications)]
    if not specs_text:
        return []

    multi_doc_note = ""
    if isinstance(extracted_fields, list):
        ef_summary = [_summarize_fields(f) for f in extracted_fields if isinstance(f, dict)]
        if not ef_summary:
            return []
        multi_doc_note = (
            f"\nNote: {len(ef_summary)} separate submitted documents of this "
            "type are shown below as a JSON array — one object per physical "
            "document (e.g. different tax years, different pay periods, "
            "different statement months, or two separate policies/filings of "
            "the same type). A specification that spans multiple documents "
            "(e.g. \"most recent 2 years\", \"last 2 months\") is satisfied if "
            "the array COLLECTIVELY covers it (e.g. two distinct tax years "
            "present across the array), even though no single document in "
            "the array covers it alone — in that case, \"satisfied_by\" must "
            "list every index that contributed. For a spec confirmed by only "
            "ONE of the documents in the array, \"satisfied_by\" must list "
            "ONLY that one index, even when other documents in the array are "
            "also present — do not list an index just because that document "
            "exists; only list it if it genuinely provides evidence for THIS "
            "specific specification.\n"
        )
    else:
        ef_summary = _summarize_fields(extracted_fields)

    reference_block = ""
    if reference_context:
        reference_block = _REFERENCE_BLOCK_TEMPLATE.format(
            reference_json=json.dumps(reference_context, indent=2, default=str),
        )

    variable_content = _SATISFACTION_VARIABLE_TEMPLATE.format(
        doc_type=doc_type,
        extracted_fields_json=multi_doc_note + json.dumps(ef_summary, indent=2, default=str),
        reference_block=reference_block,
        specs_json=json.dumps(specs_text, indent=2),
    )
    # Static instructions as their own SystemMessage with a cache-control
    # breakpoint (see _with_cache_breakpoint docstring) + the per-call
    # variable content as a plain HumanMessage -- this is the only change
    # from the old single-string prompt; the rubric text itself is
    # untouched.
    prompt = [
        _with_cache_breakpoint(SystemMessage(content=_SATISFACTION_INSTRUCTIONS)),
        HumanMessage(content=variable_content),
    ]

    logger = logging.getLogger(__name__)

    _timeout_s = float(os.environ.get("SATISFACTION_CHECK_TIMEOUT_SECONDS", "60"))

    try:
        llm = _build_satisfaction_llm_client(_timeout_s)
        response = _invoke_with_hard_deadline(llm, prompt, _timeout_s, doc_type)
        content = response.content if hasattr(response, "content") else str(response)

        if "```json" in content:
            content = content.split("```json")[1].split("```")[0]
        elif "```" in content:
            content = content.split("```")[1].split("```")[0]

        # Only meaningful when multiple physical documents were shown as an
        # array (see multi_doc_note above) -- bounds which "satisfied_by"
        # indices the model returns are even possible to trust. A single-
        # document call has nothing to attribute (there's only ever one
        # candidate), so indices are ignored entirely in that case.
        _n_docs = len(extracted_fields) if isinstance(extracted_fields, list) else 0

        result = json.loads(content.strip())
        if isinstance(result, list):
            valid = []
            for item in result:
                if isinstance(item, dict) and "specification" in item:
                    reason = item.get("reason", "Confirmed by submitted document")
                    if _reason_indicates_mismatch(reason):
                        # The model marked this "satisfied" but its own reason
                        # text describes a mismatch/discrepancy — treat as
                        # NOT satisfied instead of trusting the label.
                        logger.warning(
                            "Ignoring self-contradictory satisfied spec for %s: "
                            "%r (reason describes a mismatch: %r)",
                            doc_type, item.get("specification"), reason,
                        )
                        continue
                    # Per-document attribution (which specific document(s) in
                    # the array back this spec) -- see run_satisfaction_pass,
                    # which resolves these positional indices to real
                    # document_ids immediately after this call returns, and
                    # compute_document_confidence, which uses that
                    # attribution to score multi-document matches instead of
                    # a flat "a match exists" bonus. Silently dropped (left
                    # as []) when out of range or absent -- run_satisfaction_
                    # pass falls back to attributing the WHOLE matched set
                    # when no usable attribution comes back, same as before
                    # this feature existed.
                    raw_indices = item.get("satisfied_by")
                    indices: list[int] = []
                    if _n_docs and isinstance(raw_indices, list):
                        for idx in raw_indices:
                            if isinstance(idx, bool):
                                continue
                            if isinstance(idx, int) and 0 <= idx < _n_docs:
                                if idx not in indices:
                                    indices.append(idx)
                    valid.append({
                        "specification": item["specification"],
                        "reason": reason,
                        "satisfied_by_indices": indices,
                    })
            return _reconcile_satisfied_specs(valid, specs_text)
    except Exception as e:
        logger.warning("LLM satisfaction check failed for %s: %s", doc_type, e)

    return []


_DOC_REQUIREMENTS_SUMMARY_INSTRUCTIONS = """\
You are writing the reasoning that accompanies one document's line item in
a loan document-needs report, in the same tone as that report's "Why:" /
"Confirm:" lines -- direct, professional, and as brief as possible, like
an underwriter giving a one-line readout, not an exhaustive audit.

Below are: why this document is required, two lists of its requirements
(CONFIRMED and STILL OPEN), and the evidence actually submitted for it (or
confirmation that nothing was submitted). Write ONE SHORT paragraph of
ONLY 2 SENTENCES (3 at the absolute most, only if truly needed) that:
  1. Opens with a SHORT phrase on WHY this document is required — your
     own brief wording of "Why This Document Is Needed" below, not a
     restatement of its full text.
  2. In the same or very next sentence, briefly notes what's confirmed
     (if anything) in a few words, then names the SINGLE most important
     concrete gap in the submitted evidence (issuer, date, amount, or
     whatever's given below) — not every gap, just the one that matters
     most. If nothing has been submitted at all, say that plainly in a
     few words and tie it back to why the document is needed, instead of
     describing what a document that doesn't exist yet is missing.

Hard rules:
- 2 sentences is the target; 3 is the absolute ceiling. If you have more
  to say, cut it down to the single most important point.
- Never list or describe multiple submitted documents one by one, and
  never enumerate every missing field — summarize in general terms.
- Never invent a document, detail, or date that isn't present below.
- No filler like "In conclusion" or "It is important to note".

Return ONLY a JSON object in this exact shape:
{"reasoning": "<2-3 sentence MAX paragraph: why it's needed, what's confirmed, and the one key gap still open>"}
"""

_DOC_REQUIREMENTS_SUMMARY_VARIABLE_TEMPLATE = """\
## Document Type
{doc_type}

## Why This Document Is Needed
{reasons_needed_text}

## Evidence Status
{evidence_block}

## Already-Confirmed Requirements
{satisfied_json}

## Still-Open Requirements (not yet confirmed — explain why these remain open)
{open_json}
"""


def _fallback_document_requirements_summary(
    doc_type: str, satisfied_count: int, open_count: int, evidence_exists: bool,
) -> str:
    """Deterministic, plain-language one-paragraph fallback used ONLY when
    the LLM call in _llm_summarize_document_requirements fails even after
    its retry. Guarantees a document that still has open specs always ends
    up with SOME readable reasoning instead of none. Generic on purpose
    (there's no real evidence detail to cite without the LLM), but still
    gives the full confirmed-vs-open picture in short, plain terms.
    """
    doc_label = doc_type or "this document"
    open_plural = "requirement" if open_count == 1 else "requirements"
    open_remain = "remains" if open_count == 1 else "remain"
    if satisfied_count:
        sat_plural = "requirement" if satisfied_count == 1 else "requirements"
        has_have = "has" if satisfied_count == 1 else "have"
        confirmed_clause = (
            f"{satisfied_count} {sat_plural} on this item {has_have} already "
            "been confirmed, but "
        )
    else:
        confirmed_clause = "None of this item's requirements have been confirmed yet, and "
    if evidence_exists:
        return (
            f"{confirmed_clause}the {doc_label} that was submitted doesn't "
            f"fully cover what's still needed — {open_count} {open_plural} "
            f"{open_remain} open. It will need another look, or an updated "
            "document, before these can be checked off."
        )
    return (
        f"{confirmed_clause}no {doc_label} has been submitted yet, so its "
        f"{open_count} open {open_plural} can't be checked off yet. These "
        "will stay open until that document is provided."
    )


def _llm_summarize_document_requirements(
    doc_type: str,
    satisfied_specs: list,
    open_specs: list,
    extracted_fields: dict | list[dict] | None,
    reasons_needed: list | None = None,
) -> str:
    """Generate ONE very short (2-3 sentence MAX), direct/professional
    paragraph covering a document request's FULL requirements picture — both what's
    already CONFIRMED (satisfied_specs) and what's STILL OPEN (open_specs,
    the ones that weren't satisfied) — in GENERAL terms rather than an
    exhaustive, nitpicky audit of every single gap. This is a single
    document-level reasoning (stamped onto dr["reasoning"]), not a
    per-spec breakdown.

    Added 14 Dec 2026 per user request: "under each condition that isn't
    fully satisfied ... can you generate a short summary of those open
    inner requirements into like a few sentences". Covers BOTH evidence
    situations the request called out:
      - genuine partial evidence: extracted_fields is given (same shape
        _llm_check_specs takes — a single document's field dict, or a list
        of field dicts when multiple physical documents of this type were
        submitted), but one or more specs remain unsatisfied by it, and
      - zero evidence at all: extracted_fields=None — no matching document
        has been submitted for this request yet. Per explicit user
        direction, this ALSO gets a real LLM call (not a canned/
        deterministic string) so the phrasing stays natural.

    Revised 14 Dec 2026 (same-day, twice):
      1. The first version attached a separate reasoning to EVERY
         individual open spec. Per explicit correction — "why is there a
         reasoning for every open spec it should be one reasoning object
         summarizing the details for every spec so one paragraph
         explaining it for all" — this produces ONE combined paragraph per
         document instead.
      2. That revision then only summarized the open/unsatisfied specs.
         Per the next correction — "make it actually summary of all inner
         requirements unsatisfied or not" — the paragraph now covers the
         document's FULL requirements picture (confirmed AND open
         together), not just the gaps. Generation is still only triggered
         when the document has at least one open spec (a fully satisfied
         document has nothing left to summarize), but the content itself
         now names what's already confirmed too, not only what's missing.
      3. Correction, same day: "keep the wording like the one in this
         sample [a pasted PREDICTED DOCUMENT NEEDS report using concise
         'Why:'/'Confirm:' lines] ... dont be too strict just explain why
         some items are still open." The prompt moved from a "plain
         language for a non-technical friend" tone to that report's
         direct, professional, underwriter-readout tone, and asked for a
         general reason rather than an exhaustive per-field critique.
      4. Final correction, same day: "like word it where it states why
         its required and like say why some items are still open like say
         the extracted docs have this missing and all that." The
         paragraph now explicitly (a) opens with WHY the document is
         required (from reasons_needed), and (b) names CONCRETE gaps in
         the actual submitted/extracted evidence (not pure generalities
         like "doesn't fully cover what's needed") — while still avoiding
         an exhaustive field-by-field checklist.
      5. "can we shorten the reasoning we have the summary is still kinda
         long lets keep it as concise as possible" (15 Dec 2026): real
         output was running 100-160 words / 4-6 sentences despite the
         "3-5 sentence" instruction. Tightened the target to 2 sentences
         (3 as an absolute ceiling), and added explicit hard rules against
         describing multiple submitted documents one by one or enumerating
         every missing field — name only the single most important gap.

    Returns "" if open_specs is empty (nothing left to explain). Otherwise
    always returns a non-empty string — the LLM's paragraph, or (after one
    retry failure) a deterministic fallback
    (_fallback_document_requirements_summary) — never raises and never
    leaves a document with open specs without SOME reasoning.
    """
    import json
    import logging
    import os

    logger = logging.getLogger(__name__)

    open_text = [_spec_text(s) for s in _as_list(open_specs)]
    if not open_text:
        return ""
    satisfied_text = [_spec_text(s) for s in _as_list(satisfied_specs)]

    no_evidence_note = (
        f"No documents of this type ({doc_type}) have been submitted yet "
        "for this loan."
    )
    evidence_exists = False
    if extracted_fields is None:
        evidence_block = no_evidence_note
    elif isinstance(extracted_fields, list):
        ef_summary = [_summarize_fields(f) for f in extracted_fields if isinstance(f, dict)]
        if ef_summary:
            evidence_block = (
                f"{len(ef_summary)} submitted document(s) of this type were found; "
                "their extracted fields are shown below as a JSON array (one object "
                f"per physical document):\n{json.dumps(ef_summary, indent=2, default=str)}"
            )
            evidence_exists = True
        else:
            evidence_block = no_evidence_note
    else:
        evidence_block = (
            "A submitted document of this type was found; its extracted fields "
            f"are shown below:\n{json.dumps(_summarize_fields(extracted_fields), indent=2, default=str)}"
        )
        evidence_exists = True

    reasons_text = "; ".join(str(r) for r in _as_list(reasons_needed)) or "Not specified."
    # Separate timeout knob from SATISFACTION_CHECK_TIMEOUT_SECONDS (shares
    # the same client/model selection via _build_satisfaction_llm_client,
    # but this call writes a short paragraph rather than a short structured
    # verdict, so it's given a little more room by default).
    _timeout_s = float(os.environ.get("OPEN_SPEC_REASONING_TIMEOUT_SECONDS", "45"))

    variable_content = _DOC_REQUIREMENTS_SUMMARY_VARIABLE_TEMPLATE.format(
        doc_type=doc_type,
        reasons_needed_text=reasons_text,
        evidence_block=evidence_block,
        satisfied_json=json.dumps(satisfied_text, indent=2) if satisfied_text else "None yet.",
        open_json=json.dumps(open_text, indent=2),
    )
    prompt = [
        _with_cache_breakpoint(SystemMessage(content=_DOC_REQUIREMENTS_SUMMARY_INSTRUCTIONS)),
        HumanMessage(content=variable_content),
    ]

    def _call_llm() -> str:
        llm = _build_satisfaction_llm_client(_timeout_s)
        response = _invoke_with_hard_deadline(llm, prompt, _timeout_s, doc_type)
        content = response.content if hasattr(response, "content") else str(response)

        if "```json" in content:
            content = content.split("```json")[1].split("```")[0]
        elif "```" in content:
            content = content.split("```")[1].split("```")[0]

        result = json.loads(content.strip())
        if isinstance(result, dict):
            return (result.get("reasoning") or "").strip()
        return ""

    for attempt in range(2):
        try:
            reasoning = _call_llm()
            if reasoning:
                return reasoning
        except Exception as e:
            logger.warning(
                "LLM document-requirements summary failed for %s (attempt %d): %s",
                doc_type, attempt + 1, e,
            )

    # Guaranteed coverage: if the LLM never returned usable prose (even
    # after the retry), fall back to a short deterministic paragraph
    # rather than leaving the document without any reasoning at all.
    return _fallback_document_requirements_summary(
        doc_type, len(satisfied_text), len(open_text), evidence_exists,
    )


def _1003_employer_names(b: dict) -> list[str]:
    """Pull distinct, non-empty employer names off a single 1003 borrower
    entry — current job (section1b), additional/second job (section1c), and
    previous job (section1d) — so a submitted W2/paystub/VOE's employer can
    be cross-checked against ANY employer this borrower listed on the
    application, not just their current one.
    """
    names: list[str] = []
    seen: set[str] = set()
    for section_key in ("section1b", "section1c", "section1d"):
        section = b.get(section_key)
        if not isinstance(section, dict):
            continue
        employer = section.get("employer")
        name = employer.get("name") if isinstance(employer, dict) else None
        if isinstance(name, str) and name.strip():
            norm = name.strip().lower()
            if norm not in seen:
                seen.add(norm)
                names.append(name.strip())
    return names


def _extract_identity_reference(
    submitted_docs: list[dict],
    scenario_summary: dict | None = None,
) -> dict:
    """Pull authoritative borrower identity for cross-checking identity/
    consistency specs on other documents (e.g. "name matches the loan
    application", "matches employer on application") instead of confirming
    them in isolation.

    Prefers the submitted 1003 (URLA), which additionally carries per-borrower
    employer names for employer cross-checks. Falls back to the already
    resolved ``scenario_summary.borrowers`` (built from the eligibility file /
    loan XML / the payload's ``borrower``/``coborrower`` objects — see
    ``resolve_parties`` / ``_build_borrower_name``) when no 1003 was
    submitted — e.g. business-purpose / bank-statement loans that package
    Articles of Organization, an Operating Agreement, a Business Narrative,
    etc. instead of a URLA. Without this fallback, "name matches the loan
    application" specs have no reference to check against on those loans and
    are unconditionally treated as unsatisfied (per the reference-block
    instructions below), even though the name is in fact consistent across
    every submitted document.
    """
    borrowers: list[dict] = []

    doc = _find_submitted_doc("Loan Application (1003)", submitted_docs)
    if doc:
        ef = doc.get("extracted_fields", {}) or {}
        raw_borrowers = ef.get("new1003Borrowers") or ef.get("borrowers") or []
        for b in _as_list(raw_borrowers):
            if not isinstance(b, dict):
                continue
            nm = b.get("name") if isinstance(b.get("name"), dict) else b
            parts = [nm.get("firstName"), nm.get("middleName"), nm.get("lastName")]
            full = " ".join(str(p).strip() for p in parts if p)
            entry: dict = {}
            if full.strip():
                entry["name"] = full.strip()
            dob = b.get("DOB") or b.get("dob")
            if dob:
                entry["dob"] = dob
            ssn = b.get("last4SSN") or b.get("last4_ssn")
            if ssn:
                entry["last4_ssn"] = ssn
            employers = _1003_employer_names(b)
            if employers:
                entry["employers_on_application"] = employers
            if entry:
                borrowers.append(entry)

    if not borrowers:
        for b in (scenario_summary or {}).get("borrowers") or []:
            if not isinstance(b, dict):
                continue
            name = (b.get("name") or "").strip()
            if not name or name.lower() == "unknown":
                continue
            entry: dict = {"name": name}
            dob = b.get("dob")
            if dob:
                entry["dob"] = dob
            ssn = b.get("ssn") or b.get("last4_ssn")
            if ssn:
                entry["last4_ssn"] = str(ssn)[-4:]
            borrowers.append(entry)

    return {"loan_application_borrowers": borrowers} if borrowers else {}


_K1_NAME_KEYWORDS = ("k-1", "k1 form", "schedule k-1", "1120s", "1120-s")

# Documents that serve as the accepted way to document a self-employed
# borrower's business ownership (see step_03_assets.md Section D — "Ownership
# must be documented via CPA letter, Operating Agreement, or equivalent").
# Matched by submitted-document NAME the same way _K1_NAME_KEYWORDS is.
_OWNERSHIP_DOC_NAME_KEYWORDS = (
    "cpa letter", "operating agreement", "business funds authorization",
    "articles of organization", "articles of incorporation",
)
# Spec-text keywords that trigger pulling in an ownership companion document
# (see _find_ownership_companion_fields below) for a business/bank-statement
# document request.
_OWNERSHIP_SPEC_KEYWORDS = ("ownership", "cpa letter", "operating agreement")


def _last4(value: Any) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits[-4:] if len(digits) >= 4 else digits


def _collect_ssns_last4(fields: dict, _depth: int = 0) -> set[str]:
    """Recursively pull every SSN-like value out of a fields dict (checking
    keys named ssn/SSN/last4SSN/last4_ssn at any nesting level, up to 3
    levels deep — enough to reach e.g. extracted_fields.owner1.SSN) and
    normalize to the last 4 digits, so a full 9-digit SSN on one document
    can be matched against a last-4-only SSN on another."""
    found: set[str] = set()
    if not isinstance(fields, dict) or _depth > 3:
        return found
    for k, v in fields.items():
        kl = k.lower()
        if kl in ("ssn", "last4ssn", "last4_ssn") and v:
            last4 = _last4(v)
            if last4:
                found.add(last4)
        elif isinstance(v, dict):
            found |= _collect_ssns_last4(v, _depth + 1)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, dict):
                    found |= _collect_ssns_last4(item, _depth + 1)
    return found


def _find_k1_companion_fields(
    primary_fields: dict,
    submitted_docs: list[dict],
) -> list[dict]:
    """Find Schedule K-1 / 1120S documents belonging to the SAME borrower(s)
    as the given tax-return document (matched by last-4 SSN), so a spec like
    "Must include Schedule K-1 showing S-Corporation distributions and
    ownership percentage" can be checked against the K-1's own extracted
    fields — the ownership %/distributions live entirely on the separately
    submitted K-1 document (a different doc_type/category in the manifest),
    never embedded inside the 1040's own extracted_fields, so without this
    the spec has no evidence to find even when a matching K-1 was submitted.

    Scoped by SSN (not just "any K-1 in the file") so a borrower's Form 1040
    doesn't get credited with a business partner's/co-shareholder's K-1 —
    e.g. a 33% shareholder's 1040 shouldn't be satisfied by a 67% co-owner's
    K-1 for the same S-corp.
    """
    borrower_ssns = _collect_ssns_last4(primary_fields)
    if not borrower_ssns:
        return []

    companions: list[dict] = []
    for sdoc in submitted_docs:
        name = (sdoc.get("name") or "").strip().lower()
        if not any(kw in name for kw in _K1_NAME_KEYWORDS):
            continue
        ef = sdoc.get("extracted_fields") or {}
        k1_ssns = _collect_ssns_last4(ef)
        if k1_ssns & borrower_ssns:
            companions.append(ef)
    return companions


def _names_in_fields(fields: dict) -> list[str]:
    """Best-effort extraction of every person full-name present in a fields
    dict — checks a top-level `borrowers`/`owner`/`owners` list (firstName/
    middleName/lastName or name dict), since ownership-type documents (CPA
    letters, Operating Agreements) commonly extract to that shape rather
    than a single flat name field."""
    names: list[str] = []

    def _name_from_entry(entry: Any) -> str:
        if not isinstance(entry, dict):
            return ""
        nm = entry.get("name") if isinstance(entry.get("name"), dict) else entry
        if not isinstance(nm, dict):
            return ""
        parts = [nm.get("firstName"), nm.get("middleName"), nm.get("lastName")]
        return " ".join(str(p).strip() for p in parts if p).strip()

    for key in ("borrowers", "owners", "owner"):
        raw = fields.get(key)
        for entry in _as_list(raw):
            n = _name_from_entry(entry)
            if n:
                names.append(n)
    if not names:
        n = _name_from_entry(fields)
        if n:
            names.append(n)
    return names


def _find_ownership_companion_fields(
    applicable_parties: Any,
    submitted_docs: list[dict],
) -> list[tuple[dict, str]]:
    """Find CPA Letter / Operating Agreement / equivalent business-ownership
    documents belonging to the SAME borrower(s) named in *applicable_parties*
    (matched by fuzzy name, not SSN — these document types don't reliably
    carry an SSN field).

    A self-employed borrower's business-ownership percentage/access is
    typically documented on a SEPARATE physical document (a CPA letter or
    Operating Agreement), never embedded inside the bank statement's own
    extracted_fields — see step_03_assets.md Section D. Without pulling that
    companion document in here, a spec like "Ownership must be documented
    via CPA letter, Operating Agreement, or equivalent" (or the related
    "minimum 25% ownership" / "balance multiplied by ownership percentage"
    specs) has no evidence to find even when a matching CPA letter was
    actually submitted alongside the bank statement.

    Returns a list of (extracted_fields, matched_doc_name) tuples so the
    caller can label each companion with its classified document name.
    """
    parties = [p for p in _as_list(applicable_parties) if isinstance(p, str) and p.strip()]
    if not parties:
        return []

    companions: list[tuple[dict, str]] = []
    for sdoc in submitted_docs:
        name = (sdoc.get("name") or "").strip()
        name_lower = name.lower()
        if not any(kw in name_lower for kw in _OWNERSHIP_DOC_NAME_KEYWORDS):
            continue
        ef = sdoc.get("extracted_fields") or {}
        doc_names = _names_in_fields(ef)
        if not doc_names:
            continue
        if any(_borrower_matches_party(dn, p) for dn in doc_names for p in parties):
            companions.append((ef, name))
    return companions


def _find_bank_statement_companion_fields(submitted_docs: list[dict]) -> list[tuple[dict, str]]:
    """Find every submitted Bank Statement document, for use ONLY when a
    bank-statement-worded spec ends up attached to a document request whose
    OWN canonical document_type is NOT a bank statement (e.g. a guideline/
    merge-time misclassification puts "Must provide 12 consecutive months of
    business bank statements" on the Purchase Contract request instead of
    the Bank Statement request).

    Purchase Contract (and most other document types this can happen to)
    isn't party-scoped the way a Bank Statement request is (its
    applicable_parties is typically empty — it applies to the whole loan),
    so unlike _find_ownership_companion_fields this deliberately does NOT
    filter by borrower name/SSN match: it pulls in every submitted Bank
    Statement so the misplaced spec has SOME real evidence to check against
    rather than silently checking it against the wrong document's fields
    (a purchase contract's own buyer/seller/price data has nothing to say
    about bank statements) — see run_satisfaction_pass and the MISPLACED
    BANK-STATEMENT SPECS guidance in _SATISFACTION_INSTRUCTIONS.
    """
    companions: list[tuple[dict, str]] = []
    for sdoc in submitted_docs:
        name = (sdoc.get("name") or "").strip()
        if "bank statement" not in name.lower():
            continue
        ef = sdoc.get("extracted_fields") or {}
        if ef:
            companions.append((ef, name))
    return companions


def _find_cross_reference_companion_fields(
    other_doc_type: str,
    submitted_docs: list[dict],
) -> list[tuple[dict, str]]:
    """Find submitted document(s) of *other_doc_type* (a canonical doc_type
    name, e.g. "profit and loss") for use when evaluating a spec flagged
    with `cross_references` in data/canonical_doc_specs.json — see
    tools.doc_rules.guideline_cross_reference_map().

    Not party-scoped (unlike _find_ownership_companion_fields): most of
    these cross-document checks are loan-level, not borrower-level (e.g.
    EMD Check vs. Purchase Contract), and the ones that are borrower-level
    (e.g. Balance Sheet vs. Form 1040) still benefit more from finding SOME
    matching sibling than from risking a false negative on a party-name
    mismatch. Reuses the same primary/fallback alias matching as the rest
    of this module so "profit and loss" correctly matches whatever the
    manifest actually calls that document.

    Returns a list of (extracted_fields, matched_doc_name) tuples, or []
    when no sibling document of that type was submitted this run — callers
    use the emptiness of this result to flag the spec as
    "missing_sibling_document" rather than silently guessing.
    """
    primary, _fallback = _split_primary_fallback_docs(
        _canonical_doc_type(other_doc_type), submitted_docs,
    )
    companions: list[tuple[dict, str]] = []
    for sdoc in primary:
        ef = sdoc.get("extracted_fields") or {}
        if ef:
            companions.append((ef, sdoc.get("name") or other_doc_type.title()))
    return companions


# Keyword pattern for the "account must be shown as belonging to the
# borrower" spec family — every phrasing variant we've seen asks for some
# combination of {account holder|account owner|account ownership|authorized
# signer} tied to {borrower|business|business name/entity}. Used as a
# deterministic backstop in run_satisfaction_pass (see comment there) so
# this spec family isn't left to the LLM's inconsistent per-run wording
# matching once a real ownership companion document has already been found.
_ACCOUNT_HOLDER_NAME_SPEC_RE = re.compile(
    r"account\s*(holder|owner(ship)?|as\s*(the\s*)?owner)"
)


def _spec_text_already_satisfied(text: str, satisfied_specs: list[dict]) -> bool:
    return any(s.get("specification") == text for s in satisfied_specs)


# ---------------------------------------------------------------------------
# Deterministic backstop for tradeline-detail / mortgage-history specs
# ---------------------------------------------------------------------------
#
# The LLM-based confirmed-clean/empty-data exception added to
# _SATISFACTION_INSTRUCTIONS for mortgageSummary/creditTradeLines is not applied
# consistently — across reruns of the SAME document, and even across
# borrower vs. co-borrower copies of the SAME request in the SAME run, the
# LLM sometimes rewords these two spec families together into a single
# combined spec, and satisfies it in one instance while leaving an
# equivalent-meaning spec unsatisfied in another. This mirrors the exact
# failure mode already handled below for account-holder-name specs
# (ownership_companion_found) — the fix is the same: stop relying on the
# LLM to consistently apply the rule, and force it deterministically
# whenever the underlying field is confirmed null-stub/empty.
_TRADELINE_SPEC_KEYWORDS = (
    "tradeline", "trade line",
    # Definitional/conditional tradeline-eligibility wording from the SAME
    # canonical spec cluster (data/canonical_doc_specs.json,
    # tradeline_requirement=standard) that doesn't literally contain the
    # word "tradeline" — e.g. "The account must have been active in the
    # past 12 months and may be opened or closed", "A supplement may be
    # used to update the account activity". These describe what counts as
    # an acceptable tradeline / how a stale one may be refreshed, not an
    # independent document requirement — they belong to the exact same
    # confirmed-clean/empty-creditTradeLines treatment as their neighboring
    # cluster members ("3 tradelines reporting...", "Spouses may combine
    # tradelines", "The tradeline must be reflected on the borrower's
    # credit report", all already force-satisfied by this same backstop),
    # instead of being left to the LLM with zero field pointer at all.
    "opened or closed", "supplement may be used",
)
_MORTGAGE_HISTORY_SPEC_KEYWORDS = ("mortgage history",)
# Specs that use tradeline/mortgage wording to ask for something OTHER than
# "show me the itemized detail" — these must NOT be swept into this
# backstop, since they genuinely require real (non-null) data to compare
# against (e.g. matching named liability holders from the 1003 against the
# credit report's own tradeline lender names), not an empty-data
# confirmation. See CREDIT REFERENCES guidance in _SATISFACTION_INSTRUCTIONS.
_TRADELINE_BACKSTOP_EXCLUDE_KEYWORDS = ("credit reference", "declared", "liability holder")


def _field_is_null_stub_or_empty(fields: dict, *field_names: str) -> bool:
    """True if ANY of the given field names (case-insensitive) is present in
    `fields` with a value that's empty ([]/{}) or a null-stub (every leaf
    null) — i.e. a "confirmed clean, nothing itemized" result rather than
    the field being entirely absent from the extraction."""
    lower_keys = {k.lower(): k for k in fields}
    for name in field_names:
        real_key = lower_keys.get(name.lower())
        if real_key is None:
            continue
        val = fields[real_key]
        if val == [] or val == {} or _is_all_null(val):
            return True
    return False


def _apply_tradeline_mortgage_backstop(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    all_fields: list[dict],
) -> None:
    """Force-satisfy any remaining Credit Report spec that is clearly about
    mortgage history (not about verifying specific named credit references)
    whenever mortgageSummary is null-stub or empty on this document's own
    extracted fields — regardless of which exact wording variant the LLM
    generated this run, and regardless of whether it already satisfied an
    equivalent-meaning spec for the other party. Mutates satisfied_specs in
    place.

    NOTE: this used to ALSO force-satisfy tradeline-detail specs the same
    way whenever creditTradeLines was null-stub/empty ("Confirmed clean —
    the creditTradeLines field is present with empty data, indicating none
    were found"). Removed per a real-loan accuracy audit (engine accuracy
    report, 17 Nov 2026, PC-12): every borrower has at least some tradeline
    data on a real credit report, so an empty/null-stub creditTradeLines
    field is overwhelmingly more likely to be an extraction failure than a
    genuinely empty report — auto-satisfying on it was a false positive,
    not a confirmed-clean result. mortgageSummary is left as-is: a renter
    or first-time buyer genuinely having zero mortgage tradelines is a
    common, plausible real outcome, unlike a credit report with literally
    no tradelines at all.
    """
    if _canonical_doc_type(doc_type) != "credit report":
        return
    already = {s.get("specification") for s in satisfied_specs}
    for spec in list(specifications):
        text = _spec_text(spec)
        if text in already:
            continue
        lower = text.lower()
        if any(kw in lower for kw in _TRADELINE_BACKSTOP_EXCLUDE_KEYWORDS):
            continue
        # Tradeline-detail specs (_TRADELINE_SPEC_KEYWORDS) are intentionally
        # NOT handled by this backstop anymore — see the "NOTE" above.
        is_mortgage_history = any(kw in lower for kw in _MORTGAGE_HISTORY_SPEC_KEYWORDS)
        if not is_mortgage_history:
            continue
        if not any(_field_is_null_stub_or_empty(f, "mortgageSummary") for f in all_fields):
            continue
        satisfied_specs.append({
            "specification": text,
            "reason": (
                "Confirmed clean — the mortgageSummary field is present with "
                "empty data, indicating no mortgage history was found on this "
                "credit report."
            ),
        })
        already.add(text)


def _apply_tradeline_not_verified_wording(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    all_fields: list[dict],
) -> None:
    """Ticket 4277 acceptance criterion: "Credit report with empty
    tradelines -> tradeline requirements 'not verified'." PC-12 already
    stopped auto-SATISFYING tradeline-detail specs on a null-stub/empty
    creditTradeLines field (that was a false positive — see
    _apply_tradeline_mortgage_backstop's docstring above), so these specs
    correctly stay in the open `specifications` list rather than falsely
    passing. This rewrites their displayed text IN PLACE (same list object
    as dr["specifications"] — see run_satisfaction_pass' call site) to
    explicitly say "Not verified" instead of generic requirement wording,
    so a broker reading the open list can tell "the data needed to check
    this wasn't extracted" from "this document/evidence is missing
    entirely" at a glance, per the ticket's own distinction. Deliberately
    does NOT move these into satisfied_specs — "not verified" is not the
    same claim as "confirmed satisfied".
    """
    if _canonical_doc_type(doc_type) != "credit report":
        return
    if not any(_field_is_null_stub_or_empty(f, "creditTradeLines") for f in all_fields):
        return
    already = {s.get("specification") for s in satisfied_specs}
    for i, spec in enumerate(specifications):
        text = _spec_text(spec)
        if text in already or text.lower().startswith("not verified"):
            continue
        lower = text.lower()
        if any(kw in lower for kw in _TRADELINE_BACKSTOP_EXCLUDE_KEYWORDS):
            continue
        if not any(kw in lower for kw in _TRADELINE_SPEC_KEYWORDS):
            continue
        new_text = (
            f"Not verified: {text} (the credit report's tradeline data field "
            "was empty/unavailable, so this could not be checked against "
            "actual tradeline detail)"
        )
        if isinstance(spec, dict):
            updated = dict(spec)
            if "text" in updated:
                updated["text"] = new_text
            elif "specification" in updated:
                updated["specification"] = new_text
            else:
                updated["description"] = new_text
            specifications[i] = updated
        else:
            specifications[i] = new_text


# ---------------------------------------------------------------------------
# Deterministic backstop for the tri-merge / 3-bureau spec
# ---------------------------------------------------------------------------
#
# "Credit report must provide merged credit information from the 3 major
# national credit repositories" was previously left entirely to LLM
# discretion with no dedicated field pointer — _SPEC_FIELD_MAP (above) has a
# "tri-merge"/"three bureaus" -> scores/bureaus/experian/transunion/equifax
# mapping that LOOKS like it covers this, but it lives on
# _check_spec_satisfied, which is never actually invoked anywhere in the
# pipeline (confirmed dead code). This backstop replaces that with a real
# deterministic check against the actual scores[] schema:
# scores[i] = {"score": "<str>", "sourceName": "TRANSUNION"/"EXPERIAN"/
# "EQUIFAX", "applicant": {...}} (verified against real Tasktile Credit
# Report extractions, e.g. Mark Kashana's report). Satisfied only when
# scores contains a real (non-null/non-empty) score value tagged to each of
# the three bureau names — mirrors the SAME "stop relying on the LLM to
# consistently apply the rule" rationale as the tradeline/mortgage-history
# and account-holder-name backstops above.
# ---------------------------------------------------------------------------

_TRI_MERGE_SPEC_KEYWORDS = (
    "3 major national credit repositories", "three major national credit repositories",
    "merged credit information", "tri-merge", "tri merge",
)
_BUREAU_NAME_ALIASES: dict[str, tuple[str, ...]] = {
    "transunion": ("transunion", "trans union"),
    "experian": ("experian",),
    "equifax": ("equifax",),
}


def _apply_tri_merge_backstop(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    all_fields: list[dict],
) -> None:
    """Force-satisfy the tri-merge/3-bureau spec deterministically off the
    real `scores[].sourceName` schema — see module comment above for why
    this can't be left to the LLM alone. Mutates satisfied_specs in place.
    """
    if _canonical_doc_type(doc_type) != "credit report":
        return
    already = {s.get("specification") for s in satisfied_specs}
    for spec in list(specifications):
        text = _spec_text(spec)
        if text in already:
            continue
        lower = text.lower()
        if not any(kw in lower for kw in _TRI_MERGE_SPEC_KEYWORDS):
            continue

        found_bureaus: dict[str, str] = {}
        for fields in all_fields:
            real_key = next((k for k in fields if k.lower() == "scores"), None)
            if real_key is None:
                continue
            for entry in _as_list(fields[real_key]):
                if not isinstance(entry, dict):
                    continue
                score_val = entry.get("score")
                if score_val in (None, "", "null"):
                    continue
                source = str(entry.get("sourceName") or "").strip().lower()
                for bureau, aliases in _BUREAU_NAME_ALIASES.items():
                    if bureau in found_bureaus:
                        continue
                    if any(alias in source for alias in aliases):
                        found_bureaus[bureau] = str(score_val)

        if len(found_bureaus) == 3:
            detail = ", ".join(
                f"{name.capitalize()} ({found_bureaus[name]})"
                for name in ("transunion", "experian", "equifax")
            )
            satisfied_specs.append({
                "specification": text,
                "reason": f"Credit scores from all three bureaus are present: {detail}.",
            })
            already.add(text)


# ---------------------------------------------------------------------------
# Deterministic backstop for cross-document NAME-MATCH specs (e.g. "Name on
# the ID must match the name on the loan application, credit report, and
# title documents")
# ---------------------------------------------------------------------------
#
# Discovered live on a Government-Issued Photo ID (Passport) request for
# Leonardo Miguel Saavedra Cabrera: the cross-referenced Credit Report was
# submitted, but the LLM-based satisfaction check left the spec at
# "needs_review" anyway. Root cause — NOT "not enough cross-reference docs
# present" (cross_ref_map entries are already OR'd: finding just one of the
# three referenced doc types is structurally enough, see the
# cross_document_checks loop below) but a genuine data inconsistency WITHIN
# the single document that WAS found: this credit report's own extraction
# splits the same two-given-name/two-surname person two different ways in
# two different sections —
#   applicant1: firstName="Leonardo Miguel ", lastName="Saavedra Cabrera"
#     (matches the passport exactly)
#   scores[].applicant / alerts[].applicant: firstName="Leonardo Saavedra",
#     lastName="Cabrera" (drops "Miguel", splits differently)
# The LLM, given the whole extracted_fields blob, reasonably stayed
# cautious rather than picking one field over the other. This backstop
# removes that ambiguity deterministically: it recursively collects EVERY
# name-shaped field (firstName/middleName/lastName triplets, and single
# joined-name strings like "owner"/"customer") found ANYWHERE in the
# companion document's extracted_fields, and treats a full-token-subset
# match against ANY ONE of them as sufficient — exactly mirroring how a
# human reviewer would scan the whole document for a matching name rather
# than fixating on whichever field happens to come first.
# ---------------------------------------------------------------------------

_NAME_MATCH_SPEC_RE = re.compile(
    r"name.{0,60}match.{0,60}(loan application|credit report|title|vesting|"
    r"entity name|1003)",
    re.IGNORECASE,
)
# Deliberately excludes the "account holder name" family (handled by the
# existing _ACCOUNT_HOLDER_NAME_SPEC_RE/ownership_companion_found backstop
# above — a different evidence source, business ownership docs, not a
# cross-referenced sibling document).
_NAME_MATCH_SPEC_EXCLUDE_RE = re.compile(r"account\s*(holder|owner)", re.IGNORECASE)


def _normalize_name_tokens(name: str) -> set[str]:
    """Lowercase, strip punctuation/suffixes, split into a token set for
    lenient subset comparison. Mirrors the NAME-MATCHING leniency already
    described in _SATISFACTION_INSTRUCTIONS (case/punctuation/suffix differences
    never count as a mismatch) but as a deterministic token-set check
    instead of an LLM judgment call."""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", name.lower())
    tokens = {t for t in cleaned.split() if t}
    return tokens - {"jr", "sr", "ii", "iii", "iv"}


def _collect_name_candidates(obj: Any, _depth: int = 0) -> list[str]:
    """Recursively walk a nested dict/list structure and return every
    plausible full-name string found anywhere — reconstructed from
    firstName/middleName/lastName triplets wherever they're nested, plus
    single already-joined string fields that read as names (owner/customer/
    name/applicant-style keys holding a non-placeholder string). Caps
    recursion depth defensively; real extracted_fields trees are shallow."""
    if _depth > 8:
        return []
    candidates: list[str] = []
    if isinstance(obj, dict):
        lower_keys = {k.lower(): k for k in obj}
        first = obj.get(lower_keys.get("firstname", ""), "")
        last = obj.get(lower_keys.get("lastname", ""), "")
        if isinstance(first, str) and isinstance(last, str) and first.strip() and last.strip():
            middle = obj.get(lower_keys.get("middlename", ""), "") or ""
            parts = [first.strip(), str(middle).strip(), last.strip()]
            candidates.append(" ".join(p for p in parts if p))
        for key in ("owner", "customer", "name", "borrowername"):
            val = obj.get(lower_keys.get(key, ""))
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
        for v in obj.values():
            candidates.extend(_collect_name_candidates(v, _depth + 1))
    elif isinstance(obj, list):
        for item in obj:
            candidates.extend(_collect_name_candidates(item, _depth + 1))
    return candidates


def _apply_name_cross_reference_backstop(
    specifications: list[Any],
    satisfied_specs: list[dict],
    subject_fields: dict,
    cross_ref_companions: list[tuple[dict, str]],
) -> None:
    """Force-satisfy a cross-document name-match spec when the subject
    document's own name is, in full, a token-subset of ANY name-shaped
    field found anywhere within a companion document's extracted_fields —
    see module comment above. Mutates satisfied_specs in place."""
    if not cross_ref_companions:
        return
    already = {s.get("specification") for s in satisfied_specs}
    pending = [
        spec for spec in specifications
        if _spec_text(spec) not in already
        and _NAME_MATCH_SPEC_RE.search(_spec_text(spec))
        and not _NAME_MATCH_SPEC_EXCLUDE_RE.search(_spec_text(spec))
    ]
    if not pending:
        return

    subject_names = _collect_name_candidates(subject_fields)
    if not subject_names:
        return
    # The longest candidate is the most complete representation of the
    # subject's name (e.g. prefers "LEONARDO MIGUEL SAAVEDRA CABRERA" over
    # a shorter partial/duplicate found elsewhere in the same document).
    subject_name = max(subject_names, key=len)
    subject_tokens = _normalize_name_tokens(subject_name)
    if len(subject_tokens) < 2:
        return  # too thin (e.g. a single token) to safely assert a match

    for companion_fields, companion_label in cross_ref_companions:
        for candidate_name in _collect_name_candidates(companion_fields):
            candidate_tokens = _normalize_name_tokens(candidate_name)
            if subject_tokens and subject_tokens <= candidate_tokens:
                for spec in pending:
                    text = _spec_text(spec)
                    if text in already:
                        continue
                    satisfied_specs.append({
                        "specification": text,
                        "reason": (
                            f"Name match confirmed deterministically — every name token "
                            f"from this document ('{subject_name.strip()}') is present in the "
                            f"name recorded on the {companion_label} "
                            f"('{candidate_name.strip()}')."
                        ),
                    })
                    already.add(text)
                return  # all pending name-match specs satisfied by one hit


# ---------------------------------------------------------------------------
# Deterministic backstop: "Government ID must verify the borrower's address"
# does not apply to a Passport
# ---------------------------------------------------------------------------
#
# A Passport, by design, carries no residential address field — unlike a
# Driver's License or State ID. Leaving this spec perpetually unsatisfied/
# "needs review" whenever a borrower submits a Passport is a false
# negative: there is no document a borrower could ever submit (a valid,
# unexpired Passport is itself an acceptable Government-Issued Photo ID
# form per `acceptable_types`) that would satisfy it on THIS document.
# Deterministically mark it not-applicable (using the same "Not applicable"
# satisfied-with-reason convention already used elsewhere in this module,
# e.g. the UCDP SSR score-threshold spec) whenever the submitted ID's
# classified form is a Passport, rather than requiring manual review every
# single time.
# ---------------------------------------------------------------------------

_GOVERNMENT_ID_ADDRESS_SPEC_RE = re.compile(r"government\s*id.{0,40}address", re.IGNORECASE)


def _apply_passport_no_address_backstop(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    primary_label: str,
) -> None:
    """Force-satisfy (as not-applicable) the Government ID address-
    verification spec when the submitted ID is classified as a Passport.
    Mutates satisfied_specs in place."""
    if _canonical_doc_type(doc_type) != "government id":
        return
    if "passport" not in (primary_label or "").lower():
        return
    already = {s.get("specification") for s in satisfied_specs}
    for spec in list(specifications):
        text = _spec_text(spec)
        if text in already:
            continue
        if _GOVERNMENT_ID_ADDRESS_SPEC_RE.search(text):
            satisfied_specs.append({
                "specification": text,
                "reason": (
                    "Not applicable — submitted document is classified as a Passport, "
                    "which does not contain a residential address field (unlike a "
                    "Driver's License or State ID)."
                ),
            })
            already.add(text)


# ---------------------------------------------------------------------------
# Deterministic backstop for two real, field-backed Appraisal Report specs
# (ticket 4277 AC9 / PC-05)
# ---------------------------------------------------------------------------
#
# PC-05 ("linked document, nothing marked met") named Appraisal Report as
# one of 3 document types that stay mostly-open even when the right
# document IS linked. The original fix (tickets 4275-4278) left this as
# prompt-reinforcement only, explicitly because no local fixture had real
# Appraisal Report extraction data to build a safe, targeted backstop
# against — the same way PC-12 built one for Credit Report's
# creditTradeLines/mortgageSummary. That data now exists
# (compiled_inputs/aubrey's real Tasktile extraction: appraiser.name/
# appraiser.license, and a non-empty comps[] list with real salePrice/
# adjustedValue/distanceMiles/status per comp), confirmed against
# data/canonical_doc_specs.json's "appraisal report" entries:
#   - "Appraiser must provide his or her license or certification on the
#     appraisal report"
#   - "Appraisal report must include a completed Sales Comparison Approach
#     section... where there are comparable used..."
#
# Deliberately narrow: most of this doc type's ~35 conditioned specs
# (photos, sketches, maps, narrative commentary, limiting-conditions
# certification text, unfavorable-conditions analysis) still have NO
# corresponding field anywhere in any local fixture, so this does NOT
# close AC9 for Appraisal Report — it only stops these 2 specific,
# directly-verifiable specs from staying open by default. Flood Hazard
# Determination and Title Commitment (the other 2 document types PC-05/
# AC9 names) had ZERO real extraction samples in any local fixture as of
# 24 Nov 2026 (neither document type appears in any
# compiled_inputs/*/manifest.json).
#
# 25 Nov 2026 update: audited 94 real historical dev-deployment runs
# (DynamoDB/S3, not local fixtures — see docs/
# tickets-4275-4278-acceptance-criteria-proof.md) and confirmed real
# extraction samples for both. Flood Hazard Determination's real samples
# (49 across 38 "Flood Certification" + 11 "Flood Hazard Determination"
# category instances) carry ONLY date/lender/borrowers — NEVER a
# flood-zone-result field (no specialFloodHazardArea/isInFloodZone/
# floodZone/etc. anywhere), confirming tools/doc_rules.py's
# _flood_required_from_submitted_doc field-key guesses can never fire on
# real data. One spec is still safely backstoppable from pure presence
# (see _apply_flood_hazard_determination_backstop below). Title
# Commitment's real samples (address/vestedIn/loanAmount/vestedPersons)
# don't back ANY of its 13 canonical specs deterministically — those are
# all title-insurer/history/encroachment judgment calls with no
# corresponding extracted field — so no backstop is attempted for Title
# Commitment; guessing at field names for it risks the FALSE POSITIVE
# failure mode PC-05's own analysis flagged as worse than today's
# over-cautious "mostly open". A live cloud run against real production
# data (run 78dbae09, 25 Nov 2026) confirmed Title Commitment currently
# gets ZERO specs credited by the LLM pass either, so this stays fully
# open and in need of a real backstop later, once a field genuinely
# exists to build one from.
# ---------------------------------------------------------------------------

_APPRAISER_LICENSE_SPEC_KEYWORDS = (
    "license or certification", "licensed or certified",
)
# Deliberately NARROW to "sales comparison approach" only. Broader phrases
# like "comparable sales"/"comparable used" were tried first but caused a
# real, live-confirmed false positive: both also appear inside the totally
# unrelated "must contain a street map showing... all comparable used" spec
# (no evidence of a street map exists anywhere) and the "unfavorable
# conditions... comparable sales" commentary spec (no evidence of that
# commentary exists either) — confirmed via data/canonical_doc_specs.json's
# "appraisal report" entry, where "sales comparison approach" as a phrase
# appears in exactly one spec, the one comps[] actually backs.
_SALES_COMPARISON_SPEC_KEYWORDS = (
    "sales comparison approach",
)


def _apply_appraisal_report_backstop(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    all_fields: list[dict],
) -> None:
    """Force-satisfy the appraiser-license spec and the sales-comparison/
    comps spec deterministically off the real appraiser.license /
    comps[] fields — see module comment above for why only these 2 of
    this doc type's many conditioned specs get a backstop. Mutates
    satisfied_specs in place."""
    if _canonical_doc_type(doc_type) != "appraisal report":
        return
    already = {s.get("specification") for s in satisfied_specs}

    has_appraiser_license = False
    has_comps = False
    for fields in all_fields:
        if not isinstance(fields, dict):
            continue
        appraiser = fields.get("appraiser")
        if isinstance(appraiser, dict) and str(appraiser.get("license") or "").strip():
            has_appraiser_license = True
        comps = fields.get("comps")
        if isinstance(comps, list) and any(
            isinstance(c, dict) and (c.get("salePrice") or c.get("adjustedValue"))
            for c in comps
        ):
            has_comps = True

    for spec in list(specifications):
        text = _spec_text(spec)
        if text in already:
            continue
        lower = text.lower()
        if has_appraiser_license and any(
            kw in lower for kw in _APPRAISER_LICENSE_SPEC_KEYWORDS
        ):
            satisfied_specs.append({
                "specification": text,
                "reason": (
                    "Confirmed from the appraisal report's own extracted data — "
                    "the appraiser field includes a license/certification number."
                ),
            })
            already.add(text)
        elif has_comps and any(
            kw in lower for kw in _SALES_COMPARISON_SPEC_KEYWORDS
        ):
            satisfied_specs.append({
                "specification": text,
                "reason": (
                    "Confirmed from the appraisal report's own extracted data — "
                    "the comps field lists one or more comparable sales with "
                    "sale/adjusted price data."
                ),
            })
            already.add(text)


# ---------------------------------------------------------------------------
# Deterministic backstop for the ONE real-field-backed Flood Hazard
# Determination spec (ticket 4277 AC1/AC9/PC-05) — see the module comment
# above _apply_appraisal_report_backstop for the full 25 Nov 2026
# real-production-data audit this is based on.
# ---------------------------------------------------------------------------

# Deliberately just the base presence spec's own distinctive opening
# phrase. Unlike the appraiser-license/sales-comparison specs above, this
# one needs no field-content check at all — "a Flood Certificate was
# provided" IS satisfied by the flood hazard determination document
# itself being on file (its own category match is the evidence), so
# there's no false-positive risk the way guessing at a flood-zone-result
# field would carry.
_FLOOD_CERTIFICATE_BASE_SPEC_KEYWORDS = (
    "flood certificate must be provided",
)


def _apply_flood_hazard_determination_backstop(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    all_fields: list[dict],
) -> None:
    """Force-satisfy the Flood Hazard Determination base spec ("Flood
    Certificate must be provided by the Federal Emergency Management
    Agency (FEMA)") whenever a real flood hazard determination document
    was actually submitted and extracted. This is the ONE spec of this
    doc type's 19 conditioned specs that's pure presence rather than a
    field-content claim — every other spec (names/address/policy number/
    coverage amount/expiration/etc.) requires the SFHA flood_insurance_
    required=true evidence-of-insurance fields that no real production
    sample (49 checked, 25 Nov 2026) has ever carried for this document
    type, so none of those get a backstop. Mutates satisfied_specs in
    place."""
    if _canonical_doc_type(doc_type) != "flood hazard determination":
        return
    already = {s.get("specification") for s in satisfied_specs}

    has_flood_doc = any(isinstance(f, dict) and f for f in all_fields)
    if not has_flood_doc:
        return

    for spec in list(specifications):
        text = _spec_text(spec)
        if text in already:
            continue
        lower = text.lower()
        if any(kw in lower for kw in _FLOOD_CERTIFICATE_BASE_SPEC_KEYWORDS):
            satisfied_specs.append({
                "specification": text,
                "reason": (
                    "A Flood Hazard Determination / Flood Certificate "
                    "document is on file for this property."
                ),
            })
            already.add(text)


_CREDITOR_STOP_TOKENS = frozenset({
    "inc", "llc", "llp", "lp", "corp", "corporation", "co", "company",
    "na", "fsb", "bank", "bk", "mortgage", "mtg", "financial", "fin",
    "services", "service", "svc", "svcin", "serv", "servicing",
    "credit", "union", "cu", "auto", "automotive", "loan", "loans",
    "lending", "group", "usa", "us", "card", "hl", "lt", "of", "the",
    "and", "a", "i",
})


def _creditor_core_tokens(name: str) -> list[str]:
    raw = re.findall(r"[a-z0-9]+", (name or "").lower())
    core = [t for t in raw if t not in _CREDITOR_STOP_TOKENS and len(t) > 1]
    return core if core else raw


def _creditor_matches_any_lender(holder: str, lender_names: list[str]) -> bool:
    """Leniently match a 1003 liability holder against credit-report tradeline
    lender names without matching purely on generic words like 'mortgage'."""
    h_tokens = _creditor_core_tokens(holder)
    if not h_tokens:
        return False
    h_joined = "".join(h_tokens)
    for lender in lender_names:
        l_raw = re.findall(r"[a-z0-9]+", (lender or "").lower())
        if not l_raw:
            continue
        l_set = set(l_raw)
        l_joined = "".join(l_raw)
        if all(
            (ht in l_set)
            or (len(ht) >= 4 and any(lt.startswith(ht) or ht.startswith(lt) for lt in l_raw if len(lt) >= 4))
            for ht in h_tokens
        ):
            return True
        if len(h_joined) >= 3 and h_joined in l_joined:
            return True
    return False


def _guard_credit_references_all_verified(
    doc_type: str,
    satisfied_specs: list[dict],
    all_fields: list[dict],
    reference_context: dict | None,
) -> None:
    """Ensure Credit Report 'verification of all credit references provided on
    the loan application' is ONLY satisfied when ALL declared liability holders
    (100%, not merely a majority) appear in the credit report's tradeline
    lenders. Mutates satisfied_specs in place."""
    if _canonical_doc_type(doc_type) != "credit report":
        return
    if not any("credit reference" in (s.get("specification") or "").lower() for s in satisfied_specs):
        return

    holders = (
        ((reference_context or {}).get("loan_facts") or {}).get("liability_holders_on_application")
        or []
    )
    lenders: list[str] = []
    for f in all_fields:
        if not isinstance(f, dict):
            continue
        for tl in _as_list(f.get("creditTradeLines")):
            if not isinstance(tl, dict):
                continue
            lender_obj = tl.get("lender")
            lname = lender_obj.get("name") if isinstance(lender_obj, dict) else lender_obj
            if not lname:
                lname = tl.get("lenderName") or tl.get("creditor") or tl.get("accountName")
            if isinstance(lname, str) and lname.strip():
                lenders.append(lname.strip())

    all_matched = bool(holders) and bool(lenders) and all(
        _creditor_matches_any_lender(h, lenders) for h in holders
    )
    if not all_matched:
        satisfied_specs[:] = [
            s for s in satisfied_specs
            if "credit reference" not in (s.get("specification") or "").lower()
        ]


_FLOOD_ZONE_FIELD_KEY_TOKENS = (
    "floodzone",
    "sfha",
    "specialfloodhazard",
    "isinfloodzone",
    "infloodzone",
    "floodhazardzone",
    "floodarea",
    "femazone",
    "cbrs",
    "opa",
)

_FLOOD_ZONE_SPEC_KEYWORDS = (
    "special flood hazard",
    "sfha",
    "coastal barrier",
    "cbrs",
    "otherwise protected area",
    "flood zone",
    "flood insurance is required",
)


def _has_explicit_flood_zone_metadata(obj: Any) -> bool:
    """Return True iff *obj* contains a non-empty flood-zone / SFHA / CBRS /
    OPA determination field in its extracted metadata."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            k_norm = re.sub(r"[^a-z0-9]", "", str(k).lower())
            if any(tok in k_norm for tok in _FLOOD_ZONE_FIELD_KEY_TOKENS):
                if v not in (None, "", [], {}, "unknown", "N/A", "n/a"):
                    return True
            if _has_explicit_flood_zone_metadata(v):
                return True
    elif isinstance(obj, list):
        return any(_has_explicit_flood_zone_metadata(item) for item in obj)
    return False


def _guard_flood_zone_metadata_required(
    doc_type: str,
    satisfied_specs: list[dict],
    all_fields: list[dict],
) -> None:
    """Prevent Flood Hazard Determination SFHA / flood-zone specs from being
    falsely marked satisfied when the document's extracted metadata does not
    actually carry a flood-zone / SFHA determination value (absence of a flood
    zone field must default to unsatisfied, never 'not in SFHA'). Mutates
    satisfied_specs in place."""
    if _canonical_doc_type(doc_type) != "flood hazard determination":
        return
    if _has_explicit_flood_zone_metadata(all_fields):
        return
    satisfied_specs[:] = [
        s for s in satisfied_specs
        if not any(kw in (s.get("specification") or "").lower() for kw in _FLOOD_ZONE_SPEC_KEYWORDS)
    ]


# ---------------------------------------------------------------------------
# Deterministic backstop for 2 real-field-backed Bank Statement specs
# (ticket 4276 AC3/AC4 follow-up, 25 Nov 2026) — built on top of
# _annotate_bank_statement_coverage's _coverage_span_days/_coverage_gaps/
# has_coverage_gap fields (tools/shared/manifest_parser.py), confirmed
# real on compiled_inputs/{montes,niccum,nyarko}.
#
# data/canonical_doc_specs.json's "bank statement" entry phrases its
# duration spec as "12 OR 24 consecutive months" — which program applies
# depends on the loan's own documentation-type selection, and there is no
# existing derive_flags() flag distinguishing the two (confirmed via
# tools/doc_rules.py). Rather than guess which applies, this backstop is
# deliberately conservative: it only force-satisfies the duration spec
# when the computed, gap-free coverage span safely covers the LARGER of
# the two possible thresholds (24 months) — correct regardless of which
# program the loan is actually on. A span between 12 and 24 months stays
# open for the LLM to judge using the real documentation-type context it
# has and this code doesn't. AC4 ("gap correctly left open") falls out of
# this by construction: has_coverage_gap=True never gets credited, no
# matter how wide the overall span looks.
#
# The "must be from the same account" spec is different in kind — not a
# duration claim at all, just "do all these statements share one account
# number," which the real `accounts[].accountNumber` field answers
# directly and unambiguously.
# ---------------------------------------------------------------------------

_BANK_STATEMENT_DURATION_SPEC_KEYWORDS = (
    "12 or 24 consecutive months",
)
_BANK_STATEMENT_SAME_ACCOUNT_SPEC_KEYWORDS = (
    "must be from the same account",
)
# Conservative (not exact-calendar-math) threshold for "24 consecutive
# months" — chosen to always be safely within a genuine 24-month span
# rather than risk crediting a span that's actually a bit short of it.
_BANK_STATEMENT_FULL_COVERAGE_SPAN_DAYS = 730


def _apply_bank_statement_coverage_backstop(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    all_fields: list[dict],
) -> None:
    """Force-satisfy the 2 Bank Statement specs backed by real
    _annotate_bank_statement_coverage output (see module comment above).
    Every entry sharing an account group carries the SAME
    _coverage_span_days/has_coverage_gap values (that function's own
    design), so it's enough to find ANY one gap-free, long-enough group
    among all_fields — that one account alone is sufficient real evidence
    the file has the required continuous record. Mutates satisfied_specs
    in place."""
    if _canonical_doc_type(doc_type) != "bank statement":
        return
    already = {s.get("specification") for s in satisfied_specs}

    has_full_gap_free_coverage = False
    account_numbers: set[str] = set()
    for fields in all_fields:
        if not isinstance(fields, dict):
            continue
        span_days = fields.get("_coverage_span_days")
        has_gap = fields.get("has_coverage_gap")
        if (
            isinstance(span_days, int)
            and has_gap is False
            and span_days >= _BANK_STATEMENT_FULL_COVERAGE_SPAN_DAYS
        ):
            has_full_gap_free_coverage = True
        acct_no = _bank_statement_account_number(fields)
        if acct_no:
            account_numbers.add(acct_no)
    same_account_only = len(account_numbers) == 1

    for spec in list(specifications):
        text = _spec_text(spec)
        if text in already:
            continue
        lower = text.lower()
        if has_full_gap_free_coverage and any(
            kw in lower for kw in _BANK_STATEMENT_DURATION_SPEC_KEYWORDS
        ):
            satisfied_specs.append({
                "specification": text,
                "reason": (
                    "Confirmed from the bank statements' own computed coverage — "
                    "continuous, gap-free coverage of at least 24 months is on file."
                ),
            })
            already.add(text)
        elif same_account_only and any(
            kw in lower for kw in _BANK_STATEMENT_SAME_ACCOUNT_SPEC_KEYWORDS
        ):
            satisfied_specs.append({
                "specification": text,
                "reason": (
                    "Confirmed from the bank statements' own extracted account "
                    "numbers — every statement on file is from the same account."
                ),
            })
            already.add(text)


# ---------------------------------------------------------------------------
# Deterministic backstop for the "must include all addenda, amendments,
# and counter-offers" Purchase Contract spec
# ---------------------------------------------------------------------------
#
# This spec has no field on the Purchase Contract itself confirming whether
# any addenda/amendments/counter-offers exist — the only real evidence is
# whether a SEPARATE addendum/amendment/counter-offer document (see
# _is_addendum_like/_split_primary_fallback_docs above) was actually
# submitted alongside the primary contract. But run_satisfaction_pass
# deliberately excludes those fallback-bucket documents from all_fields
# whenever a genuine primary contract ALSO exists (`matches = primary_matches
# or fallback_matches` — see loop below), specifically so an addendum's data
# never overrides the primary contract's own price/terms. That correctly
# protects every OTHER spec, but it also means THIS spec's only possible
# evidence is silently cut off before the LLM ever sees it, leaving it
# permanently undecidable — never confirmed present, never confirmed absent.
#
# Handled here instead, off the SAME primary/fallback split
# run_satisfaction_pass already computed for this document_request: mark
# satisfied when at least one addendum/amendment/counter-offer document was
# actually submitted for this transaction; HIDE it entirely (drop from
# specifications, never surfaced as an open OR satisfied item) when none
# was — there is nothing to confirm either way without one, so leaving it
# open reads as a real documentation gap when it's actually "not checkable,
# no addendum/amendment/counter-offer was submitted."
# ---------------------------------------------------------------------------

_ADDENDA_SPEC_KEYWORDS = (
    "addenda", "addendum", "amendment", "counter-offer", "counter offer", "counteroffer",
)


def _apply_addenda_presence_backstop(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    fallback_matches: list[dict],
) -> None:
    """Resolve (satisfy or hide) the addenda/amendments/counter-offers spec
    deterministically off whether an addendum-like document was actually
    submitted — see module comment above. Mutates specifications and
    satisfied_specs in place.
    """
    if _canonical_doc_type(doc_type) != "purchase contract":
        return
    for spec in list(specifications):
        text = _spec_text(spec)
        lower = text.lower()
        if not any(kw in lower for kw in _ADDENDA_SPEC_KEYWORDS):
            continue
        specifications.remove(spec)
        if fallback_matches:
            names = sorted({
                (m.get("name") or m.get("doc_type") or "addendum document")
                for m in fallback_matches
            })
            satisfied_specs.append({
                "specification": text,
                "reason": (
                    "Addendum/amendment/counter-offer document(s) present in the "
                    f"file: {', '.join(names)}."
                ),
            })
        # else: no addendum-like document exists — dropped from
        # specifications above and NOT added to satisfied_specs, so it's
        # fully hidden rather than left open with no evidence path.


# ---------------------------------------------------------------------------
# Deterministic EMD Check amount cross-check
# ---------------------------------------------------------------------------
#
# Round-4 UAT (30 Nov 2026) found EMD Check's "amount must match the
# earnest money deposit disclosed on the purchase contract" spec graded
# wrong on both purchase loans in the report:
#   - Loan 1 ($105,000 deposit): the engine linked a banking-app
#     screenshot of RENT payments (from the housing-history folder) —
#     0 of 4 characteristics met, and it was the wrong document to begin
#     with. The real proof (4 monthly bank statements showing $106,000
#     paid to the builder) was in the file, unlinked.
#   - Loan 2 ($66,000 deposit): the engine marked this spec "2 of 2 met"
#     — a genuine FALSE PASS — on an escrow-ledger email and a $30,000
#     gift check, neither of which shows $66,000. The real proof (the
#     seller's attorney's receipt letter, the $66,000 wire debit, and the
#     title company's escrow letter) was in the file, unlinked.
#
# The engine already has the authoritative deposit figure from the loan
# data (see tools/shared/xml_parser.py's _extract_earnest_money ->
# scenario_tools.py's build_scenario_summary -> this module's
# _build_reference_context, all wired through this same UAT fix) — these
# two helpers use it to (1) prefer linking whichever EMD-category candidate
# actually contains that figure over one that doesn't, and (2) grade the
# amount-match spec itself deterministically rather than trusting the LLM's
# read of whatever document happened to get linked.
# ---------------------------------------------------------------------------

_EMD_AMOUNT_TOLERANCE_PCT = 0.02  # 2% — covers e.g. loan 1's $106,000 of
# bank-statement payments vs. a $105,000 contract deposit (0.95% apart).

_EMD_AMOUNT_MATCH_SPEC_RE = re.compile(
    r"amount\s+must\s+match.{0,80}(deposit|purchase contract)", re.IGNORECASE
)


def _coerce_amount(val: Any) -> float | None:
    """Best-effort parse of *val* as a dollar figure — handles real
    numbers and numeric strings (with "$"/"," stripped). Returns None for
    anything else, including booleans (``isinstance(True, int)`` is True
    in Python, which would otherwise silently coerce a flag to 1.0/0.0)."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        cleaned = val.strip().replace("$", "").replace(",", "")
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _fields_contain_amount(value: Any, expected: float, _depth: int = 0) -> bool:
    """Recursively scan *value* (typically a document's extracted_fields,
    or any nested dict/list within it) for a numeric leaf within
    _EMD_AMOUNT_TOLERANCE_PCT of *expected*.

    No local fixture carries a real EMD-adjacent document's (escrow
    letter, wire debit, bank statement line item) extracted_fields to
    confirm which field name Tasktile actually uses for a dollar figure
    on it, so this deliberately doesn't key off any specific field name —
    it checks every numeric-looking leaf it can find, the same
    "best-effort against plausible shapes" approach used elsewhere in this
    file (e.g. _bank_statement_account_number). Depth-limited to avoid
    pathological recursion on malformed data.
    """
    if _depth > 6:
        return False
    if isinstance(value, dict):
        return any(_fields_contain_amount(v, expected, _depth + 1) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_fields_contain_amount(v, expected, _depth + 1) for v in value)
    amount = _coerce_amount(value)
    if amount is None or amount <= 0:
        return False
    tolerance = max(expected * _EMD_AMOUNT_TOLERANCE_PCT, 1.0)
    return abs(amount - expected) <= tolerance


def _rerank_emd_matches_by_amount(
    doc_type: str,
    matches: list[dict],
    loan_facts: dict,
) -> list[dict]:
    """When several documents matched EMD Check's own category/alias set,
    prefer whichever one's own extracted_fields actually contains the
    loan's known earnest money deposit amount, instead of leaving
    whatever happened to match first (e.g. a same-category decoy like a
    rent-payment screenshot — round-4 UAT loan 1) as the one shown linked.

    Deliberately conservative: only reorders within the SAME set of
    already-matched documents — never pulls in a document from a
    different doc_type/category, and returns *matches* unchanged whenever
    there's nothing to gain from reordering (fewer than 2 candidates, no
    known deposit amount, none or all of them contain it).
    """
    if _canonical_doc_type(doc_type) != "emd check":
        return matches
    if len(matches) < 2:
        return matches
    expected = _coerce_amount(loan_facts.get("earnest_money_amount"))
    if expected is None:
        return matches
    hits = [m for m in matches if _fields_contain_amount(m.get("extracted_fields") or {}, expected)]
    if not hits or len(hits) == len(matches):
        return matches
    hit_ids = {id(m) for m in hits}
    others = [m for m in matches if id(m) not in hit_ids]
    return hits + others


def _apply_emd_amount_backstop(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    all_fields: list[dict],
    loan_facts: dict,
) -> None:
    """Deterministically grade EMD Check's "amount must match the earnest
    money deposit disclosed on the purchase contract" spec against
    loan_facts["earnest_money_amount"] — see module comment above.

    Unlike every other backstop in this module, this one can also REMOVE
    an already-granted "satisfied" verdict, not just add one: when the
    loan's deposit amount is known but that figure isn't found anywhere
    in this request's matched/companion document content, any
    LLM-granted "satisfied" verdict on this spec is reverted back to open
    instead of left as a false pass (round-4 UAT loan 2's exact finding —
    "2 of 2 met" on documents that don't show the deposit amount). This
    is deliberately narrow: it only overrides a verdict for this one spec
    family, and only when a real ground-truth number exists to check
    against — never a general "don't trust the LLM" policy. When no
    authoritative deposit amount is available at all, this function does
    nothing and the spec is left to the LLM's best-effort read, exactly as
    before this backstop existed. Mutates satisfied_specs in place.
    """
    if _canonical_doc_type(doc_type) != "emd check":
        return
    expected = _coerce_amount(loan_facts.get("earnest_money_amount"))
    if expected is None:
        return

    matching_specs = [
        spec for spec in specifications
        if _EMD_AMOUNT_MATCH_SPEC_RE.search(_spec_text(spec))
    ]
    if not matching_specs:
        return

    found = any(_fields_contain_amount(fields, expected) for fields in all_fields)

    for spec in matching_specs:
        text = _spec_text(spec)
        already = next((s for s in satisfied_specs if s.get("specification") == text), None)
        if found:
            if already is None:
                satisfied_specs.append({
                    "specification": text,
                    "reason": (
                        f"Confirmed deterministically — a submitted document's own "
                        f"data contains ${expected:,.0f}, matching the earnest money "
                        f"deposit amount on the loan file."
                    ),
                })
        elif already is not None:
            satisfied_specs.remove(already)


# ---------------------------------------------------------------------------
# Deterministic backstop for Form 1099-NEC's business-ownership eligibility
# specs
# ---------------------------------------------------------------------------
#
# Live e2e against the deployed EMD fix (30 Nov 2026, compiled_inputs/montes)
# surfaced a second instance of the exact same self-contradiction pattern as
# the EMD bug, this time on Form 1099-NEC: the LLM marked both of the
# following specs "satisfied" while its OWN stated reason said the opposite
# of "satisfied" —
#   "1099 income documentation is limited to individual borrowers being
#    paid via a 1099 who are not the business owner of the entity issuing
#    the 1099"
#   "Self-employed borrowers who are business owners paying their own
#    earnings via a 1099 are not eligible to use this income documentation
#    type"
# — reasoning given: "...ownership of the issuing entity is a program-level
# determination made upstream" / "...cannot be independently determined
# from the form." Confirmed this IS independently determinable: the loan
# file's CURRENT_INCOME_ITEM/EMPLOYER data already carries a per-source
# EmploymentBorrowerSelfEmployedIndicator flag (see
# tools/shared/xml_parser.py's _extract_income_sources(), wired into
# loan_facts["income_sources_on_application"] by _build_reference_context
# above), and montes' own loan file has self_employed=true for "Astrya
# Global" — the exact same name as the 1099's own payer field (confirmed
# against the real manifest: metadata.payer.name="ASTRYA GLOBAL",
# category_id 2103). When the 1099's payer name matches a self-employed
# income source by name, the borrower owns/self-employs through that same
# entity, which is precisely the condition both specs above say makes this
# income documentation type ineligible — so any "satisfied" verdict on them
# is reverted, the same REMOVE-capable pattern as _apply_emd_amount_backstop
# above. Deliberately narrow and one-directional: this never marks these
# specs satisfied on its own (ownership can't be deterministically
# CONFIRMED absent a match — only contradicted), and only reverts when a
# same-name self-employed income source genuinely exists; everything else
# (no name match, no self-employed income sources at all, payer name not
# extracted) is left to the LLM's own read, exactly as before this backstop
# existed.
_1099_OWNERSHIP_SPEC_RE = re.compile(
    r"business owner of the entity issuing the 1099|business owners paying their own earnings via a 1099",
    re.IGNORECASE,
)


def _extract_1099_payer_name(fields: Any) -> str | None:
    """Best-effort payer-name extraction from a Form 1099-NEC's extracted
    fields. Confirmed shape (compiled_inputs/montes manifest.json, category_id
    2103 "Form 1099-NEC"): metadata.payer.name = "ASTRYA GLOBAL" (nested
    dict, preserved as-is by manifest_parser.py's _extract_entity_fields).
    Also tries flatter payerName/payer_name variants in case a different
    extraction run uses a different shape — same "best-effort against
    plausible shapes" convention used elsewhere in this module (e.g.
    _fields_contain_amount above)."""
    if isinstance(fields, list):
        for item in fields:
            name = _extract_1099_payer_name(item)
            if name:
                return name
        return None
    if not isinstance(fields, dict):
        return None
    payer = fields.get("payer")
    if isinstance(payer, dict):
        name = payer.get("name") or payer.get("Name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    for key in ("payerName", "payer_name", "payer_name_text"):
        val = fields.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _apply_1099_owner_backstop(
    doc_type: str,
    specifications: list[Any],
    satisfied_specs: list[dict],
    all_fields: list[dict],
    loan_facts: dict,
) -> None:
    """Deterministically revert a false "satisfied" verdict on Form
    1099-NEC's two business-ownership eligibility specs when the 1099's own
    payer name matches a self-employed income source on the loan
    application — see module comment above. Mutates satisfied_specs in
    place. No-op (leaves the LLM's verdict untouched either way) whenever
    there isn't a real name match to act on.
    """
    if _canonical_doc_type(doc_type) != "1099":
        return

    matching_specs = [
        spec for spec in _as_list(specifications)
        if _1099_OWNERSHIP_SPEC_RE.search(_spec_text(spec))
    ]
    if not matching_specs:
        return

    payer_name = None
    for fields in all_fields:
        payer_name = _extract_1099_payer_name(fields)
        if payer_name:
            break
    if not payer_name:
        return
    payer_norm = _norm_text(payer_name)
    if not payer_norm:
        return

    income_sources = loan_facts.get("income_sources_on_application") or []
    self_employed_match = False
    for src in income_sources:
        if not isinstance(src, dict) or not src.get("self_employed"):
            continue
        employer = src.get("employer")
        if isinstance(employer, str) and _norm_text(employer) == payer_norm:
            self_employed_match = True
            break
    if not self_employed_match:
        return

    for spec in matching_specs:
        text = _spec_text(spec)
        already = next((s for s in satisfied_specs if s.get("specification") == text), None)
        if already is not None:
            satisfied_specs.remove(already)


def _is_account_holder_name_spec(text: str) -> bool:
    """True for specs asking the statement to show the account in the
    borrower's own name/ownership (vs. the business's name), regardless of
    exact wording — e.g. "must show account holder name matching borrower
    or business name", "must show borrower name as account holder", "must
    show clear account ownership by borrower", "must show borrower as
    account owner or authorized signer". Deliberately narrow: only matches
    specs that mention "account" together with a holder/owner/ownership
    term, so it never fires on unrelated bank-statement specs (balance,
    dates, deposits, transaction history, etc.)."""
    t = text.lower()
    if "account" not in t:
        return False
    return bool(_ACCOUNT_HOLDER_NAME_SPEC_RE.search(t))


def _build_reference_context(scenario_summary: dict, submitted_docs: list[dict]) -> dict:
    """Assemble the authoritative cross-reference facts for satisfaction checks.

    Combines borrower identity (from the 1003, or scenario_summary.borrowers
    when no 1003 was submitted) with eligibility-locked loan facts (loan
    amount, LTV, occupancy, purpose, program, subject property) so that
    consistency specs on ANY document — title, deed, hazard insurance, purchase
    contract, appraisal, etc. — can be verified against the loan file rather than
    confirmed from the submitted document alone.
    """
    ctx: dict = {}
    ctx.update(_extract_identity_reference(submitted_docs, scenario_summary))

    ss = scenario_summary or {}
    loan_facts: dict = {}

    numbers = ss.get("numbers", {}) or {}
    for src_key, out_key in (
        ("loan_amount", "loan_amount"),
        ("purchase_price", "purchase_price"),
        ("appraised_value", "appraised_value"),
        # Round-4 UAT (30 Nov 2026): surfaced so EMD Check's amount-match
        # spec can be cross-checked against a real figure — see
        # _apply_emd_amount_backstop and _rerank_emd_matches_by_amount.
        ("earnest_money_amount", "earnest_money_amount"),
        ("LTV", "ltv"),
        ("CLTV", "cltv"),
    ):
        val = numbers.get(src_key)
        if val not in (None, "", [], "unknown"):
            loan_facts[out_key] = val

    for key in ("occupancy", "purpose", "program", "loan_number",
                "cash_out_amount", "borrower_type"):
        val = ss.get(key)
        if val not in (None, "", [], "unknown"):
            loan_facts[key] = val

    # 15 Dec 2026: generalizing the ClosingDate/Note-Date-proxy fix above to
    # other MISMO-sourced fields that are already parsed into
    # scenario_summary (via tools.shared.xml_parser / build_scenario_summary)
    # but, until now, never made it into this reference block -- confirmed
    # against real spec text in data/canonical_doc_specs.json that explicitly
    # calls for cross-checking each one against "the loan file"/"the loan
    # application" rather than trusting the submitted document's own number
    # in isolation:
    #   - note_rate: Prequal Response Form spec requires "LoanNex product
    #     and pricing results matching the loan program, rate, and price
    #     reflected in the loan file" -- lets that (and similar Loan
    #     Estimate/Rate Lock Confirmation/Closing Disclosure rate-
    #     consistency specs) be checked against the loan's actual locked
    #     note rate instead of only the document's own self-reported rate.
    #   - fico / dti: Credit Report's "qualifying credit score" and
    #     threshold specs (e.g. VOE's "minimum credit score of 680", ITIN's
    #     "maximum DTI must be 50%") are evaluated against the eligibility-
    #     locked value that actually qualified this file -- a submitted
    #     Credit Report showing a materially different score/DTI than what
    #     qualified the loan is itself a real discrepancy worth surfacing,
    #     the same category of bug as the EMD-amount backstop above.
    # Deliberately NOT expanding further (property_type/units, loan_terms,
    # flood, reserves, etc. are already surfaced to the document-
    # REQUEST-GENERATION steps via build_scenario_summary's supplemental
    # context block, or handled by doc_rules.py's derive_flags for document
    # SELECTION) -- only adding facts with a concrete, found consistency
    # spec backing them, consistent with this function's existing
    # selective-not-kitchen-sink design.
    credit = ss.get("credit", {}) or {}
    note_rate_val = numbers.get("note_rate")
    if note_rate_val not in (None, "", [], "unknown"):
        loan_facts["note_rate"] = note_rate_val
    dti_val = numbers.get("DTI")
    if dti_val not in (None, "", [], "unknown"):
        loan_facts["dti"] = dti_val
    fico_val = credit.get("fico")
    if fico_val not in (None, "", [], "unknown"):
        loan_facts["fico"] = fico_val

    # 15 Dec 2026: split into two distinct, unambiguous keys instead of one
    # merged "closing_date" field that silently collapsed "a real scheduled
    # ClosingDate" and "a mere LoanEstimatedClosingDate projection" into the
    # same value (confirmed as an actual gap via a real production MISMO
    # export -- Banjara loan -- which carries a genuine <ClosingDate> tag
    # that this code used to treat identically to an estimate, permanently
    # leaving "within N days of Note Date"/"within N days of closing" specs
    # unsatisfiable even when real, usable data existed). See
    # tools.shared.xml_parser's "closing_date_actual"/"closing_date_
    # projected" _FIELD_MAP entries for how the two are told apart at parse
    # time.
    #   - loan_facts["closing_date"]: a REAL, scheduled ClosingDate from the
    #     loan's own MISMO export. The Note is dated at closing, so this IS
    #     safe to use as a Note Date proxy for document-freshness day-count
    #     math (e.g. "appraisal dated within 365 days of Note Date", "1099
    #     within 90 days of Note Date") -- see the reference-block prompt
    #     and the 1099 Note Date instructions above.
    #   - loan_facts["closing_date_estimated"]: unchanged from before -- a
    #     PROJECTION only (LoanEstimatedClosingDate), present ONLY when no
    #     real ClosingDate exists. Still never used for precise day-count
    #     math; see the reference-block prompt's caveat on this key.
    closing_date_actual_val = ss.get("closing_date_actual")
    closing_date_projected_val = ss.get("closing_date_projected")
    if closing_date_actual_val not in (None, "", [], "unknown"):
        loan_facts["closing_date"] = closing_date_actual_val
    elif closing_date_projected_val not in (None, "", [], "unknown"):
        loan_facts["closing_date_estimated"] = closing_date_projected_val

    prop = ss.get("property", {}) or {}
    prop_clean = {
        k: v for k, v in prop.items()
        if v not in (None, "", [], "unknown")
    }
    if prop_clean:
        loan_facts["subject_property"] = prop_clean

    # Liability holders declared on the loan application (parsed from the
    # loan file's LIABILITIES section — e.g. "ROCKET MTG", "ONITY MORTGAGE
    # CORPORA") so a credit-report spec like "must include verification of
    # all credit references on loan application" can be cross-checked
    # against the credit report's own tradeline lender names, instead of
    # having no evidence path at all (there is no field on the credit report
    # itself that says "these are all the borrower's declared creditors" —
    # the loan application is the only place that list exists).
    holders: list[str] = []
    seen_holders: set[str] = set()
    for liab in _as_list(ss.get("liabilities")):
        if not isinstance(liab, dict):
            continue
        holder = str(liab.get("holder") or "").strip()
        if holder and holder.lower() not in seen_holders:
            seen_holders.add(holder.lower())
            holders.append(holder)
    if holders:
        loan_facts["liability_holders_on_application"] = holders

    # 1003-declared income-by-source (employer/payer name + monthly $ amount
    # + income type) — lets income documents (1099, W2, paystub, etc.) be
    # cross-checked against BOTH the source name AND the dollar amount the
    # borrower actually declared on the loan application, not just the
    # name. See tools/shared/xml_parser.py's _extract_income_sources().
    income_sources = [
        src for src in _as_list(ss.get("income_sources"))
        if isinstance(src, dict) and src.get("monthly_amount") is not None
    ]
    if income_sources:
        loan_facts["income_sources_on_application"] = income_sources

    if loan_facts:
        ctx["loan_facts"] = loan_facts

    return ctx


# ---------------------------------------------------------------------------
# 1003 (URLA) completeness + consistency check
# ---------------------------------------------------------------------------
#
# The mandatory 1003 request carries the spec "All sections complete and
# consistent with the loan terms and program".  That is not a discrete
# attribute the generic checker can confirm (there is no single field for it,
# and the 1003 is deliberately not cross-referenced against itself), so it is
# evaluated directly here against the extracted URLA fields:
#
#   Completeness — every borrower must have identity (§1a) populated; that's
#     the one thing that can never legitimately be "not applicable" (an
#     application has to say who's applying). All other sections — income
#     §1b–1e, assets §2a, subject property/loan terms §4a, declarations §5a,
#     and the isSectionXX-conditional ones (§1c/1d, §2c/2d, §3a, §4b) — are
#     NOT required to contain data. A section with an isSectionXX flag set
#     true but every leaf value null is the exact same "flag/content
#     mismatch" pattern as a credit report's null-stub adverse-item field
#     (see the confirmed-clean/empty-data exception in _SATISFACTION_INSTRUCTIONS)
#     or a Purchase Contract's absent assignment clause — the extractor
#     couldn't map real content to the field, and there's no reliable way to
#     tell that apart from a genuine "does not apply" from the structured
#     JSON alone, so both are treated as satisfied rather than a completeness
#     gap. (Previously these were hard-required, which meant a checkbox/
#     content mismatch on the source PDF — or a borrower type like Retired/
#     Fixed Income where §1b legitimately doesn't apply — permanently kept
#     this spec unsatisfied with no way to clear it.)
#   Consistency  — loan-level values the 1003 exposes (loan amount, subject
#     property address, occupancy, purpose) do not conflict with the
#     eligibility-locked loan facts. Still enforced — an actual conflict is
#     real evidence of a problem, unlike an empty/null section.
#
# The spec clears once every borrower has identity data AND nothing on the
# 1003 contradicts the loan; otherwise it stays open for reviewer follow-up.

_1003_BORROWER_KEYS = ("new1003Borrowers", "borrowers")


def _is_1003_completeness_spec(spec_text: str) -> bool:
    t = (spec_text or "").lower()
    return "complete and consistent" in t or "sections complete" in t


def _has_any_value(obj: Any) -> bool:
    """True if *obj* contains at least one non-empty leaf value."""
    if obj is None:
        return False
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, (int, float)):
        return True
    if isinstance(obj, str):
        return obj.strip() != ""
    if isinstance(obj, dict):
        return any(_has_any_value(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_any_value(v) for v in obj)
    return bool(obj)


def _1003_borrowers(extracted_fields: dict) -> list[dict]:
    for k in _1003_BORROWER_KEYS:
        raw = extracted_fields.get(k)
        if raw:
            return [b for b in _as_list(raw) if isinstance(b, dict)]
    return []


def _1003_borrower_name(b: dict) -> str:
    nm = b.get("name") if isinstance(b.get("name"), dict) else b
    if not isinstance(nm, dict):
        return ""
    parts = [nm.get("firstName"), nm.get("middleName"), nm.get("lastName")]
    return " ".join(str(p).strip() for p in parts if p).strip()


def _to_number(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        digits = re.sub(r"[^0-9.]", "", v)
        try:
            return float(digits) if digits else None
        except ValueError:
            return None
    return None


def _norm_text(v: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(v or "").lower()).strip()


# Occupancy is recorded very differently across systems — the loan file
# commonly uses the URLA/investor codes ("NOO", "OO", "SH"), while a 1003
# extraction typically spells out the plain-English occupancy intent
# ("Investment Property", "Primary Residence", "Second Home"). A raw
# substring compare (e.g. "investment property" vs "noo") never overlaps
# even though they mean the same thing, which made the 1003 consistency
# check flag a false conflict on every investment-property loan. Bucket both
# sides into the same small set of canonical occupancy types before
# comparing so real synonyms match and only genuine mismatches (e.g. the
# 1003 saying "Primary Residence" when the loan file says "NOO") still flag.
_OCCUPANCY_BUCKETS: dict[str, str] = {
    "noo": "investment", "non owner occupied": "investment",
    "nonowneroccupied": "investment", "investment": "investment",
    "investment property": "investment", "rental property": "investment",
    "oo": "primary", "owner occupied": "primary",
    "primary residence": "primary", "primary home": "primary",
    "principal residence": "primary",
    "sh": "second_home", "second home": "second_home",
    "secondary residence": "second_home", "vacation home": "second_home",
}


def _occupancy_bucket(v: Any) -> str:
    t = _norm_text(v)
    if t in _OCCUPANCY_BUCKETS:
        return _OCCUPANCY_BUCKETS[t]
    # Fall back to substring containment against the known phrases (handles
    # values with extra words, e.g. "Investment Property - Non Owner").
    for phrase, bucket in _OCCUPANCY_BUCKETS.items():
        if phrase in t or t in phrase:
            return bucket
    return t


def _evaluate_1003_completeness_consistency(
    extracted_fields: dict,
    reference_context: dict | None,
) -> tuple[bool, str]:
    """Return (satisfied, reason) for the 1003 'complete and consistent' spec."""
    borrowers = _1003_borrowers(extracted_fields)
    if not borrowers:
        return False, "No borrower application data was extracted from the 1003."

    # --- Completeness: only borrower identity is a hard requirement ---
    # Every other section (income, assets, subject property/loan terms,
    # declarations, and all isSectionXX-conditional sections) is allowed to
    # be empty/null — see the module comment above for why an empty section
    # is treated the same as "confirmed not applicable" rather than a gap.
    missing_all: list[str] = []
    for idx, b in enumerate(borrowers):
        label = _1003_borrower_name(b) or f"borrower #{idx + 1}"
        if not _1003_borrower_name(b):
            missing_all.append(f"{label}: identity (§1a)")

    if missing_all:
        return False, (
            "Incomplete — the following 1003 sections have no extracted data: "
            + "; ".join(missing_all)
        )

    # --- Consistency: loan-level values on the 1003 must match loan facts ---
    loan_facts = (reference_context or {}).get("loan_facts", {}) or {}
    primary = borrowers[0]
    s4a = primary.get("section4a") or {}
    conflicts: list[str] = []
    checked: list[str] = []

    la_1003 = _to_number(s4a.get("loanAmount"))
    la_ref = _to_number(loan_facts.get("loan_amount"))
    if la_1003 and la_ref:
        checked.append("loan amount")
        if abs(la_1003 - la_ref) > max(1.0, 0.01 * la_ref):
            conflicts.append(f"loan amount ({la_1003:.0f} vs loan file {la_ref:.0f})")

    subj = loan_facts.get("subject_property", {}) or {}
    addr = s4a.get("propertyAddress") or {}
    if isinstance(addr, dict) and subj:
        z1 = str(addr.get("zipCode") or addr.get("zip") or "").strip()[:5]
        z2 = str(subj.get("zip") or subj.get("zipCode") or "").strip()[:5]
        if z1 and z2:
            checked.append("property ZIP")
            if z1 != z2:
                conflicts.append(f"property ZIP ({z1} vs loan file {z2})")

    occ_1003 = _norm_text(s4a.get("occupancy"))
    occ_ref = _norm_text(loan_facts.get("occupancy"))
    if occ_1003 and occ_ref:
        checked.append("occupancy")
        if _occupancy_bucket(s4a.get("occupancy")) != _occupancy_bucket(loan_facts.get("occupancy")):
            conflicts.append(f"occupancy ({s4a.get('occupancy')} vs loan file {loan_facts.get('occupancy')})")

    if conflicts:
        return False, "Inconsistent with the loan terms: " + "; ".join(conflicts)

    consistency_note = (
        f"no conflicts found against the loan file ({', '.join(checked)})"
        if checked else "no loan-level values were present on the 1003 to cross-check"
    )
    return True, (
        "Borrower identity is present for all applicants, and "
        + consistency_note + "."
    )


def _check_1003_specs(
    doc_type: str,
    specifications: list,
    extracted_fields: dict,
    reference_context: dict | None,
) -> list[dict]:
    """Satisfaction check for the 1003.

    The generic 'complete and consistent' spec is evaluated deterministically
    (completeness + consistency); any other specs (e.g. signed/dated) fall back
    to the standard extracted-fields LLM check, confirmed from the 1003's own
    fields only (no reference context, since the 1003 IS the reference).
    """
    completeness_specs: list = []
    other_specs: list = []
    for s in _as_list(specifications):
        (completeness_specs if _is_1003_completeness_spec(_spec_text(s)) else other_specs).append(s)

    satisfied = _llm_check_specs(doc_type, other_specs, extracted_fields, reference_context=None)

    for s in completeness_specs:
        ok, reason = _evaluate_1003_completeness_consistency(extracted_fields, reference_context)
        if ok:
            satisfied.append({"specification": _spec_text(s), "reason": reason})

    return satisfied


def _attribute_satisfied_specs(
    satisfied_specs: list[dict],
    all_field_doc_ids: list[list[str]],
    all_field_labels: list[str],
    matched_ids: list[str],
) -> None:
    """Resolve each satisfied spec's document attribution in place.

    _llm_check_specs (when given multiple documents as an array — see its
    ``multi_doc_note``) returns a positional ``satisfied_by_indices`` list on
    each satisfied item: which entries of the array it was actually shown
    provided evidence for that specific spec. This resolves those positions
    back to real document UUID(s)/label(s) via ``all_field_doc_ids``/
    ``all_field_labels`` (built in lockstep in run_satisfaction_pass), and
    stamps the result as ``satisfied_by_document_ids``/``satisfied_by_labels``
    on each spec — e.g. for two Hazard Insurance documents A and B where A
    alone backs spec "a", and both A and B back spec "b", spec "a" ends up
    with ``satisfied_by_document_ids == [A's id]`` and spec "b" with
    ``[A's id, B's id]``.

    This is what compute_document_confidence's multi-document corroboration
    signal is built from (see ``_multi_document_match_adjustment``) — specs
    backed by MORE than one of the matched documents are stronger evidence
    than specs backed by only one, and a matched document that never backs
    ANY satisfied spec is a signal the match may be spurious.

    Entries with no usable per-spec attribution — deterministic backstops
    that append directly to ``satisfied_specs`` (tradeline/tri-merge/name-
    cross-reference/passport/addenda), the 1003 check, the ownership-
    companion force-satisfy block, or an LLM response that omitted/
    mis-indexed ``satisfied_by`` — fall back to the WHOLE matched-document
    set. That's the same "we know *a* match exists, just not which part of
    it" information the old flat ``_CONFIDENCE_DOCUMENT_MATCH_BONUS`` relied
    on exclusively; here it's just the fallback, not the only signal.
    """
    for spec in satisfied_specs:
        if spec.get("satisfied_by_document_ids"):
            # Already attributed (blanket-alias branch stamps this directly
            # and never calls this function, but defensive regardless).
            continue
        indices = spec.pop("satisfied_by_indices", None) or []
        doc_ids: list[str] = []
        labels: list[str] = []
        for idx in indices:
            if 0 <= idx < len(all_field_doc_ids):
                for did in all_field_doc_ids[idx]:
                    if did not in doc_ids:
                        doc_ids.append(did)
                label = all_field_labels[idx] if idx < len(all_field_labels) else ""
                if label and label not in labels:
                    labels.append(label)
        if not doc_ids:
            doc_ids = list(matched_ids)
        if doc_ids:
            spec["satisfied_by_document_ids"] = doc_ids
        if labels:
            spec["satisfied_by_labels"] = labels


# Ticket 4276 ("Link the Right Copy of Each Document"): canonical types
# where a submitted document legitimately carries a DIFFERENT property's
# address (an other-properties folder on a multi-REO borrower) that must
# not be linked to the SUBJECT property's own condition -- Hazard
# Insurance linked to an expired policy from another property, or a Lease
# for another property linked to Current Lease Agreement, were both
# confirmed on loan 513.
#
# "property tax certificate" added 9 Dec 2026 (round-6 UAT, SBIQ-4276):
# confirmed on loan 3 (90000108529) -- its "property tax certificate"
# alias set matches both the real "Tax Cert" category (propertyAddress "15785
# MANDAN RD", Apple Valley CA -- the actual subject property) and an
# unrelated "Property Tax" category (propertyAddress "2925 W BARREL DR",
# Tucson AZ -- a different property entirely, presumably from another REO
# the borrower owns), and both were linking to the same condition with no
# address filtering. Confirmed both documents carry a `propertyAddress`
# dict extracted field, so this needs no new address-key lookup support.
_PROPERTY_SCOPED_TYPES = {
    "hazard insurance", "flood hazard determination", "rental agreement",
    "property tax certificate",
}

# Ticket 4277 ("Keep Each Condition's Requirements to What Applies"):
# cross-reference target names (see data/canonical_doc_specs.json's
# "cross_references" entries, e.g. Appraisal Report's "dated within 365
# days of the Note date" spec) that only exist once the loan has actually
# closed -- same closing-stage reasoning as doc_rules.py's
# _CLOSING_STAGE_SUPPRESSED set. A cross-document check against one of
# these can never resolve on a pre-closing file, on ANY loan, so it must
# not be reported as a "missing_sibling_document" gap (which reads to a
# broker as something wrong with THIS file) -- see the
# "not_yet_available_pre_closing" status in run_satisfaction_pass' cross-
# document-checks loop below.
_CLOSING_ONLY_CROSS_REF_TYPES = {
    "mortgage note", "promissory note", "note", "deed of trust",
    "security instrument", "grant deed",
}
# Candidate metadata/extracted-field keys that might carry a submitted
# document's own property address -- checked in order. Broad on purpose;
# no local fixture has a multi-property Hazard/Flood/Lease manifest to
# confirm the exact real-world key against.
_DOC_PROPERTY_ADDRESS_KEYS = (
    "propertyAddress", "property_address", "insuredPropertyAddress",
    "statementAddress", "address",
)


# Street-line keys to prefer, in order, when a document's address is a
# structured dict rather than a flat string -- see _address_key's 9 Dec
# 2026 fix below.
_ADDRESS_DICT_STREET_KEYS = (
    "address1", "address_1", "addressLine1", "address_line_1",
    "street", "street1", "streetAddress", "line1", "fullAddress",
)


def _address_key(addr: object) -> str:
    """Loose normalization for comparing two property addresses that may
    be formatted differently (unit numbers, abbreviations, casing) --
    keeps only the leading street-number + first street-name token, which
    is stable enough to tell two genuinely different properties apart
    without false-negative-ing on formatting noise. Returns "" for
    anything unusable (never used to positively match, only to compare
    two non-empty keys).

    Round-6 UAT (9 Dec 2026, SBIQ-4275): a structured address dict (e.g.
    Tasktile's `propertyAddress: {city, state, zipCode, address1, ...}`)
    used to be flattened by blindly joining EVERY string/int value in
    whatever order the dict happened to iterate in -- for a dict shaped
    {city, state, zipCode, address1, ...}, that put city/state/zip FIRST
    and the actual street line fourth, so the "first 3 tokens" truncation
    below kept only "<city> <state> <zip>" and silently discarded the
    street address entirely. Confirmed on loan 4 (round-6 UAT):
    `propertyAddress={"city": "Antioch", "state": "California", "zipCode":
    "94509", "address1": "1321 Aster Dr"}` normalized to "antioch
    california 94509" instead of "1321 aster dr", so a submitted Rental
    Agreement for the correct subject property was wrongly treated as a
    different-property document and filtered out by
    _filter_to_subject_property -- the root cause of "Current Lease
    Agreement" never linking despite the signed lease being in the file.
    Now prefers an explicit street-line key first; only falls back to
    joining every value (old behavior) when the dict has none of them."""
    if isinstance(addr, dict):
        street = next(
            (addr[k] for k in _ADDRESS_DICT_STREET_KEYS
             if isinstance(addr.get(k), (str, int)) and str(addr.get(k)).strip()),
            None,
        )
        addr = street if street is not None else " ".join(
            str(v) for v in addr.values() if isinstance(v, (str, int))
        )
    s = str(addr or "").strip().lower()
    if not s:
        return ""
    raw_tokens = "".join(c if c.isalnum() or c.isspace() else " " for c in s).split()
    # Strip ordinal suffixes ("44th" -> "44") so a street number/name token
    # compares equal regardless of which side spelled it with the ordinal
    # and which didn't. Confirmed needed on loan 2 (round-6 UAT): the
    # subject address field says "934 44th Street 1" but the submitted
    # Property Tax documents' own extracted address1 says "934 44 STREET
    # ..." (no ordinal) -- without this, "44th" vs "44" made every one of
    # that loan's 3 property-tax documents look like a different property
    # and get wrongly filtered out, a real false-negative regression risk
    # introduced by adding "property tax certificate" to
    # _PROPERTY_SCOPED_TYPES.
    tokens = [re.sub(r"^(\d+)(st|nd|rd|th)$", r"\1", t) for t in raw_tokens]
    return " ".join(tokens[:3])


def _is_subject_property_doc(sdoc: dict, subject_address: str) -> bool:
    """True unless this submitted doc clearly carries a DIFFERENT
    property's address than the subject property -- defaults to True
    (include) whenever either side's address is missing/unparseable,
    since under-filtering (missing a real address mismatch) is far safer
    than over-filtering (dropping a legitimate subject-property document
    just because this doc type doesn't happen to carry an address field).
    """
    subject_key = _address_key(subject_address)
    if not subject_key:
        return True
    fields = sdoc.get("extracted_fields") or {}
    for key in _DOC_PROPERTY_ADDRESS_KEYS:
        doc_key = _address_key(fields.get(key))
        if doc_key:
            return doc_key == subject_key
    return True


def _filter_to_subject_property(
    matches: list[dict], doc_type_canonical: str, scenario_summary: dict,
) -> list[dict]:
    """Drop submitted docs for a different property than the subject
    property, for the canonical doc_types in _PROPERTY_SCOPED_TYPES only.
    See that set's docstring (ticket 4276)."""
    if doc_type_canonical.strip().lower() not in _PROPERTY_SCOPED_TYPES:
        return matches
    subject_address = (scenario_summary.get("property") or {}).get("address") or ""
    # scenario_tools.py's build_scenario_summary uses the literal string
    # "unknown" (not None/"") as its universal sentinel for "field not
    # resolved" -- confirmed the root cause of a real bug (round-6 UAT,
    # SBIQ-4275): treating "unknown" as a real, comparable address meant a
    # genuinely correct same-property document could never match it (no
    # real address literally equals the word "unknown"), so it was wrongly
    # excluded instead of safely un-filtered. Normalize it to "" here so it
    # hits the same "address not known -> don't filter" path as a missing
    # field everywhere else in this function.
    if subject_address.strip().lower() == "unknown":
        subject_address = ""
    # Deliberately NOT falling back to the unfiltered set when this zeros
    # out every match -- that's the entire point of the ticket (513's
    # Hazard Insurance case: a policy for a different property existed,
    # the subject property's own policies did not, and the condition
    # should correctly show "not in file" rather than linking the wrong
    # property's document just because it was the only candidate).
    # _is_subject_property_doc itself already defaults to True (include)
    # whenever either address is missing/unparseable, which is the real
    # safety net against over-filtering on bad data.
    return [m for m in matches if _is_subject_property_doc(m, subject_address)]


# Statuses that read as a clean/current mortgage tradeline on a credit
# report -- see _find_credit_report_clean_mortgage_tradeline.
def _find_appraisal_report_docs(submitted_docs: list[dict]) -> list[dict]:
    """Return submitted Appraisal Report docs (excluding delivery confirmations,
    invoices, reviews, etc.) for the Rental Income / FNMA Form 1007 fallback
    link.

    Form 1007 (Single Family Comparable Rent Schedule) is frequently bundled
    inside the multi-page Appraisal Report PDF without a separate manifest
    entry or rent-schedule metadata field. Linking the Appraisal Report's
    document_ids when no standalone Lease / 1007 is present lets the UI and
    downstream OCR Auditor inspect the appraisal for the embedded 1007.
    """
    matched: list[dict] = []
    for sdoc in submitted_docs:
        name = (sdoc.get("name") or "").strip().lower()
        dtype = (sdoc.get("doc_type") or "").strip().lower()
        if (
            "appraisal report" in name
            or dtype in ("appraisal_report", "appraisal report")
        ):
            if _submitted_doc_ids(sdoc):
                matched.append(sdoc)
    return matched


_RENTAL_INCOME_APPRAISAL_FALLBACK_TYPES = frozenset({
    "rental income",
    "fnma form 1007",
    "fnma form 1025",
})


_CLEAN_MORTGAGE_TRADELINE_STATUSES = {"as agreed", "paid", "current"}


def _find_credit_report_clean_mortgage_tradeline(submitted_docs: list[dict]) -> dict | None:
    """Return the submitted Credit Report doc if its own extracted
    ``creditTradeLines`` show at least one Mortgage-type tradeline reported
    clean/current (status in _CLEAN_MORTGAGE_TRADELINE_STATUSES, no
    30/60/90-day late markers) -- else None.

    Round-8 UAT (16 Dec 2026, loan 92300220661, SBIQ-4274/3967 follow-up):
    "Verification of Mortgage" is unconditionally floored (doc_rules.py)
    whenever the borrower's current-residence basis is "own" or
    has_reo/is_refinance fires, with nothing checking whether the credit
    report already documents the mortgage payment history cleanly. VOM's
    own canonical spec text (data/canonical_doc_specs.json) literally
    scopes the requirement to "mortgage ... payments NOT reflected on the
    credit report" -- this helper lets run_satisfaction_pass act on that
    qualifier when no VOM-categorized document was submitted at all.
    Deliberately narrow: a delinquent/mixed tradeline, or no mortgage
    tradeline at all, returns None and leaves VOM exactly as unsatisfied
    as before.
    """
    for sdoc in submitted_docs:
        name = (sdoc.get("name") or "").strip().lower()
        dtype = (sdoc.get("doc_type") or "").strip().lower()
        if "credit report" not in name and "credit_report" not in dtype and dtype != "credit_report":
            continue
        fields = sdoc.get("extracted_fields")
        if not isinstance(fields, dict):
            continue
        tradelines = fields.get("creditTradeLines")
        if not isinstance(tradelines, list):
            continue
        for tl in tradelines:
            if not isinstance(tl, dict):
                continue
            if str(tl.get("creditTradeLineType") or "").strip().lower() != "mortgage":
                continue
            status = str(tl.get("status") or "").strip().lower()
            if status not in _CLEAN_MORTGAGE_TRADELINE_STATUSES:
                continue
            any_late = False
            for key in ("late30To59", "late60To89", "late90Plus"):
                try:
                    if float(tl.get(key) or 0) > 0:
                        any_late = True
                        break
                except (TypeError, ValueError):
                    continue
            if not any_late:
                return sdoc
    return None


def _business_license_satisfied_via_bank_statements(
    submitted_docs: list[dict],
    scenario_summary: dict,
) -> list[dict]:
    """Return the submitted business Bank Statement doc(s) when they already
    satisfy the "Business License" document_request's underlying purpose for
    a self-employed, bank-statement-income borrower -- else [].

    NQM Funding Underwriting Guidelines, "VERIFICATION OF SELF- EMPLOYMENT"
    (p. 55), quoted verbatim: "the existence of the business must be
    independently verified through a disinterested third party ... Sources
    may include: [CPA/EA/PTIN/CTEC/Tax Attorney, regulatory agency, or
    applicable licensing bureau] / [Secretary of State listing reflecting
    current year registration] / [Verification of a phone and address
    listing using the Internet] / [... evidence of receipt of business
    income within 30 days of the note supported by either invoices, bank
    statements showing business deposits, or similar means to support the
    business' recent operation]." A business license is only ONE of four
    listed acceptable sources, not a standalone mandatory document -- yet
    doc_rules.py's `_eligibility_category_doc_map()["business license"]`
    floors a literal, HARD-STOP "current, unexpired business license"
    requirement for every self-employed borrower whose eligibility JSON's
    generic "Income Documentation (Bank Statement - Business)" checklist
    template includes "Business License" as an `expected` key (confirmed:
    that same requirement's own `message` text -- the guideline-sourced
    field -- never mentions a business license at all, only "Proof of 2-
    year Self Employment", "NQMF Business Narrative", and the bank
    statements themselves).

    This pipeline has no real-time way to check a Secretary of State
    registry or do an internet phone/address lookup, so the only one of
    the guideline's four alternative sources it can ever act on is the
    last one -- and when the borrower's qualifying income documentation IS
    bank statements (the common case this bug hits), those bank statements
    are already being submitted and reviewed as their own document_request.
    Confirmed against a real loan (92300220661-class borrower, self-
    employed via "Bank Statements: 12 Mo." income doc, business "Prestige
    Adult Care Home LLC") where a submitted CPA letter independently
    confirms "The company is currently active for 2026" -- i.e. real,
    independent third-party verification of business existence was
    genuinely present in the file, just not in the one specific form
    ("Business License") this document_request insists on.

    Deliberately narrow: only fires when (a) the borrower's primary income
    is actually documented via bank statements (not just self-employed by
    label -- e.g. a self-employed borrower using Full Doc/P&L income isn't
    covered by this specific guideline sentence) and (b) at least one Bank
    Statement document was actually submitted.
    """
    income_profile = (scenario_summary or {}).get("income_profile") or {}
    primary_income_type = str(income_profile.get("primary_income_type") or "").strip().lower()
    income_doc_label = str(income_profile.get("income_doc_label") or "").strip().lower()
    is_bank_statement_income = (
        primary_income_type == "bank_statement" or "bank statement" in income_doc_label
    )
    if not is_bank_statement_income:
        return []
    return _find_all_submitted_docs("bank statement", submitted_docs)


def run_satisfaction_pass(
    document_requests: list[dict],
    submitted_docs: list[dict],
    scenario_summary: dict,
) -> tuple[int, int]:
    """Cross-check *document_requests* against *submitted_docs*, moving
    satisfied specs from 'specifications' to 'satisfied_specifications'.

    Mutates each request in place. Returns (total_checked, total_satisfied).

    Reused by cross_check_satisfaction (borrower) and the co-borrower pass so
    both parties are evaluated with identical satisfaction semantics against
    their own manifest.
    """
    from tools.doc_rules import canonical_display_name

    # Authoritative cross-reference facts (borrower identity from the 1003 +
    # eligibility-locked loan facts) used to cross-check consistency specs
    # (name, address, loan amount, occupancy, ...) on other documents.
    reference_context = _build_reference_context(scenario_summary, submitted_docs)

    total_checked = 0
    total_satisfied_specs = 0

    for dr in document_requests:
        doc_type = dr.get("document_type") or ""
        primary_matches, fallback_matches = _split_primary_fallback_docs(doc_type, submitted_docs)
        primary_matches = _filter_to_subject_property(primary_matches, doc_type, scenario_summary)
        fallback_matches = _filter_to_subject_property(fallback_matches, doc_type, scenario_summary)
        # Round-4 UAT (30 Nov 2026): when multiple EMD-category candidates
        # matched, prefer whichever one actually contains the loan's known
        # deposit amount over a same-category decoy — see
        # _rerank_emd_matches_by_amount's docstring.
        primary_matches = _rerank_emd_matches_by_amount(
            doc_type, primary_matches, reference_context.get("loan_facts", {}) or {},
        )
        matches = primary_matches or fallback_matches
        # True when the ONLY thing standing in for this document_type is an
        # addendum/amendment/counter-offer (no genuine primary document was
        # submitted) — e.g. a Counteroffer with no underlying Purchase
        # Contract. assign_statuses() (run earlier, before real specs are
        # checked) optimistically set status="satisfied_but_review_required"
        # just because *some* document with a matching alias/category
        # existed in document_inventory — it has no concept of "addendum
        # only". Handled immediately below: a fallback-only match is always
        # forced back to "needed" with no satisfied specs and no
        # document_ids, regardless of what a satisfaction check might say.
        fallback_only = bool(fallback_matches) and not primary_matches
        if not matches:
            # Round-8 UAT (16 Dec 2026, loan 92300220661, "Current Lease
            # Agreement" showing satisfied_but_review_required with zero
            # document_ids and every spec still open): assign_statuses()
            # (run earlier) sets status="satisfied_but_review_required"
            # purely off a category/alias hit against the raw inventory --
            # it has no concept of the subject-property filter applied
            # above. When that filter (_filter_to_subject_property) is the
            # reason *matches* ends up empty here -- i.e. a document of
            # the right type/category genuinely exists in the manifest but
            # is for a different property (e.g. a lease on one of the
            # borrower's OTHER investment properties, not the subject) --
            # the optimistic status is stale and must be corrected the
            # same way the fallback_only branch below already corrects
            # its own optimistic-status case: force back to "needed" with
            # no document_ids, so the request doesn't silently look
            # resolved while citing no real evidence.
            #
            # "Verification of Mortgage" carve-out (same round-8 UAT):
            # when no VOM-categorized document exists at all, check
            # whether the submitted Credit Report already documents the
            # mortgage payment history cleanly -- see
            # _find_credit_report_clean_mortgage_tradeline's docstring.
            if doc_type.strip().lower() == "verification of mortgage":
                credit_report_doc = _find_credit_report_clean_mortgage_tradeline(submitted_docs)
                if credit_report_doc is not None:
                    cr_ids = _submitted_doc_ids(credit_report_doc)
                    satisfied_specs = [
                        {
                            "specification": _spec_text(spec),
                            "reason": (
                                "Credit report already documents this mortgage's payment "
                                "history as current/paid-as-agreed with no 30/60/90-day "
                                "late markers -- satisfies the institutional verification "
                                "this request exists to obtain; no separate VOM needed."
                            ),
                            "satisfied_by_document_ids": cr_ids,
                        }
                        for spec in _as_list(dr.get("specifications", []))
                    ]
                    dr["specifications"] = []
                    dr["satisfied_specifications"] = satisfied_specs
                    dr["status"] = "satisfied_but_review_required"
                    dr["document_ids"] = cr_ids
                    total_checked += 1
                    total_satisfied_specs += len(satisfied_specs)
                    continue

            # "Business License" carve-out: when no document literally
            # categorized "Business License" exists, check whether the
            # borrower's own submitted bank statements already satisfy the
            # guideline's business-existence verification -- see
            # _business_license_satisfied_via_bank_statements's docstring.
            if doc_type.strip().lower() == "business license":
                bank_stmt_docs = _business_license_satisfied_via_bank_statements(
                    submitted_docs, scenario_summary,
                )
                if bank_stmt_docs:
                    bs_ids: list[str] = []
                    for bsdoc in bank_stmt_docs:
                        bs_ids.extend(_submitted_doc_ids(bsdoc))
                    satisfied_specs = [
                        {
                            "specification": _spec_text(spec),
                            "reason": (
                                "NQM Funding's VERIFICATION OF SELF-EMPLOYMENT "
                                "guideline (p. 55) treats a business license as "
                                "only one of several acceptable ways to "
                                "independently verify the business exists -- "
                                "it also explicitly accepts 'evidence of "
                                "receipt of business income ... supported by "
                                "... bank statements showing business "
                                "deposits'. This borrower's self-employment "
                                "income is documented via the submitted "
                                "business bank statements, which already "
                                "satisfies that verification; no separate "
                                "business license is required."
                            ),
                            "satisfied_by_document_ids": bs_ids,
                        }
                        for spec in _as_list(dr.get("specifications", []))
                    ]
                    dr["specifications"] = []
                    dr["satisfied_specifications"] = satisfied_specs
                    dr["status"] = "satisfied_but_review_required"
                    dr["document_ids"] = bs_ids
                    total_checked += 1
                    total_satisfied_specs += len(satisfied_specs)
                    continue

            # "Rental Income" / "FNMA Form 1007" / "FNMA Form 1025" fallback
            # link: when no standalone Lease or Form 1007 exists in the
            # manifest, link the submitted Appraisal Report's document_ids
            # because Form 1007 is commonly bundled inside the appraisal PDF.
            # Keep specifications open (satisfied_specifications=[]) and mark
            # status="satisfied_but_review_required" so the UI / OCR Auditor
            # verifies the embedded 1007 rather than assuming satisfaction.
            if doc_type.strip().lower() in _RENTAL_INCOME_APPRAISAL_FALLBACK_TYPES:
                appraisal_docs = _find_appraisal_report_docs(submitted_docs)
                if appraisal_docs:
                    app_ids: list[str] = []
                    for adoc in appraisal_docs:
                        for aid in _submitted_doc_ids(adoc):
                            if aid not in app_ids:
                                app_ids.append(aid)
                    dr["satisfied_specifications"] = []
                    dr["status"] = "satisfied_but_review_required"
                    dr["document_ids"] = app_ids
                    open_specs = _as_list(dr.get("specifications", []))
                    _summarize_fn = globals().get("_llm_summarize_document_requirements")
                    if open_specs and callable(_summarize_fn):
                        dr["reasoning"] = _summarize_fn(
                            doc_type, [], open_specs, None, dr.get("reasons_needed"),
                        )
                    continue

            dr["satisfied_specifications"] = []
            dr["status"] = "needed"
            dr["document_ids"] = []
            # 14 Dec 2026: no document of this type was submitted at all --
            # a single document-level reasoning summarizing this document's
            # full requirements picture (nothing confirmed, everything
            # open) is still generated (not skipped as a cost-saving
            # measure) per explicit user request.
            open_specs = _as_list(dr.get("specifications", []))
            if open_specs:
                dr["reasoning"] = _llm_summarize_document_requirements(
                    doc_type, [], open_specs, None, dr.get("reasons_needed"),
                )
            continue

        total_checked += 1

        # A fallback-only match (e.g. a Counteroffer standing in for a
        # Purchase Contract, with no genuine primary document submitted)
        # can never satisfy the parent document's specs, full stop — even
        # when the fallback document genuinely, non-contradictorily
        # contains some of the requested data (e.g. a buyer name that
        # happens to also appear on the counteroffer). Running the spec
        # check against it risks the LLM legitimately confirming a spec or
        # two off real (non-mismatched) data, which would keep the request
        # "satisfied_but_review_required" and leave the counteroffer's
        # document_ids as "the" connected document — exactly what the
        # addendum/fallback carve-out exists to prevent. So skip the
        # satisfaction check entirely for fallback-only matches: leave
        # specifications untouched, report zero satisfied specs, and force
        # status back to "needed" with no document_ids, regardless of what
        # module 01 happened to generate as specs on this run.
        if fallback_only:
            dr["satisfied_specifications"] = []
            dr["status"] = "needed"
            dr["document_ids"] = []
            # Same reasoning as the no-matches branch above -- a fallback-
            # only match (e.g. a Counteroffer standing in for a Purchase
            # Contract) is not genuine evidence for this request either.
            open_specs = _as_list(dr.get("specifications", []))
            if open_specs:
                dr["reasoning"] = _llm_summarize_document_requirements(
                    doc_type, [], open_specs, None, dr.get("reasons_needed"),
                )
            continue

        # Physical UUID(s) of every matched manifest document, so the
        # condition points back to all the submitted files — the ones a
        # reviewer should open to confirm/close it. Stamped on match so a
        # "satisfied_but_review_required" condition carries the file(s) the
        # reviewer needs.
        matched_ids: list[str] = []
        for m in matches:
            for mid in _submitted_doc_ids(m):
                if mid not in matched_ids:
                    matched_ids.append(mid)
        if matched_ids:
            dr["document_ids"] = matched_ids

        # The "primary" match drives blanket-alias / 1003 handling below —
        # same document that _find_submitted_doc would have picked.
        sdoc = matches[0]

        # When the match came through a blanket alias (functionally
        # equivalent document), treat ALL specs as satisfied.
        sdoc_name = (sdoc.get("name") or "").strip().lower()
        if _is_blanket_alias(doc_type, sdoc_name):
            satisfied_specs = [
                {
                    "specification": _spec_text(spec),
                    "reason": (
                        f"Satisfied — equivalent document '{sdoc.get('name', '')}' "
                        f"is present in the manifest"
                    ),
                    # Trivial attribution: a blanket alias means the single
                    # equivalent document satisfies everything on its own —
                    # see _attribute_satisfied_specs' docstring for why every
                    # other branch needs real per-spec resolution but this
                    # one doesn't.
                    "satisfied_by_document_ids": list(matched_ids),
                    "satisfied_by_labels": [sdoc.get("name", "")] if sdoc.get("name") else [],
                }
                for spec in _as_list(dr.get("specifications", []))
            ]
            dr["specifications"] = []
            dr["satisfied_specifications"] = satisfied_specs
            total_satisfied_specs += len(satisfied_specs)
            continue

        # Collect extracted_fields across ALL matched documents (not just the
        # primary one) so specs spanning several physical documents of the
        # same type — e.g. "most recent 2 years W-2 forms" when two separate
        # W2 files (one per tax year) were submitted — can be verified
        # against the full set instead of only ever seeing one of them.
        # Track each match's classified category name (e.g. "Drivers
        # License") in parallel so it can be surfaced to the LLM check below
        # — the raw extracted_fields alone never say WHAT KIND of document
        # was submitted (only its content), so without this a spec like
        # "Acceptable forms: Driver's License, Passport, State ID, Military
        # ID" has no way to be confirmed even when the classification layer
        # already knows exactly which form was submitted.
        # Physical document UUID(s) backing each entry of all_fields, in
        # lockstep with all_fields/all_field_labels -- lets
        # _attribute_satisfied_specs (below) resolve the positional
        # "satisfied_by" indices _llm_check_specs returns back to real
        # document_ids. Only the genuine same-type matches (appended in
        # this loop) carry real ids; every companion appended further down
        # (K1/ownership/bank-statement/cross-reference) gets [] here since
        # those are supporting evidence from a DIFFERENT document_type, not
        # one of the physical documents actually satisfying THIS request.
        all_fields: list[dict] = []
        all_field_labels: list[str] = []
        all_field_doc_ids: list[list[str]] = []
        for m in matches:
            ef = m.get("extracted_fields")
            if ef:
                all_fields.append(ef)
                all_field_labels.append(m.get("name") or "")
                all_field_doc_ids.append(_submitted_doc_ids(m))
        if not all_fields:
            dr["satisfied_specifications"] = []
            continue

        # Tax-return documents (Form 1040 / 1120 / 1065) commonly carry a
        # spec asking to confirm an attached Schedule K-1 (S-corp/partnership
        # ownership % and distributions) — but a K-1 is its own physical
        # document/category in the manifest, never embedded in the tax
        # return's own extracted_fields. Without pulling in the borrower's
        # matching K-1 document(s) here, that spec can never be satisfied
        # even when a real, fully-populated K-1 was submitted alongside it.
        spec_blob = " ".join(_spec_text(s).lower() for s in _as_list(dr.get("specifications", [])))
        if "k-1" in spec_blob or "k1" in spec_blob or "schedule k" in spec_blob:
            for primary in list(all_fields):
                for companion in _find_k1_companion_fields(primary, submitted_docs):
                    if companion not in all_fields:
                        all_fields.append(companion)
                        all_field_labels.append("Schedule K-1")
                        all_field_doc_ids.append([])

        # Business bank statement requests commonly carry ownership specs
        # ("Must verify borrower has minimum 25% ownership of business",
        # "Ownership must be documented via CPA letter, Operating Agreement,
        # or equivalent") whose evidence lives on a SEPARATE physical
        # document (a CPA letter/Operating Agreement), never inside the
        # bank statement's own extracted_fields — see
        # _find_ownership_companion_fields. Pull that companion in by the
        # SAME applicable_parties this document request is tagged for
        # (matches _scope_reference_context_to_parties below), so a
        # coborrower's bank statement doesn't get credited with the
        # primary borrower's ownership letter or vice versa.
        ownership_companion_found = False
        if any(kw in spec_blob for kw in _OWNERSHIP_SPEC_KEYWORDS):
            for companion_ef, companion_name in _find_ownership_companion_fields(
                dr.get("applicable_parties"), submitted_docs
            ):
                ownership_companion_found = True
                if companion_ef not in all_fields:
                    all_fields.append(companion_ef)
                    all_field_labels.append(companion_name)
                    all_field_doc_ids.append([])

        # Defensive backstop for spec-to-document misclassification: a
        # bank-statement-worded spec (e.g. "Must provide 12 consecutive
        # months of business bank statements") can end up merged onto a
        # NON-bank-statement document request (most commonly Purchase
        # Contract) via an upstream module/merge mistake. When that happens,
        # this document's own extracted_fields (e.g. a purchase contract's
        # buyer/seller/price) have nothing to say about the spec — without
        # pulling in the actual submitted Bank Statement(s) here, the spec
        # would either wrongly stay unsatisfied forever (evidence exists,
        # just never looked at) or get hallucinated as satisfied by the LLM
        # with no real basis. See _find_bank_statement_companion_fields and
        # the MISPLACED BANK-STATEMENT SPECS guidance in _SATISFACTION_INSTRUCTIONS.
        if (
            _canonical_doc_type(doc_type) != "bank statement"
            and "bank statement" in spec_blob
        ):
            for companion_ef, companion_name in _find_bank_statement_companion_fields(submitted_docs):
                if companion_ef not in all_fields:
                    all_fields.append(companion_ef)
                    all_field_labels.append(companion_name)
                    all_field_doc_ids.append([])

        # Generic cross-document consistency checks (see
        # tools.doc_rules.guideline_cross_reference_map) — e.g. Balance
        # Sheet's "must be consistent with the YTD Profit and Loss period"
        # or EMD Check's "amount must match the purchase contract". Pull in
        # the referenced sibling document type(s)' extracted_fields as
        # extra evidence BEFORE running the satisfaction check, and track
        # which referenced types were actually found so the per-spec
        # cross_document_checks verdict below can distinguish "verified
        # consistent/inconsistent" from "couldn't even check — the other
        # document isn't in this run's submission set".
        cross_ref_map: dict[str, list[str]] = dr.get("_cross_reference_map") or {}
        cross_ref_found_types: set[str] = set()
        # Parallel (fields, label) list for the name cross-reference
        # backstop below — kept separate from all_fields/all_field_labels
        # (which also mixes in K1/ownership/bank-statement companions) so
        # that backstop only ever compares against the specific sibling
        # doc types (1003/credit report/title/etc.) this spec actually
        # references, never an unrelated companion pulled in for a
        # different spec family on the same document request.
        cross_ref_companions: list[tuple[dict, str]] = []
        if cross_ref_map:
            referenced_types: set[str] = set()
            for refs in cross_ref_map.values():
                referenced_types.update(refs)
            for ref_type in referenced_types:
                for companion_ef, companion_name in _find_cross_reference_companion_fields(
                    ref_type, submitted_docs,
                ):
                    cross_ref_found_types.add(ref_type)
                    cross_ref_companions.append((companion_ef, companion_name))
                    if companion_ef not in all_fields:
                        all_fields.append(companion_ef)
                        all_field_labels.append(companion_name)
                        all_field_doc_ids.append([])

        extracted: dict | list[dict] = all_fields[0] if len(all_fields) == 1 else all_fields

        # The 1003 is special: its own consistency/completeness spec is
        # evaluated deterministically against the extracted URLA sections and
        # the eligibility-locked loan facts (see _check_1003_specs). Every other
        # document passes the authoritative loan facts as reference context so
        # consistency specs (name/address/amount matching) are cross-checked
        # against the loan file rather than confirmed from the doc alone.
        if _canonical_doc_type(doc_type) == "loan application (1003)":
            # 1003 completeness/consistency is always evaluated against a
            # single document (the primary match) — it doesn't have a
            # multi-document "coverage" concept like W2s/paystubs do.
            satisfied_specs = _check_1003_specs(
                doc_type, dr.get("specifications", []), all_fields[0], reference_context
            )
        else:
            labeled_extracted: dict | list[dict] = (
                _label_fields_with_doc_category(all_fields[0], all_field_labels[0])
                if len(all_fields) == 1
                else [
                    _label_fields_with_doc_category(f, all_field_labels[i] if i < len(all_field_labels) else "")
                    for i, f in enumerate(all_fields)
                ]
            )
            doc_reference_context = _scope_reference_context_to_parties(
                reference_context, dr.get("applicable_parties")
            )
            satisfied_specs = _llm_check_specs(
                doc_type, dr.get("specifications", []), labeled_extracted,
                reference_context=doc_reference_context,
            )
        # Deterministic backstop for tradeline-detail / mortgage-history
        # specs — see _apply_tradeline_mortgage_backstop for why this can't
        # be left to the LLM alone.
        _apply_tradeline_mortgage_backstop(
            doc_type, dr.get("specifications", []), satisfied_specs, all_fields,
        )
        # Ticket 4277: explicit "not verified" wording for tradeline-detail
        # specs left open by the backstop above — see
        # _apply_tradeline_not_verified_wording's docstring. Must run AFTER
        # the backstop above so `already` correctly excludes anything that
        # backstop (or the LLM) genuinely satisfied.
        _apply_tradeline_not_verified_wording(
            doc_type, dr.get("specifications", []), satisfied_specs, all_fields,
        )
        # Deterministic backstop for the tri-merge/3-bureau spec — see
        # _apply_tri_merge_backstop for why this can't be left to the LLM
        # alone (the _SPEC_FIELD_MAP mapping that looked like it covered
        # this was dead code, never actually invoked).
        _apply_tri_merge_backstop(
            doc_type, dr.get("specifications", []), satisfied_specs, all_fields,
        )
        # Deterministic backstop for 2 real, field-backed Appraisal Report
        # specs (appraiser license, sales-comparison/comps) — see
        # _apply_appraisal_report_backstop for why only these 2 of this
        # doc type's many conditioned specs get one (ticket 4277 AC9/PC-05).
        _apply_appraisal_report_backstop(
            doc_type, dr.get("specifications", []), satisfied_specs, all_fields,
        )
        # Deterministic backstop for the 1 real-field-backed Flood Hazard
        # Determination spec (base presence only) — see
        # _apply_flood_hazard_determination_backstop for why only this 1
        # of this doc type's 19 conditioned specs gets one (ticket 4277
        # AC1/AC9/PC-05).
        _apply_flood_hazard_determination_backstop(
            doc_type, dr.get("specifications", []), satisfied_specs, all_fields,
        )
        # Deterministic guards against two false-positive satisfaction patterns:
        # (1) Credit Report 'all credit references' must verify 100% of
        #     1003 liability holders (not just a majority);
        # (2) Flood Hazard Determination SFHA / flood-zone specs must remain
        #     unsatisfied when flood-zone metadata is absent (never assume
        #     'not in SFHA').
        _guard_credit_references_all_verified(
            doc_type, satisfied_specs, all_fields, reference_context,
        )
        _guard_flood_zone_metadata_required(
            doc_type, satisfied_specs, all_fields,
        )
        # Deterministic backstop for 2 real-field-backed Bank Statement
        # specs (duration + same-account) — see
        # _apply_bank_statement_coverage_backstop for why only these 2 of
        # this doc type's 10 conditioned specs get one (ticket 4276
        # AC3/AC4 follow-up).
        _apply_bank_statement_coverage_backstop(
            doc_type, dr.get("specifications", []), satisfied_specs, all_fields,
        )
        # Deterministic backstop for cross-document NAME-MATCH specs — see
        # _apply_name_cross_reference_backstop for why this can't be left
        # to the LLM alone (a genuine within-document name-split
        # inconsistency on the companion doc, not a missing-document issue
        # — cross_ref_map is already OR'd, see the cross_document_checks
        # loop below). all_fields[0] is always the subject document's OWN
        # extracted_fields (the first entries appended, before any K1/
        # ownership/bank-statement/cross-reference companions).
        _apply_name_cross_reference_backstop(
            dr.get("specifications", []), satisfied_specs, all_fields[0], cross_ref_companions,
        )
        # Deterministic backstop: Government ID address-verification spec
        # does not apply to a Passport — see
        # _apply_passport_no_address_backstop. all_field_labels[0] is the
        # primary submitted document's classified form name (e.g.
        # "Passport", "Drivers License"), parallel to all_fields[0].
        _apply_passport_no_address_backstop(
            doc_type, dr.get("specifications", []), satisfied_specs,
            all_field_labels[0] if all_field_labels else "",
        )
        # Deterministic backstop for the addenda/amendments/counter-offers
        # Purchase Contract spec — see _apply_addenda_presence_backstop for
        # why this can't be left to the LLM alone (its only possible
        # evidence, the fallback-bucket addendum-like documents, is
        # deliberately excluded from all_fields above whenever a primary
        # contract also exists).
        _apply_addenda_presence_backstop(
            doc_type, dr.get("specifications", []), satisfied_specs, fallback_matches,
        )
        # Deterministic backstop for EMD Check's "amount must match" spec
        # — see _apply_emd_amount_backstop for why this needs to be able
        # to both confirm AND revert a false-positive LLM verdict (ticket
        # SBIQ-4276/4277, round-4 UAT false-pass finding).
        _apply_emd_amount_backstop(
            doc_type, dr.get("specifications", []), satisfied_specs, all_fields,
            reference_context.get("loan_facts", {}) or {},
        )
        # Deterministic backstop for Form 1099-NEC's business-ownership
        # eligibility specs — see _apply_1099_owner_backstop for why this
        # also needs REMOVE capability (same self-contradiction pattern as
        # the EMD backstop above, found via live e2e against montes).
        _apply_1099_owner_backstop(
            doc_type, dr.get("specifications", []), satisfied_specs, all_fields,
            reference_context.get("loan_facts", {}) or {},
        )
        # Deterministic backstop for the "account must be shown in the
        # borrower's own name" spec family (see BUSINESS-OWNERSHIP / CPA
        # LETTER guidance in _SATISFACTION_INSTRUCTIONS above). The LLM applies
        # this leniency inconsistently across near-duplicate phrasings and
        # across borrower vs. co-borrower copies of the SAME request (e.g.
        # satisfying "must show account holder name matching borrower or
        # business name" while leaving the equivalent-meaning "must show
        # borrower name as account holder" unsatisfied for one party but not
        # the other). Once a matching ownership companion document (CPA
        # letter/Operating Agreement/etc.) was actually found for this
        # party, force-satisfy every remaining spec in this family
        # deterministically so the outcome no longer depends on which exact
        # wording variant the LLM happened to generate this run.
        if ownership_companion_found:
            for spec in _as_list(dr.get("specifications", [])):
                text = _spec_text(spec)
                if _spec_text_already_satisfied(text, satisfied_specs):
                    continue
                if _is_account_holder_name_spec(text):
                    satisfied_specs.append({
                        "specification": text,
                        "reason": (
                            "Account is held in the borrower's business name; ownership of "
                            "that business by the borrower is documented via the submitted "
                            "CPA letter/Operating Agreement, satisfying the requirement to "
                            "show the account in the borrower's name/ownership."
                        ),
                    })

        # Resolve per-spec document attribution (positional indices from
        # _llm_check_specs -> real document_ids/labels) now that every
        # deterministic backstop and the ownership force-satisfy block
        # above have had their chance to append to satisfied_specs — see
        # _attribute_satisfied_specs' docstring.
        _attribute_satisfied_specs(satisfied_specs, all_field_doc_ids, all_field_labels, matched_ids)

        satisfied_spec_texts = {s["specification"] for s in satisfied_specs}
        remaining_specs = [
            spec for spec in _as_list(dr.get("specifications", []))
            if _spec_text(spec) not in satisfied_spec_texts
        ]

        dr["satisfied_specifications"] = satisfied_specs
        total_satisfied_specs += len(satisfied_specs)

        # 14 Dec 2026: one document-level reasoning covering this
        # document's FULL requirements picture on a document that HAS real
        # evidence (partial-evidence case) -- grounded in the exact same
        # extracted-fields evidence just used for the satisfaction check
        # itself (`extracted`, computed above). Names what's already
        # confirmed (satisfied_specs) AND explains what's still open
        # (remaining_specs) in one paragraph, per explicit user request
        # ("make it actually summary of all inner requirements unsatisfied
        # or not" -- not scoped to only the gaps).
        dr["specifications"] = remaining_specs
        if remaining_specs:
            dr["reasoning"] = _llm_summarize_document_requirements(
                doc_type, satisfied_specs, remaining_specs, extracted, dr.get("reasons_needed"),
            )

        # Per-spec cross-document consistency verdicts (see
        # tools.doc_rules.guideline_cross_reference_map and the companion
        # pull above). Built from ground-truth "was the sibling document
        # even found" rather than trusted purely to the LLM's satisfied/
        # unsatisfied call — a spec can only be "consistent"/"inconsistent"
        # when the referenced document type was actually present this run;
        # otherwise there was never real evidence to check against, however
        # the satisfaction check happened to resolve it.
        if cross_ref_map:
            cross_document_checks: list[dict] = []
            for spec_text, refs in cross_ref_map.items():
                # `refs` entries are OR'd, not AND'd: a spec listing e.g.
                # ["mortgage note", "promissory note"] means "either naming
                # of the same real-world document counts" (manifests call
                # this document different things), NOT "both documents
                # must be present". A spec genuinely needing two distinct
                # documents (e.g. Balance Sheet needing both Form 1040 AND
                # Loan Application for a business-name match) still only
                # requires finding AT LEAST ONE to have real evidence to
                # check against — found_refs/missing_refs below are tracked
                # separately purely for note transparency, not to gate the
                # status on finding every single one.
                found_refs = [r for r in refs if r in cross_ref_found_types]
                missing_refs = [r for r in refs if r not in cross_ref_found_types]
                # Display names for `refs` -- using the SAME naming
                # convention real document_requests use for their own
                # `document_type` field (doc_rules.canonical_display_name,
                # preserves acronyms like ITIN/UCDP/EMD rather than a naive
                # .title() call), so a reader comparing this list against
                # the document_type values elsewhere in the same run's
                # output sees consistent names rather than the raw
                # lowercase canonical keys data/canonical_doc_specs.json
                # stores internally. Added 7 Dec 2026 per user request.
                display_refs = [canonical_display_name(r) for r in refs]
                display_found = [canonical_display_name(r) for r in found_refs]
                display_missing = [canonical_display_name(r) for r in missing_refs]
                if not found_refs:
                    # Ticket 4277 acceptance criterion: "Before closing with
                    # appraisal -> no check against the Note shows missing."
                    # The Note/security instrument is only EXECUTED at
                    # closing (same closing-stage reasoning as doc_rules.py's
                    # _CLOSING_STAGE_SUPPRESSED set for Deed of Trust/Grant
                    # Deed/Owner Occupancy Certification) — a cross-check
                    # against it genuinely cannot resolve before closing on
                    # ANY file, so "missing_sibling_document" (which reads as
                    # a real gap to a broker) is the wrong verdict. Use a
                    # distinct, explicitly non-alarming status instead.
                    if refs and all(r in _CLOSING_ONLY_CROSS_REF_TYPES for r in refs):
                        status = "not_yet_available_pre_closing"
                        note = (
                            f"Cross-checks against "
                            f"{' or '.join(display_refs)} — this "
                            "document is only executed at closing and does "
                            "not exist yet on a file at this stage; this "
                            "check will become available once the loan "
                            "closes."
                        )
                    else:
                        status = "missing_sibling_document"
                        note = (
                            f"Requires cross-checking against "
                            f"{' or '.join(display_refs)}, but no "
                            "such document was found in this run's submitted "
                            "document set — cannot verify."
                        )
                elif spec_text in satisfied_spec_texts:
                    status = "consistent"
                    note = f"Verified consistent against {', '.join(display_found)}."
                    if missing_refs:
                        note += f" ({', '.join(display_missing)} not available this run.)"
                else:
                    status = "needs_review"
                    note = (
                        f"Cross-checked against {', '.join(display_found)}, "
                        "but consistency could not be automatically confirmed — review manually."
                    )
                    if missing_refs:
                        note += f" ({', '.join(display_missing)} not available this run.)"
                cross_document_checks.append({
                    "specification": spec_text,
                    "cross_references": display_refs,
                    "status": status,
                    "note": note,
                })
            dr["cross_document_checks"] = cross_document_checks

    return total_checked, total_satisfied_specs


@tool
def cross_check_satisfaction(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Cross-check ranked document requests against submitted documents from
    the manifest.  For each request whose document exists in the manifest,
    compare specifications against the doc's extracted_fields.  Satisfied
    specs are moved from 'specifications' to 'satisfied_specifications'.
    """
    s = state or {}
    mo = s.get("module_outputs", {})
    ranked: list[dict] = _as_list(
        mo.get("08", {}).get("ranked_document_requests", [])
    )

    scenario_summary = s.get("scenario_summary", {})
    submitted_docs: list[dict] = _as_list(scenario_summary.get("_submitted_docs", []))

    total_checked, total_satisfied_specs = run_satisfaction_pass(
        ranked, submitted_docs, scenario_summary
    )

    msg = (
        f"Cross-checked {total_checked} document requests against submitted docs. "
        f"Moved {total_satisfied_specs} specifications to satisfied_specifications."
    )

    return Command(update={
        # "cross_check_done" — see the matching comment on rank_document_requests's
        # "rank_done" marker above; same purpose, next link in the chain.
        "module_outputs": {"08": {"ranked_document_requests": ranked, "cross_check_done": True}},
        "messages": [ToolMessage(msg, tool_call_id=tool_call_id)],
    })


def enrich_category_ids(
    document_requests: list[dict],
    document_inventory: list,
) -> None:
    """Populate category_ids on every document request in place: the
    manifest's own upstream classifier category_id(s) (e.g. "117" = Credit
    Report), merged from three sources, in priority order —
      (a) the manifest documents that ended up satisfying this request
          (dr["document_ids"], the physical file UUIDs) looked up against
          document_inventory's doc_id (its category_id),
      (b) required_documents_json's per-item category_ids, already
          carried on the dict by tools.doc_rules.required_documents_floor
          when this request came from that checklist, and
      (c) last resort: the request's own document_type name, canonicalized
          and matched directly against data/doctype_masterlist.json. This
          covers deterministic/LLM-drafted requests that have no matching
          uploaded document and weren't on the borrower's checklist either
          -- the goal is that every returned document_request ends up with
          at least one category_id where the masterlist has one to give.
    De-duplicated; (c) only runs if (a)+(b) produced nothing.

    Expects CANONICAL (pre-rename) document_type values -- call this
    before any apply_output_display_name() pass, same as
    generate_final_output does.

    Callable a second time against a different document_requests list with
    the SAME document_inventory -- e.g. tools.coborrower's per-party split
    builds each party's own document_requests (with document_ids rescoped
    to only that party's assigned documents) from the raw, pre-enrichment
    module_outputs["08"] list, and must re-run this exact enrichment itself
    rather than reusing generate_final_output's already-computed result,
    since (a) depends on which document_ids are actually on each dict.
    """
    category_id_by_document_id: dict[str, str] = {}
    for inv in _as_list(document_inventory):
        cat_id = inv.get("doc_id")
        if not cat_id:
            continue
        for uuid in _as_list(inv.get("document_ids", [])):
            if uuid:
                category_id_by_document_id[str(uuid)] = str(cat_id)

    for dr in document_requests:
        merged_ids: list[str] = []
        seen_ids: set[str] = set()
        for uuid in dr.get("document_ids") or []:
            cat_id = category_id_by_document_id.get(str(uuid))
            if cat_id and cat_id not in seen_ids:
                merged_ids.append(cat_id)
                seen_ids.add(cat_id)
        for cat_id in dr.get("category_ids") or []:
            cat_id = str(cat_id)
            if cat_id not in seen_ids:
                merged_ids.append(cat_id)
                seen_ids.add(cat_id)
        if not merged_ids:
            doc_type = dr.get("document_type") or ""
            canon_name = _canonical_doc_type(doc_type)
            by_name = _doctype_id_by_name()
            fallback_id = by_name.get(canon_name) or by_name.get(doc_type.strip().lower())
            if fallback_id:
                merged_ids.append(fallback_id)
            else:
                # Multi-form document types have no single masterlist row of
                # their own -- e.g. "Government-Issued Photo ID" is an
                # umbrella that can be satisfied by a Drivers License (323),
                # Passport (845), etc., each a distinct real document in the
                # masterlist. _get_aliases() already knows every name variant
                # that counts as "the same requirement" (see _DOCTYPE_ALIASES
                # above); resolve each one against the masterlist and return
                # the full set so downstream consumers know every id that
                # would satisfy this request, instead of leaving it empty
                # just because no single umbrella id exists.
                for variant in sorted(_get_aliases(doc_type)):
                    variant_id = by_name.get(variant)
                    if variant_id and variant_id not in merged_ids:
                        merged_ids.append(variant_id)
        # (d) Explicitly-curated extras (_ALWAYS_MERGE_ALIAS_NAMES) -- applies
        # unconditionally, regardless of whether (a)/(b)/(c) already resolved
        # something, since these represent a deliberately-folded-together
        # requirement (e.g. "LLC Member List" riding along on every Operating
        # Agreement request), not a fallback for an empty result.
        canon_name = _canonical_doc_type(dr.get("document_type") or "")
        for extra_name in _ALWAYS_MERGE_ALIAS_NAMES.get(canon_name, ()):
            extra_id = _doctype_id_by_name().get(extra_name)
            if extra_id and extra_id not in merged_ids:
                merged_ids.append(extra_id)
        dr["category_ids"] = merged_ids


def attach_per_spec_guideline_references(docs: list[dict]) -> int:
    """Convert every document_request's `specifications` and
    `satisfied_specifications` entries into structured
    {..., "guideline_reference": ...} dicts carrying a citation scoped to
    that ONE requirement, then drop the old whole-document
    `guideline_reference` field. Mutates in place. Returns the number of
    documents touched.

    Added 9 Dec 2026 per user request: "instead of the entire document
    it's the specifications of that document ... we tag the specific
    header where that condition stemmed from" -- previously one
    `guideline_reference` string on the document aggregated EVERY
    guidelines.md heading that doc_type's specs could ever come from (e.g.
    Credit Report cited all 11 of its headings on every single spec,
    whether that spec was about disputed accounts or tradelines).

    Runs LATE (tools.merger_tools.generate_final_output, after
    cross_check_satisfaction has already finished moving specs into
    satisfied_specifications) so it sees the final shape of both lists
    regardless of which upstream function/module produced them:

    - For doc_types covered by data/canonical_doc_specs.json,
      tools.doc_rules.guideline_canonical_specs() already embeds the
      right per-item citation directly into `specifications` at
      STEP_08-merge time -- those entries are left untouched here. But a
      spec that has since been MOVED into satisfied_specifications only
      carries {"specification", "reason", ...} (the functions that do
      that move only ever copied the text, not the whole dict), so its
      citation is recovered here via a text-keyed lookup
      (tools.doc_rules._spec_guideline_lookup) against the same
      canonical_doc_specs.json data -- safe because that family of
      doc_types never gets its spec TEXT reworded between creation and
      final output (see doc_rules.py's "Layer 5" module comment).
    - For doc_types NOT covered by that library (e.g. the dozen
      hardcoded data/conditions_masterlist.json-cited documents like
      FNMA Form 1007 / Closing Protection Letter, or pure LLM-freeform
      documents with no citation at all), every one of that document's
      specs gets the SAME single citation the whole document already had
      (whatever tools.doc_rules.conditional_docs() set at creation, or ""
      if none) -- there's no finer-grained source to split it by, so
      "repeat the one real citation on every spec" is the honest
      per-user-request answer ("everywhere" scope) rather than leaving
      those documents on the old whole-document field."""
    from tools.doc_rules import _spec_guideline_lookup

    lookup = _spec_guideline_lookup()
    touched = 0
    for dr in docs:
        ct = _canonical_doc_type((dr.get("document_type") or "").strip().lower())
        doc_lookup = lookup.get(ct, {})
        doc_level_ref = (dr.pop("guideline_reference", "") or "").strip()

        new_specs = []
        for spec in dr.get("specifications") or []:
            if isinstance(spec, dict) and "guideline_reference" in spec:
                new_specs.append(spec)
                continue
            text = _spec_text(spec)
            # Preserve any other keys already on a dict spec -- previously
            # this rebuilt a brand-new {text, guideline_reference} dict
            # from scratch, silently dropping any such extra field. (The
            # document-level open-specs `reasoning` added 14 Dec 2026 lives
            # on dr["reasoning"] directly, not per-spec, but this
            # preservation is still the right general behavior.)
            base = dict(spec) if isinstance(spec, dict) else {}
            base["text"] = text
            base["guideline_reference"] = doc_lookup.get(text, doc_level_ref)
            new_specs.append(base)
        dr["specifications"] = new_specs

        new_sat = []
        for item in dr.get("satisfied_specifications") or []:
            if isinstance(item, dict):
                text = item.get("specification") or _spec_text(item)
                ref = item.get("guideline_reference") or doc_lookup.get(text, doc_level_ref)
                new_sat.append({**item, "specification": text, "guideline_reference": ref})
            else:
                text = _spec_text(item)
                new_sat.append({
                    "specification": text,
                    "reason": "",
                    "guideline_reference": doc_lookup.get(text, doc_level_ref),
                })
        dr["satisfied_specifications"] = new_sat
        touched += 1
    return touched


@tool
def generate_final_output(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Assemble the final output JSON: scenario_summary, seen_conflicts,
    ranked document_requests, and aggregate stats.
    """
    s = state or {}
    mo = s.get("module_outputs", {})

    document_requests: list[dict] = _as_list(
        mo.get("08", {}).get("ranked_document_requests", [])
    )
    if not document_requests:
        document_requests = _as_list(
            mo.get("08", {}).get("merged_document_requests", [])
        )

    # Deterministic per-document confidence score -- must run (a) after
    # satisfaction checking/status assignment (both already done upstream in
    # STEP_08's cross_check_satisfaction/rank_document_requests tools) so it
    # can see the real satisfied_specifications split, AND (b) BEFORE
    # normalize_document_structure below, since compute_document_confidence
    # reads the internal-only _guideline_grounded/_corroborating_modules
    # fields that normalize_document_structure's field allow-list strips.
    # See assign_confidence_scores's docstring for the scoring rules.
    assign_confidence_scores(document_requests)

    # Convert the whole-document `guideline_reference` into a per-
    # REQUIREMENT citation on each specifications/satisfied_specifications
    # entry (and drop the old field) -- must run before
    # normalize_document_structure below so the new per-spec dicts aren't
    # mistaken for the field's old flat-string default. See
    # attach_per_spec_guideline_references' docstring.
    attach_per_spec_guideline_references(document_requests)

    # Enforce consistent field schema on every document request
    document_requests = [normalize_document_structure(dr) for dr in document_requests]

    enrich_category_ids(document_requests, s.get("document_inventory", []))

    scenario_summary = s.get("scenario_summary", {})

    # Deterministic guard: correct any fabricated subject-property address
    # that a module's spec-generation prompt hallucinated instead of
    # grounding on the loan's actual property — see
    # _scrub_hallucinated_addresses for why prompt wording alone can't be
    # relied on here.
    addresses_fixed = _scrub_hallucinated_addresses(document_requests, scenario_summary)

    # Final label pass: rename canonical masterlist names to NQMF display
    # wording. Runs last (after matching/dedup/satisfaction) so only the
    # customer-facing label changes; STEP_09 forces the display heading to
    # equal this document_type, so headings follow automatically.
    for dr in document_requests:
        dr["document_type"] = apply_output_display_name(dr.get("document_type", ""))

    clean_summary: dict[str, Any] = {
        k: v for k, v in scenario_summary.items()
        if not k.startswith("_")
    }

    seen_conflicts = _as_list(s.get("seen_conflicts", []))

    # Stats
    total = len(document_requests)
    hard_stops = sum(
        1 for dr in document_requests if dr.get("severity") == "HARD-STOP"
    )
    by_category: dict[str, int] = {}
    by_priority: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for dr in document_requests:
        cat = dr.get("document_category", "Other")
        pri = dr.get("priority", "P3")
        st = dr.get("status", "unknown")
        by_category[cat] = by_category.get(cat, 0) + 1
        by_priority[pri] = by_priority.get(pri, 0) + 1
        by_status[st] = by_status.get(st, 0) + 1

    stats = {
        "total_document_requests": total,
        "hard_stop_documents": hard_stops,
        "by_category": by_category,
        "by_priority": by_priority,
        "by_status": by_status,
    }

    final: dict[str, Any] = {
        "scenario_summary": clean_summary,
        "seen_conflicts": seen_conflicts,
        "document_requests": document_requests,
        "stats": stats,
    }

    msg = (
        f"Final output generated: {total} document requests, "
        f"{hard_stops} hard-stop(s). "
        f"By priority: {by_priority}. By status: {by_status}."
    )
    if addresses_fixed:
        msg += f" Corrected {addresses_fixed} fabricated property-address reference(s)."

    return Command(update={
        "final_output": final,
        "current_step": "STEP_08",
        "messages": [ToolMessage(msg, tool_call_id=tool_call_id)],
    })


# ---------------------------------------------------------------------------
# STEP_08 pipeline consolidation
# ---------------------------------------------------------------------------
#
# merge_document_requests -> rank_document_requests -> cross_check_satisfaction
# -> generate_final_output form a strict data-dependency chain (each reads,
# via InjectedState, the module_outputs["08"] key the previous one just
# wrote) with ZERO LLM judgment in between -- the model's only job calling
# each was to invoke it with empty arguments to advance the pipeline, 4
# separate orchestrator turns (4x the mandatory reasoning/tool-call-
# generation overhead) for what is, start to finish, a single deterministic
# Python computation. They were kept as 4 separate LLM-issued tool calls
# (see step_loader._gate_step_08_tools, which exposes only ONE at a time)
# because LangGraph's ToolNode dispatches every tool call in a single
# AIMessage CONCURRENTLY against one shared state snapshot -- if the model
# ever batched two of these into the same turn, the later one would read
# pre-update state (confirmed live: a batched merge+rank produced "Ranked
# 0"). Gating to one-at-a-time closed that race but still pays for 4 full
# turns every run.
#
# run_document_merger_pipeline below eliminates the race at its root
# instead of just avoiding it: it calls all 4 underlying functions as
# plain sequential Python calls within ONE tool invocation -- there is no
# concurrent dispatch possible inside a single Python call, so the race
# cannot occur here regardless of model behavior. _apply_command_update
# replicates the exact reducer semantics PredictiveConditionsState uses in
# agent.py for every key these 4 functions can write (module_outputs:
# recursive dict merge via _merge_dicts_deep, duplicated from agent.py's
# identical _merge_dicts for the same reason _with_cache_breakpoint is
# duplicated elsewhere in this file -- avoiding a circular import, since
# agent.py imports ALL_TOOLS which pulls in this module; final_output/
# current_step: last-value-wins) so the combined tool's single Command.update
# is structurally identical to what 4 separate graph turns would have
# produced. Verified via a parity test that runs both paths on identical
# input and asserts byte-identical final state (module_outputs["08"],
# final_output) -- see tests/test_step08_pipeline_consolidation.py.
#
# The original 4 tools are left fully intact and individually callable
# (agent_fast.py's experimental pipeline and existing tests call them
# directly) -- this only adds a 5th, equivalent option; step_loader.py
# decides which one the orchestrator actually sees.


def _merge_dicts_deep(old: dict, new: dict) -> dict:
    """Recursive dict merge -- duplicated from agent.py's _merge_dicts
    (the real reducer PredictiveConditionsState uses for module_outputs)."""
    merged = dict(old)
    for k, v in new.items():
        if k in merged and isinstance(merged[k], dict) and isinstance(v, dict):
            merged[k] = _merge_dicts_deep(merged[k], v)
        else:
            merged[k] = v
    return merged


def _apply_command_update(state: dict, update: dict) -> dict:
    """Apply one Command.update dict onto a plain state dict, using the same
    reducer semantics the real graph uses for every key the STEP_08 chain
    tools can write. Skips "messages" -- callers of this helper build one
    combined ToolMessage separately rather than threading each tool's
    individual message through the simulated intermediate state (none of
    the 4 functions below ever read state["messages"], so this has no
    effect on their behavior).
    """
    new_state = dict(state)
    for k, v in update.items():
        if k == "messages":
            continue
        if k == "module_outputs" and isinstance(v, dict) and isinstance(new_state.get("module_outputs"), dict):
            new_state["module_outputs"] = _merge_dicts_deep(new_state["module_outputs"], v)
        else:
            new_state[k] = v
    return new_state


@tool
def run_document_merger_pipeline(
    tool_call_id: Annotated[str, InjectedToolCallId] = "",
    state: Annotated[dict, InjectedState] = None,
) -> Command:
    """
    Run the full STEP_08 pipeline in ONE call: merge_document_requests,
    then rank_document_requests, then cross_check_satisfaction, then
    generate_final_output, in that exact order. Equivalent to calling all
    four individually and in sequence, but as a single tool call.

    Call this once, with no arguments, to complete all of STEP_08's
    document-merging/ranking/satisfaction-checking/finalization work in one
    step, then call save_step_report.
    """
    s = dict(state or {})
    chain = (
        merge_document_requests, rank_document_requests,
        cross_check_satisfaction, generate_final_output,
    )
    updates: list[dict] = []
    for fn in chain:
        result = fn.func(tool_call_id=tool_call_id, state=s)
        update = result.update or {}
        updates.append(update)
        s = _apply_command_update(s, update)

    combined_text = "\n".join(
        m.content for upd in updates for m in upd.get("messages", []) if hasattr(m, "content")
    )
    final_update: dict = {}
    for upd in updates:
        final_update = _apply_command_update(final_update, upd)
    final_update["messages"] = [ToolMessage(combined_text, tool_call_id=tool_call_id)]

    return Command(update=final_update)
