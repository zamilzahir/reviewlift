"""Tracing: logs every AI call — tier, model, cost, latency, escalation and why."""

import json
from dataclasses import asdict, dataclass, field


@dataclass
class TraceEvent:
    tier: str
    model_used: str
    confidence: float
    cost_usd: float
    seconds_elapsed: float
    escalated: bool
    reason: str = ""  # why this result was escalated, empty if it was not


@dataclass
class ChunkDecision:
    file: str
    risk_score: int
    signals: list
    start_tier: str


@dataclass
class Tracer:
    events: list[TraceEvent] = field(default_factory=list)
    chunks: list[ChunkDecision] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def log_call(self, tier, model_used, confidence, cost_usd, seconds_elapsed, escalated, reason=""):
        self.events.append(
            TraceEvent(tier, model_used, confidence, cost_usd, seconds_elapsed, escalated, reason)
        )

    def log_chunk(self, file, risk_score, signals, start_tier):
        """Record how a file was routed before any model ran, and why."""
        self.chunks.append(ChunkDecision(file, risk_score, list(signals), start_tier))

    def note(self, message: str):
        self.notes.append(message)

    def summary(self) -> dict:
        by_tier: dict[str, int] = {}
        reasons: dict[str, int] = {}
        for event in self.events:
            by_tier[event.tier] = by_tier.get(event.tier, 0) + 1
            if event.escalated and event.reason:
                reasons[event.reason] = reasons.get(event.reason, 0) + 1
        return {
            "total_calls": len(self.events),
            "calls_by_tier": by_tier,
            "escalations": sum(1 for e in self.events if e.escalated),
            "escalation_reasons": reasons,
            "chunks": [asdict(c) for c in self.chunks],
            "notes": list(self.notes),
            "total_cost_usd": round(sum(e.cost_usd for e in self.events), 6),
            "total_seconds": round(sum(e.seconds_elapsed for e in self.events), 3),
        }

    def to_json(self) -> str:
        return json.dumps({"events": [asdict(e) for e in self.events], "summary": self.summary()}, indent=2)
