# CamSimGBS

<p align="center">
  <img src="https://img.shields.io/badge/version-0.2.7-2f81f7?style=flat-square" alt="version">
  <img src="https://img.shields.io/badge/license-MIT-3fb950?style=flat-square" alt="license">
  <img src="https://img.shields.io/badge/platform-Windows%2010%20%2F%2011-6e7681?style=flat-square" alt="platform">
  <img src="https://img.shields.io/badge/GB%2FT%2028181-2016%20%2F%202022-6e7681?style=flat-square" alt="gb28181">
</p>

<p align="center">
  <a href="https://github.com/q875097612/CamSimGBS/releases/latest"><b>下载</b></a> ·
  <a href="#功能特性">功能特性</a> ·
  <a href="#界面">界面</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#许可证">许可证</a>
</p>

把一台普通电脑加一个摄像头，变成可切换两种身份的国标设备：既能模拟一台多通道 **NVR**（1 台设备挂 N 路通道），也能把每个通道拆成独立的 **IPC**（每路一台设备）。注册、心跳、目录、实时点播、历史回放、PTZ、报警和移动位置订阅一应俱全，平台侧看到的与真实设备一致。同时对外提供 RTSP 与 ONVIF，一套采集三种协议共用，不需要真实摄像机。

主要面向 **GB28181 联调** 与 **SIP / 国标平台开发测试**：平台端的设备接入、目录同步、通道切换、点播推流、回放、云台控制和订阅通知，都能在没有真实硬件的情况下跑通；出问题时可以直接查看设备侧日志，快速区分是平台解析问题还是设备应答问题。

通道接入支持两种形态：默认 **NVR 模式**（1 台设备 N 个通道，目录按字节分片下发），也可切换 **IPC 模式**（每个通道是一台独立设备，各自注册、心跳和点播）。每路来源可以不同——摄像头、图片、视频混用，通道 ID、名称、厂商、型号、安装地址和经纬度都能单独设置。

采集侧同样二合一：既能接本机真实 USB / 内置 / 虚拟摄像头，也能用图片或视频文件顶替，所以同一台机器上可以混着跑"真实摄像头一路 + 模拟画面几路"。

> 典型用途：国标平台或 SIP 服务端开发阶段缺少真实 IPC / NVR 时做设备侧联调；目录、点播、回放、云台、报警等功能回归；演示环境替代真实摄像机，用固定画面或循环视频低成本跑多路。

### 可以模拟的情况

| 模拟对象 | 可选 / 支持范围 |
|---|---|
| 设备形态 | **NVR**（1 台设备挂 N 路通道）、**IPC**（每路一台独立设备，独立注册与心跳） |
| 通道数量 | 1 ~ 8 路，可随时增删 |
| 通道来源 | 真实摄像头（USB / 内置 / 虚拟）、静态图片、视频文件，同一台机器可混用 |
| 画面复用 | 一个通道可复用另一路通道的画面（只编码一次），通道 ID / 名称 / 厂商 / 型号 / 位置仍各自独立 |
| 品牌与型号 | 设备名称 / 厂商 / 型号 / 固件 / 序列号；通道名称 / 厂商 / 型号 / 安装地址 / 经纬度 |
| 设备编号 | 设备 ID 与每个通道的通道 ID 独立设置，支持按基础 ID 自动递增 |
| 视频编码 | H.264 / H.265；硬件 `nvenc` / `qsv` / `amf` / `mf`，或软件 `libx264` / `libx265` |
| 分辨率与帧率 | 每通道独立设置（含 1080p / 720p / 540p 等预设），分辨率可自定义 |
| 码流 | 主码流 + 可选子码流，各自独立的分辨率 / 帧率 / 码率 |
| 音频 | 可开关；开启后声明 AAC 音轨，关闭则纯视频 |
| 接入协议 | RTSP、ONVIF Profile S、GB28181，三者可同时开启 |
| 国标版本 | GB/T 28181-2016、GB/T 28181-2022 |
| 信令传输 | SIP over UDP 或 TCP（TCP 长连接，适合 NAT / 隧道） |
| 认证 | ONVIF WS-Security / HTTP Basic、RTSP 取流认证，均可选开启 |
| 云台 | ONVIF PTZ、GB28181 `PTZCmd`，方向 / 变倍 / 绝对与连续移动，16 个预置位 |
| 事件与订阅 | ONVIF 事件订阅、GB28181 报警上报、移动位置订阅（`MobilePosition`） |
| 录像与回放 | 本地 NVR 分片录像、`RecordInfo` 查询、平台按时间段回放（PS/RTP） |
| 快照 | ONVIF `GetSnapshotUri` / HTTP `snapshot.jpg` |

