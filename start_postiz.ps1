param(
    [switch]$Tunnel
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$envFile = Join-Path $Root ".env.postiz"
if (-not (Test-Path $envFile)) {
    Copy-Item (Join-Path $Root ".env.postiz.example") $envFile
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host "Docker is not installed or not on PATH yet." -ForegroundColor Red
    Write-Host "Install WSL2 + Docker Desktop first (run in Administrator PowerShell):"
    Write-Host "  wsl --install"
    Write-Host "  winget install -e --id Docker.DockerDesktop"
    exit 1
}

Write-Host "Starting self-hosted Postiz stack on http://localhost:4007 ..."
docker compose --env-file $envFile -f (Join-Path $Root "docker-compose.postiz.yml") up -d
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($Tunnel) {
    $tunnelLog = Join-Path $Root "work\cloudflared_postiz.log"
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $tunnelLog) | Out-Null
    Write-Host "Starting Cloudflare Quick Tunnel for http://127.0.0.1:4007 ..."
    & "$Root\bin\cloudflared.exe" tunnel --no-autoupdate --url http://127.0.0.1:4007 --logfile $tunnelLog
}
