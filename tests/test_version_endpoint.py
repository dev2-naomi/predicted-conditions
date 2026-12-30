"""Unit tests for GET /version (api/main.py) and its underlying
api/version_info.load_version_info().

Added 18 Dec 2026 per user request: a way to tell, from the deployed API
itself, exactly which commit dev/prod are currently running and what
changed leading up to it -- without needing repo access. version_info.json
is generated at deploy time (.github/workflows/aws-deploy.yml, since git
metadata isn't available inside the running Lambda) and bundled into the
Docker image by api/Dockerfile's existing `COPY api/ ./api/` line.

The core logic lives in api/version_info.py, a standalone stdlib-only
module (no fastapi/pydantic import), specifically so it's testable here:
api/main.py (and the api.platform.* models it imports) use Python 3.10+
union syntax that this repo's local Python 3.9 test environment can't
evaluate -- the same pre-existing constraint that already keeps
tests/test_thread_store_*.py out of the default local run (see those
files' datetime.UTC ImportError). The full FastAPI route is exercised
separately, in CI's real deploy pipeline (aws-deploy.yml's "Smoke test"
step curls GET /version against the actual deployed Lambda), not here.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_DIR))

from api.version_info import load_version_info


class TestLoadVersionInfo:
    def test_returns_unknown_shape_when_file_missing(self, tmp_path):
        info = load_version_info(tmp_path / "does_not_exist.json")
        assert info["commit_sha"] is None
        assert info["recent_changes"] == []
        assert "note" in info

    def test_returns_generated_version_info_verbatim(self, tmp_path):
        generated = {
            "version": "1.0.39",
            "commit_sha": "abc123def456",
            "commit_sha_short": "abc123d",
            "commit_message": "fix: something",
            "commit_author": "Someone",
            "commit_date": "2026-12-18T00:00:00+00:00",
            "branch": "dev",
            "stage": "dev",
            "deployed_at": "2026-12-18T00:05:00+00:00",
            "recent_changes": ["abc123d fix: something", "f00dbar prior commit"],
        }
        version_file = tmp_path / "version_info.json"
        version_file.write_text(json.dumps(generated))

        assert load_version_info(version_file) == generated

    def test_malformed_json_falls_back_to_unknown_shape(self, tmp_path):
        version_file = tmp_path / "version_info.json"
        version_file.write_text("{not valid json")

        info = load_version_info(version_file)
        assert info["commit_sha"] is None
        assert "note" in info

    def test_default_path_points_at_sibling_version_info_json(self):
        from api.version_info import VERSION_INFO_PATH

        assert VERSION_INFO_PATH.name == "version_info.json"
        assert VERSION_INFO_PATH.parent == REPO_DIR / "api"


# ---------------------------------------------------------------------------
# scripts/generate_version_info.py -- builds the technical summary written to
# api/version_info.json at deploy time (parsing + rollup only; the git calls
# are exercised by the real deploy's "Generate version info" step).
# ---------------------------------------------------------------------------
sys.path.insert(0, str(REPO_DIR / "scripts"))

import generate_version_info as gvi  # noqa: E402

_F = "\x1f"
_R = "\x1e"


def _meta_record(sha, short, subject, author, date, body):
    return _F.join([sha, short, subject, author, date, body]) + _R


class TestParseMeta:
    def test_parses_records_and_preserves_multiline_body(self):
        text = _meta_record("a" * 40, "aaaaaaa", "fix: x", "Ann", "2026-12-18T10:00:00+08:00",
                            "Line one.\n\nLine two of the why.\n") + "\n" + _meta_record(
                            "b" * 40, "bbbbbbb", "feat: y", "Bob", "2026-12-17T10:00:00+08:00", "")
        commits = gvi.parse_meta(text)
        assert [c["sha_short"] for c in commits] == ["aaaaaaa", "bbbbbbb"]
        assert commits[0]["subject"] == "fix: x"
        assert "Line two of the why." in commits[0]["body"]
        assert commits[1]["body"] == ""

    def test_truncates_pathologically_long_body(self):
        big = "x" * (gvi._MAX_BODY_CHARS + 500)
        commits = gvi.parse_meta(_meta_record("c" * 40, "ccccccc", "s", "a", "d", big))
        assert commits[0]["body"].endswith("... [truncated]")
        assert len(commits[0]["body"]) < gvi._MAX_BODY_CHARS + 50


class TestParseNumstat:
    def test_groups_files_under_each_commit(self):
        text = (
            "@@COMMIT@@" + "a" * 40 + "\n"
            "10\t2\ttools/doc_rules.py\n"
            "5\t0\ttests/test_x.py\n"
            "\n"
            "@@COMMIT@@" + "b" * 40 + "\n"
            "-\t-\tdocs/diagram.png\n"
        )
        by_sha = gvi.parse_numstat(text)
        assert by_sha["a" * 40] == [
            {"path": "tools/doc_rules.py", "insertions": 10, "deletions": 2},
            {"path": "tests/test_x.py", "insertions": 5, "deletions": 0},
        ]
        # Binary files are kept (0/0), not dropped.
        assert by_sha["b" * 40] == [{"path": "docs/diagram.png", "insertions": 0, "deletions": 0}]


class TestNormalizePathAndArea:
    def test_plain_path_unchanged(self):
        assert gvi._normalize_path("tools/x.py") == "tools/x.py"

    def test_brace_rename_resolves_to_new_path(self):
        assert gvi._normalize_path("tools/{old => new}/x.py") == "tools/new/x.py"

    def test_plain_rename_resolves_to_new_path(self):
        assert gvi._normalize_path("old/a.py => new/a.py") == "new/a.py"

    def test_area_is_top_level_dir_or_root(self):
        assert gvi._area_of("api/main.py") == "api"
        assert gvi._area_of("README.md") == "(root)"
        assert gvi._area_of("{old => new}/z.py") == "new"


class TestBuildVersionInfo:
    def _commits(self):
        return [
            {"sha": "1" * 40, "sha_short": "1111111", "subject": "feat: new endpoint",
             "author": "Anton", "date": "2026-12-19T09:00:00+08:00", "body": "why"},
            {"sha": "2" * 40, "sha_short": "2222222", "subject": "Merge branch 'x'",
             "author": "Anton", "date": "2026-12-18T09:00:00+08:00", "body": ""},
        ]

    def test_summary_rollup_and_head_identity(self):
        files = {
            "1" * 40: [
                {"path": "api/main.py", "insertions": 16, "deletions": 0},
                {"path": "tests/test_v.py", "insertions": 69, "deletions": 0},
            ],
            "2" * 40: [{"path": "api/main.py", "insertions": 3, "deletions": 1}],
        }
        info = gvi.build_version_info(
            commits=self._commits(), files_by_sha=files, commit_sha="1" * 40,
            branch="dev", stage="dev", deployed_at="2026-12-19T01:00:00+00:00",
            commit_date="2026-12-19T09:00:00+08:00",
        )
        assert info["commit_sha"] == "1" * 40
        assert info["commit_sha_short"] == "1111111"
        assert info["commit_message"] == "feat: new endpoint"
        s = info["summary"]
        assert s["commits_in_window"] == 2
        assert s["unique_files_touched"] == 2
        # churn is summed across commits (api/main.py counted twice)
        assert s["insertions_total"] == 16 + 69 + 3
        assert s["deletions_total"] == 1
        assert s["areas"] == {"api": 1, "tests": 1}

    def test_merge_commit_flagged_and_body_kept(self):
        info = gvi.build_version_info(
            commits=self._commits(), files_by_sha={}, commit_sha="1" * 40,
            branch="dev", stage="dev", deployed_at="t", commit_date="d",
        )
        head, merge = info["recent_changes"]
        assert head["body"] == "why"
        assert head["merge"] is False
        assert merge["merge"] is True
        assert merge["files"] == []

    def test_note_replaces_body_and_missing_note_falls_back(self):
        info = gvi.build_version_info(
            commits=self._commits(), files_by_sha={}, commit_sha="1" * 40,
            branch="dev", stage="dev", deployed_at="t", commit_date="d",
            version="1.0.39", notes={"Merge branch 'x'": "Plain note."},
        )
        assert [c["body"] for c in info["recent_changes"]] == ["why", "Plain note."]
        assert [c["version"] for c in info["recent_changes"]] == ["1.0.39", "1.0.38"]

    def test_no_bump_commit_is_skipped_but_still_identified_as_deployed(self):
        no_bump = {"sha": "3" * 40, "sha_short": "3333333", "subject": "docs: notes",
                   "author": "Anton", "date": "d", "body": "Why.\n\nVersion-Bump: none"}
        commits = [no_bump] + self._commits()
        info = gvi.build_version_info(
            commits=gvi._versioned_commits(commits, 15), files_by_sha={},
            commit_sha="3" * 40, branch="dev", stage="dev", deployed_at="t",
            commit_date="d", version="1.0.39", head=no_bump,
        )
        assert info["commit_sha_short"] == "3333333"
        assert info["recent_changes"][0]["sha_short"] == "1111111"
        assert info["recent_changes"][0]["version"] == "1.0.39"

    def test_shared_version_commits_stay_listed_without_shifting_older_versions(self):
        shared = {"sha": "4" * 40, "sha_short": "4444444", "author": "Anton", "date": "d", "body": "",
                  "subject": "fix: shorten document-requirements reasoning to 2-3 sentences max"}
        first, second = self._commits()
        info = gvi.build_version_info(
            commits=[first, shared, second], files_by_sha={}, commit_sha="1" * 40,
            branch="main", stage="prod", deployed_at="t", commit_date="d", version="1.0.39",
        )
        assert [c["version"] for c in info["recent_changes"]] == ["1.0.39", "1.0.38", "1.0.38"]


def test_version_notes_are_short_and_free_of_code():
    notes = gvi.load_version_notes()
    assert notes
    for subject, note in notes.items():
        assert 0 < len(note) <= 400, subject
        assert not any(tok in note for tok in ("_", "`", "()", ".py", "/")), subject
