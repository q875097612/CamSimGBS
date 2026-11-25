# 打包 CamSimGBS 为免安装目录
#
# 产物：release\CamSimGBS-<版本>\CamSimGBS.exe
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\build.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\build.ps1 -Version 0.1.1
#
# 版本号默认取 sim_shell.py 的 APP_VERSION。
# 已存在的版本目录默认拒绝覆盖，只有显式 -Force 才会重建。

param(
    [string]$Version = "",
    [switch]$Force,
    [switch]$SkipCheck
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

function Step($text) {
    Write-Host ""
    Write-Host "==> $text"
}

# ---------------------------------------------------------------- 版本号
Step "确定版本"

if (-not $Version) {
    $m = Select-String -Path (Join-Path $root "sim_shell.py") `
        -Pattern '^APP_VERSION = "([^"]+)"'
    if (-not $m) { throw "sim_shell.py 里找不到 APP_VERSION" }
    $Version = $m.Matches[0].Groups[1].Value
}

$parts = @($Version.Split("."))
while ($parts.Count -lt 4) { $parts += "0" }
$version4 = ($parts[0..3] -join ".")

$release = Join-Path $root "release\CamSimGBS-$Version"
Write-Host "  版本    : $Version"
Write-Host "  目录    : $release"

# 备份必须放在 build 之外，PyInstaller 构建前会清空 build
$backupConfig = Join-Path $root "release\.config-backup-$Version"
$backupRecords = Join-Path $root "release\.records-backup-$Version"
if (Test-Path $release) {
    if (-not $Force) {
        throw "release\CamSimGBS-$Version 已存在。为保护调试版本，请换版本号，或加 -Force 明确覆盖"
    }
    Step "覆盖旧版本"
    # 录像属于设备存储，覆盖版本不能丢
    $oldRecords = Join-Path $release "runtime\records"
    if (Test-Path $oldRecords) {
        if (Test-Path $backupRecords) {
            Remove-Item -Recurse -Force $backupRecords
        }
        New-Item -ItemType Directory -Force -Path (Split-Path $backupRecords) | Out-Null
        Copy-Item $oldRecords $backupRecords -Recurse -Force
        Write-Host "  已备份 $(@(Get-ChildItem $backupRecords -File).Count) 个录像分片"
    }
    # 保留用户改过的配置，重建后再放回去
    $oldConfig = Join-Path $release "config"
    if (Test-Path $oldConfig) {
        if (Test-Path $backupConfig) {
            Remove-Item -Recurse -Force $backupConfig
        }
        New-Item -ItemType Directory -Force -Path (Split-Path $backupConfig) | Out-Null
        Copy-Item $oldConfig $backupConfig -Recurse -Force
    }
    Get-Process CamSimGBS -ErrorAction SilentlyContinue | Stop-Process -Force
    Get-Process mediamtx -ErrorAction SilentlyContinue | Stop-Process -Force
    Get-CimInstance Win32_Process -Filter "Name='ffmpeg.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*8554*" -or $_.CommandLine -like "*CamSimGBS*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 1000
    for ($i = 0; $i -lt 6; $i++) {
        try {
            Remove-Item -Recurse -Force $release -ErrorAction Stop
            break
        } catch {
            if ($i -eq 5) {
                throw "无法删除 $release，请先关闭正在运行的 CamSimGBS"
            }
            Start-Sleep -Milliseconds 600
        }
    }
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

# ---------------------------------------------------------------- 外部依赖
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
    Write-Host "  从 PATH 复制 ffmpeg：$sysFfmpeg"
}

# ---------------------------------------------------------------- 构建目录
Step "准备构建目录"
$build = Join-Path $root "build"
if (Test-Path $build) { Remove-Item -Recurse -Force $build }
New-Item -ItemType Directory -Force -Path $build | Out-Null

$infoPath = Join-Path $root "build_version_info.txt"
$info = @"
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=($($parts[0]), $($parts[1]), $($parts[2]), $($parts[3])),
    prodvers=($($parts[0]), $($parts[1]), $($parts[2]), $($parts[3])),
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
        StringTable(
          '080404b0',
          [StringStruct('CompanyName', 'CamSimGBS'),
           StringStruct('FileDescription', 'CamSimGBS 三协议摄像头模拟器'),
           StringStruct('FileVersion', '$version4'),
           StringStruct('InternalName', 'CamSimGBS'),
           StringStruct('OriginalFilename', 'CamSimGBS.exe'),
           StringStruct('ProductName', 'CamSimGBS'),
           StringStruct('ProductVersion', '$version4')])
      ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"@
[System.IO.File]::WriteAllText($infoPath, $info, (New-Object System.Text.UTF8Encoding($false)))

# ---------------------------------------------------------------- 打包
Step "PyInstaller 打包"
Push-Location $root
try {
    & $python -m PyInstaller "CamSimGBS.spec" --noconfirm --clean `
        --distpath (Join-Path $build "dist") --workpath $build
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }
} finally {
    Pop-Location
}

