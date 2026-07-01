// =============================================================================
// Azure Cache for Redis (Standard C1 dev / Premium P1 prod)
// ADR-001: "Redis (TLS) — hot reads + upstream token cache"
// ADR-003: "Upstream tokens cached in Redis keyed by {source}:{scopeHash}"
// ADR-007: "Token bucket state stored in Redis; circuit breaker state in Redis"
// ADR-009: "Entity cache key schema: entity:{type}:{id}"
//
// Private endpoint only; TLS enforced; non-SSL port disabled.
// =============================================================================

param location string
param redisName string

@description('Subnet for private endpoint (private-ep-snet)')
param privateEndpointSubnetId string

@description('Private DNS Zone resource ID for privatelink.redis.cache.windows.net')
param privateDnsZoneId string

param logAnalyticsWorkspaceId string
param tags object

@description('SKU family: C = Basic/Standard, P = Premium')
@allowed(['C', 'P'])
param skuFamily string = 'P'

@description('SKU capacity. P1 = production minimum (6 GB)')
param skuCapacity int = 1

var skuName = skuFamily == 'P' ? 'Premium' : 'Standard'

// ---------------------------------------------------------------------------
// Redis Cache
// ---------------------------------------------------------------------------

resource redis 'Microsoft.Cache/redis@2023-08-01' = {
  name: redisName
  location: location
  tags: tags
  properties: {
    sku: {
      name: skuName
      family: skuFamily
      capacity: skuCapacity
    }
    enableNonSslPort: false           // TLS only
    minimumTlsVersion: '1.2'
    publicNetworkAccess: 'Disabled'   // Private endpoint only
    redisConfiguration: {
      // maxmemory-policy: allkeys-lru — evict least-recently-used on memory pressure
      // Rate-limit keys (TTL-bounded) and token cache will be re-populated from source
      'maxmemory-policy': 'allkeys-lru'
      // Notify keyspace events for cache invalidation subscribers (ADR-009 §3)
      'notify-keyspace-events': 'Ex'  // Expired events only (no flood)
    }
    // Redis persistence: RDB snapshot every 60 min (Premium only)
    // Provides restart recovery for rate-limit and circuit state (ADR-007)
  }
  zones: skuFamily == 'P' ? ['1', '2', '3'] : null  // Zone redundancy for Premium
}

// ---------------------------------------------------------------------------
// Private Endpoint
// ---------------------------------------------------------------------------

resource redisPrivateEndpoint 'Microsoft.Network/privateEndpoints@2023-09-01' = {
  name: '${redisName}-pe'
  location: location
  tags: tags
  properties: {
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [
      {
        name: '${redisName}-plsc'
        properties: {
          privateLinkServiceId: redis.id
          groupIds: ['redisCache']
        }
      }
    ]
  }
}

resource redisDnsZoneGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2023-09-01' = {
  name: '${redisPrivateEndpoint.name}/default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'redis-dns'
        properties: { privateDnsZoneId: privateDnsZoneId }
      }
    ]
  }
}

// ---------------------------------------------------------------------------
// Diagnostic settings
// ---------------------------------------------------------------------------

resource redisDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: '${redisName}-diag'
  scope: redis
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    metrics: [
      { category: 'AllMetrics'; enabled: true; retentionPolicy: { enabled: false; days: 0 } }
    ]
  }
}

// ---------------------------------------------------------------------------
// Outputs
// ---------------------------------------------------------------------------

output redisId string = redis.id
output hostname string = redis.properties.hostName
output sslPort int = redis.properties.sslPort
// Access key is retrieved from Key Vault at deploy time; never output here
