targetScope = 'subscription'

param environmentName string
param location string
param principalId string
param deployKnowledgeAdapter bool = false
param deployAdapterService bool = true
param adapterImage string = ''
param snowUrl string = ''
@secure()
param snowUsername string = ''
@secure()
param snowPassword string = ''
@secure()
param knowledgeApiKey string = ''

var tags = {
  'azd-env-name': environmentName
  purpose: 'Standalone Service Desk knowledge retrieval evaluation'
}

resource evaluationGroup 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

module search '../../../../../otis/ai-foundry-config-testing/options-infra/modules/ai/ai-search-standalone.bicep' = {
  name: 'iq-search'
  scope: evaluationGroup
  params: {
    aiSearchName: 'srch-${environmentName}-${uniqueString(subscription().id, environmentName)}'
    location: location
    sku: 'basic'
    knowledgeRetrieval: 'standard'
    tags: tags
  }
}

module author '../../../../../otis/ai-foundry-config-testing/options-infra/modules/iam/ai-search-role-assignments.bicep' = {
  name: 'iq-evaluation-author'
  scope: evaluationGroup
  params: {
    aiSearchName: search.outputs.aiSearchName
    principalId: principalId
    principalType: 'User'
  }
}

module reader '../../../../../otis/ai-foundry-config-testing/options-infra/modules/iam/role-assignment-search.bicep' = {
  name: 'iq-evaluation-reader'
  scope: evaluationGroup
  params: {
    aiSearchName: search.outputs.aiSearchName
    principalId: principalId
    servicePrincipalType: 'User'
    roleName: 'Search Index Data Reader'
  }
}

module identity '../../../../../otis/ai-foundry-config-testing/options-infra/modules/iam/identity.bicep' = if (deployKnowledgeAdapter) {
  name: 'iq-adapter-identity'
  scope: evaluationGroup
  params: {
    identityName: 'id-knowledge-mcp'
    location: location
    tags: tags
  }
}

module monitoring '../../../../../otis/ai-foundry-config-testing/options-infra/modules/monitor/loganalytics.bicep' = if (deployKnowledgeAdapter) {
  name: 'iq-adapter-monitoring'
  scope: evaluationGroup
  params: {
    newLogAnalyticsName: 'log-${environmentName}'
    newApplicationInsightsName: 'appi-${environmentName}'
    managedIdentityResourceId: identity!.outputs.MANAGED_IDENTITY_RESOURCE_ID
    location: location
    tags: tags
  }
}

module appsEnvironment '../../../../../otis/ai-foundry-config-testing/options-infra/modules/aca/container-app-environment.bicep' = if (deployKnowledgeAdapter) {
  name: 'iq-adapter-environment'
  scope: evaluationGroup
  params: {
    name: 'cae-${environmentName}'
    location: location
    tags: tags
    logAnalyticsWorkspaceResourceId: monitoring!.outputs.LOG_ANALYTICS_WORKSPACE_RESOURCE_ID
    appInsightsConnectionString: monitoring!.outputs.APPLICATION_INSIGHTS_CONNECTION_STRING
    publicNetworkAccess: 'Enabled'
  }
}

module adapterRegistry '../../../../../otis/call-center-voice-agent-accelerator/infra/modules/containerregistry.bicep' = if (deployKnowledgeAdapter) {
  name: 'iq-adapter-registry'
  scope: evaluationGroup
  params: {
    environmentName: environmentName
    uniqueSuffix: uniqueString(subscription().id, environmentName)
    identityName: identity!.outputs.MANAGED_IDENTITY_NAME
    location: location
    tags: tags
    adminUserEnabled: false
    anonymousPullEnabled: false
    sku: { name: 'Basic' }
  }
}

module adapter '../../../../../otis/ai-foundry-config-testing/options-infra/modules/aca/container-app.bicep' = if (deployKnowledgeAdapter && deployAdapterService) {
  name: 'iq-adapter'
  scope: evaluationGroup
  params: {
    name: 'knowledge-mcp'
    existingImage: empty(adapterImage) ? fail('Publish the adapter image with azd before provisioning.') : adapterImage
    location: location
    tags: tags
    containerAppsEnvironmentResourceId: appsEnvironment!.outputs.CONTAINER_APPS_ENVIRONMENT_ID
    workloadProfileName: appsEnvironment!.outputs.CONTAINER_APPS_WORKLOAD_PROFILE_CONSUMPTION
    userAssignedManagedIdentityResourceId: identity!.outputs.MANAGED_IDENTITY_RESOURCE_ID
    userAssignedManagedIdentityClientId: identity!.outputs.MANAGED_IDENTITY_CLIENT_ID
    applicationInsightsConnectionString: monitoring!.outputs.APPLICATION_INSIGHTS_CONNECTION_STRING
    containerRegistryLoginServer: adapterRegistry!.outputs.loginServer
    ingressExternal: true
    ingressTargetPort: 8080
    cpu: '0.25'
    memory: '0.5Gi'
    scaleMinReplicas: 0
    scaleMaxReplicas: 1
    probes: [
      {
        type: 'Readiness'
        httpGet: { path: '/healthz', port: 8080 }
        periodSeconds: 10
      }
    ]
    definition: {
      settings: [
        {
          name: 'KNOWLEDGE_MCP_SNOW_URL'
          value: empty(snowUrl) ? fail('Set IQ_SNOW_URL before deploying the adapter.') : snowUrl
        }
        {
          name: 'KNOWLEDGE_MCP_USERNAME'
          secret: true
          secretValue: empty(snowUsername) ? fail('Set IQ_SNOW_USERNAME before deploying the adapter.') : snowUsername
        }
        {
          name: 'KNOWLEDGE_MCP_PASSWORD'
          secret: true
          secretValue: empty(snowPassword) ? fail('Set IQ_SNOW_PASSWORD before deploying the adapter.') : snowPassword
        }
        {
          name: 'KNOWLEDGE_MCP_API_KEY'
          secret: true
          secretValue: length(knowledgeApiKey) < 32 ? fail('Set a strong IQ_MCP_API_KEY before deploying the adapter.') : knowledgeApiKey
        }
        {
          name: 'KNOWLEDGE_MCP_ALLOWED_HOSTS'
          value: string(['knowledge-mcp.${appsEnvironment!.outputs.CONTAINER_APPS_ENVIRONMENT_DEFAULT_DOMAIN}'])
        }
      ]
    }
  }
}

output AZURE_RESOURCE_GROUP string = evaluationGroup.name
output IQ_SEARCH_ENDPOINT string = search.outputs.aiSearchEndpoint
output IQ_SEARCH_RESOURCE_ID string = search.outputs.aiSearchId
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = deployKnowledgeAdapter ? adapterRegistry!.outputs.loginServer : ''
output AZURE_CONTAINER_REGISTRY_NAME string = deployKnowledgeAdapter ? adapterRegistry!.outputs.name : ''
output KNOWLEDGE_MCP_ENDPOINT string = deployKnowledgeAdapter && deployAdapterService ? '${adapter!.outputs.CONTAINER_APP_FQDN}/mcp' : ''
