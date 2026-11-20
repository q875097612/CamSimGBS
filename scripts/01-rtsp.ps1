# 启动 MediaMTX + 把 USB 摄像头推成 RTSP
# 用法: powershell -ExecutionPolicy Bypass -File scripts\01-rtsp.ps1
#       Ctrl+C 停止推流；MediaMTX 会在后台继续运行，用 scripts\stop.ps1 关闭

param(
    [string]$Camera     = "1080P USB Camera",
    [string]$Microphone = "麦克风 (1080P USB Camera-Audio)",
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

if (-not (Test-Path $mtx)) {
    throw "找不到 $mtx，请先下载 MediaMTX 到 bin\mediamtx"
}

# 启动 MediaMTX（如果没在跑）
if (-not (Get-Process mediamtx -ErrorAction SilentlyContinue)) {
    Write-Host "[mediamtx] 启动 RTSP 服务 :8554 ..."
    Start-Process -FilePath $mtx -ArgumentList "`"$cfg`"" `
        -WorkingDirectory (Join-Path $root "bin\mediamtx") `
        -WindowStyle Hidden
    Start-Sleep -Seconds 2
} else {
    Write-Host "[mediamtx] 已在运行"
}

Write-Host "[ffmpeg] $Camera -> 1920x1080@$Fps -> rtsp://127.0.0.1:8554/$Stream"
Write-Host "[ffmpeg] 按 Ctrl+C 停止推流"

$audioArgs = @()
if (-not $NoAudio) {
    $audioArgs = @(
        "-f", "dshow", "-rtbufsize", "64M",
        "-i", "audio=$Microphone"
    )
}
$mapArgs = if ($NoAudio) { @("-an") } else { @("-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "2") }

& ffmpeg -hide_banner -loglevel warning `
    -f dshow -rtbufsize 256M -vcodec mjpeg `
    -video_size "${Width}x${Height}" -framerate $Fps `
    -i "video=$Camera" `
    @audioArgs `
    @mapArgs `
    -c:v $Encoder -preset veryfast -tune zerolatency `
    -profile:v main -pix_fmt yuv420p `
    -g ([int]($Fps * 2)) -keyint_min ([int]($Fps * 2)) -sc_threshold 0 `
    -b:v "${BitrateK}k" -maxrate "$([int]($BitrateK * 1.2))k" -bufsize "$([int]($BitrateK * 1.5))k" `
    -f rtsp -rtsp_transport tcp "rtsp://127.0.0.1:8554/$Stream"
