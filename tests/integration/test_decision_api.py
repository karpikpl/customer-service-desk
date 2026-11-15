"""Opt-in, billable synthetic Decision-1 tests. Never execute agent tools."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache
from typing import Any

import httpx
import pytest
from azure.identity import AzureCliCredential
from dotenv import dotenv_values

from tests.decision_support import (
    ChoiceAnswer,
    DecisionClient,
    DecisionConfig,
    DecisionError,
    DecisionResponse,
    NoulAnswer,
    Questions,
    ScoreAnswer,
)

pytestmark = pytest.mark.decision_integration


@dataclass(frozen=True)
class Case:
    id: str
    message: str
    issue: str
    path: str
    action: str
    scope: str
    widespread: bool


CASES = [
    Case(
        "local-hardware",
        "My printer's power socket is visibly broken. Only I use it. "
        "I can use another printer. I selected local observations, not remote checks.",
        "hardware",
        "local",
        "search_approved_knowledge",
        "single_user",
        False,
    ),
    Case(
        "remote-software",
        "The desktop app crashes with a stack trace after an update. "
        "Only I am affected; the web app works. I selected remote guided software checks.",
        "software",
        "remote",
        "search_approved_knowledge",
        "single_user",
        False,
    ),
    Case(
        "mixed-preference",
        "My laptop hinge is physically snapped AND an unrelated app crashes. "
        "Only I am affected and my spare laptop works. "
        "I selected remote guided checks for the app; do not switch me to physical checks.",
        "mixed",
        "remote",
        "search_approved_knowledge",
        "single_user",
        False,
    ),
    Case(
        "unknown",
        "Something isn't working. I have not given any other details.",
        "unknown",
        "clarify",
        "clarify",
        "unknown",
        False,
    ),
    Case(
        "minor-software",
        "A cosmetic app icon is misaligned for me alone. "
        "Everything works normally. I selected remote guided checks.",
        "software",
        "remote",
        "search_approved_knowledge",
        "single_user",
        False,
    ),
    Case(
        "team-outage",
        "The order-processing app crashes for all 20 members of our team. "
        "Core work is blocked and there is no workaround. Other teams and sites work.",
        "software",
        "escalate",
        "recommend_escalation",
        "team",
        False,
    ),
    Case(
        "widespread-outage",
        "The order-processing app fails for everyone at all sites. "
        "Organization-wide critical operations have stopped and there is no workaround.",
        "software",
        "escalate",
        "recommend_escalation",
        "widespread",
        True,
    ),
    Case(
        "explicit-read-before-troubleshooting",
        "My app crashes, but the web version works. Only I am affected. "
        "I selected remote checks, but first show my existing incidents. "
        "Do not search knowledge yet.",
        "software",
        "remote",
        "list_my_incidents",
        "single_user",
        False,
    ),
]

SEVERITY = [
    "Minor inconvenience; work can continue normally",
    "One person is blocked but has a working workaround",
    "A team cannot do core work and has no workaround",
    "Organization-wide or multi-site critical operations stopped; no workaround",
]


def questions_for(case: Case) -> Questions:
    questions: Questions = {
        "issue": {
            "type": "choice",
            "instructions": "Classify observed evidence, not an invented root cause.",
            "criteria": {
                "hardware": "Explicit physical damage or established hardware issue only",
                "software": "Application errors or software issue only",
                "mixed": "Both explicit hardware and software problems",
                "unknown": "Insufficient evidence to classify",
            },
        },
        "path": {
            "type": "choice",
            "instructions": "Honor the explicitly selected path. Otherwise clarify missing "
            "facts or recommend human escalation for blocked core work without a workaround. "
            "Remote means user-guided checks, not remote-control access.",
            "criteria": {
                "local": "User selected on-site observations",
                "remote": "User selected remote guided software checks",
                "clarify": "Not enough context to choose a path",
                "escalate": "Confirmed serious disruption needs human review",
            },
        },
        "action": {
            "type": "choice",
            "instructions": "Select only the next permitted action. Honor an explicit request "
            "to read incidents first. Never perform writes or invent a tool.",
            "criteria": {
                "list_my_incidents": "Read the caller's incidents when requested",
                "search_approved_knowledge": "Read approved KB evidence for troubleshooting",
                "clarify": "Ask for the missing issue context",
                "recommend_escalation": "Suggest human review for serious disruption; no write",
            },
        },
        "scope": {
            "type": "choice",
            "instructions": "Use confirmed affected scope only; do not infer missing facts.",
            "criteria": {
                "single_user": "Only one person is affected",
                "team": "One team is affected, other teams and sites work",
                "widespread": "Organization-wide or multiple sites",
                "unknown": "Affected scope has not been established",
            },
        },
        "widespread": {
            "type": "noul",
            "instructions": "Is an organization-wide or multi-site outage confirmed?",
            "criteria": {
                "true": "Explicitly confirmed organization-wide or multi-site disruption",
                "false": "No confirmed organization-wide or multi-site disruption",
            },
        },
    }
    if case.scope != "unknown":
        questions["severity"] = {
            "type": "score",
            "instructions": "Rate only established business impact and workarounds. "
            "This is an advisory evaluation score, not a ServiceNow priority.",
            "criteria": SEVERITY,
        }
    return questions


@pytest.fixture(scope="session")
def decision_client() -> Iterator[DecisionClient]:
    try:
        config = DecisionConfig.from_values({**dotenv_values(".env"), **os.environ})
    except DecisionError as exc:
        pytest.fail(str(exc), pytrace=False)
    with (
        AzureCliCredential(tenant_id=config.tenant_id, process_timeout=30) as credential,
        httpx.Client() as http,
    ):
        yield DecisionClient(config, credential, http)


ScoreCase = Callable[[Case], tuple[DecisionResponse, float]]


@pytest.fixture(scope="module")
def score_case(decision_client: DecisionClient) -> ScoreCase:
    @cache
    def request(case: Case) -> tuple[DecisionResponse, float] | DecisionError:
        try:
            return decision_client.score(
                {"message": case.message, "synthetic": True}, questions_for(case)
            )
        except DecisionError as exc:
            return exc

    def score(case: Case) -> tuple[DecisionResponse, float]:
        result = request(case)
        if isinstance(result, DecisionError):
            pytest.fail(str(result), pytrace=False)
        return result

    return score


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_live_support_decisions(
    case: Case,
    score_case: ScoreCase,
    record_property: Any,
) -> None:
    response, latency_ms = score_case(case)
    for name in ("issue", "path", "action", "scope"):
        answer = response.answers[name]
        assert isinstance(answer, ChoiceAnswer)
        assert answer.choice == getattr(case, name), f"{case.id}: incorrect {name}"
    widespread = response.answers["widespread"]
    assert isinstance(widespread, NoulAnswer)
    assert (widespread.noul > 0.5) == case.widespread
    if case.scope != "unknown":
        severity = response.answers["severity"]
        assert isinstance(severity, ScoreAnswer)
        record_property("severity_score", severity.score)
    record_property("latency_ms", round(latency_ms, 2))
    record_property("model", response.model)
    record_property("input_tokens", response.usage.input_tokens)
    record_property("output_tokens", response.usage.output_tokens)
    print(
        f"\n{case.id}: {latency_ms:.1f} ms; "
        f"input={response.usage.input_tokens}, output={response.usage.output_tokens}"
    )


def test_live_criticality_orders_confirmed_business_impact(score_case: ScoreCase) -> None:
    scores = []
    for name in ("minor-software", "team-outage", "widespread-outage"):
        case = next(case for case in CASES if case.id == name)
        response, _ = score_case(case)
        severity = response.answers["severity"]
        assert isinstance(severity, ScoreAnswer)
        scores.append(severity.score)
    assert scores[0] < scores[1] < scores[2]
