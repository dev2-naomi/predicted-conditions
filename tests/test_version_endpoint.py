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
