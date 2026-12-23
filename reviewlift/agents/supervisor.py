import concurrent.futures

from reviewlift.agents.advanced_reviewer import AdvancedReviewerAgent
from reviewlift.agents.low_tier_reviewer import LowTierReviewerAgent
from reviewlift.agents.mid_tier_reviewer import MidTierReviewerAgent
from reviewlift.core.diff_split import split_diff_by_file
from reviewlift.core.models import CostReport, ReviewResult
from reviewlift.core.router import RiskAssessment, assess_risk, escalation_reason, next_tier
from reviewlift.core.tracing import Tracer

MAX_WORKERS = 4
VALID_MODES = ("adaptive", "free_only", "smart_only")


def build_verification_chunk(content: str, findings: list) -> str:
    """Append an earlier tier's findings to the diff so the next tier verifies them
    (keep the real ones, drop the wrong ones, add what was missed) instead of
    starting from scratch."""
    notes = "\n".join(f"- {f.file}:{f.line} [{f.severity}] {f.message}" for f in findings)
    return (
        f"{content}\n\n"
        "A previous reviewer reported the issues below. Check each one against the diff above: "
        "keep the ones that are real, drop the ones that are wrong, and add anything that was missed.\n"
        f"{notes}\n"
    )


class Supervisor:
    """Splits a PR diff into one task per file, dispatches each to a worker
    concurrently, and merges results.

    mode controls routing, so the same PR can be benchmarked three ways:
    - "adaptive" (default): real ReviewLift behavior. A risk score picks the
      starting tier, then several triggers (low confidence, a model error, a
      silent result on a risky change, a critical finding to verify) decide
      whether to climb. Each climb passes the earlier findings up for
      verification.
    - "free_only": simulates never paying for the advanced tier. Starts at
      low, always takes one free upgrade to mid, but never reaches advanced.
    - "smart_only": simulates sending everything to the expensive model.
      Every file goes straight to advanced, no escalation loop.
    """

    def __init__(self, max_workers: int = MAX_WORKERS, mode: str = "adaptive"):
        if mode not in VALID_MODES:
            raise ValueError(f"mode must be one of {VALID_MODES}, got '{mode}'")
        self.tiers = {
            "low": LowTierReviewerAgent(),
            "mid": MidTierReviewerAgent(),
            "advanced": AdvancedReviewerAgent(),
        }
        self.tracer = Tracer()
        self.max_workers = max_workers
        self.mode = mode

    def _starting_tier(self, assessment: RiskAssessment) -> str:
        if self.mode == "smart_only":
            return "advanced"
        if self.mode == "free_only":
            return "low"
        return assessment.start_tier

    def _next_tier(self, current_tier: str) -> str | None:
        if self.mode == "smart_only":
            return None
        if self.mode == "free_only":
            return "mid" if current_tier == "low" else None
        return next_tier(current_tier)

    def _escalation_reason(self, tier: str, result: ReviewResult, assessment: RiskAssessment) -> str | None:
        if self.mode == "adaptive":
            return escalation_reason(tier, result, assessment)
        if self.mode == "free_only":
            return "free_upgrade" if tier == "low" else None
        return None  # smart_only

    def _review_chunk(self, file_name: str, content: str) -> tuple[ReviewResult, CostReport]:
        assessment = assess_risk(content, file_name)
        tier = self._starting_tier(assessment)
        self.tracer.log_chunk(file_name, assessment.score, assessment.signals, tier)

        chunk_cost = CostReport()
        payload = content
        last_good: ReviewResult | None = None  # most recent result from a model that answered

        while True:
            result = self.tiers[tier].review(payload)

            if tier == "advanced":
                chunk_cost.smart_calls += 1
            else:
                chunk_cost.free_calls += 1
            chunk_cost.total_cost_usd += result.cost_usd
            chunk_cost.seconds_elapsed += result.seconds_elapsed

            failed = result.model_used.endswith("_error")
            if not failed:
                last_good = result

            reason = self._escalation_reason(tier, result, assessment)
            escalated_to = self._next_tier(tier) if reason else None

            self.tracer.log_call(
                tier=tier,
                model_used=result.model_used,
                confidence=result.confidence,
                cost_usd=result.cost_usd,
                seconds_elapsed=result.seconds_elapsed,
                escalated=escalated_to is not None,
                reason=reason if escalated_to is not None else "",
            )

            if escalated_to is None:
                if failed and last_good is not None:
                    # The top tier failed (for example a missing API key). Keep the
                    # earlier tier's answer instead of returning an empty result.
                    self.tracer.note(f"{file_name}: {tier} failed, kept the {last_good.model_used} result")
                    return last_good, chunk_cost
                return result, chunk_cost

            if result.findings and not failed:
                payload = build_verification_chunk(content, result.findings)
            else:
                payload = content
            tier = escalated_to

    def review(self, diff: str) -> tuple[ReviewResult, CostReport]:
        file_chunks = split_diff_by_file(diff)
        if not file_chunks:
            return ReviewResult(confidence=1.0, model_used="none"), CostReport()

        merged = ReviewResult(confidence=1.0)
        cost_report = CostReport()

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futures = {
                pool.submit(self._review_chunk, chunk["file"], chunk["content"]): chunk["file"]
                for chunk in file_chunks
            }
            for future in concurrent.futures.as_completed(futures):
                result, chunk_cost = future.result()
                merged.findings.extend(result.findings)
                merged.confidence = min(merged.confidence, result.confidence)
                merged.model_used = result.model_used
                cost_report.free_calls += chunk_cost.free_calls
                cost_report.smart_calls += chunk_cost.smart_calls
                cost_report.total_cost_usd += chunk_cost.total_cost_usd
                cost_report.seconds_elapsed = max(cost_report.seconds_elapsed, chunk_cost.seconds_elapsed)

        return merged, cost_report
