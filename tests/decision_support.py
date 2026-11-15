"""Isolated Decision-1 API spike; deliberately not wired into the agent."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from time import perf_counter
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from azure.core.credentials import TokenCredential
from azure.core.exceptions import AzureError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

TOKEN_SCOPE = "https://cognitiveservices.azure.com/.default"
Questions = dict[str, dict[str, Any]]
Probability = Annotated[float, Field(ge=0, le=1)]


class DecisionError(RuntimeError):
    pass


@dataclass(frozen=True)
class DecisionConfig:
    endpoint: str
    deployment: str
    tenant_id: str

    @classmethod
    def from_values(cls, values: Mapping[str, str | None]) -> DecisionConfig:
        endpoint = (values.get("DESK_DECISION_ENDPOINT") or "").rstrip("/")
        deployment = values.get("DESK_DECISION_DEPLOYMENT") or ""
        tenant = values.get("DESK_DECISION_TENANT_ID") or ""
        try:
            url = urlsplit(endpoint)
            valid = (
                url.scheme == "https"
                and url.hostname is not None
                and url.hostname.endswith(".services.ai.azure.com")
                and url.port in (None, 443)
                and not (url.username or url.password or url.path or url.query or url.fragment)
                and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", deployment))
            )
            tenant = str(UUID(tenant))
        except ValueError:
            valid = False
        if not valid:
            raise DecisionError(
                "Configure DESK_DECISION_ENDPOINT (Foundry resource HTTPS origin), "
                "DESK_DECISION_DEPLOYMENT, and DESK_DECISION_TENANT_ID."
            )
        return cls(endpoint, deployment, tenant)


class WireModel(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class ChoiceAnswer(WireModel):
    type: Literal["choice"]
    choice: str
    confidence: Probability
    probabilities: dict[str, Probability]


class NoulAnswer(WireModel):
    type: Literal["noul"]
    noul: Probability


class ScoreAnswer(WireModel):
    type: Literal["score"]
    score: float
    confidence: Probability
    legend: dict[str, str]
    probabilities: dict[str, Probability]


class Usage(WireModel):
    input_tokens: Annotated[int, Field(ge=0)]
    output_tokens: Annotated[int, Field(ge=0)]


class DecisionResponse(WireModel):
    model: str
    answers: dict[
        str, Annotated[ChoiceAnswer | NoulAnswer | ScoreAnswer, Field(discriminator="type")]
    ]
    usage: Usage


def read_response(payload: Any, questions: Questions) -> DecisionResponse:
    try:
        response = DecisionResponse.model_validate(payload)
    except ValidationError:
        raise DecisionError("Decision-1 returned invalid typed answers.") from None
    if not response.model.casefold().startswith("microsoft-decision-1"):
        raise DecisionError("The response does not identify Microsoft-Decision-1.")
    if response.answers.keys() != questions.keys():
        raise DecisionError("Decision-1 did not answer exactly the requested questions.")
    for name, question in questions.items():
        answer = response.answers[name]
        if answer.type != question["type"]:
            raise DecisionError("Decision-1 returned the wrong answer type.")
        if isinstance(answer, NoulAnswer):
            continue
        if isinstance(answer, ChoiceAnswer):
            labels = set(question["criteria"])
        else:
            legend = {str(i): text for i, text in enumerate(question["criteria"])}
            labels = set(legend)
            if answer.legend != legend:
                raise DecisionError("Decision-1 changed the requested score scale.")
        if set(answer.probabilities) != labels or not math.isclose(
            sum(answer.probabilities.values()), 1, abs_tol=0.001
        ):
            raise DecisionError("Decision-1 returned an incomplete probability distribution.")
        if isinstance(answer, ChoiceAnswer):
            if answer.choice not in labels or (
                answer.probabilities[answer.choice] + 0.001 < max(answer.probabilities.values())
            ):
                raise DecisionError("Decision-1 selected an unsupported or non-leading choice.")
        else:
            expected = sum(int(key) * value for key, value in answer.probabilities.items())
            if not 0 <= answer.score <= len(labels) - 1 or not math.isclose(
                answer.score, expected, abs_tol=0.001
            ):
                raise DecisionError("Decision-1 score is not the expected zero-based mean.")
    return response


class DecisionClient:
    def __init__(
        self, config: DecisionConfig, credential: TokenCredential, http: httpx.Client
    ) -> None:
        self.config = config
        self.credential = credential
        self.http = http

    def score(self, state: dict[str, Any], questions: Questions) -> tuple[DecisionResponse, float]:
        try:
            token = self.credential.get_token(TOKEN_SCOPE)
        except AzureError:
            raise DecisionError("Decision-1 authentication failed; check the CLI tenant.") from None
        start = perf_counter()
        try:
            raw = self.http.post(
                self.config.endpoint + "/providers/microsoft/v1/systemone",
                headers={"Authorization": f"Bearer {token.token}"},
                json={
                    "model": self.config.deployment,
                    "state": state,
                    "questions": questions,
                },
                timeout=httpx.Timeout(60, connect=10),
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise DecisionError(f"Decision-1 request failed ({type(exc).__name__}).") from None
        latency_ms = (perf_counter() - start) * 1000
        if raw.status_code != 200:
            raise DecisionError(f"Decision-1 returned HTTP {raw.status_code}.")
        try:
            payload = raw.json()
        except ValueError:
            raise DecisionError("Decision-1 returned invalid JSON.") from None
        return read_response(payload, questions), latency_ms
