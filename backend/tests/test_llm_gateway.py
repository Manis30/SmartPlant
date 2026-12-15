from types import SimpleNamespace

from sqlalchemy.exc import OperationalError

from app.llm import LLMGateway
from app.llm import gateway as gateway_module
from app.llm.redaction import project_advisory_context
from app.services.domo_client import NarrativeResult, _response_text


def test_context_projection_drops_nested_personal_data_and_free_text():
    assert project_advisory_context({
        "focus_case": {
            "case_code": "CS-1234",
            "owner_name": "Employee Full Name",
            "title": "Contains a name or arbitrary text",
            "status": "Pending Approval",
        },
        "action_plan": [{
            "action_code": "ACT-1234",
            "evidence_ids": ["EVD-1234", "unknown value"],
            "requires_approval": True,
            "email": "person@example.test",
        }],
        "output_loss_uph": float("nan"),
    }) == {
        "focus_case": {"case_code": "CS-1234", "status": "Pending Approval"},
        "action_plan": [{
            "action_code": "ACT-1234",
            "evidence_ids": ["EVD-1234"],
            "requires_approval": True,
        }],
    }


def test_gateway_withholds_operator_text_and_opens_circuit_on_provider_failure(monkeypatch):
    calls = []

    def fail(**kwargs):
        calls.append(kwargs)
        return NarrativeResult(
            text=kwargs["fallback_text"], source="deterministic_fallback",
            failure_category="domo_timeout", attempts=1, fallback_used=True,
        )

    monkeypatch.setattr(gateway_module.domo_client, "generate_advisory_text", fail)
    monkeypatch.setattr(gateway_module, "get_settings", lambda: SimpleNamespace(domo_configured=False))
    gateway = LLMGateway()
    params = {
        "plant_id": "PL-01", "case_id": None, "is_synthetic": True,
        "purpose": "test", "system_prompt": "advisory", "fallback_text": "local",
    }
    result = gateway.generate_advisory_text(evidence_context={"question": "free text"}, **params)
    assert result.failure_category == "unstructured_input_withheld"
    assert not calls

    for _ in range(3):
        gateway.generate_advisory_text(evidence_context={"open_case_count": 1}, **params)
    result = gateway.generate_advisory_text(evidence_context={"open_case_count": 1}, **params)
    assert result.failure_category == "domo_circuit_open"
    assert result.text == "local"
    assert len(calls) == 3


def test_chat_response_accepts_completed_text_and_rejects_tool_requests():
    assert _response_text({
        "stopReason": "END_TURN",
        "content": [{"type": "TEXT", "text": " Advisory summary. "}],
    }, use_chat=True) == "Advisory summary."
    assert _response_text({
        "stopReason": "TOOL_USE",
        "content": [{"type": "TOOL_USE", "name": "unexpected"}],
    }, use_chat=True) == ""


def test_budget_denial_or_database_failure_returns_deterministic_advice(monkeypatch):
    settings = SimpleNamespace(domo_configured=True, domo_max_tokens=600, domo_max_retries=2)
    monkeypatch.setattr(gateway_module, "get_settings", lambda: settings)

    def unexpected_request(**kwargs):
        raise AssertionError("Provider called without a budget reservation")

    monkeypatch.setattr(gateway_module.domo_client, "generate_advisory_text", unexpected_request)
    gateway = LLMGateway()
    kwargs = {
        "plant_id": "PL-01", "case_id": "case-id", "is_synthetic": False,
        "purpose": "test", "system_prompt": "advisory", "fallback_text": "local",
        "evidence_context": {"open_case_count": 1},
    }
    monkeypatch.setattr(gateway_module, "reserve_advisory_budget", lambda **_: False)
    assert gateway.generate_advisory_text(**kwargs).failure_category == "domo_budget_exhausted"

    def unavailable(**_):
        raise OperationalError(None, None, RuntimeError())

    monkeypatch.setattr(gateway_module, "reserve_advisory_budget", unavailable)
    result = gateway.generate_advisory_text(**kwargs)
    assert result.failure_category == "domo_budget_unavailable"
    assert result.text == "local"