## 功能特性

| 能力 | 说明 |
|---|---|
| **三协议同一路流** | 采集一次，RTSP / ONVIF / GB28181 同时可用；只编码主码流，打开子码流后再编一路辅流 |
| **点播共享** | 同一路流被多个通道或多个客户端同时点播时，只拉一次 RTSP、只做一次 PS 封装，各会话独立 SSRC / 端口；新会话从最近关键帧起播，带宽仍按实际点播路数 |
| **多通道混合源** | 最多 8 路，每路可选摄像头 / 图片 / 视频，可混用；每路独立分辨率、帧率、码率、编码器 |
| **画面复用** | 通道可复用另一路通道的画面，本地只采集编码一次；平台侧仍是独立通道，通道 ID、名称、厂商、型号、位置各自设置，适合模拟多个设备对准同一场景 |
| **独立通道 ID** | 每个采集通道可单独指定 20 位国标通道编码，也可按基础 ID 自动递增；支持 NVR（1 设备 N 通道）和 IPC（每通道 1 台设备）两种接入形态 |
| **硬件编码** | `nvenc → qsv → amf → mf → libx264` 自动探测，不可用自动回退 CPU；图片源预缩放，静态画面 4 路整机约 2%~4% CPU |
| **ONVIF Profile S** | 设备发现、能力查询、主/子码流、PTZ、预置位、事件订阅、快照、RTSP 认证 |
| **GB28181 全链路** | 注册/心跳、目录分片、实时点播、历史回放、`RecordInfo`、PTZCmd、预置位、移动位置订阅、报警、`ConfigDownload`，支持 2016/2022 |
| **本地录像** | 模拟 NVR 分片存储，可按容量/天数/磁盘余量清理，平台可查询与回放 |
| **桌面客户端** | 概览、实时预览监控墙、云台、链路流量、接入地址、配置、日志；常驻托盘 |
| **低干扰** | 采集进程按安装目录隔离，切换版本不会误接管旧版残留；运行时配置不入库 |

## 界面

<table>
  <tr>
    <td width="33%" valign="top"><a href="docs/images/overview.png"><img src="docs/images/overview.png" alt="概览：三协议状态与一键启停"></a></td>
    <td width="33%" valign="top"><a href="docs/images/preview.png"><img src="docs/images/preview.png" alt="实时预览：1/2/4/6/9 分屏监控墙"></a></td>
    <td width="33%" valign="top"><a href="docs/images/capture.png"><img src="docs/images/capture.png" alt="采集配置：多通道混合源、独立通道 ID"></a></td>
  </tr>
  <tr>
    <td width="33%" valign="top"><a href="docs/images/traffic.png"><img src="docs/images/traffic.png" alt="链路流量：按设备视角统计上下行"></a></td>
    <td width="33%" valign="top"><a href="docs/images/access.png"><img src="docs/images/access.png" alt="接入信息：RTSP / ONVIF / GB28181 地址一键复制"></a></td>
    <td width="33%"></td>
  </tr>
</table>

## 架构

```mermaid
flowchart LR
    SRC["采集源<br/>USB 摄像头 / 图片 / 视频<br/>（每路独立）"]
    ENC["采集编码<br/>ffmpeg + 硬件编码<br/>H.264 / H.265"]
    MTX["MediaMTX<br/>RTSP :8554<br/>live / live_N / live_sub"]
    ONVIF["ONVIF 服务<br/>SOAP :8000<br/>Profile S + PTZ + 事件"]
    GB["GB28181 服务<br/>SIP :15090<br/>PS/RTP 推流"]

    SRC --> ENC -->|"RTSP 推流"| MTX
    MTX -->|"RTSP 取流"| ONVIF
    MTX -->|"RTSP 拉流"| GB
    ONVIF -->|"SOAP + 取流地址"| UP["上级平台 / NVR / 客户端"]
    GB -->|"SIP 信令 + RTP 媒体"| UP
    MTX -->|"RTSP 直播"| UP
```

控制面与媒体面分离：ONVIF / GB28181 只负责信令和地址协商，实际画面统一由 MediaMTX 提供；GB28181 点播时，国标进程从 MediaMTX 拉 RTSP，再转成 PS/RTP 发给平台。

<details>
<summary>文本版架构图</summary>

