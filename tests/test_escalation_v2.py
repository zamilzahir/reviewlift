from unittest.mock import patch

from reviewlift.agents.supervisor import Supervisor, build_verification_chunk
from reviewlift.core.models import ReviewFinding, ReviewResult
from reviewlift.core.router import (
    assess_risk,
    escalation_reason,
    escalation_threshold,
    should_escalate,
)

# A diff that deletes a divide-by-zero check: the bug the free tier used to miss.
REMOVED_GUARD_DIFF = (
    "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1,4 +1,2 @@\n"
    " def divide(a, b):\n-    if b == 0:\n-        raise ValueError('b is zero')\n     return a / b\n"
)
STYLE_ONLY_DIFF = (
    "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n"
    "-def add(x, y):\n+def add_numbers(x, y):\n"
)


def _result(conf, model="low_tier", findings=None, cost=0.0):
    return ReviewResult(findings=findings or [], confidence=conf, model_used=model,
                        cost_usd=cost, seconds_elapsed=0.1)


def _finding(severity="info", msg="m"):
    return ReviewFinding(file="calc.py", line=2, message=msg, severity=severity)


# ---- risk assessment ----

def test_removed_guard_is_not_sent_to_the_style_only_low_tier():
    a = assess_risk(REMOVED_GUARD_DIFF)
    assert a.start_tier in ("mid", "advanced")
    assert any("removed safety check" in s for s in a.signals)


def test_pure_rename_stays_on_low_tier():
    assert assess_risk(STYLE_ONLY_DIFF).start_tier == "low"


def test_author_does_not_trigger_the_auth_keyword():
    chunk = "diff --git a/readme.py b/readme.py\n+# written by the author\n+AUTHOR_NAME = 'sam'\n"
    assert assess_risk(chunk).start_tier == "low"


def test_tokenizer_does_not_trigger_the_token_keyword():
    chunk = "diff --git a/nlp.py b/nlp.py\n+def tokenizer(text):\n+    return text.split()\n"
    assert "sensitive keyword: token" not in assess_risk(chunk).signals


def test_snake_and_camel_case_identifiers_still_match():
    assert assess_risk("cursor.execute(raw_sql_query)").start_tier == "advanced"
    assert assess_risk("def getAuthToken(): pass").start_tier == "advanced"


def test_keyword_inside_a_comment_is_ignored():
    chunk = "diff --git a/util.py b/util.py\n+# TODO: add password rules later\n+x = 1\n"
    assert assess_risk(chunk).start_tier == "low"


def test_sensitive_file_path_routes_to_advanced():
    chunk = "diff --git a/auth/login.py b/auth/login.py\n+x = 1\n"
    assert assess_risk(chunk).start_tier == "advanced"


def test_dangerous_pattern_routes_to_advanced():
    chunk = "diff --git a/run.py b/run.py\n+subprocess.run(cmd, shell=True)\n"
    a = assess_risk(chunk)
    assert a.start_tier == "advanced"
    assert any("dangerous pattern" in s for s in a.signals)


def test_large_change_raises_the_start_tier():
    body = "".join(f"+value_{i} = {i}\n" for i in range(100))
    chunk = "diff --git a/data.py b/data.py\n" + body
    a = assess_risk(chunk)
    assert a.start_tier == "mid"
    assert any("large change" in s for s in a.signals)


# ---- risk-adjusted threshold ----

def test_threshold_rises_with_risk_and_is_capped():
    assert escalation_threshold(0) == 0.6
    assert escalation_threshold(2) > escalation_threshold(1) > escalation_threshold(0)
    assert escalation_threshold(50) == 0.9


def test_same_confidence_escalates_on_risky_chunk_but_not_on_safe_one():
    assert should_escalate(0.7, risk_score=0) is False
    assert should_escalate(0.7, risk_score=2) is True


# ---- escalation triggers ----

def test_model_error_triggers_escalation():
    a = assess_risk("x = 1")
    assert escalation_reason("low", _result(0.0, model="low_tier_error"), a) == "model_error"


def test_silent_result_on_risky_change_triggers_escalation():
    a = assess_risk(REMOVED_GUARD_DIFF)
    assert a.score >= 2
    assert escalation_reason("mid", _result(0.95, model="mid_tier"), a) == "silent_on_risky_change"


def test_silent_result_on_safe_change_does_not_escalate():
    a = assess_risk(STYLE_ONLY_DIFF)
    assert escalation_reason("low", _result(0.95), a) is None


