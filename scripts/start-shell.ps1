# 启动模拟器桌面外壳（无黑框窗口）
# 用法: powershell -ExecutionPolicy Bypass -File scripts\start-shell.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

$pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source

# python 已安装但没进 PATH 时，从 py 启动器反查同目录的 pythonw
if (-not $pyw) {
    $py = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
    if ($py) { $pyw = Join-Path (Split-Path $py) "pythonw.exe" }
}
if (-not $pyw -and (Get-Command py.exe -ErrorAction SilentlyContinue)) {
    $pyExe = & py -3 -c "import sys; print(sys.executable)"
    if ($pyExe) { $pyw = Join-Path (Split-Path $pyExe) "pythonw.exe" }
}

if (-not $pyw -or -not (Test-Path $pyw)) {
    throw "未找到 Python。请安装 Python 3（含 tkinter）并加入 PATH。"
}

Start-Process -FilePath $pyw `
    -ArgumentList "`"$(Join-Path $root 'sim_shell.py')`"" `
    -WorkingDirectory $root

Write-Host "模拟器窗口已启动。关闭窗口会停止所有服务。"