```
                         ┌── RTSP ──────→ rtsp://<IP>:8554/live（主码流）
USB Camera / 图片 / 视频 ── ffmpeg ──→ MediaMTX
  （每路独立采集与编码）                     ├── ONVIF ─────→ http://<IP>:8000/onvif/device_service
                         │                 （SOAP + WS-Security + WS-Discovery）
                         └── GB28181 ───→ SIP 注册到上级平台，INVITE 时拉 RTSP → PS/RTP 推流
```
</details>

默认只编码主码流，配置页打开「子码流」后同一路信号再编码一路辅流，三种协议共用。

## 目录

```
CamSimGBS/
├─ sim_shell.py            桌面客户端（概览/预览/云台/链路/接入/配置/日志）
├─ core.py                 服务管理核心（启停、状态、流量汇总）
├─ paths.py                路径解析（源码运行与打包后共用）
├─ ui_tray.py              Windows 托盘图标与右键菜单
├─ CamSimGBS.spec          PyInstaller 打包配置
├─ assets/                 应用图标、侧栏 logo 与菜单图标
├─ bin/
│  └─ mediamtx/            MediaMTX v1.21.4（RTSP 服务）
├─ config/
│  └─ defaults/            默认配置模板（随仓库分发，不含本机测试数据）
│     ├─ mediamtx.yml      RTSP 服务配置
│     ├─ onvif.json        ONVIF 设备参数
│     └─ gb28181.json      GB28181 平台参数（需填写）
├─ onvif/onvif_server.py   ONVIF Profile S 设备端（含 PTZ）
├─ gb28181/
│  ├─ device.py            GB28181 设备端（SIP + PS/RTP + 回放 + DeviceControl）
│  ├─ transport.py         SIP 传输层（UDP / TCP，TCP 分帧与断线重连）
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
│  └─ 01-rtsp.ps1          仅启动 RTSP 推流（前台）
└─ logs/                   运行日志
```

## 依赖

`bin/mediamtx/` 不入库（约 90 MB），克隆后需自行放置：

| 目录 | 内容 | 来源 |
|---|---|---|
| `bin/mediamtx/` | MediaMTX v1.21.4 | https://github.com/bluenviron/mediamtx/releases |

另外需要本机安装 `ffmpeg` 并加入 PATH。

## 快速开始

```powershell
cd CamSimGBS

# 推荐：双击 scripts\start-shell.vbs，或执行
powershell -ExecutionPolicy Bypass -File scripts\start-shell.ps1
```

会弹出一个桌面客户端，日常操作都在这里完成：

| 页面 | 内容 |
|---|---|
| 概览 | 三协议状态、单行启停、全部启停、本地录像、本机信息 |
| 预览 | 本机 RTSP 实时画面，切走自动停流 |
| 云台 | ONVIF / GB28181 方向、变倍、预置位，按协议独立控制 |
| 链路 | 采集 / RTSP / ONVIF / GB28181 的实时上行、下行、连接与累计流量 |
| 接入 | RTSP 主/辅码流、ONVIF、事件、快照、账号，一键复制 |
| 配置 | 参数按分类分组；GB28181 / ONVIF / 录像三个标签；摄像头等采集设备全局切换 |
| 日志 | 四路日志切换，默认自动刷新 |

窗口依赖 Python 标准库 `tkinter`，不需要额外安装。

### 云台

- ONVIF：直接调用 `http://<IP>:8000/onvif/ptz_service`，支持方向、变倍、Absolute/Relative/ContinuousMove 和 16 个预置位。
- GB28181：平台下发 `DeviceControl/PTZCmd` 与客户端本地控制口共用同一状态机；客户端通过 `127.0.0.1:15091` 控制。
- 预置位和当前位置保存在 `runtime/`，重启服务后不丢。

### 本地录像

概览页「本地录像」可以手动开始/停止，模拟 NVR 本地存储：

