# 启动 Web 控制台并打开浏览器
$root = Split-Path -Parent $PSScriptRoot
$logs = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null

$running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*console_server.py*" }

if (-not $running) {
    Start-Process -FilePath "python" `
        -ArgumentList "-u web\console_server.py" `
        -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logs "console.log") `
        -RedirectStandardError (Join-Path $logs "console.err.log")
    Start-Sleep -Seconds 2
}

Write-Host "控制台 http://127.0.0.1:8090"
Start-Process "http://127.0.0.1:8090"
