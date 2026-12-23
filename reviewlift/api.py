"""FastAPI wrapper around the ReviewLift pipeline + static frontend.

Built to be safe to expose publicly: input size cap, per-IP rate limit and a
daily cap on total reviews, so strangers can't drain the Claude API credits.
"""

import os
import time
from collections import defaultdict, deque
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from reviewlift.agents.supervisor import Supervisor
from reviewlift.memory.store import MemoryStore
from reviewlift.tools.github_pr import PRFetchError, fetch_pr_diff, parse_pr_url
from reviewlift.tools.mcp_server import get_diff

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# ---- public-demo guard rails (override via environment variables) ----
MAX_DIFF_CHARS = int(os.environ.get("MAX_DIFF_CHARS", "6000"))
RATE_LIMIT_PER_MIN = int(os.environ.get("RATE_LIMIT_PER_MIN", "4"))
DAILY_REVIEW_CAP = int(os.environ.get("DAILY_REVIEW_CAP", "60"))

_hits: dict[str, deque] = defaultdict(deque)
_day = {"date": "", "count": 0}

app = FastAPI(title="ReviewLift")
memory = MemoryStore()


class ReviewRequest(BaseModel):
    diff: str
    label: str = "pasted-diff"


class PRReviewRequest(BaseModel):
    url: str


def _client_ip(request: Request) -> str:
    # Behind a tunnel/proxy the real visitor IP arrives in these headers
    fwd = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _enforce_limits(request: Request, diff: str) -> None:
    if len(diff) > MAX_DIFF_CHARS:
        raise HTTPException(413, f"Diff too long for the public demo (max {MAX_DIFF_CHARS} characters).")
    _enforce_rate(request)


def _enforce_rate(request: Request) -> None:
    now = time.time()
    hits = _hits[_client_ip(request)]
    while hits and now - hits[0] > 60:
        hits.popleft()
    if len(hits) >= RATE_LIMIT_PER_MIN:
        raise HTTPException(429, "Too many requests. Please wait a minute and try again.")

    today = time.strftime("%Y-%m-%d")
    if _day["date"] != today:
        _day.update(date=today, count=0)
    if _day["count"] >= DAILY_REVIEW_CAP:
        raise HTTPException(429, "The demo has reached its daily limit. Please try again tomorrow.")

    hits.append(now)
    _day["count"] += 1


def _run_review(label: str, diff: str) -> dict:
    if not diff or not diff.strip():
        raise HTTPException(400, "The diff is empty. Nothing to review.")
    try:
        supervisor = Supervisor()
        result, cost_report = supervisor.review(diff)
    except RuntimeError as e:  # e.g. missing ANTHROPIC_API_KEY
        raise HTTPException(500, f"Configuration error: {e}")
    except Exception as e:
        raise HTTPException(500, f"Review pipeline failed: {type(e).__name__}: {e}")

    tracer = getattr(supervisor, "tracer", None)
    output = {
        "label": label,
        "findings": [asdict(f) for f in result.findings],
        "confidence": result.confidence,
        "cost_report": asdict(cost_report),
        "trace_summary": tracer.summary() if tracer else {},
    }
    memory.save(label, output)
    return output


@app.post("/api/review")
def review_diff(req: ReviewRequest, request: Request):
    _enforce_limits(request, req.diff)
    return _run_review(req.label, req.diff)


@app.post("/api/review-pr")
def review_pr_link(req: PRReviewRequest, request: Request):
    """Review a public GitHub pull request given its link."""
    try:
        parse_pr_url(req.url)  # reject bad links before spending a rate-limit slot
    except PRFetchError as e:
        raise HTTPException(e.status, str(e))

    _enforce_rate(request)  # counts the fetch itself, so GitHub is protected too
    try:
        pr = fetch_pr_diff(req.url, MAX_DIFF_CHARS)
    except PRFetchError as e:
        raise HTTPException(e.status, str(e))

    output = _run_review(pr.label, pr.diff)
    output["pr"] = {
        "label": pr.label,
        "url": f"https://github.com/{pr.owner}/{pr.repo}/pull/{pr.number}",
        "files_total": pr.files_total,
        "files_included": pr.files_included,
        "skipped": pr.skipped[:20],
        "trimmed_file": pr.trimmed_file,
        "truncated": pr.truncated,
        "diff": pr.diff,
    }
    return output


@app.get("/api/review/{pr_id}")
def review_pr(pr_id: str, request: Request):
    diff = get_diff(pr_id)
    _enforce_limits(request, diff or "")
    return _run_review(pr_id, diff)


# Mounted last so the /api routes above take priority
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")