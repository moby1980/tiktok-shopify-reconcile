# Test connessione Shopify (app Dev Dashboard: client credentials).
# Uso: dalla root del progetto
#   .\src\test_connect_shopify.ps1
#
# In .env (root progetto) servono:
#   SHOPIFY_SHOP=mionegozio.myshopify.com
#   SHOPIFY_CLIENT_ID=...
#   SHOPIFY_CLIENT_SECRET=...
#
# Il token ottenuto NON è shpat_: va bene. Scade dopo ~24h (expires_in).
# Per tiktok-shopify-import: copia access_token in SHOPIFY_ACCESS_TOKEN nel .env
# oppure: $env:SHOPIFY_ACCESS_TOKEN = "<token stampato>"

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path $PSScriptRoot -Parent
$envFile = Join-Path $projectRoot ".env"
if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#")) { return }
        $i = $line.IndexOf("=")
        if ($i -lt 1) { return }
        $key = $line.Substring(0, $i).Trim()
        $val = $line.Substring($i + 1).Trim().Trim('"').Trim("'")
        if ($key -and -not [Environment]::GetEnvironmentVariable($key)) {
            [Environment]::SetEnvironmentVariable($key, $val, "Process")
        }
    }
}

$shop = if ($env:SHOPIFY_SHOP) { $env:SHOPIFY_SHOP.Trim() } else { "" }
$clientId = if ($env:SHOPIFY_CLIENT_ID) { $env:SHOPIFY_CLIENT_ID.Trim() } else { "" }
$clientSecret = if ($env:SHOPIFY_CLIENT_SECRET) { $env:SHOPIFY_CLIENT_SECRET.Trim() } else { "" }

if (-not $shop) { throw "SHOPIFY_SHOP mancante in .env" }
if (-not $clientId) { throw "SHOPIFY_CLIENT_ID mancante in .env" }
if (-not $clientSecret) { throw "SHOPIFY_CLIENT_SECRET mancante in .env" }

if ($shop -notmatch "\.myshopify\.com$") {
    $shop = "$shop.myshopify.com"
}

$uri = "https://$shop/admin/oauth/access_token"
$body = @{
    grant_type    = "client_credentials"
    client_id     = $clientId
    client_secret = $clientSecret
}

Write-Host "Richiesta token: $uri"

try {
    $response = Invoke-RestMethod -Method Post -Uri $uri -Body $body -ContentType "application/x-www-form-urlencoded"
} catch {
    $status = $_.Exception.Response.StatusCode.value__
    Write-Error "Token fallito (HTTP $status). Verifica shop, Client ID/Secret e che l'app sia installata su questo negozio."
    throw
}

if (-not $response.access_token) {
    throw "Risposta senza access_token: $($response | ConvertTo-Json -Compress)"
}

Write-Host ""
Write-Host "OK: token ottenuto (scade tra $($response.expires_in) secondi, scope: $($response.scope))"
Write-Host ""
Write-Host "Per shopify-probe, imposta nel .env:"
Write-Host "SHOPIFY_ACCESS_TOKEN=$($response.access_token)"
Write-Host ""

# Prova GraphQL Admin (come tiktok-shopify-import)
$gqlUri = "https://$shop/admin/api/2025-01/graphql.json"
$gqlBody = @{ query = "{ shop { name myshopifyDomain } }" } | ConvertTo-Json
$headers = @{
    "X-Shopify-Access-Token" = $response.access_token
    "Content-Type"           = "application/json"
}
$gql = Invoke-RestMethod -Method Post -Uri $gqlUri -Headers $headers -Body $gqlBody
$shopNode = $gql.data.shop
if ($shopNode) {
    Write-Host "OK GraphQL: $($shopNode.name) ($($shopNode.myshopifyDomain))"
} else {
    Write-Warning "Token OK ma GraphQL anomalo: $($gql | ConvertTo-Json -Depth 5)"
}
