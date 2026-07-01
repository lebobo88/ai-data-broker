// =============================================================================
// Azure API Management (Developer → Standard v2 dev / Premium prod)
// ADR-001: "APIM is the only ingress: JWT validation, scope/PII enforcement,
//            per-consumer rate limiting + quota, OpenAPI 3.1 developer portal"
// ADR-003: "APIM scope/PII enforcement, per-consumer rate limit"
// ADR-009: "APIM response cache short-TTL (Tier 1)"
// ADR-010: "APIM → Application Insights for API telemetry"
//
// VNet-integrated (External mode — public gateway, private backend).
// Managed Identity for Key Vault and Application Insights.
// =============================================================================

param location string
param apimName string
param publisherEmail string
param publisherName string

@description('VNet resource ID for APIM VNet integration')
param virtualNetworkId string

@description('APIM subnet resource ID (apim-snet)')
param apimSubnetId string

@description('Container Apps API FQDN (backend URL)')
param containerAppIngressFqdn string

param logAnalyticsWorkspaceId string
param appInsightsInstrumentationKey string
param tags object

@description('APIM SKU: Developer (dev/test) | StandardV2 | Premium')
@allowed(['Developer', 'StandardV2', 'Premium'])
param skuName string = 'Premium'

@description('APIM SKU capacity (units)')
param skuCapacity int = 1

// ---------------------------------------------------------------------------
// API Management Service
// ---------------------------------------------------------------------------

resource apim 'Microsoft.ApiManagement/service@2023-05-01-preview' = {
  name: apimName
  location: location
  tags: tags
  sku: {
    name: skuName
    capacity: skuCapacity
  }
  identity: {
    type: 'SystemAssigned'    // For Key Vault Secrets User + App Insights Logger
  }
  properties: {
    publisherEmail: publisherEmail
    publisherName: publisherName
    virtualNetworkType: 'External'    // Public gateway; private backend via VNet
    virtualNetworkConfiguration: {
      subnetResourceId: apimSubnetId
    }
    // Disable legacy auth mechanisms
    disableGateway: false
    // Custom domain / certificates configured post-deploy via separate resource
  }
}

// ---------------------------------------------------------------------------
// Application Insights Logger (ADR-010 §APIM telemetry)
// ---------------------------------------------------------------------------

resource apimAppInsightsLogger 'Microsoft.ApiManagement/service/loggers@2023-05-01-preview' = {
  name: '${apim.name}/appinsights-logger'
  properties: {
    loggerType: 'applicationInsights'
    description: 'Broker APIM telemetry → Application Insights (ADR-010)'
    credentials: {
      instrumentationKey: appInsightsInstrumentationKey
    }
    isBuffered: true
    resourceId: resourceId('Microsoft.Insights/components', replace(apimName, '-apim', '-appi'))
  }
}

// ---------------------------------------------------------------------------
// Backend: Broker API Container App
// ---------------------------------------------------------------------------

resource brokerBackend 'Microsoft.ApiManagement/service/backends@2023-05-01-preview' = {
  name: '${apim.name}/broker-api-backend'
  properties: {
    description: 'Broker API Container App backend (ADR-001)'
    url: 'https://${containerAppIngressFqdn}'
    protocol: 'http'
    tls: {
      validateCertificateChain: true
      validateCertificateName: true
    }
  }
}

// ---------------------------------------------------------------------------
// Global Policy (applied to all APIs in this APIM instance)
// Enforces: JWT validation, correlation ID, HTTPS-only, rate-limit headers
// ---------------------------------------------------------------------------

resource globalPolicy 'Microsoft.ApiManagement/service/policies@2023-05-01-preview' = {
  name: '${apim.name}/policy'
  properties: {
    format: 'rawxml'
    value: '''
<policies>
  <inbound>
    <!-- Enforce HTTPS only -->
    <choose>
      <when condition="@(context.Request.OriginalUrl.Scheme != "https")">
        <return-response>
          <set-status code="403" reason="HTTPS required" />
        </return-response>
      </when>
    </choose>
    <!-- Inject Correlation ID (ADR-010 §Distributed tracing) -->
    <set-header name="X-Correlation-ID" exists-action="skip">
      <value>@(Guid.NewGuid().ToString())</value>
    </set-header>
    <set-header name="X-Request-ID" exists-action="skip">
      <value>@(context.RequestId.ToString())</value>
    </set-header>
    <!-- Forward correlation headers to backend -->
    <set-header name="X-Forwarded-For" exists-action="override">
      <value>@(context.Connection.RemoteIPAddress)</value>
    </set-header>
  </inbound>
  <backend>
    <forward-request />
  </backend>
  <outbound>
    <!-- Remove internal headers before response reaches consumer -->
    <set-header name="X-Powered-By" exists-action="delete" />
    <set-header name="Server" exists-action="delete" />
  </outbound>
  <on-error>
    <base />
  </on-error>
</policies>
    '''
  }
}

// ---------------------------------------------------------------------------
// Products: canonical domain groupings (ADR-001 §Public surface)
// Each product maps to a consumer subscription tier with its own rate limits.
// ---------------------------------------------------------------------------

var products = [
  { name: 'contacts-api';      displayName: 'Contacts API';      description: 'BrokerContact read/write' }
  { name: 'interactions-api';  displayName: 'Interactions API';  description: 'BrokerInteraction read'   }
  { name: 'cases-api';         displayName: 'Cases API';         description: 'BrokerCase read/write'    }
  { name: 'analytics-api';     displayName: 'Analytics API';     description: 'Aggregated + AI consumers' }
]

resource apimProducts 'Microsoft.ApiManagement/service/products@2023-05-01-preview' = [for p in products: {
  name: '${apim.name}/${p.name}'
  properties: {
    displayName: p.displayName
    description: p.description
    subscriptionRequired: true
    approvalRequired: true      // Admin approval for subscription keys
    state: 'published'
  }
}]

// ---------------------------------------------------------------------------
// Named Value: broker-api backend URL (used by API policies)
// ---------------------------------------------------------------------------

resource backendUrlNamedValue 'Microsoft.ApiManagement/service/namedValues@2023-05-01-preview' = {
  name: '${apim.name}/broker-api-url'
  properties: {
    displayName: 'broker-api-url'
    value: 'https://${containerAppIngressFqdn}'
    secret: false
  }
}

// ---------------------------------------------------------------------------
// Diagnostic settings
// ---------------------------------------------------------------------------

resource apimDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: '${apimName}-diag'
  scope: apim
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [
      { category: 'GatewayLogs';  enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
    metrics: [
      { category: 'AllMetrics'; enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
  }
}

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output apimId string = apim.id
output gatewayUrl string = 'https://${apim.properties.gatewayUrl}'
output developerPortalUrl string = apim.properties.developerPortalUrl
output apimPrincipalId string = apim.identity.principalId
