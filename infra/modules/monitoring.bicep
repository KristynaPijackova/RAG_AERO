// =============================================================================
// Log Analytics + Application Insights (logy Container Apps, diagnostika služeb)
// =============================================================================

param location string
param prefix string
param tags object

resource law 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-${prefix}'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource appi 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-${prefix}'
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: law.id
    // Telemetrie se posílá s Entra auth (DisableLocalAuth) by šla také, pro hackathon necháváme connection string.
  }
}

output logAnalyticsId string = law.id
output logAnalyticsName string = law.name
output appInsightsConnectionString string = appi.properties.ConnectionString
