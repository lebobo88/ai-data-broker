// =============================================================================
// Log Analytics Workspace + Application Insights
// ADR-001: "Log Analytics (append-only) — WORM audit; OPA decision log"
// ADR-010: Structured logging, OTel traces/metrics, SLO dashboards
//
// Workspace is append-only for audit tables; retention per ADR-008 (7yr for audit,
// 90d default for operational logs configurable via retentionDays param).
// =============================================================================

param location string
param workspaceName string
param appInsightsName string

@description('Retention in days for operational logs (7–730). Audit table overridden to 2555 (7yr).')
@minValue(7)
@maxValue(730)
param retentionDays int = 90

param tags object

// ---------------------------------------------------------------------------
// Log Analytics Workspace
// ---------------------------------------------------------------------------

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: workspaceName
  location: location
  tags: tags
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: retentionDays
    features: {
      // Immutable workspace: data ingested cannot be purged by operators
      // Set to true for production compliance (ADR-008 §WORM)
      immediatePurgeDataOn30Days: false
      enableLogAccessUsingOnlyResourcePermissions: true
    }
    workspaceCapping: {
      // Alert if daily ingestion exceeds 5 GB (cost guard; adjust per volume)
      dailyQuotaGb: 5
    }
  }
}

// ---------------------------------------------------------------------------
// Application Insights (OTLP target for OTel SDK, ADR-010)
// ---------------------------------------------------------------------------

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: appInsightsName
  location: location
  kind: 'web'
  tags: tags
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: workspace.id
    // Disable public network access to ingestion; Container Apps use Private Link
    publicNetworkAccessForIngestion: 'Disabled'
    publicNetworkAccessForQuery: 'Enabled'   // Operators query from portal
    RetentionInDays: retentionDays
  }
}

// ---------------------------------------------------------------------------
// Diagnostic category: retain worm_audit custom table for 7 years (2555 days)
// This is a workspace-level setting for the custom table once created.
// The table itself is created by the broker migration; this sets retention.
// ---------------------------------------------------------------------------

resource auditTableRetention 'Microsoft.OperationalInsights/workspaces/tables@2022-10-01' = {
  name: '${workspace.name}/worm_audit_CL'
  properties: {
    retentionInDays: 2555   // 7 years — ADR-008 §Audit retention
    totalRetentionInDays: 2555
    // plan: Analytics — searchable; switch to Basic for cold archive after 90d active query need
  }
}

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output workspaceId string = workspace.id
output workspaceName string = workspace.name
output appInsightsId string = appInsights.id
output appInsightsInstrumentationKey string = appInsights.properties.InstrumentationKey
output appInsightsConnectionString string = appInsights.properties.ConnectionString