- ffmpeg 从 RTSP 分片录制，默认直接复制码流，存放在 `runtime/records/`（配置页可改为任意磁盘目录），内部为 MPEG-TS。
- 平台用 `RecordInfo` 查询时返回实际存在的录像段；回放 `INVITE` 按 `u=` 或 `t=` 里的时间段读取对应文件，按 PS/RTP 推送。
- 没有录像的时间段不会出现在列表里；查询跨多段时会合并相邻分片。
- 容量上限、保留天数、磁盘满策略、最低剩余空间都会严格执行；低于最低剩余空间会停止录像。
- 录像码率可选「跟随码流」或 1/2/3/4/8 Mbps（转码），转码会占用更多 CPU。
- 停止 RTSP 或退出客户端会同时停止录像。
- 「配置 → 录像」可调整：录像模式（手动 / 全天）、码流、分片时长、存储目录、容量、保留、满盘策略、码率、最低剩余。
- 对应 `config/recording.json`：`mode`（`manual` / `always`）、`stream`（`main` / `sub`）、`segment_minutes`、`dir`、`max_gb`（0 不限）、`retention_days`（0 不清理）、`overwrite`（`true` 覆盖 / `false` 停止）、`bitrate_kbps`（0 跟随码流）、`min_free_gb`。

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
| RTSP | `rtsp://<IP>:8554/live` |
| ONVIF | `http://<IP>:8000/onvif/device_service` |
| 快照 | `http://<IP>:8000/snapshot.jpg` |
| GB28181 | `config\gb28181.json` 里的设备 ID / 平台参数 |

## 接入上级平台

三种接入方式可以同时开启，按平台支持能力任选。设备地址和当前生效的账号在客户端「接入」页可直接复制。

### 方式一：ONVIF

1. 在平台的设备管理中选择 **ONVIF** 添加设备
2. IP 填本机地址，端口填 `8000`
3. 用户名 `admin`、密码 `admin123`（可在配置页修改）
4. 保存后平台应能自动取到主码流 `rtsp://<IP>:8554/live`

设备按配置暴露主码流 Profile（默认 `Profile_Main`，分辨率为配置值）；打开「子码流」后会再暴露子码流 Profile（`Profile_Sub`），平台可用它验证主辅切换。

认证规则：

- 请求里带了 `UsernameToken` 或 HTTP Basic，凭据必须正确，否则返回 HTTP 401。
- 未带凭据时默认仍放行（方便发现与调试）；把 `auth.require` 设为 `true` 后，除设备信息类查询外全部要求认证。

平台若通过 WS-Discovery 自动发现设备，需要两台机器在同一网段，并放行 UDP 3702 组播。

### 方式二：GB28181（国标）

在「配置 → GB28181」填写平台参数，或直接编辑 `config/gb28181.json`：

```json
{
  "server": {
    "ip": "上级平台 SIP 地址",
    "port": 8116,
    "id": "34020000002000000001",
    "domain": "3402000000"
  },
  "device": {
    "id": "34020000001320000009",
    "password": "平台侧设置的接入密码",
    "local_port": 15090
  },
  "channel": {
    "id": "34020000001310000001"
  }
}
```

保存后重启 GB28181 服务（客户端里点「重启」或执行下列命令）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
powershell -ExecutionPolicy Bypass -File scripts\start-all.ps1 -WithGB28181
```

设备 ID 规则：20 位，第 11–13 位 `132` 表示 IPC；通道 ID 用 `131`。平台侧的 SIP ID、域和端口以平台配置为准。

### 方式三：RTSP

平台按 RTSP 拉流地址接入即可：`rtsp://<IP>:8554/live`（多通道为 `live_2`、`live_3` …）。

## 配置说明

### config/onvif.json

| 字段 | 说明 |
|---|---|
| `http_port` | ONVIF HTTP 端口，默认 8000 |
| `public_host` | ONVIF 对外地址，格式 `host:port` 或 `http://host:port`；留空按客户端请求的 Host 头生成 |
| `rtsp_url` | `auto` 表示自动用 `rtsp://<本机IP>:8554/live` |
| `width/height/fps/bitrate` | 主码流参数，需与实际流一致；实际设备不支持时自动降级 |
| `camera` | 采集摄像头名，`auto` 自动识别本机设备（USB/内置/虚拟/无线），留空同 `auto` |
| `microphone` | 麦克风名，`auto` 自动识别；`none` 关闭音频，设备不存在时也会自动关闭 |
| `codec` | `h264` 或 `h265`；H.265 仅用于验证编码切换，国标 2016 平台建议保持 H.264 |
| `encoder` | `auto` / `cpu` / `nvenc` / `qsv` / `amf` / `mf`，不可用时自动回退 CPU |
| `source.channels[]` | 每通道来源（`camera` / `image` / `video`）与可选覆盖参数 `width/height/fps/bitrate/codec/encoder` |
| `sub_stream.*` | 子码流开关与 `width/height/fps/bitrate`，对应 `live_sub`；默认关闭，只推主码流 |
| `audio.enabled` | 是否在 ONVIF Profile 中声明 AAC 音轨 |
| `auth.enabled` | ONVIF 凭据校验总开关 |
| `auth.username/password` | ONVIF 账号密码，默认 `admin` / `admin123` |
| `auth.require` | `true` 时，非设备信息类请求必须带凭据 |
| `rtsp_auth.enabled` | RTSP 取流认证开关，开启后 MediaMTX 要求读写账号 |
| `rtsp_auth.username/password` | RTSP 账号密码，开启后 ONVIF 返回带凭据的取流地址 |

