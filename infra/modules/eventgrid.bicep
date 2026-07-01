// =============================================================================
// Event Grid System Topic (fan-out from Service Bus ChangeEvents)
// ADR-001: "Event Grid — consumer subscriptions to entity-scoped topics"
// ADR-009: "ChangeEvent → APIM cache purge + Redis invalidation + MV refresh"
//
// Event Grid subscriptions route ChangeEvents from Service Bus to:
//   - APIM (cache invalidation webhook)
//   - Key Vault rotation handler (SecretNearExpiry events — ADR-003)
// =============================================================================

param location string
param topicName string

@description('Service Bus namespace resource ID (source of ChangeEvents)')
param serviceBusNamespaceId string

param logAnalyticsWorkspaceId string
param tags object

// ---------------------------------------------------------------------------
// Event Grid System Topic — Service Bus as event source
// ---------------------------------------------------------------------------

resource egSystemTopic 'Microsoft.EventGrid/systemTopics@2023-12-15-preview' = {
  name: topicName
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'   // Allows EG to deliver to Service Bus with MI auth
  }
  properties: {
    source: serviceBusNamespaceId
    topicType: 'Microsoft.ServiceBus.Namespaces'
  }
}

// ---------------------------------------------------------------------------
// Subscription: Key Vault SecretNearExpiry → Container Apps rotation worker
// The broker credential rotation worker subscribes to SecretNearExpiry events
// (ADR-003: "dual-slot rotation via Event Grid trigger")
// Full subscription config requires the Container Apps ingress URL; set post-deploy
// or parameterize once Container Apps is deployed.
// ---------------------------------------------------------------------------

// NOTE: Webhook endpoint URL comes from Container Apps output (main.bicep ordering).
// This subscription is defined here for structure; the endpoint param must be supplied
// after Container Apps deployment. In production, use a separate post-deploy script
// or a Bicep deploymentScript resource.

// ---------------------------------------------------------------------------
// Diagnostic settings
// ---------------------------------------------------------------------------

resource egDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: '${topicName}-diag'
  scope: egSystemTopic
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [
      { category: 'DeliveryFailures';   enabled: true; retentionPolicy: { enabled: false; days: 0 } }
      { category: 'PublishFailures';    enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
    metrics: [
      { category: 'AllMetrics'; enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
  }
}

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output systemTopicId string = egSystemTopic.id
output systemTopicName string = egSystemTopic.name
output systemTopicManagedIdentityPrincipalId string = egSystemTopic.identity.principalId
