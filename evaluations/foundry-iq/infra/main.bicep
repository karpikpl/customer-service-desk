targetScope = 'subscription'

param environmentName string
param location string
param principalId string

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

output AZURE_RESOURCE_GROUP string = evaluationGroup.name
output IQ_SEARCH_ENDPOINT string = search.outputs.aiSearchEndpoint
output IQ_SEARCH_RESOURCE_ID string = search.outputs.aiSearchId