ONVIF 的 `GetCapabilities` / `GetServices` / `GetStreamUri` / `GetSnapshotUri` / 事件订阅地址，默认按客户端本次请求的 `Host` 头拼，不写死网卡 IP。平台经 NAT、WireGuard 或其他非直连网段访问时，拿到的地址就是它刚访问成功的那个，不会出现「返回 192.168.x.x、平台连不上」的问题。`GetStreamUri` 只取 Host 里的主机部分，RTSP 端口固定 8554。WS-Discovery 的 `XAddrs` 仍用本机网卡 IP，因为组播发现只在本网段有效。

如果客户端不带 `Host`、或经过会改写 Host 的反向代理，可在配置页 ONVIF「设备信息 → 对外地址」填写 `10.88.0.3:8000`（也接受 `http://10.88.0.3:8000`），该值优先于请求头。

### config/gb28181.json

| 字段 | 说明 |
|---|---|
| `server.ip/port` | 上级平台 SIP 地址 |
| `server.id/domain` | 平台 SIP ID 与域 |
| `device.id` | 本设备 20 位 ID（第 11–13 位 132） |
| `device.password` | Digest 认证密码 |
| `device.local_port` | UDP 信令的本地监听端口，默认 15090 |
| `device.sip_transport` | 信令传输：`udp`（默认）或 `tcp`；TCP 时设备主动连平台并保持长连接，不占本地信令端口 |
| `device_mode` | 接入形态：`nvr`（1 设备 N 通道，默认）或 `ipc`（每通道 1 台独立设备） |
| `channel.id` | 通道 20 位 ID（第 11–13 位 131），多通道时末四位递增 |
| `channel.items[]` | 可选，每个通道的 `id/name/manufacturer/model/address`；长度不足时用默认值补齐 |
| `media.rtsp_url` | `auto` = MediaMTX；也可填其他 RTSP 源 |
| `media.protocol_version` | `2016` 或 `2022`，影响 `X-GB-Ver`、SDP 字段和字符集 |
| `media.rtp_payload_size` | RTP 负载大小，默认 1200（适配 VPN/隧道 MTU） |
| `media.shared_source` | 共享推流源，默认 `true`：同一路流被多通道或多客户端点播时只拉一次 RTSP；设为 `false` 退回每会话一个 ffmpeg |
| `media.ready_timeout` | 点播时等待该路出发布者的秒数，默认 `2`；采集刚重启、`live_N` 还没推上来时，超时回 `480` 而不是接受后 0 包退出 |
| `media.source_restarts` | 共享源断流后的重连次数，默认 `10`（指数退避，约 37 秒）；覆盖采集重启的十几秒空窗 |
| `device.position_capability` | 移动位置能力，`1` 表示支持，平台设备详情显示 positionCapability=1 |
| `device.longitude/latitude` | 上报的经纬度 |
| `device.position_interval` | 移动位置推送间隔秒数，默认 5 |

设备支持 `PresetQuery` 预置位查询：有预置位返回完整列表，没有则返回 `SumNum=0` 的空 `PresetList`，不会让平台等到超时。

设备接受 `SUBSCRIBE` 移动位置订阅，按 `position_interval` 周期发送 `NOTIFY`（`CmdType=MobilePosition`），经纬度随云台位置产生细微变化，便于平台验证订阅链路。

`ConfigDownload` 返回 `BasicParam`（心跳间隔/次数、`PositionCapability`）。部分平台在设备首次上线时通过该接口读取位置能力，仅靠 DeviceInfo 不够。

概览页的「已注册」来自 GB 进程写入的 `runtime/gb_state.json`，带注册有效期：注册成功才为真，服务停止、注册失败或超过有效期立即变回未注册，不再靠日志推断。

SIP 身份地址默认取「到平台的实际出网网卡地址」，多网卡 / VPN 时和设备用自身网卡对接平台一致；`config/network.json` 显式指定时以配置为准。概览页 GB28181 行显示的 `本机SIP地址:端口` 就是设备实际发给平台的地址。

