# 贡献指南

感谢关注 CamSimGBS。欢迎提交问题反馈、功能建议和代码改进。

## 反馈问题

提交 Issue 前请先搜索是否已有相同问题，并尽量附上：

- CamSimGBS 版本（窗口标题或 `VERSION.txt`）
- Windows 版本、显卡型号（使用硬件编码时）
- 复现步骤、期望结果和实际结果
- 相关日志：`logs\shell.log`、`logs\ffmpeg.log`、`logs\onvif.log`、`logs\gb28181.log`
- 涉及的协议（RTSP / ONVIF / GB28181）及平台类型

请勿在 Issue 中粘贴真实密码、公网 IP、设备序列号等敏感信息。

## 提交代码

1. Fork 本仓库并从 `main` 创建分支
2. 保持改动聚焦，一个提交解决一个问题
3. 提交前自检：
   - `python -m py_compile sim_shell.py core.py onvif\onvif_server.py gb28181\device.py`
   - 本地启动客户端，确认三个协议服务能正常启停
   - 涉及媒体链路时，用 VLC 或 ffplay 拉流验证画面
4. 提交信息使用 `feat:` / `fix:` / `docs:` / `perf:` / `chore:` 前缀
5. 发起 Pull Request，说明改动内容和验证方式

## 代码约定

- Python 3.11+，仅使用标准库；不引入新的第三方依赖
- 中文注释，说明「为什么」而不是「做了什么」
- 协议实现以 GB/T 28181-2016 / 2022 与 ONVIF Profile S 为准
- 不要提交本机配置、日志、录像和 `bin/` 下的二进制

## 许可证

提交的代码默认按本仓库的 MIT 许可证发布。
