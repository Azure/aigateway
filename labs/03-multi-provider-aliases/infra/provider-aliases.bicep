// Adds a model provider to an existing AI Gateway as a custom provider, registers two of its models, and publishes
// them behind three callable aliases: support-chat and batch-chat, each with its own per-caller token limit, and
// <provider>/<smart model>. The defaults add Anthropic; the lab's provider panels list the values for OpenAI, AWS
// Bedrock, Vertex AI, the Gemini API, and Hugging Face. main.bicep calls it after the quick start's template, and you
// can also deploy it on its own to a gateway you already have. The provider key is a secure parameter: the gateway
// stores it, it never appears in the deployment history or the outputs, and clients never receive it.

@description('Name of the existing AI Gateway (Microsoft.ApiManagement/aigateways).')
param gatewayName string

@description('Name of the custom provider to create. It\'s part of the resource ID, so you can\'t change it later.')
param providerName string = 'anthropic'

@description('Display name of the provider in the portal.')
param providerDisplayName string = 'Anthropic'

@description('Base URL of the provider\'s API, without the path that the models add. For example https://api.anthropic.com or https://api.openai.com.')
param endpointUrl string = 'https://api.anthropic.com'

@description('Header that carries the key: x-api-key for Anthropic, Authorization for the others.')
param authHeaderName string = 'x-api-key'

@description('Scheme that goes before the key in the header: empty for Anthropic, Bearer for the others.')
@allowed([ '', 'Bearer' ])
param authScheme string = ''

@secure()
@description('The provider\'s API key or access token, which the gateway sends in authHeaderName.')
param apiKey string

@description('Path that the gateway appends to endpointUrl: /v1/messages for Anthropic Messages, /v1/chat/completions or /chat/completions for OpenAI Chat Completions.')
param providerPath string = '/v1/messages'

@description('A fast model that your key can call, with the provider\'s own model ID.')
param fastModel string = 'claude-haiku-5-5'

@description('A bigger model that your key can call, with the provider\'s own model ID.')
param smartModel string = 'claude-sonnet-5-5'

@description('The backend model behind the support-chat alias: fastModel or smartModel, as the model ID or the resource name.')
param supportChatModel string = fastModel

@description('Per-caller tokens per minute for the support-chat alias.')
@minValue(1)
param supportChatTokensPerMinute int = 20000

@description('Per-caller tokens per minute for the batch-chat alias.')
@minValue(1)
param batchChatTokensPerMinute int = 2000

#disable-next-line BCP081
resource gateway 'Microsoft.ApiManagement/aigateways@2026-11-01' existing = {
  name: gatewayName
}

#disable-next-line BCP081
resource workspace 'Microsoft.ApiManagement/aigateways/workspaces@2026-11-01' existing = {
  parent: gateway
  name: 'default'
}

// A custom provider takes exactly one header. Anthropic expects the raw key in x-api-key; the others expect
// "Bearer <key>" in Authorization. Reads hide the header's value, so every deployment sends the key again.
#disable-next-line BCP081
resource provider 'Microsoft.ApiManagement/aigateways/workspaces/modelProviders@2026-11-01' = {
  parent: workspace
  name: providerName
  properties: {
    modelProviderType: 'Custom'
    displayName: providerDisplayName
    description: '${providerDisplayName} models, with the key in the ${authHeaderName} header.'
    custom: {
      endpoint: {
        url: endpointUrl
      }
    }
    authentication: {
      headers: [
        {
          name: authHeaderName
          value: empty(authScheme) ? apiKey : '${authScheme} ${apiKey}'
        }
      ]
    }
  }
}

// Resource names may only contain lowercase letters, digits, and hyphens, so gpt-6.2-sol becomes gpt-6-2-sol and
// openai/gpt-oss-20b becomes openai-gpt-oss-20b. modelName keeps the provider's real model ID.
var modelIds = [ fastModel, smartModel ]
var modelNames = [for id in modelIds: replace(replace(replace(replace(toLower(id), '.', '-'), '/', '-'), ':', '-'), '_', '-')]

// Custom providers list the provider path in supportedEndpoints and leave out apiFormat. The gateway infers the
// API format from the path: Anthropic Messages for /messages, OpenAI Chat Completions for /chat/completions.
#disable-next-line BCP081
resource models 'Microsoft.ApiManagement/aigateways/workspaces/modelProviders/models@2026-11-01' = [for (id, i) in modelIds: {
  parent: provider
  name: modelNames[i]
  properties: {
    displayName: id
    supportedEndpoints: [ providerPath ]
    deployment: {
      modelName: id
    }
  }
}]

var fastModelId = models[0].id
var smartModelId = models[1].id

// The callable name goes in aliasName and can contain "/". The resource name can't, so it uses "-" instead.
var aliases = [
  {
    name: 'support-chat'
    aliasName: 'support-chat'
    modelId: contains([ smartModel, modelNames[1] ], supportChatModel) ? smartModelId : fastModelId
    tokensPerMinute: supportChatTokensPerMinute
  }
  {
    name: 'batch-chat'
    aliasName: 'batch-chat'
    modelId: fastModelId
    tokensPerMinute: batchChatTokensPerMinute
  }
  {
    name: '${providerName}-${modelNames[1]}'
    aliasName: '${providerName}/${modelNames[1]}'
    modelId: smartModelId
    tokensPerMinute: 0
  }
]

#disable-next-line BCP081
resource aliasResources 'Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01' = [for alias in aliases: {
  parent: workspace
  name: alias.name
  properties: {
    aliasName: alias.aliasName
    backendModels: [
      { resourceId: alias.modelId }
    ]
    policies: alias.tokensPerMinute > 0 ? [
      {
        type: 'tokenLimit'
        count: alias.tokensPerMinute
        period: 'minute'
        counterKey: [ 'identity' ]
      }
    ] : []
  }
}]

// Anthropic Messages models answer on the gateway's Anthropic route, and the others on its OpenAI route.
var route = endsWith(providerPath, '/messages') ? 'anthropic/v1/messages' : 'openai/v1/chat/completions'

output providerName string = provider.name
output fastModel string = models[0].name
output smartModel string = models[1].name
output aliasNames array = [for (alias, i) in aliases: aliasResources[i].properties.aliasName]
output callUrl string = 'https://${gateway.properties.frontend.defaultHostname}/default/models/${route}'