`device.sip_transport` 选 `tcp` 后，设备主动连接平台 SIP 端口并保持这条长连接，平台在同一连接上回送查询、点播和云台命令，行为和真实 IPC/NVR 的「TCP 信令」一致：

- 隧道 / NAT 只需一条出站映射，不受 UDP 丢包和 MTU 分片影响，目录应答不会再因丢包整次作废。
- TCP 是字节流，按 `Content-Length` 分帧；可靠传输不再重传，但保留 32 秒事务超时（注册超时仍会降级为未注册）。
- `Via` / `Contact` 使用实际连接的本地端口，并带 `transport=tcp`。
- 连接被平台关闭后自动重连并重新注册；配置页保存后重启 GB28181 服务生效。
- 平台侧需要开启 TCP 信令。没开启时日志会显示 `TCP 连接 … 失败` 或长时间无响应，切回 `udp` 即可。

### 接入形态

`device_mode` 决定平台侧看到的是「1 台 N 通道设备」还是「N 台单通道设备」：

| 值 | 平台侧 | 设备 ID | 进程 |
|---|---|---|---|
| `nvr`（默认） | 1 台设备，N 个通道，目录按字节分片下发 | `device.id` | 1 个 |
| `ipc` | 每通道 1 台设备，各自目录只有 1 条 | 等于该通道 ID | 每通道 1 个 |

IPC 形态和真实 IPC 直连平台一致：每台设备独立注册、心跳、事务和点播，一台崩溃不影响其他。设备 N 的 UDP 端口是 `local_port + N`，本地控制口是 `control_port + N`；runtime 文件带 `_1`、`_2` 后缀，互不覆盖。

报警命令会广播给所有设备，每台只处理属于自己通道的那条。切换形态后，旧形态在平台上的设备记录不会自动消失，需要在平台删除，或等它注册超时后下线。客户端启动 GB28181 时会先清掉本安装残留的旧 GB 进程，避免新旧形态同时注册。

国标目录的通道数以 `channel.items` 为准（真实 NVR 即使某通道没接摄像头，目录里也保留这条通道）；表比采集路数少时按采集路数补足。配置页增删采集通道时会同步这张表，所以一般不会出现目录和采集不一致。手工改大 `channel.items` 后，多出的通道会显示在目录里，但没有对应采集源，点播不会有流。

### 通道表与采集路数

- 新增采集通道：自动追加一条国标目录，ID 按基础通道号递增，名称继承通道 1 并加序号。
- 删除采集通道：同步删除对应目录条目，并把通道表裁剪到当前路数。
- 只改 `onvif.json` 不经过界面时，目录仍按 `channel.items` 显示；改完建议重启 GB28181 让平台重新查询 Catalog。

实时推流对应一次平台 `INVITE`：每个通道各自一个推流线程和一个 ffmpeg 进程，不同通道可以同时点播，互不踢流；同一通道重复点播只替换自己那一路。平台发 `BYE` 时按 Call-ID 精确停止对应通道，其他通道继续发送。媒体连接被平台关闭或 RTSP 源中断时推流结束，等待平台重新点播，行为和真实国标设备一致。异常原因会写进 `logs/gb_stream.log`，`logs/gb28181.log` 里能看到「RTP 发送中断」「ffmpeg 提前退出」，每行都带通道 ID。

GB28181 平台的 `RecordInfo` 查询、`INVITE` 回放使用的是本地录像分片；实时推流与录像互不影响，录像停止不会中断直播。

### 摄像头 / 麦克风名称

`config/onvif.json` 的 `camera` / `microphone` 默认都是 `auto`：

- 自动枚举本机 DirectShow 设备，兼容 USB、内置、笔记本、虚拟（OBS 等）和无线摄像头。
- 配置的设备名在这台机器上不存在时，自动退回可用设备（真实设备优先于虚拟设备）。
- 麦克风不存在或被其他程序占用时自动降为无音频，不影响视频。
- 配置的分辨率/格式不被支持时，按「1080p MJPG → 自动格式 → 设备默认 → 无音频」逐级降级。
- 想固定设备时，把 `camera` / `microphone` 填成设备名；`microphone` 填 `none` 表示不要音频。

也可以不编辑文件，直接在客户端「配置」页顶部的「采集设备」卡片操作（三种协议共用，与 GB28181 / ONVIF 标签无关）：