def test_critical_finding_from_a_free_tier_is_verified():
    a = assess_risk(STYLE_ONLY_DIFF)
    r = _result(0.95, findings=[_finding("critical")])
    assert escalation_reason("low", r, a) == "verify_critical"


def test_advanced_tier_never_escalates_on_findings():
    a = assess_risk(STYLE_ONLY_DIFF)
    r = _result(0.95, model="advanced", findings=[_finding("critical")])
    assert escalation_reason("advanced", r, a) is None


# ---- supervisor behaviour ----

def test_removed_guard_diff_reaches_a_stronger_tier_and_records_why():
    with patch("reviewlift.agents.low_tier_reviewer.LowTierReviewerAgent.review") as low, \
         patch("reviewlift.agents.mid_tier_reviewer.MidTierReviewerAgent.review") as mid, \
         patch("reviewlift.agents.advanced_reviewer.AdvancedReviewerAgent.review") as adv:
        mid.return_value = _result(0.95, model="mid_tier")  # confident but silent
        adv.return_value = _result(0.95, model="advanced", cost=0.002,
                                   findings=[_finding("critical", "zero check removed")])
        supervisor = Supervisor()
        result, cost = supervisor.review(REMOVED_GUARD_DIFF)

    low.assert_not_called()
    assert result.model_used == "advanced"
    assert len(result.findings) == 1
    summary = supervisor.tracer.summary()
    assert summary["escalation_reasons"] == {"silent_on_risky_change": 1}
    assert summary["chunks"][0]["file"] == "calc.py"
    assert any("removed safety check" in s for s in summary["chunks"][0]["signals"])


def test_escalation_passes_earlier_findings_up_for_verification():
    seen = {}

    def advanced_review(payload):
        seen["payload"] = payload
        return _result(0.95, model="advanced", cost=0.001)

    with patch("reviewlift.agents.low_tier_reviewer.LowTierReviewerAgent.review") as low, \
         patch("reviewlift.agents.mid_tier_reviewer.MidTierReviewerAgent.review") as mid, \
         patch("reviewlift.agents.advanced_reviewer.AdvancedReviewerAgent.review", side_effect=advanced_review):
        low.return_value = _result(0.2, findings=[_finding("warning", "possible off-by-one")])
        mid.return_value = _result(0.3, model="mid_tier", findings=[_finding("warning", "possible off-by-one")])
        Supervisor().review("def helper():\n    return 1")

    assert "possible off-by-one" in seen["payload"]
    assert "keep the ones that are real" in seen["payload"]


def test_top_tier_failure_falls_back_to_the_earlier_tiers_findings():
    with patch("reviewlift.agents.low_tier_reviewer.LowTierReviewerAgent.review") as low, \
         patch("reviewlift.agents.mid_tier_reviewer.MidTierReviewerAgent.review") as mid, \
         patch("reviewlift.agents.advanced_reviewer.AdvancedReviewerAgent.review") as adv:
        low.return_value = _result(0.2)
        mid.return_value = _result(0.3, model="mid_tier", findings=[_finding("warning", "real issue")])
        adv.return_value = _result(0.0, model="advanced_error")
        supervisor = Supervisor()
        result, cost = supervisor.review("def helper():\n    return 1")

    assert [f.message for f in result.findings] == ["real issue"]
    assert result.model_used == "mid_tier"
    assert any("failed" in n for n in supervisor.tracer.summary()["notes"])


def test_free_only_mode_ignores_the_new_triggers():
    with patch("reviewlift.agents.low_tier_reviewer.LowTierReviewerAgent.review") as low, \
         patch("reviewlift.agents.mid_tier_reviewer.MidTierReviewerAgent.review") as mid, \
         patch("reviewlift.agents.advanced_reviewer.AdvancedReviewerAgent.review") as adv:
        low.return_value = _result(0.9)
        mid.return_value = _result(0.9, model="mid_tier")
        supervisor = Supervisor(mode="free_only")
        _, cost = supervisor.review(REMOVED_GUARD_DIFF)
    adv.assert_not_called()
    assert cost.smart_calls == 0
    assert supervisor.tracer.summary()["escalation_reasons"] == {"free_upgrade": 1}


def test_build_verification_chunk_lists_each_finding():
    text = build_verification_chunk("DIFF", [_finding("warning", "a"), _finding("info", "b")])
    assert text.startswith("DIFF")
    assert "[warning] a" in text and "[info] b" in text
