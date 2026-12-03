// =============================================================================
// User-assigned managed identity pro aplikaci.
// Vytváří se jako první, aby šlo přiřadit role ještě před vznikem Container App.
// https://learn.microsoft.com/entra/identity/managed-identities-azure-resources/overview
// =============================================================================

param location string
param prefix string
param tags object

resource uamiApp 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${prefix}-app'
  location: location
  tags: tags
}

output appIdentityId string = uamiApp.id
output appPrincipalId string = uamiApp.properties.principalId
output appClientId string = uamiApp.properties.clientId
