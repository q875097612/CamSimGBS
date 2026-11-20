# 停止所有模拟器进程（ffmpeg / mediamtx / python）
$ErrorActionPreference = "SilentlyContinue"

foreach ($name in @("ffmpeg", "mediamtx")) {
    $procs = Get-Process $name -ErrorAction SilentlyContinue
    if ($procs) {
        $procs | Stop-Process -Force
        Write-Host "已停止 $name ($($procs.Count) 个进程)"
    }
}

# 只停本项目启动的 python 服务，避免误杀其他 Python 程序
# 不杀 sim_shell.py 本身，保留窗口让用户自己关闭
$root = Split-Path -Parent $PSScriptRoot
Get-CimInstance Win32_Process |
    Where-Object {
        ($_.Name -eq "python.exe" -or $_.Name -eq "pythonw.exe") -and
        $_.CommandLine -like "*$root*" -and
        $_.CommandLine -notlike "*sim_shell.py*"
    } |
    ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force
        Write-Host "已停止 $($_.Name) PID $($_.ProcessId)"
    }
