// =============================================================================
// Azure PostgreSQL Flexible Server
// ADR-001: "PostgreSQL Flexible Server — private endpoint; JSONB extensions"
// ADR-002: "extensions{} JSONB bag"; cross-cutting fields incl. ttl
// ADR-008: "Purge engine — nightly PostgreSQL job"; worm_audit; legal_holds
// ADR-011: "tenant_id TEXT NOT NULL on all entity tables; Row Security Policies"
//
// VNet-integrated (delegated subnet) — no public access.
// High availability: zone-redundant standby for production.
// =============================================================================

param location string
param serverName string
param adminLogin string

@secure()
param adminPassword string

@description('Delegated subnet for PostgreSQL VNet integration (postgres-snet)')
param delegatedSubnetId string

@description('Private DNS Zone resource ID for privatelink.postgres.database.azure.com')
param privateDnsZoneId string

param logAnalyticsWorkspaceId string
param tags object

@description('Compute SKU name. Dev: Standard_B2ms; Prod: Standard_D4ds_v5')
param skuName string = 'Standard_D4ds_v5'

@description('Storage size in MB (32768 = 32 GB min; autogrow enabled)')
param storageSizeMb int = 65536   // 64 GB initial; autogrow to 16 TB

// ---------------------------------------------------------------------------
// PostgreSQL Flexible Server
// ---------------------------------------------------------------------------

resource pg 'Microsoft.DBforPostgreSQL/flexibleServers@2023-06-01-preview' = {
  name: serverName
  location: location
  tags: tags
  sku: {
    name: skuName
    tier: 'GeneralPurpose'
  }
  properties: {
    version: '16'
    administratorLogin: adminLogin
    administratorLoginPassword: adminPassword
    authConfig: {
      activeDirectoryAuth: 'Enabled'    // Managed Identity auth (ADR-003)
      passwordAuth: 'Enabled'           // Bootstrap only; disable after MI setup
    }
    storage: {
      storageSizeGB: storageSizeMb / 1024
      autoGrow: 'Enabled'
    }
    backup: {
      backupRetentionDays: 35           // 35-day PITR window (prod)
      geoRedundantBackup: 'Enabled'     // GRS backup for DR
    }
    highAvailability: {
      mode: 'ZoneRedundant'             // Active-standby across AZs (prod)
    }
    network: {
      delegatedSubnetResourceId: delegatedSubnetId
      privateDnsZoneArmResourceId: privateDnsZoneId
    }
    maintenanceWindow: {
      customWindow: 'Enabled'
      dayOfWeek: 0        // Sunday
      startHour: 3        // 03:00 UTC
      startMinute: 0
    }
  }
}

// ---------------------------------------------------------------------------
// Extensions (uuid-ossp, pg_trgm for fuzzy MDM matching — ADR-011)
// ---------------------------------------------------------------------------

resource pgExtUuid 'Microsoft.DBforPostgreSQL/flexibleServers/configurations@2023-06-01-preview' = {
  name: '${pg.name}/azure.extensions'
  properties: {
    // Comma-separated list of extensions to allow
    value: 'uuid-ossp,pg_trgm,pgcrypto,pg_stat_statements'
    source: 'user-override'
  }
}

// ---------------------------------------------------------------------------
// Firewall: deny all public access (VNet-integrated = no public endpoint)
// The 0.0.0.0/0 rule below enables Azure-internal services only when
// publicNetworkAccess is not set; VNet delegation overrides this.
// ---------------------------------------------------------------------------
// No firewall rules needed — VNet delegation controls all access.

// ---------------------------------------------------------------------------
// Diagnostic settings
// ---------------------------------------------------------------------------

resource pgDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: '${serverName}-diag'
  scope: pg
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [
      { category: 'PostgreSQLLogs';   enabled: true; retentionPolicy: { enabled: false; days: 0 } }
      { category: 'QueryStore';        enabled: true; retentionPolicy: { enabled: false; days: 0 } }
      // QueryStore feeds the slow-query analysis for adaptive index hints (ADR-009 §3)
    ]
    metrics: [
      { category: 'AllMetrics'; enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
  }
}

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output serverId string = pg.id
output serverFqdn string = pg.properties.fullyQualifiedDomainName
output serverName string = pg.name