- 「摄像头」「麦克风」是下拉框，列出本机所有可用设备，并标注内置 / USB / 虚拟。
- 「音频」开关控制是否采集声音；关闭后 ONVIF 也不再声明音轨，采集 ffmpeg 完全不再打开音频设备（排查 `audiodg` 内存占用时用这个开关对比）。
- 采集是常驻的，不随平台点播启停；点播只在 MediaMTX 上增加读者，不会新建音频会话。
- 虚拟源路径为空或文件已不存在（例如指向旧版本目录）时自动回退内置画面，不会让该路采集直接退出。
- 选择后立即写回 `config/onvif.json`，并自动重启 RTSP / ONVIF，不需要再点保存。
- 卡片第二行显示当前实际设备、分辨率、帧率、格式和音频状态。
- 插拔设备后点「刷新设备」重新枚举。

### 多通道采集（真实与模拟可混用）

「采集设备」卡片是一个通道列表，每路独立配置：

- 「来源」每路可选 **摄像头 / 图片 / 视频**，同一台设备上可以混用。例如通道 1 接真实摄像头，通道 2/3 放图片或视频。
- Windows 的 DirectShow 摄像头是独占的，同一时刻只有第一路能用真实设备；其他路选「摄像头」时会自动退成内置图片。
- 每路可单独覆盖分辨率、帧率、码率；选「跟随全局」则使用「视频编码」里的值。
- 「＋ 添加通道」新增的一路直接继承通道 1 的参数，不弹窗；最多 8 路。
- 通道行右侧的 ✕ 删除该路，通道 1 不能删。
- 每路对应独立 RTSP 路径：

| 通道 | 主码流 | 子码流 |
|---|---|---|
| 1 | `rtsp://<IP>:8554/live` | `live_sub` |
| N | `rtsp://<IP>:8554/live_N` | `live_sub_N` |

- GB28181 目录通道数跟随采集路数，平台可分别点播每一路；点播按 INVITE 里的通道号路由到对应流。
- 每个通道可以在通道行里单独填「国标通道 ID」（20 位数字），留空则按 GB28181 页「通道 ID」的末四位递增：
  - 单独设置的值写入 `gb28181.json` 的 `channel.items[i].id`，只影响该通道，不动基础通道号；
  - 采集页的所有修改（来源、参数、画面复用、通道 ID）先暂存在内存，点「保存并应用」才写盘；
  - 保存后才重启采集和国标服务，避免调一个参数就中断正在运行的点播；
  - 保存时会校验 ID 格式，不合法会提示，不会写入无效 ID。
- ONVIF 每路暴露一个主码流 Profile 和一个子码流 Profile：

| 通道 | 主 Profile | 子 Profile |
|---|---|---|
| 1 | `Profile_Main` | `Profile_Sub` |
| N | `Profile_ChN` | `Profile_ChN_Sub` |

- 「接入」页按通道列出主/副地址，并标注对应的 ONVIF Profile。

```json
"source": {
  "channels": [
    {"type": "camera", "path": ""},
    {"type": "image", "path": "", "width": 1280, "height": 720, "fps": 25},
    {"type": "video", "path": "D:\\demo.mp4", "loop": true, "audio": false}
  ]
}
```

图片不填 `path` 时用随包内置的 `assets/media/virtual-camera.jpg`。旧版 `"channels": 2` 的数字写法仍兼容，会自动展开成同一来源的多路。

### 编码器（硬件加速）

「配置 → ONVIF → 视频编码 → 编码器」：

| 选项 | 说明 |
|---|---|
| 自动（默认） | 按 `nvenc → qsv → amf → mf → libx264` 探测，用第一个可用的 |
| CPU | 固定 `libx264` / `libx265` |
| NVIDIA / Intel / AMD / 系统 | 指定硬件编码器，不可用时自动回退 CPU |

- 探测结果缓存在 `runtime/encoder.json`，换显卡后删掉该文件即可重新探测。
- 采集日志会写实际生效的编码器，例如 `encoder=h264_amf`。
- 本机实测（2 路 1080p30，12 逻辑核）：`libx264` 约 23% CPU，AMD AMF 约 6%。

### 图片源预缩放缓存

图片源用 `-loop 1` 播放时，ffmpeg 每一帧都会重新解码原图再做软件缩放：一张 2848x1600 的 PNG
在 720p25 下要吃掉约 1.7 个核，4 路就能把 12 线程的机器压到 80%。所以程序启动通道前会先把
图片一次性缩放到目标分辨率、存成 JPEG 放在 `runtime/source_cache/`，采集时直接读这份缓存：

