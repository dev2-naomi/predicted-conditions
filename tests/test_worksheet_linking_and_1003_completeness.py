"""Griffin loan (thread d1a03814, 30 Dec 2026): worksheets dropped by the
manifest dedup, and the 1003 completeness spec satisfied from metadata."""
import pytest

from tools import merger_tools as mt
from tools.doc_rules import guideline_cross_reference_map
from tools.shared.manifest_parser import _parse_manifest_dict

WORKSHEET = "Non QM Bank Statement Analysis Worksheet"
COMPLETENESS = "All sections complete and consistent with the loan terms and program"
SIGNED = "Final signed and dated URLA (Form 1003) for all borrowers"
DECLINE = (
    "Excessive declining income or negative ending balances may preclude the borrower "
    "from bank statement eligibility at underwriter's discretion."
)
FROM_1003 = [
    "Borrowers must be self-employed for at least 2 years.",
    "The Employment Section of the application must include a minimum of 2 years employment history.",
    "Non-Permanent Resident Aliens without U.S. Credit are ineligible.",
    "Foreign Nationals are ineligible.",
    "At least one of the borrowers must be self-employed.",
]


def _doc(doc_id, blob_id, category_id=363, name="Income Calculations Worksheet", middle=None):
    return {
        "id": doc_id, "blob_id": blob_id,
        "category": {"category_id": category_id, "category_name": name},
        "metadata": {
            "group_name": "1",
            "borrowers": [{"firstName": "Tina", "lastName": "Griffin", "middleName": middle}],
        },
    }


def _ids(docs):
    return sorted(d["document_id"] for d in _parse_manifest_dict({"documents": docs}))


def _satisfied(*texts):
    return [{"specification": t, "reason": "x"} for t in texts]


def _borrower(**kw):
    return {"name": {"firstName": "TINA", "lastName": "GRIFFIN"}, **kw}


def test_worksheets_from_separate_files_are_all_kept():
    assert _ids([_doc("a", "f1", middle="M"), _doc("b", "f2"), _doc("c", "f3", middle="")]) == ["a", "b", "c"]


def test_reextraction_of_same_worksheet_file_still_collapses():
    assert len(_ids([_doc("a", "f1"), _doc("b", "f1")])) == 1


def test_other_categories_keep_existing_dedup():
    docs = [_doc(i, b, 339, "Lock Confirmation") for i, b in (("a", "f1"), ("b", "f2"))]
    assert len(_ids(docs)) == 1


def test_1003_completeness_is_never_checked_against_metadata(monkeypatch):
    sent = []

    def fake(doc_type, specs, fields, reference_context=None):
        sent.extend(mt._spec_text(s) for s in specs)
        return _satisfied(*sent)

    monkeypatch.setattr(mt, "_llm_check_specs", fake)
    out = mt._check_1003_specs(
        "Initial Loan Application (1003)", [{"text": COMPLETENESS}, {"text": SIGNED}], {"signed": "Yes"},
    )
    assert sent == [SIGNED]
    assert [s["specification"] for s in out] == [SIGNED]


def test_worksheet_specs_cross_reference_the_1003():
    refs = guideline_cross_reference_map("non qm bank statement analysis worksheet", {})
    for text in FROM_1003:
        assert refs[text] == ["loan application (1003)"]


def test_blank_1003_fields_are_not_evidence():
    blank = _borrower(citizenship="", section1b={
        "selfEmployed": False, "startDate": "", "yrsOnThisJob": {"years": 0, "months": 0}})
    satisfied = _satisfied(DECLINE, *FROM_1003, "Tax returns and 4506-C are not required.")
    mt._guard_worksheet_requires_evidence(WORKSHEET, satisfied, [{"borrowers": []}, {"new1003Borrowers": [blank]}])
    assert [s["specification"] for s in satisfied] == ["Tax returns and 4506-C are not required."]


def test_populated_1003_fields_are_evidence_but_trend_stays_open():
    full = _borrower(citizenship="U.S. Citizen", section1b={"selfEmployed": True, "startDate": "12/22/2010"})
    satisfied = _satisfied(DECLINE, *FROM_1003)
    mt._guard_worksheet_requires_evidence(WORKSHEET, satisfied, [{"new1003Borrowers": [full]}])
    assert [s["specification"] for s in satisfied] == FROM_1003


def test_citizenship_must_be_known_for_every_borrower():
    fields = [{"new1003Borrowers": [_borrower(citizenship="U.S. Citizen"), _borrower(citizenship="")]}]
    satisfied = _satisfied("Foreign Nationals are ineligible.")
    mt._guard_worksheet_requires_evidence(WORKSHEET, satisfied, fields)
    assert satisfied == []


@pytest.mark.parametrize("doc_type", ["Bank Statement", "Credit Report"])
def test_guard_ignores_other_documents(doc_type):
    satisfied = _satisfied(DECLINE)
    mt._guard_worksheet_requires_evidence(doc_type, satisfied, [])
    assert len(satisfied) == 1
