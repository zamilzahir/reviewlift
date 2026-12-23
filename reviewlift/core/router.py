"""Routing logic: decides which reviewer tier handles a chunk, and when to escalate.

Two decisions are made here:

1. WHERE TO START. assess_risk() scores a diff chunk from signals that cost nothing
   to compute (no model call): sensitive keywords, removed safety checks, dangerous
   patterns, change size. The score maps to a starting tier.

2. WHEN TO CLIMB. escalation_reason() combines several independent triggers instead
   of trusting the model's self-reported confidence alone. Small models are often
   confidently wrong, and the low tier is prompted for style/naming only, so a high
   confidence from it says little about logic bugs.
"""

import re
from dataclasses import dataclass

# Confidence below this means "not sure enough" for a chunk with no risk signals.
CONFIDENCE_THRESHOLD = 0.6
# Riskier chunks must clear a higher bar before a tier's answer is accepted.
MAX_THRESHOLD = 0.9
THRESHOLD_STEP_PER_RISK_POINT = 0.1

# The low tier is prompted for style and naming only. When True, any change that
# touches logic starts at the mid tier (still free) instead of the low tier.
STYLE_ONLY_LOW_TIER = True
# A critical finding from a free tier is double-checked by the next tier up.
VERIFY_CRITICAL = True

LARGE_CHANGE_LINES = 80
VERY_LARGE_CHANGE_LINES = 200

# Kept for documentation and backwards compatibility. Matching now uses the
# word-boundary patterns below, so "author" no longer triggers "auth".
HIGH_RISK_KEYWORDS = [
    "auth", "password", "token", "sql", "payment", "security", "encrypt",
    "eval(", "exec(", "api_key", "secret",
]

# Matched against text where snake_case, camelCase and paths are split into words,
# so raw_sql_query, getAuthToken and auth/login.py all match as expected.
_KEYWORD_PATTERNS = {
    "auth": re.compile(r"\b(?:auth|authn|authz|authenticat\w*|authoriz\w*|oauth\d*|login)\b"),
    "password": re.compile(r"\b(?:passwords?|passwd|pwd)\b"),
    "token": re.compile(r"\btokens?\b"),
    "sql": re.compile(r"\bsql\b|\b(?:select|insert|update|delete)\b.+\b(?:from|into|set)\b"),
    "payment": re.compile(r"\b(?:payments?|credit ?card|checkout)\b"),
    "security": re.compile(r"\b(?:security|csrf|xss)\b"),
    "encrypt": re.compile(r"\b(?:encrypt\w*|decrypt\w*|cipher)\b"),
    "eval/exec": re.compile(r"\b(?:eval|exec)\s*\("),
    "api key / secret": re.compile(r"\bapi ?keys?\b|\bsecrets?\b"),
}

# Dangerous constructs, matched on added lines only.
_DANGEROUS_PATTERNS = [
    (re.compile(r"\bsubprocess\b|\bos\.system\b|shell\s*=\s*True"), "shell execution"),
    (re.compile(r"\bpickle\.loads?\b|\byaml\.load\s*\((?![^)]*Safe)"), "unsafe deserialization"),
    (re.compile(r"verify\s*=\s*False"), "TLS verification disabled"),
    (re.compile(r"""(?i)(?:api[_-]?key|secret|token|passw\w*)\s*[:=]\s*['"][^'"]{6,}['"]"""),
     "hardcoded credential"),
    (re.compile(r"\b(?:md5|sha1)\s*\("), "weak hash"),
]

# A removed line like this is a deleted safety check (the phi3 divide-by-zero miss).
_GUARD_PATTERN = re.compile(
    r"^\s*(?:if|elif|assert|raise|try|except|finally)\b"
    r"|\b(?:validate|sanitize|verify|escape|isinstance)\w*\s*\("
    r"|(?:==|!=|<=|>=|\bis\s+not\b|\bis\b)\s*(?:0|None|null|''|\"\")"
)

# A changed line that carries logic, as opposed to a rename, import or comment.
_LOGIC_PATTERN = re.compile(
    r"\b(?:if|elif|else|while|for|return|raise|assert|try|except|and|or|not|lambda)\b"
    r"|[<>=!]=|(?<=\w)\s*[%/*+]\s*(?=\w)"
)

_FILE_HEADER = re.compile(r"^diff --git a/\S+ b/(\S+)", re.MULTILINE)
_COMMENT_PREFIXES = ("#", "//", "/*", "*/", "* ")


@dataclass(frozen=True)
class RiskAssessment:
    score: int
    signals: tuple
    start_tier: str


