# 启动 MediaMTX + 把本机摄像头推成 RTSP
# 用法: powershell -ExecutionPolicy Bypass -File scripts\01-rtsp.ps1
#       Ctrl+C 停止推流；MediaMTX 会在后台继续运行，用 scripts\stop.ps1 关闭
#
# 摄像头/麦克风默认 auto，自动适配 USB、内置、虚拟、无线摄像头；
# 也可以传具体设备名（用 ffmpeg -f dshow -list_devices true -i dummy 查看）。

param(
    [string]$Camera     = "auto",
    [string]$Microphone = "auto",
    [int]$Width         = 1920,
    [int]$Height        = 1080,
    [int]$Fps           = 30,
    [int]$BitrateK      = 3000,
    [string]$Stream     = "live",
    [string]$Encoder    = "libx264",
    [switch]$NoAudio
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$mtx  = Join-Path $root "bin\mediamtx\mediamtx.exe"
$cfg  = Join-Path $root "config\mediamtx.yml"
$bundledFfmpeg = Join-Path $root "bin\ffmpeg\ffmpeg.exe"
$ffmpeg = if (Test-Path $bundledFfmpeg) { $bundledFfmpeg } else { "ffmpeg" }

if (-not (Test-Path $mtx)) {
    throw "找不到 $mtx，请先下载 MediaMTX 到 bin\mediamtx"
}

# --- 设备发现 -------------------------------------------------------------

$virtualPattern = 'virtual|vcam|obs|manycam|xsplit|e2esoft|droidcam|iriun|youcam|snap camera|screen capture|虚拟'

function Get-DshowDeviceList {
    $text = (& $ffmpeg -hide_banner -list_devices true -f dshow -i dummy 2>&1 |
        Out-String)
    $video = New-Object System.Collections.Generic.List[string]
    $audio = New-Object System.Collections.Generic.List[string]
    $section = ""
    foreach ($line in ($text -split "`r?`n")) {
        if ($line -match 'DirectShow video devices') { $section = "video"; continue }
        if ($line -match 'DirectShow audio devices') { $section = "audio"; continue }
        if (-not $section -or $line -match 'Alternative name') { continue }
        $m = [regex]::Match($line, '\]\s+"([^"]+)"')
        if (-not $m.Success) { continue }
        $name = $m.Groups[1].Value
        if ($section -eq "video" -and -not $video.Contains($name)) { $video.Add($name) }
        if ($section -eq "audio" -and -not $audio.Contains($name)) { $audio.Add($name) }
    }
    return @{ Video = $video; Audio = $audio }
}

function Select-VideoDevice {
    param([string]$Name, $Devices)
    if ($Devices.Count -eq 0) { return $null }
    if ($Name -and $Name -notmatch '^(auto|default)$') {
        $hit = $Devices | Where-Object { $_ -eq $Name } | Select-Object -First 1
        if (-not $hit) {
            $hit = $Devices | Where-Object { $_ -like "*$Name*" } | Select-Object -First 1
        }
        if ($hit) { return $hit }
        Write-Host "[devices] 找不到 '$Name'，自动选择可用摄像头"
    }
    foreach ($key in @("usb", "integrated", "内置", "camera", "摄像")) {
        $hit = $Devices | Where-Object {
            $_ -match $key -and $_ -notmatch $virtualPattern } | Select-Object -First 1
        if ($hit) { return $hit }
    }
    $real = $Devices | Where-Object { $_ -notmatch $virtualPattern } |
        Select-Object -First 1
    if ($real) { return $real }
    return $Devices[0]
}

function Select-AudioDevice {
    param([string]$Name, $Devices, [string]$Video)
    if ($Devices.Count -eq 0) { return $null }
    if ($Name -and $Name -notmatch '^(auto|default|none|off)$') {
        $hit = $Devices | Where-Object { $_ -eq $Name } | Select-Object -First 1
        if (-not $hit) {
            $hit = $Devices | Where-Object { $_ -like "*$Name*" } | Select-Object -First 1
        }
        if ($hit) { return $hit }
    }
    if ($Name -match '^(none|off)$') { return $null }
    if ($Video) {
        $tokens = [regex]::Matches($Video.ToLower(), '[0-9a-z]{3,}') |
            ForEach-Object { $_.Value }
        foreach ($device in $Devices) {
            foreach ($token in $tokens) {
                if ($device.ToLower().Contains($token)) { return $device }
            }
        }
    }
    $real = $Devices | Where-Object { $_ -notmatch $virtualPattern } |
        Select-Object -First 1
    if ($real) { return $real }
    return $Devices[0]
}

$devices = Get-DshowDeviceList
if ($devices.Video.Count -eq 0) {
    throw "未发现任何 DirectShow 摄像头，请检查设备是否连接、是否被其他程序独占。"
}

$Camera = Select-VideoDevice $Camera $devices.Video
$mic = $null
if (-not $NoAudio) {
    $mic = Select-AudioDevice $Microphone $devices.Audio $Camera
    if (-not $mic) {
        Write-Host "[devices] 未发现可用麦克风，自动关闭音频"
        $NoAudio = $true
    }
}

Write-Host "[devices] 摄像头: $Camera"
if ($NoAudio) {
    Write-Host "[devices] 麦克风: 不使用"
} else {
    Write-Host "[devices] 麦克风: $mic"
}

# --- 启动 -----------------------------------------------------------------

if (-not (Get-Process mediamtx -ErrorAction SilentlyContinue)) {
    Write-Host "[mediamtx] 启动 RTSP 服务 :8554 ..."
    Start-Process -FilePath $mtx -ArgumentList "`"$cfg`"" `
        -WorkingDirectory (Join-Path $root "bin\mediamtx") `
        -WindowStyle Hidden
    Start-Sleep -Seconds 2
} else {
    Write-Host "[mediamtx] 已在运行"
}

Write-Host "[ffmpeg] ${Width}x${Height}@$Fps -> rtsp://127.0.0.1:8554/$Stream"
Write-Host "[ffmpeg] 按 Ctrl+C 停止推流"

$audioArgs = @()
if (-not $NoAudio) {
    $audioArgs = @(
        "-f", "dshow", "-rtbufsize", "64M",
        "-i", "audio=$mic"
    )
}
$mapArgs = if ($NoAudio) {
    @("-map", "0:v", "-an")
} else {
    @("-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "64k",
      "-ar", "44100", "-ac", "2")
}

& $ffmpeg -hide_banner -loglevel warning `
    -f dshow -rtbufsize 256M -vcodec mjpeg `
    -video_size "$($Width)x$($Height)" -framerate $Fps `
    -i "video=$Camera" `
    @audioArgs `
    @mapArgs `
    -c:v $Encoder -preset veryfast -tune zerolatency `
    -profile:v main -pix_fmt yuv420p `
    -g ([int]($Fps * 2)) -keyint_min ([int]($Fps * 2)) -sc_threshold 0 `
    -b:v "$($BitrateK)k" -maxrate "$([int]($BitrateK * 1.2))k" `
    -bufsize "$([int]($BitrateK * 1.5))k" `
    -f rtsp -rtsp_transport tcp "rtsp://127.0.0.1:8554/$Stream"
