# 启动模拟器桌面外壳（无黑框窗口）
# 用法: powershell -ExecutionPolicy Bypass -File scripts\start-shell.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

$pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pyw) { $pyw = "pythonw" }

Start-Process -FilePath $pyw `
    -ArgumentList "`"$(Join-Path $root 'sim_shell.py')`"" `
    -WorkingDirectory $root

Write-Host "模拟器窗口已启动。关闭窗口会停止所有服务。"
