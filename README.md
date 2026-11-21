# CamSimGBS

把一只普通 USB 摄像头（`1080P USB Camera`）模拟成标准安防设备，同时提供 **RTSP / ONVIF / GB28181** 三种接入方式，用于对接 EasyNVR 等上级汇聚平台做联调。

## 架构

```
                         ┌── RTSP ──────→ rtsp://<IP>:8554/live（主码流）
USB Camera ── ffmpeg ──→ MediaMTX        rtsp://<IP>:8554/live_sub（子码流）
  (MJPG 1080p30)         ├── ONVIF ─────→ http://<IP>:8000/onvif/device_service
                         │                 （SOAP + WS-Security + WS-Discovery）
                         └── GB28181 ───→ SIP 注册到上级平台，INVITE 时拉 RTSP → PS/RTP 推流
```

只做一次采集，同一路信号编码出主、辅两路 H.264/H.265，三种协议共用。

## 目录

```
usb-camera-sim/
├─ sim_shell.py            桌面客户端（概览/预览/云台/链路/接入/配置/日志）
├─ core.py                 服务管理核心（启停、状态、流量汇总）
├─ paths.py                路径解析（源码运行与打包后共用）
├─ ui_tray.py              Windows 托盘图标与右键菜单
├─ CamSimGBS.spec          PyInstaller 打包配置
├─ assets/                 应用图标、侧栏 logo 与菜单图标
├─ bin/
│  ├─ mediamtx/            MediaMTX v1.21.4（RTSP 服务）
│  └─ easygbd/             EasyGBD 官方包（备用方案，未启用）
├─ config/
│  ├─ mediamtx.yml         RTSP 服务配置
│  ├─ onvif.json           ONVIF 设备参数
│  └─ gb28181.json         GB28181 平台参数（需填写）
├─ onvif/onvif_server.py   ONVIF Profile S 设备端（含 PTZ）
├─ gb28181/
│  ├─ device.py            GB28181 设备端（SIP + PS/RTP + 回放 + DeviceControl）
│  └─ ptz.py               国标 PTZCmd 解析与云台状态机
├─ runtime/                运行期状态（云台位置、预置位、流量，自动生成）
├─ scripts/
│  ├─ build.ps1            打包 release/CamSimGBS-<版本>
│  ├─ make_icon.py         由 SVG 生成 icon.ico 与侧栏 logo
│  ├─ make_nav_icons.py    由菜单 SVG 生成两色多尺寸图标
│  ├─ make_ui_icons.py     由界面 SVG 生成图标与加载动画
│  ├─ start-shell.ps1      启动桌面外壳（无黑框）
│  ├─ start-shell.vbs      双击启动桌面外壳
│  ├─ start-all.ps1        命令行一键启动
│  ├─ stop.ps1             停止
│  ├─ 01-rtsp.ps1          仅启动 RTSP 推流（前台）
│  ├─ test_discovery.py    测试 WS-Discovery
│  ├─ shot-page.ps1        按页面截图自检
│  ├─ click_start.ps1      EasyGBD GUI 辅助（备用）
│  └─ click_xy.ps1         鼠标点击辅助
├─ tests/
│  ├─ mock_platform.py     本地假 GB28181 平台（闭环自测）
│  ├─ test_ptz.py          云台与流量回归自测
│  ├─ test_playback.py     回放与 DeviceControl 端到端自测
│  └─ test_defects.py      认证、双码流、音频/事件、国标预置位回归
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
| 云台 | ONVIF / GB28181 方向、变倍、预置位，按协议独立控制 |
| 链路 | 采集 / RTSP / ONVIF / GB28181 的实时上行、下行、连接与累计流量 |
| 接入 | RTSP 主/辅码流、ONVIF、事件、快照、账号，一键复制 |
| 配置 | ONVIF 与 GB28181 参数在线编辑，保存即写回 config |
| 日志 | 四路日志切换，默认自动刷新 |

窗口依赖 Python 标准库 `tkinter`，不需要额外安装。

### 云台

- ONVIF：直接调用 `http://<IP>:8000/onvif/ptz_service`，支持方向、变倍、Absolute/Relative/ContinuousMove 和 16 个预置位。
- GB28181：平台下发 `DeviceControl/PTZCmd` 与客户端本地控制口共用同一状态机；客户端通过 `127.0.0.1:15091` 控制。
- 预置位和当前位置保存在 `runtime/`，重启服务后不丢。

