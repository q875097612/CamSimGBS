# USB Camera Simulator

把一只普通 USB 摄像头（`1080P USB Camera`）模拟成标准安防设备，同时提供 **RTSP / ONVIF / GB28181** 三种接入方式，用于对接 EasyNVR 等上级汇聚平台做联调。

## 架构

```
                         ┌── RTSP ──────→ rtsp://<IP>:8554/live
USB Camera ── ffmpeg ──→ MediaMTX
  (MJPG 1080p30)         ├── ONVIF ─────→ http://<IP>:8000/onvif/device_service
                         │                 （SOAP + WS-Discovery，媒体地址复用上述 RTSP）
                         └── GB28181 ───→ SIP 注册到上级平台，INVITE 时拉 RTSP → PS/RTP 推流
```

只做一次采集和编码，三种协议共用同一路 H.264 流。

## 目录

```
usb-camera-sim/
├─ sim_shell.py            桌面客户端（概览/预览/接入/配置/日志）
├─ bin/
│  ├─ mediamtx/            MediaMTX v1.21.4（RTSP 服务）
│  └─ easygbd/             EasyGBD 官方包（备用方案，未启用）
├─ config/
│  ├─ mediamtx.yml         RTSP 服务配置
│  ├─ onvif.json           ONVIF 设备参数
│  └─ gb28181.json         GB28181 平台参数（需填写）
├─ onvif/onvif_server.py   ONVIF Profile S 设备端（Python 标准库）
├─ gb28181/device.py       GB28181 设备端（SIP + PS/RTP）
├─ web/
│  ├─ console_server.py    Web 控制台后端（状态/启停/预览/配置/日志）
│  └─ index.html           控制台界面
├─ scripts/
│  ├─ start-shell.ps1      启动桌面外壳（无黑框）
│  ├─ start-shell.vbs      双击启动桌面外壳
│  ├─ start-all.ps1        命令行一键启动
│  ├─ stop.ps1             停止
│  ├─ 01-rtsp.ps1          仅启动 RTSP 推流（前台）
│  ├─ test_discovery.py    测试 WS-Discovery
│  ├─ click_start.ps1      EasyGBD GUI 辅助（备用）
│  └─ click_xy.ps1         鼠标点击辅助
├─ tests/mock_platform.py  本地假 GB28181 平台（闭环自测）
└─ logs/                   运行日志
```

## 依赖

`bin/` 下的两个二进制不入库（合计约 295 MB），克隆后需自行放置：

| 目录 | 内容 | 来源 |
|---|---|---|
| `bin/mediamtx/` | MediaMTX v1.21.4 | https://github.com/bluenviron/mediamtx/releases |
| `bin/easygbd/` | EasyGBD 官方设备端 | 备用方案，未启用 |

另外需要本机安装 `ffmpeg` 并加入 PATH。

## 快速开始

```powershell
cd "D:\Claude project\usb-camera-sim"

# 推荐：双击 scripts\start-shell.vbs，或执行
powershell -ExecutionPolicy Bypass -File scripts\start-shell.ps1
```

会弹出一个桌面客户端，日常操作都在这里完成：

| 页面 | 内容 |
|---|---|
| 概览 | 三协议状态、单行启停、全部启停、本机信息 |
| 预览 | 本机 RTSP 实时画面，切走自动停流 |
| 接入 | RTSP / ONVIF / 快照 / GB28181 地址，一键复制 |
| 配置 | ONVIF 与 GB28181 参数在线编辑，保存即写回 config |
| 日志 | 四路日志切换，默认自动刷新 |

窗口依赖 Python 标准库 `tkinter`，不需要额外安装。

### 托盘

程序常驻系统托盘：

| 操作 | 效果 |
|---|---|
| 关闭窗口 | 收进托盘，服务继续运行，首次会提示 |
| 双击托盘图标 | 显示主窗口 |
| 右键托盘图标 | 显示主窗口 / 启动全部 / 停止全部 / 打开网页控制台 / 退出 |

只有托盘菜单里的「退出」会停止所有服务并结束进程。Windows 11 可能把新图标折叠在任务栏的 `^` 溢出区，拖出来即可固定。

窗口依赖 Python 标准库 `tkinter`，不需要额外安装。

也可以完全用命令行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-all.ps1
powershell -ExecutionPolicy Bypass -File scripts\start-all.ps1 -WithGB28181

# 停止
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
```

Web 控制台地址：**http://127.0.0.1:8090**（控制台自身也可以用 `python -u web\console_server.py` 前台启动）。

控制台提供：

- 实时画面（MJPEG，不需要额外播放器）
- RTSP / ONVIF / GB28181 三个服务的启动、停止、重启
- 国标参数与设备参数在线编辑
- 三路运行日志切换查看

启动后本机地址（以实际网卡为准）：

| 协议 | 地址 |
|---|---|
| RTSP | `rtsp://192.168.1.201:8554/live` |
| ONVIF | `http://192.168.1.201:8000/onvif/device_service` |
| 快照 | `http://192.168.1.201:8000/snapshot.jpg` |
| GB28181 | `config\gb28181.json` 里的设备 ID / 平台参数 |

