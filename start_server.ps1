param(
    [int]$Port = 8000,
    [switch]$Tunnel
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PATH = "$Root\bin;$env:PATH"

$tunnelToken = $env:CLOUDFLARE_TUNNEL_TOKEN
$envFile = Join-Path $Root ".env"
if (-not $tunnelToken -and (Test-Path $envFile)) {
    $line = Select-String -Path $envFile -Pattern "^\s*CLOUDFLARE_TUNNEL_TOKEN=(.+)$" -ErrorAction Ignore | Select-Object -First 1
    if ($line) {
        $tunnelToken = $line.Matches[0].Groups[1].Value.Trim()
    }
}

$cfProc = $null
try {
    if ($Tunnel) {
        $tunnelLog = Join-Path $Root "work\cloudflared_pipeline.log"
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $tunnelLog) | Out-Null
        Remove-Item -Force -ErrorAction SilentlyContinue $tunnelLog

        if ($tunnelToken) {
            Write-Host "Starting Named Cloudflare Tunnel using CLOUDFLARE_TUNNEL_TOKEN ..."
            $cfProc = Start-Process -FilePath "$Root\bin\cloudflared.exe" `
                -ArgumentList "tunnel", "--no-autoupdate", "--logfile", $tunnelLog, "run", "--token", $tunnelToken `
                -PassThru -WindowStyle Hidden
            Start-Sleep -Seconds 3
            Write-Host "Named Cloudflare Tunnel process running (PID $($cfProc.Id))." -ForegroundColor Green
        } else {
            Write-Host "Starting Cloudflare Quick Tunnel for http://127.0.0.1:$Port ..."
            $cfProc = Start-Process -FilePath "$Root\bin\cloudflared.exe" `
                -ArgumentList "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:$Port", "--logfile", $tunnelLog `
                -PassThru -WindowStyle Hidden
            $match = $null
            for ($i = 0; $i -lt 20; $i++) {
                Start-Sleep -Seconds 1
                if (Test-Path $tunnelLog) {
                    $match = Select-String -Path $tunnelLog -Pattern "https://[a-z0-9-]+\.trycloudflare\.com" -ErrorAction Ignore | Select-Object -First 1
                    if ($match) {
                        Write-Host "Public Pipeline URL: $($match.Matches[0].Value)" -ForegroundColor Green
                        break
                    }
                }
            }
            if (-not $match) {
                Write-Host "Tunnel starting... check $tunnelLog for your https://*.trycloudflare.com URL." -ForegroundColor Yellow
            }
        }
    }

    Write-Host "Starting Pipeline Web Dashboard on http://127.0.0.1:$Port"
    & "$Root\.venv\Scripts\python.exe" -m uvicorn server:app --host 127.0.0.1 --port $Port
} finally {
    if ($cfProc -and -not $cfProc.HasExited) {
        Stop-Process -Id $cfProc.Id -Force -ErrorAction SilentlyContinue
    }
}
