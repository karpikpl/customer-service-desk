# Standalone Foundry IQ evaluation

Tests the Search knowledge-base REST API directly. It does not import, invoke,
or deploy the service-desk agent, and it does not write ServiceNow records.

## Observed results

Live checks on December 8, 2026, using `2026-11-01-preview`:

| Check | Result |
| --- | --- |
| GPT-5.2 through the existing APIM deployment route | HTTP 200; no new model deployment |
| IQ medium-effort retrieval from Microsoft Learn MCP | HTTP 200; model-planning and MCP activities, document evidence, three references |
| Retriever-1-only knowledge base with MCP and minimal effort | HTTP 400: the knowledge source does not support minimal retrieval reasoning effort |
| Retriever-1-only knowledge base with medium effort | HTTP 400: reasoning efforts other than minimal are not supported |
| Temporary knowledge bases and MCP source | Deleted after the checks |

**Retriever 1 cannot be the only model for this live MCP design.** Although
Foundry IQ supports both MCP and remote SharePoint knowledge sources, MCP
requires low or medium reasoning, while a Retriever-1-only knowledge base
supports minimal reasoning. Retrieval instructions do not remove this
restriction. Use a supported external planner; this evaluation reused GPT-5.2.

The public MCP result proves the IQ/planner/MCP path, **not** ServiceNow or
SharePoint integration or production readiness.

| Actual source | Current prerequisite |
| --- | --- |
| ServiceNow | The application currently uses Table API, not MCP. The default native MCP URL redirected the existing integration credentials to `/session_timeout.do`. Configure native MCP authentication or approve a read-only knowledge adapter. |
| SharePoint | The current Azure CLI Graph request returned HTTP 403. Confirm the site and provide delegated access with the required consent and tenant licensing/pay-as-you-go configuration. This does not establish that the tenant lacks SharePoint. |
| Existing private Function MCP | HTTP 403 from the evaluation environment; no public-access or network settings were changed. |

## Setup

Run commands from the repository root. Azure CLI and azd must be signed into
the intended tenant/subscription. The Bicep template references reusable
modules in the local `projects/otis/ai-foundry-config-testing` checkout; preserve
that sibling layout or update the module references for your checkout.

```bash
azd env new service-desk-iq-eval --cwd evaluations/foundry-iq \
  --subscription <subscription-id> --location westus3 --no-prompt
azd env set AZURE_PRINCIPAL_ID \
  "$(az ad signed-in-user show --query id -o tsv)" \
  --cwd evaluations/foundry-iq
azd provision --cwd evaluations/foundry-iq --no-prompt
```

This provisions a separate resource group and a Basic Search service with
local/key authentication disabled, plus evaluation-user RBAC. Its HTTPS
endpoint is public but requires Entra authentication. It does not modify the
agent deployment or existing private services.

The current evaluation environment is `service-desk-iq-eval`, with resource group
`rg-service-desk-iq-eval`. The Basic service remains provisioned and incurs
charges until removed.

## Run

The check is explicitly opt-in and billable. Use the existing approved APIM
Chat Completions deployment URL, including its API version. The route must
select GPT-5.2 without requiring a `model` property in the body.

```bash
uv run python evaluations/foundry-iq/smoke.py \
  --endpoint "$(azd env get-values --cwd evaluations/foundry-iq --output json \
    | jq -r .IQ_SEARCH_ENDPOINT)" \
  --model-uri 'https://<apim>.azure-api.net/inference/openai/deployments/gpt-5.2/chat/completions?api-version=2025-04-01-preview' \
  --tenant <tenant-id>
```

The script creates uniquely named evaluation objects, calls the public Learn
MCP server using only `microsoft_docs_search`, checks source/tool attribution
and document URLs, and verifies both Retriever-1 incompatibility cases.
It deletes its own objects in reverse dependency order, including on failure.
It never enumerates or deletes other knowledge bases.

For this short-lived evaluation only, the model connection stores an Azure CLI
bearer token in write-only IQ headers. The token is not printed or written to
local configuration, and the connection is deleted afterwards. This is not a
renewable production authentication design. If cleanup is interrupted, remove
the run's temporary knowledge bases before removing its source.

## Integration findings

- The live preview retrieve action accepts `maxOutputSize`, not
  `maxOutputSizeInTokens`; the latter returned HTTP 400. The live `$metadata`
  action signature confirmed the accepted field.
- With automatic MCP output parsing, Learn document JSON was nested in
  `references[].sourceData.content`. Its citation was `contentUrl` inside that
  JSON, not a top-level `citationUrl`. A ServiceNow adapter must define and test
  its actual document contract before application integration.
- Extractive retrieval can return pruning warnings. These are output-budget
  warnings, not proof of a complete procedure or an exhaustive knowledge search.
- Remote SharePoint requires a delegated user token. Never substitute the
  integration account or drop user security restrictions on authentication
  failure. Omitting per-source parameters does not exclude an attached source.

To remove only this evaluation deployment:

```bash
azd down --cwd evaluations/foundry-iq
```

## References

- [Microsoft Retriever 1](https://learn.microsoft.com/azure/search/agentic-retrieval-how-to-use-microsoft-retriever)
- [MCP knowledge sources](https://learn.microsoft.com/azure/search/agentic-knowledge-source-how-to-mcp-server)
- [Remote SharePoint knowledge sources](https://learn.microsoft.com/azure/search/agentic-knowledge-source-how-to-sharepoint-remote)
- [Knowledge-base models and APIM connections](https://learn.microsoft.com/azure/search/agentic-retrieval-how-to-create-knowledge-base)
