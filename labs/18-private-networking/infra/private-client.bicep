// A throwaway client inside the virtual network, to test the gateway's inbound private endpoint: an Azure Container
// Instances container group in a subnet delegated to Microsoft.ContainerInstance/containerGroups. It resolves the
// gateway's host name, calls the model alias once through the gateway, prints the IP it reached and the HTTP status,
// and stops. Run it again with "az container start", and read its output with "az container logs".
// The client uses its own managed identity, authorized only on the requested alias.
// Every track of lab 18 deploys it with "az deployment group create". Container Instances bills only while it runs.

@description('Name of the container group.')
param name string = 'aci-private-client'

@description('Region of the container group. It must be the region of its virtual network.')
param location string = resourceGroup().location

@description('Resource ID of a subnet delegated to Microsoft.ContainerInstance/containerGroups.')
param subnetId string

@description('Runtime host name of the gateway, without https://.')
param gatewayHostName string

@description('Model alias to call.')
param model string

@description('Name of the gateway in this resource group.')
param gatewayName string

@description('Tags applied to the container group.')
param tags object = {}

// Resolve the host, then call the alias and print the HTTP status and the IP that answered.
var probe = '''
set -euo pipefail
echo "DNS: $(getent hosts "$AI_GATEWAY_HOST")"
az login --identity --client-id "$AZURE_CLIENT_ID" --allow-no-subscriptions --output none
for attempt in $(seq 1 15); do
  token="$(az account get-access-token --scope https://ai.gateway.azure.com/.default --query accessToken -o tsv)"
  result="$(curl -sS -o /dev/null -w '%{http_code} from %{remote_ip}' \
    "https://$AI_GATEWAY_HOST/default/models/openai/v1/chat/completions" \
    -H "Authorization: Bearer $token" -H "Content-Type: application/json" \
    -d "{\"model\":\"$AI_GATEWAY_MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with exactly one word: ok\"}],\"max_completion_tokens\":128}")"
  echo "HTTP $result"
  case "$result" in
    200\ *) exit 0 ;;
    403\ *) if [ "$attempt" -lt 15 ]; then sleep 10; continue; fi ;;
  esac
  echo "Private model probe failed." >&2
  exit 1
done
'''

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${name}-identity'
  location: location
  tags: tags
}

module caller '../../11-entra-rbac/infra/role-assignment.bicep' = {
  name: '${name}-models-user'
  params: {
    gatewayName: gatewayName
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    role: 'models'
    scope: 'alias'
    scopeName: model
  }
}

resource client 'Microsoft.ContainerInstance/containerGroups@2023-05-01' = {
  name: name
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  dependsOn: [ caller ]
  properties: {
    osType: 'Linux'
    restartPolicy: 'Never'
    subnetIds: [
      {
        id: subnetId
      }
    ]
    containers: [
      {
        name: 'probe'
        properties: {
          image: 'mcr.microsoft.com/azure-cli:latest'
          command: [ '/bin/bash', '-c', probe ]
          environmentVariables: [
            {
              name: 'AI_GATEWAY_HOST'
              value: gatewayHostName
            }
            {
              name: 'AI_GATEWAY_MODEL'
              value: model
            }
            {
              name: 'AZURE_CLIENT_ID'
              value: identity.properties.clientId
            }
          ]
          resources: {
            requests: {
              cpu: 1
              memoryInGB: 1
            }
          }
        }
      }
    ]
  }
}

output name string = client.name
