# Standalone Foundry IQ evaluation

Tests the Search knowledge-base REST API directly. It does not import, invoke,
or deploy the service-desk agent, and it does not write ServiceNow records.

## Observed results

Live checks on December 8, 2026, using `2026-11-01-preview`:

| Check | Result |
| --- | --- |
| GPT-5.2 through the existing APIM deployment route | HTTP 200; no new model deployment |
| IQ medium-effort retrieval from Microsoft Learn MCP | HTTP 200; model-planning and MCP activities, document evidence, three references |
| IQ medium-effort retrieval from the authenticated ServiceNow adapter | HTTP 200; original URLs and numbers for KB0010001 and KB0010002, matching an independent Table API read |
| Live ServiceNow adapter authentication and repeated calls | Health HTTP 200; unauthenticated MCP HTTP 401; only the knowledge-search tool advertised; repeated reads succeeded |
| Retriever-1-only knowledge base with MCP and minimal effort | HTTP 400: the knowledge source does not support minimal retrieval reasoning effort |
| Retriever-1-only knowledge base with medium effort | HTTP 400: reasoning efforts other than minimal are not supported |
| Temporary knowledge bases and MCP source | Deleted after the checks |

**Retriever 1 cannot be the only model for this live MCP design.** Although
Foundry IQ supports both MCP and remote SharePoint knowledge sources, MCP
requires low or medium reasoning, while a Retriever-1-only knowledge base
supports minimal reasoning. Retrieval instructions do not remove this
restriction. Use a supported external planner; this evaluation reused GPT-5.2.

The checks prove the IQ/planner/MCP path for both public documentation and the
configured ServiceNow knowledge integration. They do **not** prove SharePoint
integration, delegated ServiceNow article ACLs, agent integration, or production
readiness.

| Actual source | Current prerequisite |
| --- | --- |
| ServiceNow | Native MCP redirected the existing credentials to `/session_timeout.do`. The approved read-only adapter now works through IQ; it preserves published/active filters and the integration account's visibility, not employee-specific ACLs. |
| SharePoint | A tenant-owned public client now authenticates the test user: Graph identity verification, the root site, and the Copilot Retrieval API returned HTTP 200. The initial IT-support query returned zero hits. Relevant document evidence and retrieval through IQ remain unverified; Search must be in the SharePoint tenant. |
| Existing private Function MCP | HTTP 403 from the evaluation environment; no public-access or network settings were changed. |

## Setup

Run commands from the repository root. Azure CLI and azd must be signed into
the intended tenant/subscription. The Bicep template references reusable
modules in the local `projects/otis/ai-foundry-config-testing` checkout; preserve
that sibling layout or update the module references for your checkout.
The optional adapter also references the local
`projects/otis/call-center-voice-agent-accelerator` registry module.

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
`rg-service-desk-iq-eval`. It now also contains the optional Consumption Container
App, its managed identity, a Basic container registry, and monitoring resources.
Search and the registry remain provisioned and incur charges until removed.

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

By default, the script creates uniquely named evaluation objects and calls the
public Learn MCP server using only `microsoft_docs_search`. It checks source/tool
attribution and document URLs and verifies both Retriever-1 incompatibility cases.
It deletes its own objects in reverse dependency order, including on failure.
It never enumerates or deletes other knowledge bases.

For this short-lived evaluation only, the model connection stores an Azure CLI
bearer token in write-only IQ headers. The token is not printed or written to
local configuration, and the connection is deleted afterwards. This is not a
renewable production authentication design. If cleanup is interrupted, remove
the run's temporary knowledge bases before removing its source.

## Delegated SharePoint authentication

Use a single-tenant app registration owned by the SharePoint tenant. Enable
**Allow public client flows**, request delegated Graph `User.Read`,
`Files.Read.All`, and `Sites.Read.All`, and do not create a client secret.
Both Files and Sites permissions are required by the Copilot Retrieval API.
Do not request these scopes through Azure CLI's first-party client: that
returned AADSTS65002, which tenant-admin consent cannot fix.

Run the standalone Graph check with the tenant-owned client ID:

```bash
uv run python -m service_desk.sharepoint_eval \
  --tenant-id <sharepoint-tenant-id> \
  --client-id <tenant-owned-public-client-id> \
  --expected-user <test-user-upn> \
  --question 'How do employees request help with workplace IT problems?'
```

Sign in as the expected user. The check rejects a different identity before
requesting SharePoint data. It keeps tokens in memory, does not follow redirects,
and reports status codes and citation URLs without printing document contents
or tokens. Exit code zero means the Retrieval API accepted the request; an
empty result does not prove that a relevant procedure is accessible.

If user consent is blocked, an Entra admin can approve the app for just the
test user. Use a normal Azure CLI management sign-in in an isolated
`AZURE_CONFIG_DIR`, without requesting Files/Sites scopes. Ensure the app's
enterprise-application service principal exists before granting consent
(`az ad sp create --id "$CLIENT_ID"` creates one if absent).

