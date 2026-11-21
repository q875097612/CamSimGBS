# 打包 CamSimGBS 为免安装目录
#
# 产物：dist\CamSimGBS\CamSimGBS.exe
# 用法：powershell -ExecutionPolicy Bypass -File scripts\build.ps1
param(
    [switch]$SkipCheck
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$dist = Join-Path $root "dist\CamSimGBS"

function Step($text) {
    Write-Host ""
    Write-Host "==> $text"
}

# ---------------------------------------------------------------- 环境检查
Step "检查环境"

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) { throw "未找到 python，请先安装 Python 3.11+" }

& $python -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "缺少 PyInstaller：python -m pip install pyinstaller"
}

if (-not $SkipCheck) {
    & $python -m py_compile (Join-Path $root "sim_shell.py")
    if ($LASTEXITCODE -ne 0) { throw "sim_shell.py 编译失败" }
}

# ---------------------------------------------------------------- 依赖二进制
Step "检查外部依赖"

$mediamtxDir = Join-Path $root "bin\mediamtx"
$mediamtx = Join-Path $mediamtxDir "mediamtx.exe"
if (-not (Test-Path $mediamtx)) {
    throw "缺少 $mediamtx，请按 README 放入 MediaMTX"
}

$ffmpegDir = Join-Path $root "bin\ffmpeg"
$ffmpeg = Join-Path $ffmpegDir "ffmpeg.exe"
if (-not (Test-Path $ffmpeg)) {
    $sysFfmpeg = (Get-Command ffmpeg -ErrorAction SilentlyContinue).Source
    if (-not $sysFfmpeg) {
        throw "缺少 ffmpeg：放到 bin\ffmpeg\ffmpeg.exe，或加入 PATH 后重试"
    }
    New-Item -ItemType Directory -Force -Path $ffmpegDir | Out-Null
    Copy-Item $sysFfmpeg $ffmpeg -Force
    Write-Host "从 PATH 复制 ffmpeg：$sysFfmpeg"
}

# ---------------------------------------------------------------- 清理
Step "清理旧产物"
# 关闭正在运行的旧版本，避免占用 dist 里的文件
Get-Process CamSimGBS -ErrorAction SilentlyContinue | Stop-Process -Force
Get-Process mediamtx -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Milliseconds 800

foreach ($path in @("build", "dist")) {
    $full = Join-Path $root $path
    if (Test-Path $full) {
        try {
            Remove-Item -Recurse -Force $full
        } catch {
            throw "无法删除 $full，请先关闭正在运行的 CamSimGBS，或把项目移出占用中的目录"
        }
    }
}

# ---------------------------------------------------------------- 打包
Step "PyInstaller 打包"
Push-Location $root
try {
    & $python -m PyInstaller "CamSimGBS.spec" --noconfirm --clean `
        --distpath "dist" --workpath "build"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }
} finally {
    Pop-Location
}

# ---------------------------------------------------------------- 外置文件
Step "布置外置依赖与配置"

New-Item -ItemType Directory -Force -Path (Join-Path $dist "bin\mediamtx") | Out-Null
Copy-Item (Join-Path $mediamtxDir "*") (Join-Path $dist "bin\mediamtx") -Recurse -Force

New-Item -ItemType Directory -Force -Path (Join-Path $dist "bin\ffmpeg") | Out-Null
Copy-Item $ffmpeg (Join-Path $dist "bin\ffmpeg") -Force

$distConfig = Join-Path $dist "config"
New-Item -ItemType Directory -Force -Path $distConfig | Out-Null
Copy-Item (Join-Path $root "config\*.json") $distConfig -Force
Copy-Item (Join-Path $root "config\mediamtx.yml") $distConfig -Force

New-Item -ItemType Directory -Force -Path (Join-Path $dist "logs") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $dist "runtime") | Out-Null

# ---------------------------------------------------------------- 自检
Step "产物自检"

$exe = Join-Path $dist "CamSimGBS.exe"
if (-not (Test-Path $exe)) { throw "未生成 $exe" }

$size = (Get-ChildItem $dist -Recurse -File |
        Measure-Object -Property Length -Sum).Sum / 1MB
$version = (Get-Item $exe).VersionInfo.FileVersion

Write-Host ""
Write-Host "完成" -ForegroundColor Green
Write-Host "  目录    : $dist"
Write-Host "  程序    : CamSimGBS.exe"
Write-Host "  版本    : $version"
Write-Host ("  总大小  : {0:N0} MB" -f $size)
Write-Host ""
Write-Host "双击 CamSimGBS.exe 即可运行；配置、日志、运行状态都在该目录内。"
