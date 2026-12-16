// Lab 03 with azd: "azd up" creates the resource group rg-<environment name>, the quick start's gateway, Foundry
// model, default alias, and runtime API key, then a custom model provider with two models behind three aliases. The
// defaults add Anthropic; set the PROVIDER_* values in the azd environment for another provider. The provider key
// comes from PROVIDER_API_KEY in the azd environment and is never an output.
targetScope = 'subscription'

@description('azd environment name. The resource group is rg-<environmentName>.')
@minLength(1)
@maxLength(60)
param environmentName string

@description('Region for every resource. Pick one where AI Gateway and the lab\'s Foundry models are available. List them with az provider show --namespace Microsoft.ApiManagement (Setup guide, Find the available regions).')
@metadata({ azd: { type: 'location' } })
param location string

@description('Name of the custom provider. azd reads it from PROVIDER_NAME.')
param providerName string = 'anthropic'

@description('Display name of the provider. azd reads it from PROVIDER_DISPLAY_NAME.')
param providerDisplayName string = 'Anthropic'

@description('Base URL of the provider\'s API. azd reads it from PROVIDER_ENDPOINT.')
param endpointUrl string = 'https://api.anthropic.com'

@description('Header that carries the key. azd reads it from PROVIDER_AUTH_HEADER.')
param authHeaderName string = 'x-api-key'

@description('Scheme before the key: empty or Bearer. azd reads it from PROVIDER_AUTH_SCHEME.')
@allowed([ '', 'Bearer' ])
param authScheme string = ''

@secure()
@description('The provider\'s API key or access token. azd reads it from PROVIDER_API_KEY.')
param apiKey string

@description('Path that the gateway appends to the endpoint. azd reads it from PROVIDER_PATH.')
param providerPath string = '/v1/messages'

@description('A fast model that your key can call. azd reads it from FAST_MODEL.')
param fastModel string = 'claude-haiku-5-5'

@description('A bigger model that your key can call. azd reads it from SMART_MODEL.')
param smartModel string = 'claude-sonnet-5-5'

@description('The backend model behind support-chat: empty for fastModel, or smartModel as the model ID or the resource name. azd reads it from SUPPORT_CHAT_MODEL.')
param supportChatModel string = ''

@description('Per-caller tokens per minute for support-chat. azd reads it from SUPPORT_CHAT_TOKENS_PER_MINUTE.')
@minValue(1)
param supportChatTokensPerMinute int = 20000

@description('Per-caller tokens per minute for batch-chat. azd reads it from BATCH_CHAT_TOKENS_PER_MINUTE.')
@minValue(1)
param batchChatTokensPerMinute int = 2000

var suffix = take(uniqueString(subscription().id, environmentName, location), 6)
var tags = { 'azd-env-name': environmentName }

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

// The quick start's template: a gateway, a Foundry model behind the default alias, and the app-first-call key.
module base '../../quickstart/infra/resources.bicep' = {
  name: 'aigw-base'
  scope: rg
  params: {
    location: location
    tags: tags
    gatewayName: 'aigw-${suffix}'
    foundryName: 'aigw${suffix}'
  }
}

module providerAliases 'provider-aliases.bicep' = {
  name: 'aigw-provider-aliases'
  scope: rg
  params: {
    gatewayName: base.outputs.gatewayName
    providerName: providerName
    providerDisplayName: providerDisplayName
    endpointUrl: endpointUrl
    authHeaderName: authHeaderName
    authScheme: authScheme
    apiKey: apiKey
    providerPath: providerPath
    fastModel: fastModel
    smartModel: smartModel
    supportChatModel: empty(supportChatModel) ? fastModel : supportChatModel
    supportChatTokensPerMinute: supportChatTokensPerMinute
    batchChatTokensPerMinute: batchChatTokensPerMinute
  }
}

output AZURE_RESOURCE_GROUP string = rg.name
output AI_GATEWAY_NAME string = base.outputs.gatewayName
output AI_GATEWAY_ID string = base.outputs.gatewayId
output AI_GATEWAY_URL string = base.outputs.gatewayUrl
output AI_GATEWAY_PROVIDER string = base.outputs.providerName
output AI_GATEWAY_BACKEND_MODEL string = base.outputs.modelName
output AI_GATEWAY_MODEL string = base.outputs.aliasName
output FOUNDRY_ACCOUNT_NAME string = base.outputs.foundryName
output PROVIDER_NAME string = providerAliases.outputs.providerName
output PROVIDER_FAST_MODEL string = providerAliases.outputs.fastModel
output PROVIDER_SMART_MODEL string = providerAliases.outputs.smartModel
output PROVIDER_CALL_URL string = providerAliases.outputs.callUrl
