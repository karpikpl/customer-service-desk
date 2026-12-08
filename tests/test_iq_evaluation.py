from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "evaluations/foundry-iq/smoke.py"
SPEC = importlib.util.spec_from_file_location("foundry_iq_smoke", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
SMOKE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SMOKE)


@pytest.fixture
def evidence():
    return {
        "activity": [{"id": 1, "type": "mcpServer", "knowledgeSourceName": "snow-source"}],
        "references": [
            {
                "id": "0",
                "type": "mcpServer",
                "activitySource": 1,
                "toolName": "servicenow_search_knowledge",
                "sourceData": {
                    "title": "Generated MCP wrapper title",
                    "content": json.dumps(
                        {
                            "number": "KB0010001",
                            "title": "Printer instructions",
                            "content": "Read the visible display.",
                            "url": "https://example.service-now.com/kb_view.do?sys_kb_id=123",
                        }
                    ),
                },
            }
        ],
    }


def citations(evidence):
    return SMOKE.document_citations(
        evidence,
        "snow-source",
        "servicenow_search_knowledge",
        "https://example.service-now.com",
    )


@pytest.mark.parametrize("wrapped", [True, False])
def test_iq_evidence_accepts_observed_wrapped_documents_and_canonical_fields(evidence, wrapped):
    if not wrapped:
        reference = evidence["references"][0]
        reference["sourceData"] = json.loads(reference["sourceData"]["content"])
    [citation] = citations(evidence)
    assert citation == {
        "number": "KB0010001",
        "title": "Printer instructions",
        "url": "https://example.service-now.com/kb_view.do?sys_kb_id=123",
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://example.service-now.com/kb_view.do",
        "https://example.service-now.com.untrusted.example/kb_view.do",
        "https://user:password@example.service-now.com/kb_view.do",
        "https://example.service-now.com:8443/kb_view.do",
    ],
)
def test_iq_evidence_rejects_untrusted_citations(evidence, url):
    source = evidence["references"][0]["sourceData"]
    document = json.loads(source["content"])
    document["url"] = url
    source["content"] = json.dumps(document)
    with pytest.raises(RuntimeError, match="trustworthy"):
        citations(evidence)


def test_iq_evidence_rejects_wrong_source_attribution(evidence):
    evidence["activity"][0]["knowledgeSourceName"] = "another-source"
    with pytest.raises(RuntimeError, match="attribution"):
        citations(evidence)


def test_iq_evidence_does_not_accept_a_wrapper_title_without_article_content(evidence):
    source = evidence["references"][0]["sourceData"]
    document = json.loads(source["content"])
    document["content"] = " "
    source["content"] = json.dumps(document)
    with pytest.raises(RuntimeError, match="trustworthy"):
        citations(evidence)
