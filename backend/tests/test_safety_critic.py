from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.agentic.safety_critic import _check_live_permit, _evidence_issues
from app.services.agents import workforce_agent

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def test_loto_required_by_asset_policy_even_if_action_claims_otherwise(monkeypatch):
    monkeypatch.setattr(workforce_agent, "asset_skill_requirement", lambda *_: ("Electrical", True))
    permit = SimpleNamespace(
        source_updated_at_utc=NOW - timedelta(seconds=10), line_id="LN-A",
        loto_state="released", loto_observed_at_utc=NOW - timedelta(seconds=10),
    )
    db = SimpleNamespace(scalars=lambda _: SimpleNamespace(all=lambda: [permit]))
    case = SimpleNamespace(id="case-1", plant_id="PL-01")
    action = SimpleNamespace(asset_id="AC-01", line_id="LN-A", requires_loto=False, due_utc=NOW + timedelta(minutes=10))
    issues = []
    def add(code, *_):
        issues.append(code)

    _check_live_permit(db, case, action, NOW, add)
    assert issues == ["loto_unverified"]
    permit.loto_state = "verified_applied"
    permit.loto_observed_at_utc = NOW - timedelta(seconds=301)
    issues.clear()
    _check_live_permit(db, case, action, NOW, add)
    assert issues == ["loto_unverified"]
    permit.loto_observed_at_utc = NOW - timedelta(seconds=30)
    issues.clear()
    _check_live_permit(db, case, action, NOW, add)
    assert issues == []


def test_uncited_foreign_evidence_is_blocked(monkeypatch):
    from app.agentic import safety_critic

    monkeypatch.setattr(safety_critic, "get_threshold_map", lambda *_: {
        "recovery_rank_max_evidence_age_seconds": SimpleNamespace(value_num=60),
    })
    db = SimpleNamespace(scalars=lambda _: iter([]))
    case = SimpleNamespace(id="case-1", plant_id="PL-01", is_synthetic=False)
    issues = _evidence_issues(db, case, ["EVD-other-plant"], NOW)
    assert [(issue.code, issue.severity) for issue in issues] == [("evidence_scope_unverified", "block")]
