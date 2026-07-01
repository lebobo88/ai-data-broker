// =============================================================================
// Azure Container Apps Environment + Broker API App + Ingest Worker App
// ADR-001: "Container Apps for the API and the ingest workers,
//            each with a Managed Identity for all Azure resource access"
// ADR-005: "Connector Runtime + Normalization Layer split"
// ADR-010: "OTel → Application Insights; structlog JSON"
//
// Two Container Apps:
//   broker-api     — serves the REST API (ADR-001 §Public surface)
//   broker-worker  — ingest workers, CDC subscriptions, purge engine (ADR-007, ADR-008)
//
// Both apps use a shared User-Assigned Managed Identity.
// Secrets injected via Key Vault references; no plain-text secrets in env.
// =============================================================================

param location string
param environmentName string
param uamiName string

@description('Infrastructure subnet for Container Apps environment (container-apps-snet)')
param infrastructureSubnetId string

param logAnalyticsWorkspaceId string
param appInsightsConnectionString string
param keyVaultUri string
param redisCacheHostname string
param pgServerFqdn string
param serviceBusNamespace string
param tags object

@description('Container image tag for the broker API (e.g. acr.azurecr.io/broker-api:latest)')
param apiImageTag string = 'PLACEHOLDER_SET_AT_DEPLOY'

@description('Container image tag for the broker worker')
param workerImageTag string = 'PLACEHOLDER_SET_AT_DEPLOY'

// ---------------------------------------------------------------------------
// User-Assigned Managed Identity
// (shared by both Container Apps — Key Vault, PostgreSQL MI auth, Service Bus)
// ---------------------------------------------------------------------------

resource uami 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: uamiName
  location: location
  tags: tags
}

// ---------------------------------------------------------------------------
// Container Apps Environment (VNet-integrated, internal + external ingress)
// ---------------------------------------------------------------------------

resource caEnv 'Microsoft.App/managedEnvironments@2023-11-02-preview' = {
  name: environmentName
  location: location
  tags: tags
  properties: {
    vnetConfiguration: {
      infrastructureSubnetId: infrastructureSubnetId
      internal: false    // Allow external ingress for APIM backend + webhook callbacks
    }
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: reference(logAnalyticsWorkspaceId, '2023-09-01').customerId
        sharedKey: listKeys(logAnalyticsWorkspaceId, '2023-09-01').primarySharedKey
      }
    }
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
    // Zone redundancy (prod)
    zoneRedundant: true
  }
}

// ---------------------------------------------------------------------------
// Broker API Container App
// ---------------------------------------------------------------------------

resource brokerApi 'Microsoft.App/containerApps@2023-11-02-preview' = {
  name: '${environmentName}-api'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${uami.id}': {} }
  }
  properties: {
    environmentId: caEnv.id
    workloadProfileName: 'Consumption'
    configuration: {
      // External ingress: APIM routes to this FQDN (ADR-001 §Public surface)
      ingress: {
        external: true
        targetPort: 8000
        transport: 'http'
        allowInsecure: false
      }
      secrets: [
        // Key Vault references — no plain-text secrets (ADR-001 §Compute & identity)
        {
          name: 'pg-connection-string'
          keyVaultUrl: '${keyVaultUri}secrets/pg-connection-string'
          identity: uami.id
        }
        {
          name: 'redis-access-key'
          keyVaultUrl: '${keyVaultUri}secrets/redis-access-key'
          identity: uami.id
        }
      ]
      registries: []   // Populate with ACR details at deploy
    }
    template: {
      containers: [
        {
          name: 'broker-api'
          image: apiImageTag
          resources: {
            cpu: json('1.0')
            memory: '2Gi'
          }
          env: [
            { name: 'ENVIRONMENT';                    value: 'production' }
            { name: 'LOG_FORMAT';                     value: 'json' }        // structlog JSON (ADR-010)
            { name: 'OTEL_EXPORTER_OTLP_ENDPOINT';   value: 'https://dc.services.visualstudio.com/v2/track' }
            { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'; value: appInsightsConnectionString }
            { name: 'AZURE_CLIENT_ID';                value: uami.properties.clientId }
            { name: 'KEY_VAULT_URI';                  value: keyVaultUri }
            { name: 'REDIS_HOST';                     value: redisCacheHostname }
            { name: 'REDIS_SSL';                      value: 'true' }
            { name: 'PG_HOST';                        value: pgServerFqdn }
            { name: 'SERVICE_BUS_NAMESPACE';          value: serviceBusNamespace }
            { name: 'CONNECTOR_MODE';                 value: 'live' }        // ADR-005: mock|live
            // PG_CONNECTION_STRING injected from secret reference
            { name: 'PG_CONNECTION_STRING'; secretRef: 'pg-connection-string' }
          ]
        }
      ]
      scale: {
        minReplicas: 2    // HA minimum
        maxReplicas: 20
        rules: [
          {
            name: 'http-scale'
            http: { metadata: { concurrentRequests: '50' } }
          }
        ]
      }
    }
  }
}