def _normalize(text: str) -> str:
    """Lowercase and split snake_case, camelCase, dots and slashes into words."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return re.sub(r"[_\-./]", " ", text).lower()


def _is_comment(line: str) -> bool:
    return line.strip().startswith(_COMMENT_PREFIXES)


def _changed_lines(chunk: str) -> tuple[list[str], list[str]]:
    added, removed = [], []
    for line in chunk.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    return added, removed


def _first_dangerous(lines: list[str]) -> str | None:
    for line in lines:
        for pattern, label in _DANGEROUS_PATTERNS:
            if pattern.search(line):
                return label
    return None


def assess_risk(chunk: str, file_path: str | None = None) -> RiskAssessment:
    """Score a diff chunk from free signals and pick the tier it should start at."""
    added, removed = _changed_lines(chunk)
    has_markers = bool(added or removed)
    added_code = [ln for ln in added if ln.strip() and not _is_comment(ln)]
    removed_code = [ln for ln in removed if ln.strip() and not _is_comment(ln)]

    # Plain text without +/- markers is scanned whole (small snippets, unit tests).
    if has_markers:
        scanned = "\n".join(added_code + removed_code)
    else:
        scanned = "\n".join(ln for ln in chunk.splitlines() if not _is_comment(ln))
    header = _FILE_HEADER.search(chunk)
    path = file_path or (header.group(1) if header else "")

    score = 0
    signals: list[str] = []

    normalized = _normalize(scanned + "\n" + path)
    for name, pattern in _KEYWORD_PATTERNS.items():
        if pattern.search(normalized):
            score += 3
            signals.append(f"sensitive keyword: {name}")
            break  # one keyword hit is enough to reach the top tier

    danger = _first_dangerous(added_code if has_markers else scanned.splitlines())
    if danger:
        score += 3
        signals.append(f"dangerous pattern: {danger}")

    for line in removed_code:
        if _GUARD_PATTERN.search(line):
            score += 2
            signals.append(f"removed safety check: {line.strip()[:60]}")
            break

    changed = len(added_code) + len(removed_code)
    if changed >= VERY_LARGE_CHANGE_LINES:
        score += 2
        signals.append(f"very large change: {changed} lines")
    elif changed >= LARGE_CHANGE_LINES:
        score += 1
        signals.append(f"large change: {changed} lines")

    # Only matters when nothing else flagged the chunk: it moves a logic change off
    # the style-only low tier without pushing already-flagged chunks any higher.
    if STYLE_ONLY_LOW_TIER and has_markers and score == 0:
        if any(_LOGIC_PATTERN.search(ln) for ln in added_code + removed_code):
            score += 1
            signals.append("logic change")

    if score >= 3:
        tier = "advanced"
    elif score >= 1:
        tier = "mid"
    else:
        tier = "low"
    return RiskAssessment(score=score, signals=tuple(signals), start_tier=tier)


def classify_chunk(chunk: str) -> str:
    """Return the tier a chunk should start at ('low', 'mid' or 'advanced')."""
    return assess_risk(chunk).start_tier


def next_tier(current_tier: str) -> str | None:
    """Given the tier that just reviewed a chunk, return the next tier to escalate to,
    or None if already at the top tier."""
    order = ["low", "mid", "advanced"]
    idx = order.index(current_tier)
    if idx + 1 < len(order):
        return order[idx + 1]
    return None


def escalation_threshold(risk_score: int = 0) -> float:
    """Confidence needed to accept a tier's answer. Rises with risk, up to MAX_THRESHOLD."""
    return min(MAX_THRESHOLD, CONFIDENCE_THRESHOLD + THRESHOLD_STEP_PER_RISK_POINT * max(0, risk_score))


def should_escalate(confidence: float, risk_score: int = 0) -> bool:
    """True when confidence is below the (risk-adjusted) threshold."""
    return confidence < escalation_threshold(risk_score)


def escalation_reason(tier: str, result, assessment: RiskAssessment) -> str | None:
    """Return why a tier's result should be escalated, or None if it can stand.

    Triggers, checked in order:
    - model_error: the model call failed, so there is nothing to trust.
    - low_confidence: confidence below the risk-adjusted threshold.
    - silent_on_risky_change: a free tier found nothing on a risky change. A calm
      "all clear" on a risky diff is itself a warning sign.
    - verify_critical: a free tier reported a critical finding; get a second opinion.
    """
    if result.model_used.endswith("_error"):
        return "model_error"
    if should_escalate(result.confidence, assessment.score):
        return "low_confidence"
    if tier != "advanced":
        if not result.findings and assessment.score >= 2:
            return "silent_on_risky_change"
        if VERIFY_CRITICAL and any(f.severity == "critical" for f in result.findings):
            return "verify_critical"
    return None