## 对接 EasyNVR

### 方式一：ONVIF（最简单）

1. EasyNVR → 设备管理 → 添加设备 → 选择 ONVIF
2. IP 填本机地址，端口填 `8000`
3. 用户名/密码留空或任意（本模拟器不校验）
4. 保存后应能自动拉取 `rtsp://<IP>:8554/live`

EasyNVR 若支持自动发现，需保证两台机器在同一网段，且放行 UDP 3702 组播。

### 方式二：GB28181（国标）

编辑 `config/gb28181.json`：

```json
{
  "server": {
    "ip": "EasyNVR 的 IP",
    "port": 5060,
    "id": "34020000002000000001",
    "domain": "3402000000"
  },
  "device": {
    "id": "34020000001320000009",
    "password": "EasyNVR 里设置的接入密码",
    "local_port": 15090
  },
  "channel": {
    "id": "34020000001310000001"
  }
}
```

然后重启 GB28181 进程：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
powershell -ExecutionPolicy Bypass -File scripts\start-all.ps1 -WithGB28181
```

设备 ID 规则：20 位，第 11–13 位 `132` 表示 IPC；通道 ID 用 `131`。EasyNVR 的 SIP 参数在「平台配置 / 国标级联」里查看。

### 方式三：RTSP

EasyNVR 添加 RTSP 拉流地址即可：`rtsp://<IP>:8554/live`。

## 配置说明

### config/onvif.json

| 字段 | 说明 |
|---|---|
| `http_port` | ONVIF HTTP 端口，默认 8000 |
| `rtsp_url` | `auto` 表示自动用 `rtsp://<本机IP>:8554/live` |
| `width/height/fps/bitrate` | 上报给平台的视频参数，需与实际流一致 |

### config/gb28181.json

| 字段 | 说明 |
|---|---|
| `server.ip/port` | 上级平台 SIP 地址 |
| `server.id/domain` | 平台 SIP ID 与域 |
| `device.id` | 本设备 20 位 ID（第 11–13 位 132） |
| `device.password` | Digest 认证密码 |
| `device.local_port` | 本地 SIP 端口，默认 15090 |
| `channel.id` | 通道 20 位 ID（第 11–13 位 131） |
| `media.rtsp_url` | `auto` = MediaMTX；也可填其他 RTSP 源 |
| `media.protocol_version` | `2016` 或 `2022`，影响 `X-GB-Ver`、SDP 字段和字符集 |
| `media.rtp_payload_size` | RTP 负载大小，默认 1200（适配 VPN/隧道 MTU） |

### 摄像头 / 麦克风名称

`scripts/01-rtsp.ps1` 顶部的 `$Camera` 和 `$Microphone` 默认值对应本机设备。换机器时用下面命令查名字：

```powershell
ffmpeg -f dshow -list_devices true -i dummy
```

## 自测

```powershell
# 1. 检查 RTSP
ffprobe -rtsp_transport tcp rtsp://127.0.0.1:8554/live

# 2. 检查 ONVIF 发现
python scripts\test_discovery.py

# 3. 检查 GB28181 全流程（本地假平台，40 秒）
python tests\mock_platform.py
# 另开一个窗口
python gb28181\device.py
```

正常时假平台会输出：

```
registered: True
RTP packets: 2995 bytes: 4022776
first PS head: 00 00 01 ba ...
OK: RTP received
```

## 常见问题

**1. 平台能看到设备但不出画面**

- 检查 Windows 防火墙是否放行 TCP 8000 / 8554、UDP 5060 / 15090 / 30000-30100。
- GB28181 的 RTP 是设备主动推到平台指定端口，确认平台 IP 可达。
- 确认 `rtsp://127.0.0.1:8554/live` 本身可播（`ffplay`）。

**2. ONVIF 自动发现不到**

WS-Discovery 依赖 UDP 3702 组播，跨网段、云服务器通常不通。直接在平台里手动填 `IP:8000`。

**3. 摄像头被其他程序占用**

OBS、微信、浏览器会议等可能独占摄像头。先关闭，或改用 `-NoAudio` 减少占用。

**4. GB28181 注册 401 后没有 200**

- `device.id`、`password`、`server.domain` 三者必须与平台一致。
- 有的平台要求 `local_port` 固定并放行 UDP。

**5. 想直接采集本机摄像头而不经过 RTSP**

`gb28181/device.py` 的 `media.rtsp_url` 可以指向任何 RTSP 源；如需直接采集 USB，可改用 `bin/easygbd` 里的 EasyGBD_Demo（官方 Windows 设备端，支持本机 Camera）。