// ---------------------------------------------------------------------------
// Broker Worker Container App (ingest, CDC, purge)
// ---------------------------------------------------------------------------

resource brokerWorker 'Microsoft.App/containerApps@2023-11-02-preview' = {
  name: '${environmentName}-worker'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${uami.id}': {} }
  }
  properties: {
    environmentId: caEnv.id
    workloadProfileName: 'Consumption'
    configuration: {
      // No ingress for worker (scale-to-zero when idle)
      secrets: [
        {
          name: 'pg-connection-string'
          keyVaultUrl: '${keyVaultUri}secrets/pg-connection-string'
          identity: uami.id
        }
        {
          name: 'redis-access-key'
          keyVaultUrl: '${keyVaultUri}secrets/redis-access-key'
          identity: uami.id
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'broker-worker'
          image: workerImageTag
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: [
            { name: 'ENVIRONMENT';                    value: 'production' }
            { name: 'WORKER_MODE';                    value: 'true' }
            { name: 'LOG_FORMAT';                     value: 'json' }
            { name: 'OTEL_EXPORTER_OTLP_ENDPOINT';   value: 'https://dc.services.visualstudio.com/v2/track' }
            { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'; value: appInsightsConnectionString }
            { name: 'AZURE_CLIENT_ID';                value: uami.properties.clientId }
            { name: 'KEY_VAULT_URI';                  value: keyVaultUri }
            { name: 'REDIS_HOST';                     value: redisCacheHostname }
            { name: 'REDIS_SSL';                      value: 'true' }
            { name: 'PG_HOST';                        value: pgServerFqdn }
            { name: 'SERVICE_BUS_NAMESPACE';          value: serviceBusNamespace }
            { name: 'DELTA_SWEEP_CRON';               value: '*/30 * * * *' }  // ADR-007 §5
            { name: 'PG_CONNECTION_STRING'; secretRef: 'pg-connection-string' }
          ]
        }
      ]
      scale: {
        minReplicas: 0    // Scale-to-zero when no Service Bus messages (ADR-001)
        maxReplicas: 10
        rules: [
          {
            name: 'servicebus-scale'
            custom: {
              type: 'azure-servicebus'
              metadata: {
                queueName: 'contact-events'
                namespace: serviceBusNamespace
                messageCount: '20'
              }
              auth: [
                {
                  secretRef: 'azure-servicebus-connection-string'
                  triggerParameter: 'connection'
                }
              ]
            }
          }
        ]
      }
    }
  }
}

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output environmentId string = caEnv.id
output apiFqdn string = brokerApi.properties.configuration.ingress.fqdn
output workerAppId string = brokerWorker.id
output managedIdentityClientId string = uami.properties.clientId
output managedIdentityPrincipalId string = uami.properties.principalId
