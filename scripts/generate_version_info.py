#!/usr/bin/env python3
"""Generate api/version_info.json for the GET /version endpoint.

Run at deploy time by .github/workflows/aws-deploy.yml (git metadata isn't
available inside the running Lambda -- .git is never part of the Docker
image). Produces, for the deployed commit:

  - identity: sha, author, date, branch, stage, deployed_at
  - summary:  a technical rollup across the last N commits -- how many
              commits, unique files touched, total insertions/deletions,
              and which top-level areas (tools/, api/, tests/, ...) moved
  - recent_changes: each of the last N commits with its full message body
              (the "why"/technical detail) and the exact files it changed
              with per-file +/- line counts (the "what")

Pure stdlib. The parsing/rollup is split from the git calls so it's
unit-testable without a real repository (see tests/test_version_endpoint.py).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

# Field/record separators for `git log --format`. Control characters so
# they can't collide with commit subjects/bodies.
_FIELD = "\x1f"
_RECORD = "\x1e"
_HEADER_PREFIX = "@@COMMIT@@"

# Bodies can be long (some commit messages here are ~40 lines). Cap each one
# so the response stays small even on a pathological commit.
_MAX_BODY_CHARS = 4000

_NUMSTAT_RE = re.compile(r"^(\d+|-)\t(\d+|-)\t(.+)$")


def parse_meta(meta_text: str) -> list[dict]:
    """Parse `git log --format=<_FIELD-separated, _RECORD-terminated>` output
    into commit dicts (sha, short, subject, author, date, body, merge)."""
    commits: list[dict] = []
    for raw in meta_text.split(_RECORD):
        raw = raw.strip("\n")
        if not raw.strip():
            continue
        parts = raw.split(_FIELD)
        if len(parts) < 6:
            continue
        sha, short, subject, author, date, body = parts[:6]
        body = body.strip()
        if len(body) > _MAX_BODY_CHARS:
            body = body[:_MAX_BODY_CHARS].rstrip() + " ... [truncated]"
        commits.append({
            "sha": sha.strip(),
            "sha_short": short.strip(),
            "subject": subject.strip(),
            "author": author.strip(),
            "date": date.strip(),
            "body": body,
        })
    return commits


def parse_numstat(numstat_text: str) -> dict[str, list[dict]]:
    """Parse `git log --numstat --format=@@COMMIT@@%H` output into
    {full_sha: [{path, insertions, deletions}, ...]}. Binary files (git
    reports '-') are recorded as 0/0 rather than dropped, so they still
    show up in the file list."""
    files_by_sha: dict[str, list[dict]] = {}
    current: str | None = None
    for line in numstat_text.splitlines():
        if line.startswith(_HEADER_PREFIX):
            current = line[len(_HEADER_PREFIX):].strip()
            files_by_sha.setdefault(current, [])
            continue
        if current is None:
            continue
        m = _NUMSTAT_RE.match(line)
        if not m:
            continue
        add, dele, path = m.groups()
        files_by_sha[current].append({
            "path": path,
            "insertions": int(add) if add != "-" else 0,
            "deletions": int(dele) if dele != "-" else 0,
        })
    return files_by_sha


_RENAME_BRACES_RE = re.compile(r"\{[^{}]* => ([^{}]*)\}")
_RENAME_PLAIN_RE = re.compile(r"^.* => (.*)$")


def _normalize_path(path: str) -> str:
    """Collapse git's rename notation to the NEW path: 'a/{old => new}/b' ->
    'a/new/b' and 'old => new' -> 'new'. Plain paths pass through unchanged."""
    if " => " not in path:
        return path
    if "{" in path:
        return _RENAME_BRACES_RE.sub(lambda m: m.group(1), path).replace("//", "/")
    m = _RENAME_PLAIN_RE.match(path)
    return m.group(1) if m else path


def _area_of(path: str) -> str:
    """Top-level directory a file lives in ('tools', 'api', ...), or
    '(root)' for files at the repo root."""
    head = _normalize_path(path).lstrip("/").split("/", 1)
    return head[0] if len(head) > 1 else "(root)"


def _commit_version(base_version: str, index: int) -> str:
    """Compute the semver string for the `index`-th newest commit (0 = HEAD)
    by decrementing the patch component of `base_version` (e.g. 1.0.38 ->
    1.0.37 -> 1.0.36). Returns '' if `base_version` is empty."""
    if not base_version:
        return ""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(.*)$", base_version.strip())
    if not m:
        return base_version
    major, minor, patch, suffix = m.group(1), m.group(2), int(m.group(3)), m.group(4)
    return f"{major}.{minor}.{max(0, patch - index)}{suffix}"


_TRAILER_RE = re.compile(
    r"^(co-authored-by|signed-off-by|reviewed-by|acked-by)\s*:",
    re.IGNORECASE,
)
_NOISE_LINE_RE = re.compile(
    r"^(full\s+(test\s+)?suite|verified(\s+via|\s+end-to-end|\s*:)|tests?\s*:|re-verified)",
    re.IGNORECASE,
)
_FILE_PATH_RE = re.compile(
    r"\b(?:api|tools|scripts|tests|data|plans|docs|infra|\.github)/[\w./-]+\b"
)
_CODE_IDENT_RE = re.compile(r"\b_[a-zA-Z0-9_]+\(\)?|\b[a-z]+_[a-z0-9_]+\(\)")
_COMMIT_PREFIX_RE = re.compile(
    r"^(?:feat|fix|chore|docs|refactor|test|perf|ci|build|style|data|merge)(?:\([^)]*\))?\s*:\s*",
    re.IGNORECASE,
)


# Hand-written plain-English notes, keyed by commit subject (not SHA) because
# cherry-picks give the same change a different SHA on dev and main. Lives in
# api/ so that editing a note triggers a deploy (see aws-deploy.yml's paths).
VERSION_NOTES_PATH = Path(__file__).resolve().parent.parent / "api" / "version_notes.json"

# A commit whose message carries this line doesn't get its own version: it is
# left out of recent_changes, so existing version numbers don't shift.
_NO_BUMP_RE = re.compile(r"^version-bump:\s*none\s*$", re.IGNORECASE | re.MULTILINE)
_MAX_SKIPPED = 5

# Released to main under 1.0.38 without a bump of their own. They stay listed,
# but share that version so main and dev number every other commit the same.
_SHARED_VERSION_SUBJECTS = frozenset({
    "feat: document-level reasoning summary for open/unsatisfied requirements",
    "fix: shorten document-requirements reasoning to 2-3 sentences max",
})


def load_version_notes(path: Path = VERSION_NOTES_PATH) -> dict[str, str]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _versioned_commits(commits: list[dict], n: int) -> list[dict]:
    """The newest `n` commits that have their own version number."""
    return [c for c in commits if not _NO_BUMP_RE.search(c["body"])][:n]


def _humanize_body(subject: str, body: str, merge: bool = False) -> str:
    """Convert a git commit body into a concise, non-technical plain-English
    summary suitable for PMs, ops, and clients."""
    clean_subject = _COMMIT_PREFIX_RE.sub("", (subject or "").strip()).strip()
    if clean_subject:
        clean_subject = clean_subject[0].upper() + clean_subject[1:]

    if merge and not (body or "").strip():
        return f"Merged update: {clean_subject}." if clean_subject else "Merged updates into this release."

    # Split into paragraphs, dropping git trailers and test/verification footers.
    paragraphs: list[str] = []
    current: list[str] = []
    for raw_line in (body or "").splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                paragraphs.append(" ".join(current))
                current = []
            continue
        if _TRAILER_RE.match(line):
            continue
        if _NOISE_LINE_RE.match(line):
            # Stop collecting once we hit test/verification footers.
            break
        # Strip leading markdown list bullets for smooth prose.
        line = re.sub(r"^[-*•]\s+", "", line)
        current.append(line)
    if current:
        paragraphs.append(" ".join(current))

    if not paragraphs:
        return f"{clean_subject}." if clean_subject and not clean_subject.endswith(".") else clean_subject

    # Clean up technical jargon (backticks, file paths, internal function names)
    # and keep the lead paragraph (the high-level 'what & why' without per-file
    # implementation bullets).
    p = paragraphs[0]
    p = p.replace("`", "")
    p = _FILE_PATH_RE.sub("", p)
    p = _CODE_IDENT_RE.sub("", p)
    p = re.sub(r"\(\s*[,;:/-]*\s*\)", "", p)
    p = re.sub(r"\bIn\s*,", "", p)
    p = re.sub(r"\s{2,}", " ", p)
    p = re.sub(r"\s+([.,;:])", r"\1", p).strip(" -:;")

    summary = p.strip()
    if not summary:
        return f"{clean_subject}." if clean_subject and not clean_subject.endswith(".") else clean_subject

    max_len = 360
    if len(summary) > max_len:
        cut = summary[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-")
        summary = cut + "..."
    return summary


def build_version_info(
    *,
    commits: list[dict],
    files_by_sha: dict[str, list[dict]],
    commit_sha: str,
    branch: str,
    stage: str,
    deployed_at: str,
    commit_date: str,
    version: str = "",
    notes: dict[str, str] | None = None,
    head: dict | None = None,
) -> dict:
    """Assemble the final version_info document. `commits` is newest-first,
    as returned by `git log`. `head` is the deployed commit, when that isn't
    `commits[0]` (see _NO_BUMP_RE). `notes` maps subject -> plain-English body;
    commits without a note fall back to an automatic cleanup."""
    notes = notes or {}
    head = head or (commits[0] if commits else {})
    recent: list[dict] = []
    all_paths: set[str] = set()
    areas: dict[str, set[str]] = {}
    total_add = 0
    total_del = 0

    version_index = 0
    for c in commits:
        files = files_by_sha.get(c["sha"], [])
        for f in files:
            f["path"] = _normalize_path(f["path"])
            all_paths.add(f["path"])
            areas.setdefault(_area_of(f["path"]), set()).add(f["path"])
            total_add += f["insertions"]
            total_del += f["deletions"]
        is_merge = len(files) == 0 and c["subject"].lower().startswith("merge")
        recent.append({
            "version": _commit_version(version, version_index),
            "sha_short": c["sha_short"],
            "subject": c["subject"],
            "author": c["author"],
            "date": c["date"],
            "body": notes.get(c["subject"]) or _humanize_body(c["subject"], c["body"], merge=is_merge),
            "merge": is_merge,
            "files": files,
        })
        if c["subject"] not in _SHARED_VERSION_SUBJECTS:
            version_index += 1

    return {
        "version": version,
        "commit_sha": commit_sha,
        "commit_sha_short": head.get("sha_short"),
        "commit_message": head.get("subject"),
        "commit_author": head.get("author"),
        "commit_date": commit_date,
        "branch": branch,
        "stage": stage,
        "deployed_at": deployed_at,
        "summary": {
            "commits_in_window": len(commits),
            "unique_files_touched": len(all_paths),
            # Summed across commits (churn), so a file edited in three
            # commits contributes three times -- labelled as churn on purpose.
            "insertions_total": total_add,
            "deletions_total": total_del,
            "areas": {
                area: len(paths)
                for area, paths in sorted(areas.items(), key=lambda kv: -len(kv[1]))
            },
        },
        "recent_changes": recent,
    }


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True)


def collect(n: int, branch: str, stage: str) -> dict:
    """Gather real git data for the last `n` commits and build the document."""
    meta_fmt = _FIELD.join(["%H", "%h", "%s", "%an", "%cI", "%b"]) + _RECORD
    commits = parse_meta(_git("log", f"-{n + _MAX_SKIPPED}", f"--format={meta_fmt}"))
    numstat_text = _git(
        "log", f"-{n + _MAX_SKIPPED}", "--no-merges", "--numstat", f"--format={_HEADER_PREFIX}%H"
    )
    files_by_sha = parse_numstat(numstat_text)

    head_sha = commits[0]["sha"] if commits else _git("rev-parse", "HEAD").strip()
    head_date = commits[0]["date"] if commits else ""
    import sys
    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from api.version_info import ENGINE_VERSION
    return build_version_info(
        commits=_versioned_commits(commits, n),
        files_by_sha=files_by_sha,
        commit_sha=head_sha,
        branch=branch,
        stage=stage,
        deployed_at=datetime.now(timezone.utc).isoformat(),
        commit_date=head_date,
        version=ENGINE_VERSION,
        notes=load_version_notes(),
        head=commits[0] if commits else None,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", default="api/version_info.json")
    parser.add_argument("--count", type=int, default=15, help="How many recent commits to include")
    parser.add_argument("--branch", default="")
    parser.add_argument("--stage", default="")
    args = parser.parse_args()

    info = collect(args.count, args.branch, args.stage)
    with open(args.output, "w") as f:
        json.dump(info, f, indent=2)
    print(f"wrote {args.output}: {info['summary']['commits_in_window']} commits, "
          f"{info['summary']['unique_files_touched']} files, "
          f"+{info['summary']['insertions_total']}/-{info['summary']['deletions_total']}")


if __name__ == "__main__":
    main()
