// =============================================================================
// Enterprise Data Broker — Main Bicep Orchestration
// ADR-001 topology: APIM · Container Apps · PostgreSQL · Redis ·
//                   Service Bus · Event Grid · Key Vault · Log Analytics · VNet
//
// DESIGN ARTIFACT — not yet wired to production parameters.
// Requires param file: main.parameters.example.json
// Deploy: az deployment sub create --location <loc> --template-file main.bicep \
//           --parameters @main.parameters.example.json
// =============================================================================

targetScope = 'subscription'

// ---------------------------------------------------------------------------
// Parameters
// ---------------------------------------------------------------------------

@description('Azure region for all resources')
param location string = 'westeurope'

@description('Short environment tag: dev | staging | prod')
@allowed(['dev', 'staging', 'prod'])
param environment string = 'dev'

@description('Resource-name prefix, e.g. "broker"')
param prefix string = 'broker'

@description('Azure AD tenant ID for Managed Identity and Key Vault RBAC')
param tenantId string

@description('Log Analytics workspace retention in days (7–730)')
param logRetentionDays int = 90

@description('PostgreSQL admin login name')
param pgAdminLogin string = 'brokeradmin'

@description('PostgreSQL admin login password — stored in Key Vault after deploy')
@secure()
param pgAdminPassword string

@description('APIM publisher email')
param apimPublisherEmail string

@description('APIM publisher org name')
param apimPublisherName string = 'Enterprise Data Broker'

@description('Address space for the broker VNet, e.g. 10.0.0.0/16')
param vnetAddressPrefix string = '10.100.0.0/16'

// ---------------------------------------------------------------------------
// Resource Group
// ---------------------------------------------------------------------------

resource rg 'Microsoft.Resources/resourceGroups@2023-07-01' = {
  name: '${prefix}-${environment}-rg'
  location: location
  tags: {
    application: 'enterprise-data-broker'
    environment: environment
    managedBy: 'bicep'
  }
}

// ---------------------------------------------------------------------------
// Shared name variables (passed into modules for consistency)
// ---------------------------------------------------------------------------

var names = {
  vnet:             '${prefix}-${environment}-vnet'
  logAnalytics:     '${prefix}-${environment}-law'
  appInsights:      '${prefix}-${environment}-appi'
  keyVault:         '${prefix}-${environment}-kv'
  redis:            '${prefix}-${environment}-redis'
  postgres:         '${prefix}-${environment}-pg'
  serviceBus:       '${prefix}-${environment}-sb'
  eventGridTopic:   '${prefix}-${environment}-egt'
  containerEnv:     '${prefix}-${environment}-cae'
  apim:             '${prefix}-${environment}-apim'
  uami:             '${prefix}-${environment}-uami'  // User-assigned managed identity
}

// ---------------------------------------------------------------------------
// Network (VNet + subnets + private DNS zones + NSGs)
// ---------------------------------------------------------------------------

module network 'modules/network.bicep' = {
  name: 'network'
  scope: rg
  params: {
    location: location
    vnetName: names.vnet
    vnetAddressPrefix: vnetAddressPrefix
    tags: rg.tags
  }
}

// ---------------------------------------------------------------------------
// Log Analytics + Application Insights
// ---------------------------------------------------------------------------

module loganalytics 'modules/loganalytics.bicep' = {
  name: 'loganalytics'
  scope: rg
  params: {
    location: location
    workspaceName: names.logAnalytics
    appInsightsName: names.appInsights
    retentionDays: logRetentionDays
    tags: rg.tags
  }
}

// ---------------------------------------------------------------------------
// Key Vault (Premium SKU, HSM-backed, private endpoint)
// ---------------------------------------------------------------------------

module keyvault 'modules/keyvault.bicep' = {
  name: 'keyvault'
  scope: rg
  params: {
    location: location
    keyVaultName: names.keyVault
    tenantId: tenantId
    vnetId: network.outputs.vnetId
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    privateDnsZoneId: network.outputs.kvPrivateDnsZoneId
    logAnalyticsWorkspaceId: loganalytics.outputs.workspaceId
    tags: rg.tags
  }
}

// ---------------------------------------------------------------------------
// Redis Cache (TLS, private endpoint)
// ---------------------------------------------------------------------------

