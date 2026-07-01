// =============================================================================
// Key Vault (Premium SKU — HSM-backed)
// ADR-001: "Key Vault Premium (HSM) — per-source namespaces; Event Grid rotation"
// ADR-003: "Each source has its own Key Vault namespace (HSM-backed)"
//
// Access model: RBAC only (no legacy access policies).
// The broker Managed Identity is granted Key Vault Secrets User via Container Apps module.
// Soft-delete + purge protection are mandatory for HSM-backed keys.
// =============================================================================

param location string
param keyVaultName string
param tenantId string

@description('VNet resource ID (for network ACL)')
param vnetId string

@description('Subnet for private endpoint (private-ep-snet)')
param privateEndpointSubnetId string

@description('Private DNS Zone resource ID for privatelink.vaultcore.azure.net')
param privateDnsZoneId string

param logAnalyticsWorkspaceId string
param tags object

// ---------------------------------------------------------------------------
// Key Vault
// ---------------------------------------------------------------------------

resource kv 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: keyVaultName
  location: location
  tags: tags
  properties: {
    sku: {
      family: 'A'
      name: 'premium'        // HSM-backed — required for T1 vault tokens (ADR-004)
    }
    tenantId: tenantId
    enableRbacAuthorization: true     // RBAC only; no legacy access policies
    enableSoftDelete: true
    softDeleteRetentionInDays: 90
    enablePurgeProtection: true       // Prevents premature key destruction
    enabledForDeployment: false
    enabledForDiskEncryption: false
    enabledForTemplateDeployment: false
    networkAcls: {
      // Deny all public access; only Private Link
      bypass: 'AzureServices'
      defaultAction: 'Deny'
      ipRules: []
      virtualNetworkRules: []
    }
    publicNetworkAccess: 'Disabled'
  }
}

// ---------------------------------------------------------------------------
// Private Endpoint
// ---------------------------------------------------------------------------

resource kvPrivateEndpoint 'Microsoft.Network/privateEndpoints@2023-09-01' = {
  name: '${keyVaultName}-pe'
  location: location
  tags: tags
  properties: {
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [
      {
        name: '${keyVaultName}-plsc'
        properties: {
          privateLinkServiceId: kv.id
          groupIds: ['vault']
        }
      }
    ]
  }
}

resource kvDnsZoneGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2023-09-01' = {
  name: '${kvPrivateEndpoint.name}/default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'keyvault-dns'
        properties: { privateDnsZoneId: privateDnsZoneId }
      }
    ]
  }
}

// ---------------------------------------------------------------------------
// Diagnostic settings → Log Analytics
// ---------------------------------------------------------------------------

resource kvDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: '${keyVaultName}-diag'
  scope: kv
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [
      { category: 'AuditEvent'; enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
    metrics: [
      { category: 'AllMetrics'; enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
  }
}

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output vaultId string = kv.id
output vaultUri string = kv.properties.vaultUri
output vaultName string = kv.name
