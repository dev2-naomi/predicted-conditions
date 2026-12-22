"""Reads the deploy-time-generated version_info.json for GET /version
(api/main.py).

Deliberately a standalone, stdlib-only module (no fastapi/pydantic import)
so its logic is unit-testable even in environments that can't import
api/main.py at all -- api/platform/models.py uses Python 3.10+ union
syntax (`dict[str, Any] | None`) that older pydantic/typing combinations
can't evaluate, same pre-existing constraint that already keeps this
repo's api/ package out of the local Python 3.9 test environment (see
tests/test_thread_store_decimal_conversion.py's datetime.UTC ImportError
for the same root cause on a different file).

version_info.json itself is generated at deploy time by
.github/workflows/aws-deploy.yml (git log metadata isn't available inside
the running Lambda -- .git is never part of the Docker image, see
api/Dockerfile's explicit per-path COPYs) and bundled into the image by
that Dockerfile's existing `COPY api/ ./api/` line, so it ships with every
deploy without needing its own COPY entry.
"""
from __future__ import annotations

import json
from pathlib import Path

ENGINE_VERSION = "1.0.38"

VERSION_INFO_PATH = Path(__file__).parent / "version_info.json"

_UNKNOWN_VERSION_INFO: dict = {
    "version": ENGINE_VERSION,
    "commit_sha": None,
    "commit_sha_short": None,
    "commit_message": None,
    "commit_author": None,
    "commit_date": None,
    "branch": None,
    "stage": None,
    "deployed_at": None,
    "recent_changes": [],
    "note": "version_info.json not present -- not a CDK-deployed build",
}


def load_version_info(path: Path | None = None) -> dict:
    """Returns the deployed engine's version info (see module docstring),
    or a minimal "unknown" shape (never raises) when `path` doesn't exist
    or isn't valid JSON -- e.g. a local `uvicorn api.main:app` run from a
    plain checkout, never built through the CDK/Docker pipeline."""
    target = path if path is not None else VERSION_INFO_PATH
    if target.exists():
        try:
            data = json.loads(target.read_text())
            if isinstance(data, dict) and "version" not in data:
                data = {"version": ENGINE_VERSION, **data}
            return data
        except (json.JSONDecodeError, OSError):
            pass
    return dict(_UNKNOWN_VERSION_INFO)
