// Isolated model endpoint for opt-in live Perturb experiments.
// Keys are disabled; callers authenticate with Microsoft Entra ID.
targetScope = 'resourceGroup'

@description('Region with GlobalStandard capacity for both deployments.')
param location string = resourceGroup().location

@description('Object ID of the user or workload identity that runs live experiments.')
param principalId string

@allowed(['User', 'ServicePrincipal', 'Group'])
param principalType string = 'User'

@description('Globally unique custom subdomain for the account.')
param accountName string = 'perturb-${uniqueString(resourceGroup().id)}'

@description('Deployments used to compare resilience across a model change. Capacity is in thousands of tokens per minute.')
param deployments array = [
  { name: 'gpt-5.4-nano', model: 'gpt-5.4-nano', version: '2026-03-17', capacity: 50 }
  { name: 'gpt-6-luna', model: 'gpt-6-luna', version: '2026-09-22', capacity: 20 }
]

@description('Public IPv4 addresses or CIDR ranges allowed to reach the endpoint. Empty leaves public access open to any Entra-authenticated caller.')
param allowedIpRanges array = []

@description('Optional Log Analytics workspace resource ID for audit and request logs.')
param logAnalyticsWorkspaceId string = ''

var openAiUser = '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
var ipRules = [for range in allowedIpRanges: { value: range }]

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: accountName
  location: location
  kind: 'AIServices'
  sku: { name: 'S0' }
  tags: { purpose: 'perturb-live-tests' }
  properties: {
    customSubDomainName: accountName
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
    networkAcls: empty(allowedIpRanges) ? null : {
      defaultAction: 'Deny'
      ipRules: ipRules
    }
  }
}

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (!empty(logAnalyticsWorkspaceId)) {
  name: 'perturb-audit'
  scope: account
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [{ categoryGroup: 'allLogs', enabled: true }]
  }
}

@batchSize(1)
resource model 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = [for d in deployments: {
  parent: account
  name: d.name
  sku: { name: 'GlobalStandard', capacity: d.capacity }
  properties: {
    model: { format: 'OpenAI', name: d.model, version: d.version }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
}]

resource access 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(account.id, principalId, openAiUser)
  scope: account
  properties: {
    principalId: principalId
    principalType: principalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', openAiUser)
  }
}

output endpoint string = account.properties.endpoint
output openAiEndpoint string = 'https://${accountName}.openai.azure.com/'
output deploymentNames array = [for d in deployments: d.name]
