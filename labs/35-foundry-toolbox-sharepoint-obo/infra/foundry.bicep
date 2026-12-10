// The agent side of lab 35: a Foundry resource with a project and a model deployment for the agent. The Copilot
// harness runs on a model that the project deploys itself, not on a model behind an AI Gateway connection. The
// identity that builds and calls the agent gets Foundry User on the Foundry resource.
targetScope = 'resourceGroup'

@description('Foundry resource name. It\'s also its custom subdomain, so it must be globally unique.')
@minLength(2)
@maxLength(64)
param accountName string

@description('Foundry project name.')
param projectName string = 'sharepoint-agent'

@description('Region of the Foundry resource. Pick one where the Copilot harness is available.')
param location string = resourceGroup().location

param tags object = {}

@description('Model of the agent, and the name of its deployment.')
param modelName string = 'gpt-5-mini'
param modelVersion string = '2025-08-07'

@description('Deployment capacity in thousands of tokens per minute.')
param capacity int = 50

@description('Object ID of the identity that builds and calls the agent. It gets Foundry User. Empty skips the assignment.')
param principalId string = ''

@description('Type of that identity.')
@allowed([ 'User', 'Group', 'ServicePrincipal' ])
param principalType string = 'User'

var foundryUserRoleId = '53ca6127-db72-4b80-b1b0-d745d6d5456d'

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: accountName
  location: location
  tags: tags
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    customSubDomainName: accountName
    allowProjectManagement: true
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: account
  name: projectName
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    displayName: projectName
    description: 'Lab 35: a Foundry agent that reads SharePoint as the signed-in user through Azure AI Gateway.'
  }
}

// After the project: the Foundry resource accepts one change at a time.
resource deployment 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: account
  dependsOn: [ project ]
  name: modelName
  sku: {
    name: 'GlobalStandard'
    capacity: capacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: modelName
      version: modelVersion
    }
  }
}

resource foundryUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(principalId)) {
  scope: account
  name: guid(account.id, principalId, foundryUserRoleId)
  properties: {
    principalId: principalId
    principalType: principalType
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', foundryUserRoleId)
  }
}

output accountName string = account.name
output projectName string = project.name
output projectId string = project.id
output projectEndpoint string = 'https://${accountName}.services.ai.azure.com/api/projects/${projectName}'
output modelDeploymentName string = deployment.name