### 链路流量

按设备视角统计：**上行 = 设备发出，下行 = 设备接收**。

| 通路 | 数据来源 |
|---|---|
| 摄像头采集 | MediaMTX 的 `inboundBytes` |
| RTSP 下发 | MediaMTX 的 `outboundBytes` 与读者数 |
| ONVIF | `runtime/onvif_traffic.json`（HTTP 请求/响应字节） |
| GB28181 | `runtime/gb_traffic.json`（SIP + PS/RTP 字节） |

### 托盘

程序常驻系统托盘：

| 操作 | 效果 |
|---|---|
| 关闭窗口 | 收进托盘，服务继续运行，首次会提示 |
| 双击托盘图标 | 显示主窗口 |
| 右键托盘图标 | 显示主窗口 / 启动全部 / 停止全部 / 打开日志目录 / 退出 |

只有托盘菜单里的「退出」会停止所有服务并结束进程。Windows 11 可能把新图标折叠在任务栏的 `^` 溢出区，拖出来即可固定。

窗口依赖 Python 标准库 `tkinter`，不需要额外安装。

也可以完全用命令行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-all.ps1
powershell -ExecutionPolicy Bypass -File scripts\start-all.ps1 -WithGB28181

# 停止
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
```

客户端是唯一入口，不再提供 Web 控制台，也不再监听 8090。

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
3. 用户名 `admin`、密码 `admin123`（在配置页可改）
4. 保存后应能自动拉取主码流 `rtsp://<IP>:8554/live`

设备返回两个 Profile：`MainStream`（1920×1080）与 `SubStream`（640×360），平台可用子码流验证主辅切换。

认证规则：

- 请求里带了 `UsernameToken` 或 HTTP Basic，凭据必须正确，否则返回 HTTP 401。
- 未带凭据时默认仍放行（方便发现与调试）；把 `auth.require` 设为 `true` 后，除设备信息类查询外全部要求认证。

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
| `width/height/fps/bitrate` | 主码流参数，需与实际流一致 |
| `codec` | `h264` 或 `h265`；H.265 仅用于验证编码切换，国标 2016 平台建议保持 H.264 |
| `sub_stream.*` | 子码流开关与 `width/height/fps/bitrate`，对应 `live_sub` |
| `audio.enabled` | 是否在 ONVIF Profile 中声明 AAC 音轨 |
| `auth.enabled` | ONVIF 凭据校验总开关 |
| `auth.username/password` | ONVIF 账号密码，默认 `admin` / `admin123` |
| `auth.require` | `true` 时，非设备信息类请求必须带凭据 |
| `rtsp_auth.enabled` | RTSP 取流认证开关，开启后 MediaMTX 要求读写账号 |
| `rtsp_auth.username/password` | RTSP 账号密码，开启后 ONVIF 返回带凭据的取流地址 |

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
| `device.position_capability` | 移动位置能力，`1` 表示支持，平台设备详情显示 positionCapability=1 |
| `device.longitude/latitude` | 上报的经纬度 |
| `device.position_interval` | 移动位置推送间隔秒数，默认 5 |

设备支持 `PresetQuery` 预置位查询：有预置位返回完整列表，没有则返回 `SumNum=0` 的空 `PresetList`，不会让平台等到超时。

设备接受 `SUBSCRIBE` 移动位置订阅，按 `position_interval` 周期发送 `NOTIFY`（`CmdType=MobilePosition`），经纬度随云台位置产生细微变化，便于平台验证订阅链路。

