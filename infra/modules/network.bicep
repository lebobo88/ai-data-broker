// =============================================================================
// Network module — VNet, subnets, NSGs, Private DNS Zones
// ADR-001: "VNet + Private Link — zero public data-plane endpoints"
// ADR-003: "No secrets in env vars" enforced by Private Link to Key Vault
//
// Subnets:
//   apim-snet          — Azure API Management (sole public-facing)
//   container-apps-snet — Container Apps environment (infrastructure)
//   private-ep-snet    — Private endpoints for KV, Redis, Service Bus, Event Grid
//   pg-snet            — PostgreSQL Flexible Server (VNet integration / delegation)
// =============================================================================

param location string
param vnetName string
param vnetAddressPrefix string
param tags object

// ---------------------------------------------------------------------------
// NSGs
// ---------------------------------------------------------------------------

resource apimNsg 'Microsoft.Network/networkSecurityGroups@2023-09-01' = {
  name: '${vnetName}-apim-nsg'
  location: location
  tags: tags
  properties: {
    securityRules: [
      // Required by APIM management plane
      {
        name: 'AllowAPIMManagement'
        properties: {
          priority: 100
          protocol: 'Tcp'
          access: 'Allow'
          direction: 'Inbound'
          sourceAddressPrefix: 'ApiManagement'
          sourcePortRange: '*'
          destinationAddressPrefix: 'VirtualNetwork'
          destinationPortRange: '3443'
        }
      }
      // Allow HTTPS from Internet to APIM gateway (public ingress)
      {
        name: 'AllowHTTPS'
        properties: {
          priority: 200
          protocol: 'Tcp'
          access: 'Allow'
          direction: 'Inbound'
          sourceAddressPrefix: 'Internet'
          sourcePortRange: '*'
          destinationAddressPrefix: 'VirtualNetwork'
          destinationPortRange: '443'
        }
      }
    ]
  }
}

resource defaultNsg 'Microsoft.Network/networkSecurityGroups@2023-09-01' = {
  name: '${vnetName}-default-nsg'
  location: location
  tags: tags
  properties: {
    securityRules: [
      // Deny all inbound from Internet — private-only subnets
      {
        name: 'DenyInternetInbound'
        properties: {
          priority: 4000
          protocol: '*'
          access: 'Deny'
          direction: 'Inbound'
          sourceAddressPrefix: 'Internet'
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '*'
        }
      }
    ]
  }
}

// ---------------------------------------------------------------------------
// Virtual Network + Subnets
// ---------------------------------------------------------------------------

// Subnet CIDRs carved from the vnetAddressPrefix (10.100.0.0/16 default)
var subnets = {
  apim:          '10.100.0.0/24'
  containerApps: '10.100.1.0/23'   // /23 required for Container Apps infra
  privateEp:     '10.100.4.0/24'
  postgres:      '10.100.5.0/24'
}

resource vnet 'Microsoft.Network/virtualNetworks@2023-09-01' = {
  name: vnetName
  location: location
  tags: tags
  properties: {
    addressSpace: {
      addressPrefixes: [vnetAddressPrefix]
    }
    subnets: [
      {
        name: 'apim-snet'
        properties: {
          addressPrefix: subnets.apim
          networkSecurityGroup: { id: apimNsg.id }
        }
      }
      {
        name: 'container-apps-snet'
        properties: {
          addressPrefix: subnets.containerApps
          networkSecurityGroup: { id: defaultNsg.id }
          // Container Apps requires infrastructure delegation
          delegations: [
            {
              name: 'Microsoft.App/environments'
              properties: { serviceName: 'Microsoft.App/environments' }
            }
          ]
        }
      }
      {
        name: 'private-ep-snet'
        properties: {
          addressPrefix: subnets.privateEp
          networkSecurityGroup: { id: defaultNsg.id }
          privateEndpointNetworkPolicies: 'Disabled'
        }
      }
      {
        name: 'postgres-snet'
        properties: {
          addressPrefix: subnets.postgres
          networkSecurityGroup: { id: defaultNsg.id }
          // PostgreSQL Flexible Server VNet integration delegation
          delegations: [
            {
              name: 'Microsoft.DBforPostgreSQL/flexibleServers'
              properties: { serviceName: 'Microsoft.DBforPostgreSQL/flexibleServers' }
            }
          ]
        }
      }
    ]
  }
}

// ---------------------------------------------------------------------------
// Private DNS Zones (required for Private Link name resolution)
// ---------------------------------------------------------------------------

var privateDnsZones = [
  'privatelink.vaultcore.azure.net'            // Key Vault
  'privatelink.redis.cache.windows.net'         // Redis
  'privatelink.servicebus.windows.net'          // Service Bus
  'privatelink.eventgrid.azure.net'             // Event Grid
  'privatelink.postgres.database.azure.com'     // PostgreSQL (VNet-integrated, no PE needed)
]

resource dnsZones 'Microsoft.Network/privateDnsZones@2020-06-01' = [for zone in privateDnsZones: {
  name: zone
  location: 'global'
  tags: tags
}]

resource dnsVnetLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2020-06-01' = [for (zone, i) in privateDnsZones: {
  name: '${dnsZones[i].name}/${vnetName}-link'
  location: 'global'
  properties: {
    virtualNetwork: { id: vnet.id }
    registrationEnabled: false
  }
}]

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output vnetId string = vnet.id
output apimSubnetId string = '${vnet.id}/subnets/apim-snet'
output containerAppsSubnetId string = '${vnet.id}/subnets/container-apps-snet'
output privateEndpointSubnetId string = '${vnet.id}/subnets/private-ep-snet'
output pgSubnetId string = '${vnet.id}/subnets/postgres-snet'

output kvPrivateDnsZoneId string = resourceId('Microsoft.Network/privateDnsZones', 'privatelink.vaultcore.azure.net')
output redisPrivateDnsZoneId string = resourceId('Microsoft.Network/privateDnsZones', 'privatelink.redis.cache.windows.net')
output sbPrivateDnsZoneId string = resourceId('Microsoft.Network/privateDnsZones', 'privatelink.servicebus.windows.net')
output pgPrivateDnsZoneId string = resourceId('Microsoft.Network/privateDnsZones', 'privatelink.postgres.database.azure.com')
