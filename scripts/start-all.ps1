# 一键启动 RTSP + ONVIF + GB28181
param(
    [switch]$WithGB28181,
    [switch]$NoAudio
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$logs = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null

# python 不在 PATH 时退回 py 启动器（Windows 官方安装常只有 py.exe）
$python = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
$pythonPrefix = @()
if (-not $python) {
    $py = (Get-Command py.exe -ErrorAction SilentlyContinue).Source
    if (-not $py) {
        throw "未找到 Python，请先安装 Python 3 并加入 PATH。"
    }
    $python = "py"
    $pythonPrefix = @("-3")
}

function Is-Running($namePattern) {
    return [bool](Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like $namePattern })
}

# 1. MediaMTX
if (-not (Get-Process mediamtx -ErrorAction SilentlyContinue)) {
    Write-Host "[1/4] 启动 MediaMTX :8554"
    Start-Process -FilePath (Join-Path $root "bin\mediamtx\mediamtx.exe") `
        -ArgumentList "`"$(Join-Path $root 'config\mediamtx.yml')`"" `
        -WorkingDirectory (Join-Path $root "bin\mediamtx") `
        -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logs "mediamtx.log") `
        -RedirectStandardError (Join-Path $logs "mediamtx.err.log")
    Start-Sleep -Seconds 2
} else {
    Write-Host "[1/4] MediaMTX 已在运行"
}

# 2. ffmpeg 推流
if (-not (Get-Process ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Host "[2/4] 启动 ffmpeg 采集 USB 摄像头"
    $extra = if ($NoAudio) { " -NoAudio" } else { "" }
    Start-Process -FilePath "powershell" `
        -ArgumentList "-ExecutionPolicy Bypass -File `"$(Join-Path $root 'scripts\01-rtsp.ps1')`"$extra" `
        -WindowStyle Hidden `
        -RedirectStandardError (Join-Path $logs "ffmpeg.log") `
        -RedirectStandardOutput (Join-Path $logs "ffmpeg.out.log")
    Start-Sleep -Seconds 5
} else {
    Write-Host "[2/4] ffmpeg 已在运行"
}

# 3. ONVIF
if (-not (Is-Running "*onvif_server.py*")) {
    Write-Host "[3/4] 启动 ONVIF 服务 :8000"
    Start-Process -FilePath $python `
        -ArgumentList (@($pythonPrefix) + @("-u", "onvif\onvif_server.py")) `
        -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logs "onvif.log") `
        -RedirectStandardError (Join-Path $logs "onvif.err.log")
    Start-Sleep -Seconds 2
} else {
    Write-Host "[3/4] ONVIF 已在运行"
}

# 4. GB28181（需要先配置 config\gb28181.json 的平台参数）
if ($WithGB28181) {
    if (-not (Is-Running "*gb28181\device.py*")) {
        Write-Host "[4/4] 启动 GB28181 设备端"
        Start-Process -FilePath $python `
            -ArgumentList (@($pythonPrefix) + @("-u", "gb28181\device.py")) `
            -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $logs "gb28181.out.log") `
            -RedirectStandardError (Join-Path $logs "gb28181.err.log")
        Start-Sleep -Seconds 2
    } else {
        Write-Host "[4/4] GB28181 已在运行"
    }
} else {
    Write-Host "[4/4] 跳过 GB28181（加 -WithGB28181 启动）"
}

$sock = New-Object System.Net.Sockets.Socket(
    [System.Net.Sockets.AddressFamily]::InterNetwork,
    [System.Net.Sockets.SocketType]::Dgram,
    [System.Net.Sockets.ProtocolType]::Udp)
try {
    $sock.Connect("8.8.8.8", 80)
    $ip = $sock.LocalEndPoint.Address.ToString()
} catch {
    $ip = "127.0.0.1"
} finally {
    $sock.Close()
}

Write-Host ""
Write-Host "===== 接入地址 ====="
Write-Host "RTSP      : rtsp://${ip}:8554/live"
Write-Host "ONVIF     : http://${ip}:8000/onvif/device_service  (手动添加: IP $ip, 端口 8000)"
Write-Host "快照      : http://${ip}:8000/snapshot.jpg"
Write-Host "GB28181   : 平台参数见 config\gb28181.json"
Write-Host "停止      : powershell -ExecutionPolicy Bypass -File scripts\stop.ps1"