- 缓存按「源图路径 + 修改时间 + 目标分辨率」命名，换图或改分辨率会自动重建，旧文件最多保留 64 份。
- 同一条采集命令实测从约 1.75 核降到 0.10 核（编码器仍是 `h264_nvenc`）。
- 缓存生成失败（图损坏、ffmpeg 不可用）会回退到原图，行为与之前一致，不影响启动。
- 预览、快照、录像、国标推流都走同一条媒体链路，自动受益。

### 实时预览（监控墙）

「预览」页支持 1 / 2 / 4 / 6 / 9 分屏：

- 每格左上角的按钮选择要看的通道，「已用」标记提示该通道已在其他格显示；允许重复。
- 切换分屏不重置已选通道，新增格子按顺序自动填通道，没有就留空。
- 每格按格子尺寸缩放，帧率按 1/2 路 6fps、4 路 5fps、6/9 路 3fps 递减；先降帧再缩放，避免对 25fps 的每一帧都做缩放。
- 同一通道放在多个格子时共用一个解码进程，帧广播给各格，不会重复拉流。
- 开启子码流时预览优先拉 `live_sub`，关闭时回退主码流 `live`。
- 帧以 PPM 原始像素交给 Tk，主线程只做拷贝，不再解压 PNG。
- 切到其他页面自动停止全部拉流，停止过程不阻塞界面。
- 分屏与每格通道保存在 `config/ui.json`，下次打开还原。

### 采集守护与故障恢复

- 采集进程异常退出后自动重启，单路最多连续 3 次，间隔 5 秒；稳定运行 60 秒后计数清零。
- 概览页显示「N 路运行」；有通道中断时显示「2 / 3 路运行 · 通道 3 恢复中」，连续失败后显示「已停止」并提供「重试」。
- 通过界面启动的采集才有守护；如果客户端启动时发现上次残留的采集进程，会自动接管并重新登记。
- 界面回调异常、线程未捕获异常、原生崩溃的堆栈都写入 `logs/shell.log` 和 `logs/crash.log`。

### 配置页参数

- 参数按「设备信息 / 视频编码 / 认证 / 子码流 / RTSP 认证」分类，GB28181 按「平台接入 / 设备参数 / 通道 / 媒体与位置」分类。
- GB28181 的「目录通道」跟随采集路数，每通道可单独设置 ID、名称、厂商、型号、安装地址，保存后重启 GB28181 生效；改通道名称后平台需要重新查询 Catalog。
- 「网络」标签可选择设备对外使用的网卡地址（默认自动）。自动模式下 RTSP / ONVIF 取默认路由网卡，GB28181 取到平台的实际出网网卡；多网卡或 VPN 时两者可能不同，保存后需重启对应服务。
- 帧率、码率使用预设档位，不需要手输；分辨率仍可自定义。
- 认证、子码流、RTSP 认证关闭时，对应的账号密码 / 子码流参数自动隐藏。子码流默认关闭，只推主码流；打开后才编码 `live_sub` 并在 ONVIF 中提供子 Profile。
- 位置不再手填经纬度：点「地图选择」打开地图，可搜索地名、拖动/缩放地图、单击选点，确定后自动回填。底图为高德（GCJ-02），写入配置时自动转换为 WGS-84。

查看本机设备名：

```powershell
ffmpeg -f dshow -list_devices true -i dummy
```

`scripts/01-rtsp.ps1` 的 `-Camera` / `-Microphone` 参数同样支持 `auto`。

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
├─ config\                首次运行从 config\defaults 复制，可直接编辑
├─ logs\
└─ runtime\
```

版本库里只提交 `config/defaults/`：`config/*.json` 和 `config/mediamtx.yml` 属于本机运行时配置
（图片路径、平台 IP、接入密码等），已在 `.gitignore` 中忽略，clone 下来不会带入别人的测试环境。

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

## 许可证

本项目以 [MIT License](LICENSE) 开源发布，可自由用于商业项目，修改、分发不受限制，保留版权声明即可。

第三方组件：

| 组件 | 许可证 |
|---|---|
| [MediaMTX](https://github.com/bluenviron/mediamtx) | MIT |
| FFmpeg | LGPL 2.1+ / GPL（以所用发行版为准） |

参与贡献前请阅读 [贡献指南](CONTRIBUTING.md) 与 [行为准则](CODE_OF_CONDUCT.md)；安全问题请按 [安全策略](SECURITY.md) 私下报告。
