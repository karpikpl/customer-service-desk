from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest
from azure.core.credentials import AccessToken
from azure.core.exceptions import ClientAuthenticationError

from tests.decision_support import (
    TOKEN_SCOPE,
    DecisionClient,
    DecisionConfig,
    DecisionError,
    Questions,
    ScoreAnswer,
    read_response,
)
from tests.integration.test_decision_api import CASES, score_case

VALUES = {
    "DESK_DECISION_ENDPOINT": "https://example.services.ai.azure.com",
    "DESK_DECISION_DEPLOYMENT": "my-decision-deployment",
    "DESK_DECISION_TENANT_ID": "00000000-0000-0000-0000-000000000001",
}
QUESTIONS: Questions = {
    "path": {"type": "choice", "criteria": {"local": "On site", "remote": "Guided checks"}},
    "outage": {"type": "noul"},
    "severity": {"type": "score", "criteria": ["Minor", "Major", "Critical"]},
}


@pytest.fixture
def payload() -> dict[str, Any]:
    return {
        "model": "microsoft-decision-1",
        "answers": {
            "path": {
                "type": "choice",
                "choice": "remote",
                "confidence": 0.8,
                "probabilities": {"local": 0.2, "remote": 0.8},
            },
            "outage": {"type": "noul", "noul": 0.01},
            "severity": {
                "type": "score",
                "score": 1.7,
                "confidence": 0.8,
                "legend": {"0": "Minor", "1": "Major", "2": "Critical"},
                "probabilities": {"0": 0.1, "1": 0.1, "2": 0.8},
            },
        },
        "usage": {"input_tokens": 123, "output_tokens": 12},
    }


def test_typed_response_preserves_fractional_score_and_model_identity(payload):
    response = read_response(payload, QUESTIONS)
    score = response.answers["severity"]
    assert isinstance(score, ScoreAnswer)
    assert score.score == 1.7
    assert response.model != VALUES["DESK_DECISION_DEPLOYMENT"]


@pytest.mark.parametrize(
    ("name", "replacement"),
    [
        ("path", {"choice": "prepare_incident_change"}),
        ("path", {"choice": "local"}),
        ("path", {"probabilities": {"remote": 1.0}}),
        ("path", {"probabilities": {"remote": 0.9, "local": 0.5}}),
        ("path", {"probabilities": {"remote": float("nan"), "local": 0.5}}),
        ("path", {"confidence": float("inf")}),
        ("outage", {"noul": 1.01}),
        ("outage", {"noul": -0.1}),
        ("outage", {"noul": True}),
        ("severity", {"score": 2.0}),
        ("severity", {"score": -1.0}),
        ("severity", {"score": float("nan")}),
        ("severity", {"legend": {"1": "Minor", "2": "Major", "3": "Critical"}}),
    ],
)
def test_invalid_answers_fail_closed(payload, name, replacement):
    payload["answers"][name].update(replacement)
    with pytest.raises(DecisionError):
        read_response(payload, QUESTIONS)


def test_missing_extra_and_wrong_typed_answers_are_rejected(payload):
    for changed in [
        {},
        {"path": payload["answers"]["path"]},
        {**payload["answers"], "extra": payload["answers"]["outage"]},
        {**payload["answers"], "path": payload["answers"]["outage"]},
    ]:
        candidate = copy.deepcopy(payload)
        candidate["answers"] = changed
        with pytest.raises(DecisionError):
            read_response(candidate, QUESTIONS)
    payload["model"] = "gpt-5.2"
    with pytest.raises(DecisionError, match="identify"):
        read_response(payload, QUESTIONS)


@pytest.mark.parametrize(
    "endpoint",
    [
        "",
        "http://example.services.ai.azure.com",
        "https://example.org",
        "https://example.services.ai.azure.com.evil.example",
        "https://example.services.ai.azure.com/api/projects/project",
        "https://example.services.ai.azure.com?key=secret",
        "https://user:secret@example.services.ai.azure.com",
        "https://example.services.ai.azure.com:8443",
    ],
)
def test_config_rejects_non_resource_origins(endpoint):
    with pytest.raises(DecisionError, match="Configure"):
        DecisionConfig.from_values({**VALUES, "DESK_DECISION_ENDPOINT": endpoint})


def test_config_never_substitutes_main_model_or_default_tenant():
    for missing in VALUES:
        with pytest.raises(DecisionError):
            DecisionConfig.from_values(
                {**VALUES, missing: "", "AZURE_AI_MODEL_DEPLOYMENT_NAME": "gpt-5.2"}
            )


class Credential:
    def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
        assert scopes == (TOKEN_SCOPE,)
        return AccessToken("synthetic-token", 2**31)


def test_client_uses_dedicated_wire_contract(payload):
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == VALUES["DESK_DECISION_ENDPOINT"] + (
            "/providers/microsoft/v1/systemone"
        )
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        body = json.loads(request.content)
        assert body == {
            "model": VALUES["DESK_DECISION_DEPLOYMENT"],
            "state": {"message": "Synthetic issue"},
            "questions": QUESTIONS,
        }
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = DecisionClient(DecisionConfig.from_values(VALUES), Credential(), http)
        response, latency_ms = client.score({"message": "Synthetic issue"}, QUESTIONS)
    assert response.model == "microsoft-decision-1"
    assert latency_ms >= 0


@pytest.mark.parametrize("failure", [302, 401, 403, 429, 500, "json", "timeout"])
def test_client_sanitizes_errors_and_does_not_retry_or_follow_redirects(failure):
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("sensitive upstream message", request=request)
        if failure == "json":
            return httpx.Response(200, text="sensitive upstream message")
        return httpx.Response(
            failure,
            text="sensitive upstream message",
            headers={"Location": "https://other.example"},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = DecisionClient(DecisionConfig.from_values(VALUES), Credential(), http)
        with pytest.raises(DecisionError) as error:
            client.score({"message": "Synthetic issue"}, QUESTIONS)
    assert len(calls) == 1
    assert "sensitive" not in str(error.value)
    assert "synthetic-token" not in str(error.value)


def test_authentication_failure_never_calls_model():
    class Unavailable(Credential):
        def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
            raise ClientAuthenticationError("sensitive authentication detail")

    def handle(request: httpx.Request) -> httpx.Response:
        pytest.fail("HTTP must not run after failed authentication")

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = DecisionClient(DecisionConfig.from_values(VALUES), Unavailable(), http)
        with pytest.raises(DecisionError, match="authentication failed"):
            client.score({}, QUESTIONS)


def test_comparison_does_not_retry_a_failed_case():
    class FailingClient:
        calls = 0

        def score(self, state, questions):
            self.calls += 1
            raise DecisionError("Decision-1 returned HTTP 401.")

    client = FailingClient()
    score = score_case.__wrapped__(client)
    for _ in range(2):
        with pytest.raises(pytest.fail.Exception, match="HTTP 401"):
            score(CASES[0])
    assert client.calls == 1