```bash
CLIENT_SP_ID="$(az ad sp show --id "$CLIENT_ID" --query id -o tsv)"
GRAPH_SP_ID="$(az ad sp show \
  --id 00000003-0000-0000-c000-000000000000 --query id -o tsv)"
TEST_USER_ID="$(az ad user show --id "$TEST_USER_UPN" --query id -o tsv)"
az ad app permission grant --id "$CLIENT_SP_ID" --api "$GRAPH_SP_ID" \
  --consent-type Principal --principal-id "$TEST_USER_ID" \
  --scope 'User.Read Files.Read.All Sites.Read.All openid profile offline_access'
az ad app permission list-grants --id "$CLIENT_ID" \
  --query '[].{consentType:consentType,principalId:principalId,scope:scope}'
```

The extra OIDC scopes are standard sign-in scopes requested by MSAL. Verify
`consentType` is `Principal` and `principalId` is the intended test user.
Do not use the command's default `AllPrincipals` or grant tenant-wide consent
for this test. Close the isolated admin session after verification, then sign
in through the test app as the expected user.

The live check returned HTTP 200 for `/me`, `/sites/root`, and
`/copilot/retrieval`, with zero hits for the initial question. The existing IQ
evaluation deployment remains in its original tenant. These results establish
delegated API access, not SharePoint evidence retrieval through IQ or agent
acceptance. No agent was invoked.

## Optional ServiceNow MCP adapter

The adapter exposes only `servicenow_search_knowledge`, with bounded keyword
input and at most three articles per call. There are no incident, device-control,
or write tools. A strong API key is required before MCP requests are processed;
health is the only unauthenticated route. Host and Origin validation remain
enabled. Credentials are Container Apps secrets, not image build arguments.

For a new deployment, provision the supporting resources before publishing the
image. The registry disables admin and anonymous access; the app identity has
`AcrPull`. No existing service firewall needs to be opened.

```bash
azd env set IQ_DEPLOY_KNOWLEDGE_ADAPTER true --cwd evaluations/foundry-iq
azd env set IQ_DEPLOY_ADAPTER_SERVICE false --cwd evaluations/foundry-iq
azd provision --cwd evaluations/foundry-iq --no-prompt
azd publish knowledge-mcp --cwd evaluations/foundry-iq --no-prompt
```

Provide secrets only in the provisioning process environment. Do not put secret
values in command arguments, Bicep files, committed configuration, or shell history.

```bash
mkdir -p local-secrets
(umask 077; set -C; openssl rand -base64 48 > local-secrets/iq-mcp.key)
export IQ_MCP_API_KEY="$(cat local-secrets/iq-mcp.key)"
read -r -p 'ServiceNow integration username: ' IQ_SNOW_USERNAME
read -r -s -p 'ServiceNow integration password: ' IQ_SNOW_PASSWORD
printf '\n'
export IQ_SNOW_USERNAME IQ_SNOW_PASSWORD
export IQ_SNOW_URL='https://<instance>.service-now.com'
azd env set IQ_DEPLOY_ADAPTER_SERVICE true --cwd evaluations/foundry-iq
azd provision --cwd evaluations/foundry-iq --no-prompt
unset IQ_SNOW_USERNAME IQ_SNOW_PASSWORD IQ_MCP_API_KEY
```

Repeat the secret-environment setup before reprovisioning the enabled app.
Missing values fail template evaluation rather than replacing working secrets
with empty values. Keep the key file private and retain it for evaluation calls.
The adapter scales to zero when idle.

To test IQ against it, append the following options to the earlier smoke command:

```bash
--mcp-url "$(azd env get-values --cwd evaluations/foundry-iq --output json \
  | jq -r .KNOWLEDGE_MCP_ENDPOINT)" \
--mcp-key-file local-secrets/iq-mcp.key \
--snow-origin 'https://<instance>.service-now.com' \
--expected-article KB0010001
```

Use an article independently confirmed in your instance. `--question` can replace
the default printer scenario. The JSON report includes source article text;
keep real-source reports local and out of Git. The source's API key is stored
in write-only IQ headers only while the evaluation objects exist.

`mcp_evaluation.xml` contains ten independently answerable, read-only consumer
evaluation questions grounded in the two verified demo articles. These are a
future consumer benchmark, not a claim that agent-based acceptance was run.

## Integration findings

- The live preview retrieve action accepts `maxOutputSize`, not
  `maxOutputSizeInTokens`; the latter returned HTTP 400. The live `$metadata`
  action signature confirmed the accepted field.
- Both Learn's automatic parsing and the adapter's JSON parsing returned document
  JSON nested in `references[].sourceData.content`, without a top-level citation
  URL. Learn uses nested `contentUrl`; the adapter uses nested `url`, `number`,
  `title`, and `content`. Source attribution comes from `activitySource` and the
  configured source/tool. Application parsers must handle this observed shape
  before integration.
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
- [Copilot Retrieval API](https://learn.microsoft.com/microsoft-365/copilot/extensibility/api/ai-services/retrieval/copilotroot-retrieval)
- [Consent on behalf of one user](https://learn.microsoft.com/entra/identity/enterprise-apps/grant-consent-single-user)