`ConfigDownload` 返回 `BasicParam`（心跳间隔/次数、`PositionCapability`）。wvp 等平台在设备首次上线时通过该接口读取位置能力，仅靠 DeviceInfo 不够。

概览页的「已注册」来自 GB 进程写入的 `runtime/gb_state.json`，带注册有效期：注册成功才为真，服务停止、注册失败或超过有效期立即变回未注册，不再靠日志推断。

### 摄像头 / 麦克风名称

`scripts/01-rtsp.ps1` 顶部的 `$Camera` 和 `$Microphone` 默认值对应本机设备。换机器时用下面命令查名字：

```powershell
ffmpeg -f dshow -list_devices true -i dummy
```

## 打包

生成免安装目录，目标机不需要装 Python。

```powershell
# 按 sim_shell.py 里的 APP_VERSION 打包
powershell -ExecutionPolicy Bypass -File scripts\build.ps1

# 指定版本
powershell -ExecutionPolicy Bypass -File scripts\build.ps1 -Version 0.1.1
```

产物在 `release\CamSimGBS-<版本>\`，双击 `CamSimGBS.exe` 运行。**已存在的版本目录默认不覆盖**，需要重建时显式加 `-Force`，避免迭代版本冲掉用于联调的固定版本。

```
release\CamSimGBS-0.1.0\
├─ CamSimGBS.exe          客户端
├─ VERSION.txt            版本与构建时间
├─ _internal\             Python 运行时与 Tk
├─ bin\
│  ├─ mediamtx\           RTSP 服务
│  └─ ffmpeg\ffmpeg.exe   采集、预览、快照、国标推流共用
├─ config\                首次运行自动生成，可直接编辑
├─ logs\
└─ runtime\
```

打包前提：

- 安装 PyInstaller：`python -m pip install pyinstaller`
- 准备好 `bin\mediamtx\mediamtx.exe`
- `ffmpeg` 优先用 `bin\ffmpeg\ffmpeg.exe`，没有则从 PATH 复制一份
- 图标已生成在 `assets/`；改图标后先运行 `python scripts\make_icon.py`
- 菜单图标改版后运行 `python scripts\make_nav_icons.py`（需要 `pip install svgpathtools`）

版本号只有一个来源：`sim_shell.py` 的 `APP_VERSION`，exe 文件属性与侧栏显示都取自它。

打包后 `sys.executable` 指向客户端自身，所以 ONVIF / GB28181 服务进程由 `CamSimGBS.exe --service onvif|gb28181` 自调启动；配置、日志、运行状态都写入 exe 所在目录，不会落到临时解包目录。

命令行兜底（给脚本和自检用，不占界面入口）：

```powershell
CamSimGBS.exe --start-all
CamSimGBS.exe --stop-all
CamSimGBS.exe --page=traffic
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

# 4. 云台与流量回归（需要服务已启动）
python tests\test_ptz.py
python tests\test_ptz.py --unit   # 只跑解析和状态机

# 5. 认证、双码流、音频/事件、国标预置位回归
python tests\test_defects.py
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

**2.1 ONVIF 返回 401**

默认账号是 `admin` / `admin123`，可在配置页修改。平台里填了错误密码会直接收到 401，这是预期行为。若平台第一步匿名查询也失败，检查 `auth.require` 是否为 `true`。

**3. 摄像头被其他程序占用**

OBS、微信、浏览器会议等可能独占摄像头。先关闭，或改用 `-NoAudio` 减少占用。

**4. GB28181 注册 401 后没有 200**

- `device.id`、`password`、`server.domain` 三者必须与平台一致。
- 有的平台要求 `local_port` 固定并放行 UDP。

**5. 想直接采集本机摄像头而不经过 RTSP**

`gb28181/device.py` 的 `media.rtsp_url` 可以指向任何 RTSP 源；如需直接采集 USB，可改用 `bin/easygbd` 里的 EasyGBD_Demo（官方 Windows 设备端，支持本机 Camera）。
