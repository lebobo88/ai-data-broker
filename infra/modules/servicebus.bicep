// =============================================================================
// Azure Service Bus Premium Namespace + Topics + Subscriptions
// ADR-001: "Service Bus Premium + Event Grid — per-entity topics; consumer subscriptions"
// ADR-001 entity taxonomy: contact.resolved, interaction.started, case.updated, <entity>.changed
// ADR-008: "contact.purged ChangeEvent" for deletion propagation
// ADR-009: "ChangeEvent is the single source of cache invalidation truth"
//
// Premium SKU required for: VNet integration, private endpoints, message sessions.
// =============================================================================

param location string
param namespaceName string

@description('Subnet for private endpoint (private-ep-snet)')
param vnetId string

param privateEndpointSubnetId string

@description('Private DNS Zone resource ID for privatelink.servicebus.windows.net')
param privateDnsZoneId string

param logAnalyticsWorkspaceId string
param tags object

// ---------------------------------------------------------------------------
// Service Bus Namespace (Premium)
// ---------------------------------------------------------------------------

resource sbNamespace 'Microsoft.ServiceBus/namespaces@2022-10-01-preview' = {
  name: namespaceName
  location: location
  tags: tags
  sku: {
    name: 'Premium'
    tier: 'Premium'
    capacity: 1      // 1 messaging unit (scale to 2–16 under load)
  }
  properties: {
    zoneRedundant: true         // Zone-redundant within region
    minimumTlsVersion: '1.2'
    publicNetworkAccess: 'Disabled'
    disableLocalAuth: true      // Managed Identity only (ADR-003)
  }
}

// ---------------------------------------------------------------------------
// ChangeEvent Topics — one per canonical entity type (ADR-001 taxonomy)
// ---------------------------------------------------------------------------

var entityTopics = [
  'contact-events'         // contact.resolved, contact.purged (ADR-008)
  'interaction-events'     // interaction.started, interaction.ended
  'case-events'            // case.updated, case.closed
  'agent-events'           // agent.updated
  'account-events'         // account.updated
  'activity-events'        // activity.created
]

resource topics 'Microsoft.ServiceBus/namespaces/topics@2022-10-01-preview' = [for topic in entityTopics: {
  name: '${sbNamespace.name}/${topic}'
  properties: {
    defaultMessageTimeToLive: 'P7D'    // 7-day TTL; consumer must ACK within this window
    maxSizeInMegabytes: 5120
    enablePartitioning: true           // Required for ordering guarantees
    requiresDuplicateDetection: false
    supportOrdering: false             // Fan-out; ordering per-subscription if needed
  }
}]

// ---------------------------------------------------------------------------
// Standard subscriptions for broker-internal consumers
// (cache-invalidation worker, purge worker, analytics worker)
// ---------------------------------------------------------------------------

resource cacheInvalidationSub 'Microsoft.ServiceBus/namespaces/topics/subscriptions@2022-10-01-preview' = {
  name: '${sbNamespace.name}/contact-events/cache-invalidation'
  dependsOn: topics
  properties: {
    lockDuration: 'PT1M'
    maxDeliveryCount: 5
    deadLetteringOnMessageExpiration: true
  }
}

resource analyticsWorkerSub 'Microsoft.ServiceBus/namespaces/topics/subscriptions@2022-10-01-preview' = {
  name: '${sbNamespace.name}/contact-events/analytics-worker'
  dependsOn: topics
  properties: {
    lockDuration: 'PT5M'
    maxDeliveryCount: 10
    deadLetteringOnMessageExpiration: true
  }
}

// ---------------------------------------------------------------------------
// Private Endpoint
// ---------------------------------------------------------------------------

resource sbPrivateEndpoint 'Microsoft.Network/privateEndpoints@2023-09-01' = {
  name: '${namespaceName}-pe'
  location: location
  tags: tags
  properties: {
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [
      {
        name: '${namespaceName}-plsc'
        properties: {
          privateLinkServiceId: sbNamespace.id
          groupIds: ['namespace']
        }
      }
    ]
  }
}

resource sbDnsZoneGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2023-09-01' = {
  name: '${sbPrivateEndpoint.name}/default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'servicebus-dns'
        properties: { privateDnsZoneId: privateDnsZoneId }
      }
    ]
  }
}

// ---------------------------------------------------------------------------
// Diagnostic settings
// ---------------------------------------------------------------------------

resource sbDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: '${namespaceName}-diag'
  scope: sbNamespace
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [
      { category: 'OperationalLogs';     enabled: true; retentionPolicy: { enabled: false; days: 0 } }
      { category: 'VNetAndIPFilteringLogs'; enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
    metrics: [
      { category: 'AllMetrics'; enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
  }
}

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output namespaceId string = sbNamespace.id
output namespaceFqdn string = '${sbNamespace.name}.servicebus.windows.net'
output namespaceName string = sbNamespace.name
