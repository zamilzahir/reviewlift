"""Fetch the diff of a public GitHub pull request, safely.

Safety rules (this runs on a public server):
- Only https://github.com/<owner>/<repo>/pull/<number> links are accepted.
- The request goes to api.github.com, and the URL is built here from the
  parsed owner, repo and number. The visitor's text is never requested directly,
  so it cannot point the server at another host (no SSRF).
- Hard timeout and a hard download cap.
- Large pull requests are trimmed to whole files that fit the review limit,
  and the caller is told what was left out.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

import requests

GITHUB_API_BASE = "https://api.github.com"
FETCH_TIMEOUT_SECONDS = 10
MAX_DOWNLOAD_BYTES = 2_000_000

PR_URL_PATTERN = re.compile(
    r"^https://(?:www\.)?github\.com/"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"(?P<repo>[A-Za-z0-9._-]{1,100})/pull/(?P<number>\d{1,7})"
    r"(?:/(?:files|commits)?)?(?:\.diff|\.patch)?/?(?:[?#].*)?$"
)

# Files that are noise for a code review: lockfiles, minified bundles, snapshots.
SKIP_FILE_PATTERN = re.compile(
    r"(?:^|/)(?:package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|Pipfile\.lock|"
    r"Cargo\.lock|go\.sum|composer\.lock)$|\.min\.(?:js|css)$|\.(?:svg|png|jpe?g|gif|ico|pdf|woff2?)$|"
    r"(?:^|/)(?:dist|build|vendor|node_modules)/|\.snap$"
)


class PRFetchError(Exception):
    """A problem the visitor can understand. `status` is the HTTP code to return."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class PRDiff:
    diff: str
    owner: str
    repo: str
    number: int
    files_total: int
    files_included: int
    skipped: list[str] = field(default_factory=list)
    trimmed_file: str | None = None

    @property
    def label(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"

    @property
    def truncated(self) -> bool:
        return bool(self.skipped) or self.trimmed_file is not None


def parse_pr_url(text: str) -> tuple[str, str, int]:
    cleaned = (text or "").strip()
    match = PR_URL_PATTERN.match(cleaned)
    if not match:
        raise PRFetchError(
            "That is not a GitHub pull request link. Use the form "
            "https://github.com/owner/repo/pull/123",
            400,
        )
    return match["owner"], match["repo"], int(match["number"])


def split_files(diff: str) -> list[tuple[str, str]]:
    """Split a unified diff into (path, text) per file."""
    parts = re.split(r"(?m)^(?=diff --git )", diff)
    files = []
    for part in parts:
        if not part.startswith("diff --git "):
            continue
        header = part.split("\n", 1)[0]
        m = re.match(r"diff --git a/(.+?) b/(.+)$", header)
        files.append((m.group(2) if m else header[11:], part))
    return files


def fit_to_limit(diff: str, max_chars: int) -> tuple[str, int, list[str], str | None]:
    """Keep whole files, in order, until the limit. Returns
    (diff, files_total, skipped_paths, trimmed_path)."""
    files = split_files(diff)
    if not files:
        return diff[:max_chars], 0, [], None

    kept: list[str] = []
    skipped: list[str] = []
    trimmed: str | None = None
    used = 0

    candidates = [(p, t) for p, t in files if not SKIP_FILE_PATTERN.search(p)]
    skipped.extend(p for p, _ in files if SKIP_FILE_PATTERN.search(p))

    for path, text in candidates:
        if used + len(text) <= max_chars:
            kept.append(text)
            used += len(text)
        else:
            skipped.append(path)

    if not kept and candidates:
        # Even the smallest single file is too long: cut the first at a line boundary.
        path, text = candidates[0]
        cut = text[:max_chars].rsplit("\n", 1)[0] + "\n"
        kept.append(cut)
        trimmed = path
        skipped = [p for p in skipped if p != path]

    return "".join(kept), len(files), skipped, trimmed


def fetch_pr_diff(url: str, max_chars: int, session: requests.Session | None = None) -> PRDiff:
    owner, repo, number = parse_pr_url(url)
    api_url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{number}"
    headers = {
        "Accept": "application/vnd.github.v3.diff",
        "User-Agent": "reviewlift-demo",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    http = session or requests
    try:
        response = http.get(
            api_url, headers=headers, timeout=FETCH_TIMEOUT_SECONDS, stream=True
        )
    except requests.Timeout:
        raise PRFetchError("GitHub took too long to answer. Try again in a moment.", 504)
    except requests.RequestException:
        raise PRFetchError("Could not reach GitHub. Try again in a moment.", 502)

    try:
        if response.status_code == 404:
            raise PRFetchError(
                "Pull request not found. Check the link, and that the repository is public.", 404
            )
        if response.status_code in (403, 429):
            raise PRFetchError(
                "GitHub is limiting requests from this server right now. Try again in a few minutes, "
                "or paste the diff directly.",
                503,
            )
        if response.status_code == 406 or response.status_code == 422:
            raise PRFetchError(
                "GitHub will not produce a diff for this pull request (it is probably too large). "
                "Paste part of the diff instead.",
                422,
            )
        if response.status_code != 200:
            raise PRFetchError(f"GitHub returned an unexpected status ({response.status_code}).", 502)

        chunks, total = [], 0
        for block in response.iter_content(chunk_size=65536):
            total += len(block)
            if total > MAX_DOWNLOAD_BYTES:
                raise PRFetchError(
                    "This pull request is too large for the demo. Paste part of the diff instead.", 413
                )
            chunks.append(block)
        text = b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        response.close()

    if not text.strip():
        raise PRFetchError("This pull request has no changes to review.", 422)

    diff, files_total, skipped, trimmed = fit_to_limit(text, max_chars)
    if not diff.strip():
        raise PRFetchError(
            "Every changed file in this pull request is a lockfile, image or generated file, "
            "so there is no code to review.",
            422,
        )
    included = len(split_files(diff)) if files_total else 0
    return PRDiff(
        diff=diff, owner=owner, repo=repo, number=number,
        files_total=files_total, files_included=included,
        skipped=skipped, trimmed_file=trimmed,
    )
