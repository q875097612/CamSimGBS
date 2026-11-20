# 放行模拟器所需端口（需要管理员权限）
# 用法：右键“以管理员身份运行 PowerShell”，然后执行本脚本

$ErrorActionPreference = "Stop"

$rules = @(
    @{ Name = "CamSimGBS-RTSP";      Proto = "TCP"; Ports = "8554" },
    @{ Name = "CamSimGBS-ONVIF";     Proto = "TCP"; Ports = "8000" },
    @{ Name = "CamSimGBS-ONVIF-Disc";Proto = "UDP"; Ports = "3702" },
    @{ Name = "CamSimGBS-GB28181";   Proto = "UDP"; Ports = "15090" },
    @{ Name = "CamSimGBS-GB28181-RTP";Proto = "UDP"; Ports = "30000-30100" }
)

foreach ($r in $rules) {
    $existing = Get-NetFirewallRule -DisplayName $r.Name -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Host "已存在: $($r.Name)"
        continue
    }
    New-NetFirewallRule -DisplayName $r.Name -Direction Inbound `
        -Protocol $r.Proto -LocalPort $r.Ports -Action Allow -Profile Any | Out-Null
    Write-Host "已添加: $($r.Name) $($r.Proto)/$($r.Ports)"
}

Write-Host ""
Write-Host "完成。如果 EasyNVR 在另一台机器，请确认本机网络类型为“专用网络”或规则已应用到当前配置文件。"