module redis 'modules/redis.bicep' = {
  name: 'redis'
  scope: rg
  params: {
    location: location
    redisName: names.redis
    vnetId: network.outputs.vnetId
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    privateDnsZoneId: network.outputs.redisPrivateDnsZoneId
    logAnalyticsWorkspaceId: loganalytics.outputs.workspaceId
    tags: rg.tags
  }
}

// ---------------------------------------------------------------------------
// PostgreSQL Flexible Server (private endpoint, no public access)
// ---------------------------------------------------------------------------

module postgres 'modules/postgres.bicep' = {
  name: 'postgres'
  scope: rg
  params: {
    location: location
    serverName: names.postgres
    adminLogin: pgAdminLogin
    adminPassword: pgAdminPassword
    delegatedSubnetId: network.outputs.pgSubnetId
    privateDnsZoneId: network.outputs.pgPrivateDnsZoneId
    logAnalyticsWorkspaceId: loganalytics.outputs.workspaceId
    tags: rg.tags
  }
}

// ---------------------------------------------------------------------------
// Service Bus Premium (private endpoint, entity-scoped topics)
// ---------------------------------------------------------------------------

module servicebus 'modules/servicebus.bicep' = {
  name: 'servicebus'
  scope: rg
  params: {
    location: location
    namespaceName: names.serviceBus
    vnetId: network.outputs.vnetId
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    privateDnsZoneId: network.outputs.sbPrivateDnsZoneId
    logAnalyticsWorkspaceId: loganalytics.outputs.workspaceId
    tags: rg.tags
  }
}

// ---------------------------------------------------------------------------
// Event Grid (ChangeEvent fan-out from Service Bus)
// ---------------------------------------------------------------------------

module eventgrid 'modules/eventgrid.bicep' = {
  name: 'eventgrid'
  scope: rg
  params: {
    location: location
    topicName: names.eventGridTopic
    serviceBusNamespaceId: servicebus.outputs.namespaceId
    logAnalyticsWorkspaceId: loganalytics.outputs.workspaceId
    tags: rg.tags
  }
  dependsOn: [servicebus]
}

// ---------------------------------------------------------------------------
// Container Apps Environment + API and Worker apps
// ---------------------------------------------------------------------------

module containerApps 'modules/container-apps.bicep' = {
  name: 'container-apps'
  scope: rg
  params: {
    location: location
    environmentName: names.containerEnv
    uamiName: names.uami
    infrastructureSubnetId: network.outputs.containerAppsSubnetId
    logAnalyticsWorkspaceId: loganalytics.outputs.workspaceId
    appInsightsConnectionString: loganalytics.outputs.appInsightsConnectionString
    keyVaultUri: keyvault.outputs.vaultUri
    redisCacheHostname: redis.outputs.hostname
    pgServerFqdn: postgres.outputs.serverFqdn
    serviceBusNamespace: servicebus.outputs.namespaceFqdn
    tags: rg.tags
  }
  dependsOn: [network, keyvault, redis, postgres, servicebus, loganalytics]
}

// ---------------------------------------------------------------------------
// API Management (sole public ingress; VNet integration; managed identity)
// ---------------------------------------------------------------------------

module apim 'modules/apim.bicep' = {
  name: 'apim'
  scope: rg
  params: {
    location: location
    apimName: names.apim
    publisherEmail: apimPublisherEmail
    publisherName: apimPublisherName
    virtualNetworkId: network.outputs.vnetId
    apimSubnetId: network.outputs.apimSubnetId
    containerAppIngressFqdn: containerApps.outputs.apiFqdn
    logAnalyticsWorkspaceId: loganalytics.outputs.workspaceId
    appInsightsInstrumentationKey: loganalytics.outputs.appInsightsInstrumentationKey
    tags: rg.tags
  }
  dependsOn: [containerApps, loganalytics]
}

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output resourceGroupName string = rg.name
output apimGatewayUrl string = apim.outputs.gatewayUrl
output containerAppsEnvId string = containerApps.outputs.environmentId
output keyVaultUri string = keyvault.outputs.vaultUri
output postgresServerFqdn string = postgres.outputs.serverFqdn
output logAnalyticsWorkspaceId string = loganalytics.outputs.workspaceId
