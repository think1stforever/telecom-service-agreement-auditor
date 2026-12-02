[CmdletBinding()]
param(
    [switch]$Fix,
    [string]$Subscription = "00000000-0000-0000-0000-000000000000",
    [string]$Tenant = "00000000-0000-0000-0000-000000000000",
    [string]$IdentityResourceGroup = "<identity-rg>",
    [string]$IdentityName = "<managed-identity>",
    [string]$StorageResourceGroup = "<storage-rg>",
    [string]$StorageAccount = "<storage-account>"
)

$ErrorActionPreference = "Stop"
Import-Module Az.Accounts

if (-not (Get-AzContext -ErrorAction SilentlyContinue)) {
    Connect-AzAccount -Tenant $Tenant -Subscription $Subscription | Out-Null
}

$identityId = "/subscriptions/$Subscription/resourceGroups/$IdentityResourceGroup/providers/Microsoft.ManagedIdentity/userAssignedIdentities/$IdentityName"
$scope = "/subscriptions/$Subscription/resourceGroups/$StorageResourceGroup/providers/Microsoft.Storage/storageAccounts/$StorageAccount"

# Microsoft Azure built-in RBAC role definition IDs (public well-known GUIDs)
# Microsoft Azure built-in RBAC role definition IDs (public well-known GUIDs)
$roles = @{
    "Storage Blob Data Owner"        = "b7e6dc6d-f1e8-4753-8033-0f276bb0955b"
    "Storage Queue Data Contributor" = "974c5e8b-45b9-4653-ba55-5f855dd0fb88"
    "Storage Table Data Contributor" = "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3"
}

$identity = (Invoke-AzRestMethod -Method GET -Path "$identityId`?api-version=2023-01-31").Content | ConvertFrom-Json
$principalId = $identity.properties.principalId
Write-Host "UAMI '$IdentityName' principalId: $principalId"

$assignmentsPath = "$scope/providers/Microsoft.Authorization/roleAssignments?api-version=2022-04-01&`$filter=principalId eq '$principalId'"
$existing = (Invoke-AzRestMethod -Method GET -Path $assignmentsPath).Content | ConvertFrom-Json
$existingRoleIds = $existing.value.properties.roleDefinitionId | ForEach-Object { ($_ -split "/")[-1] }

Write-Host "`nExisting role assignments on '$StorageAccount' for this identity:"
if ($existingRoleIds) {
    foreach ($name in $roles.Keys) {
        $have = $existingRoleIds -contains $roles[$name]
        Write-Host ("  {0,-32} {1}" -f $name, ($(if ($have) { "PRESENT" } else { "MISSING" })))
    }
} else {
    Write-Host "  (none) -- this is the root cause of AuthorizationPermissionMismatch"
}

if (-not $Fix) {
    Write-Host "`nRe-run with -Fix to create any MISSING assignments."
    return
}

foreach ($name in $roles.Keys) {
    if ($existingRoleIds -contains $roles[$name]) { continue }
    $roleDefId = "/subscriptions/$Subscription/providers/Microsoft.Authorization/roleDefinitions/$($roles[$name])"
    $guid = [guid]::NewGuid().ToString()
    $body = @{ properties = @{ roleDefinitionId = $roleDefId; principalId = $principalId; principalType = "ServicePrincipal" } } | ConvertTo-Json
    $result = Invoke-AzRestMethod -Method PUT -Path "$scope/providers/Microsoft.Authorization/roleAssignments/$guid`?api-version=2022-04-01" -Payload $body
    Write-Host ("Created '{0}' -> HTTP {1}" -f $name, $result.StatusCode)
}

Write-Host "`nDone. Wait ~5-10 min for RBAC propagation, then STOP and START the function app (not just Restart) to flush its cached AAD token."