# ---------------------------------------------------------------- 组装
Step "组装发布目录"

New-Item -ItemType Directory -Force -Path (Split-Path $release) | Out-Null
Move-Item (Join-Path $build "dist\CamSimGBS") $release

New-Item -ItemType Directory -Force -Path (Join-Path $release "bin\mediamtx") | Out-Null
Copy-Item (Join-Path $mediamtxDir "*") (Join-Path $release "bin\mediamtx") -Recurse -Force

New-Item -ItemType Directory -Force -Path (Join-Path $release "bin\ffmpeg") | Out-Null
Copy-Item $ffmpeg (Join-Path $release "bin\ffmpeg") -Force

$releaseConfig = Join-Path $release "config"
New-Item -ItemType Directory -Force -Path $releaseConfig | Out-Null
if (Test-Path $backupConfig) {
    Copy-Item (Join-Path $backupConfig "*") $releaseConfig -Recurse -Force
    Remove-Item -Recurse -Force $backupConfig
    Write-Host "  已保留原有配置"
} else {
    Copy-Item (Join-Path $root "config\*.json") $releaseConfig -Force
}
Copy-Item (Join-Path $root "config\mediamtx.yml") $releaseConfig -Force

New-Item -ItemType Directory -Force -Path (Join-Path $release "logs") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $release "runtime") | Out-Null
if (Test-Path $backupRecords) {
    $recordDir = Join-Path $release "runtime\records"
    New-Item -ItemType Directory -Force -Path $recordDir | Out-Null
    Copy-Item (Join-Path $backupRecords "*") $recordDir -Recurse -Force
    Remove-Item -Recurse -Force $backupRecords
    Write-Host "  已恢复旧录像 $(@(Get-ChildItem $recordDir -File).Count) 个分片"
}

$stamp = Get-Date -Format "yyyy-MM-dd HH:mm"
$note = @"
CamSimGBS $Version
构建时间：$stamp

这是固定调试版本。后续打包会生成新的版本目录，不会覆盖这里。
"@
[System.IO.File]::WriteAllText((Join-Path $release "VERSION.txt"), $note,
    (New-Object System.Text.UTF8Encoding($true)))

# ---------------------------------------------------------------- 自检
Step "产物自检"

$exe = Join-Path $release "CamSimGBS.exe"
if (-not (Test-Path $exe)) { throw "未生成 $exe" }

$size = (Get-ChildItem $release -Recurse -File |
        Measure-Object -Property Length -Sum).Sum / 1MB

Write-Host ""
Write-Host "完成" -ForegroundColor Green
Write-Host "  版本    : $Version"
Write-Host "  目录    : $release"
Write-Host "  程序    : CamSimGBS.exe"
Write-Host ("  总大小  : {0:N0} MB" -f $size)
Write-Host ""
Write-Host "该目录已固定，后续打包不会覆盖。"
