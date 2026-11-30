#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CamSimGBS - GB/T 28181 设备端（IPC 模拟）

实现内容：
  - SIP REGISTER（Digest 认证）+ 周期刷新
  - Keepalive 心跳
  - Catalog / DeviceInfo / DeviceStatus 查询应答
  - INVITE 实时点播 -> 从 MediaMTX 拉 RTSP，转 PS over RTP 推给平台
  - BYE 停止推流

媒体链路：ffmpeg 读 rtsp://127.0.0.1:8554/live，输出 MPEG-PS 到 stdout，
Python 按 1400 字节切块加 RTP 头发给平台。纯视频（H.264），符合 GB28181 常见要求。
"""
import hashlib
import json
import os
import queue
import random
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(HERE)
for _p in (HERE, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:  # 包导入（打包后与 --service 分流）
    from .ptz import PtzController, parse_ptz_cmd  # noqa: F401
    from . import alarm as alarm_mod
    from . import transport as sip_transport
except ImportError:  # 直接运行脚本
    from ptz import PtzController, parse_ptz_cmd  # noqa: F401,E402
    import alarm as alarm_mod  # noqa: E402
    import transport as sip_transport  # noqa: E402

import paths  # noqa: E402

CONFIG_PATH = (os.environ.get("USB_SIM_GB_CONFIG")
               or os.path.join(paths.CONFIG_DIR, "gb28181.json"))
LOG_DIR = paths.LOG_DIR
RUNTIME_DIR = paths.RUNTIME_DIR

paths.ensure_config()

# pythonw 与打包后的无窗口进程里，子进程不能弹控制台
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def log(*args):
    line = time.strftime("%H:%M:%S ") + " ".join(str(a) for a in args)
    print(line)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "gb28181.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


with open(CONFIG_PATH, "r", encoding="utf-8-sig") as _f:
    CFG = json.load(_f)

SERVER_IP = CFG["server"]["ip"]
SERVER_PORT = int(CFG["server"]["port"])
SERVER_ID = CFG["server"]["id"]
DOMAIN = CFG["server"]["domain"]

DEV = CFG["device"]
DEVICE_ID = DEV["id"]
PASSWORD = DEV["password"]
# 接入形态：nvr = 一个设备带 N 个通道；ipc = 每个通道一台独立设备。
# IPC 形态由客户端为每路起一个进程，用环境变量告诉本进程是哪一路。
DEVICE_MODE = str(CFG.get("device_mode") or "nvr").lower()
_IPC_ENV = os.environ.get("USB_SIM_GB_CHANNEL_INDEX", "")
try:
    IPC_INDEX = int(_IPC_ENV) if _IPC_ENV != "" else None
except ValueError:
    IPC_INDEX = None
if IPC_INDEX is not None and IPC_INDEX < 0:
    IPC_INDEX = None
IPC_MODE = IPC_INDEX is not None
LOCAL_PORT = int(os.environ.get("USB_SIM_GB_LOCAL_PORT")
                 or DEV.get("local_port", 15090))
# 信令传输：udp（设备监听端口，平台回包）或 tcp（设备主动连平台并保持长连接）。
# 真实 IPC/NVR 的 GB28181 配置项里就是这一对单选。
SIP_TRANSPORT = str(DEV.get("sip_transport", "udp") or "udp").lower()
if SIP_TRANSPORT not in ("udp", "tcp"):
    SIP_TRANSPORT = "udp"
REGISTER_EXPIRE = int(DEV.get("register_expire", 3600))
# 平台可能在 200 OK 里给出不同的有效期，按实际值刷新
register_expires = REGISTER_EXPIRE
HEARTBEAT = int(DEV.get("heartbeat", 60))
# 部分平台只在心跳参数与库中默认值（60s/3 次）不同时，才把 BasicParam 里的
# PositionCapability 写回设备；默认给 5 次以触发该更新。
HEARTBEAT_COUNT = max(1, int(DEV.get("heartbeat_count", 5)))
# 设备是否支持移动位置订阅（0/1），平台据此显示 positionCapability
POSITION_CAPABILITY = 1 if int(DEV.get("position_capability", 1)) else 0
LONGITUDE = DEV.get("longitude", 116.397128)
LATITUDE = DEV.get("latitude", 39.916527)
POSITION_INTERVAL = max(1, int(DEV.get("position_interval", 5)))

CH = CFG["channel"]
CHANNEL_ID = CH["id"]
CHANNEL_NAME = CH.get("name", "USB Camera")
# 目录里的默认通道名用原始值；IPC 形态会把 CHANNEL_ID/CHANNEL_NAME 换成该路自己的
BASE_CHANNEL_ID = CHANNEL_ID
BASE_CHANNEL_NAME = CHANNEL_NAME


def _ipc_index_id(index):
    """第 index 路（0 起）在 IPC 形态下的设备 ID：设备自己就是通道。"""
    items = CH.get("items") or []
    if isinstance(items, list) and 0 <= index < len(items):
        cid = str((items[index] or {}).get("id") or "").strip()
        if cid:
            return cid
    prefix = str(BASE_CHANNEL_ID)[:-4]
    try:
        base = int(str(BASE_CHANNEL_ID)[-4:])
    except ValueError:
        base = 1
    return f"{prefix}{base + index:04d}"


if IPC_MODE:
    # 独立设备形态：设备 ID 等于自己的通道 ID，和多数 IPC 的实际行为一致
    DEVICE_ID = _ipc_index_id(IPC_INDEX)
    over = ((CH.get("items") or [])[IPC_INDEX]
            if 0 <= IPC_INDEX < len(CH.get("items") or []) else {})
    CHANNEL_ID = DEVICE_ID
    CHANNEL_NAME = str((over or {}).get("name") or CHANNEL_NAME)

# 目录/录像应答按整包字节分片：UDP 报文超过路径 MTU 会被整包丢弃
CATALOG_LIMIT = CFG.get("catalog") or {}
CATALOG_BATCH_BYTES = int(CATALOG_LIMIT.get("batch_bytes", 1200) or 0)
CATALOG_BATCH_ITEMS = int(CATALOG_LIMIT.get("batch_items", 0) or 0)
RECORD_BATCH_BYTES = 1200

# --------------------------------------------------------------------------
# 报警与品牌画像
# --------------------------------------------------------------------------
ALARM_PATH = os.path.join(paths.CONFIG_DIR, "alarm.json")
ALARM_DEFAULT = {
    "enabled": True,
    "armed": True,
    "profile": "generic_ipc",
    "channels": 0,
    "loop_interval": 30,
}


def _load_alarm_cfg():
    data = dict(ALARM_DEFAULT)
    try:
        with open(ALARM_PATH, "r", encoding="utf-8-sig") as f:
            loaded = json.load(f) or {}
        if isinstance(loaded, dict):
            data.update(loaded)
    except (OSError, ValueError):
        pass
    return data


ALARM_CFG = _load_alarm_cfg()
ALARM_KINDS = {}
ALARM_KINDS.update(
    {k: ("video", v[0], v[1]) for k, v in alarm_mod.VIDEO_TYPES.items()})
ALARM_KINDS.update(
    {k: ("device", v[0], v[1], v[2]) for k, v in alarm_mod.DEVICE_TYPES.items()})
ALARM_STATE = {
    "enabled": bool(ALARM_CFG.get("enabled", True)),
    "armed": bool(ALARM_CFG.get("armed", True)),
    "last": None,
    "sent": 0,
}
ALARM_LOOP = {"enabled": False, "interval": 30, "type": "motion",
              "priority": 1, "device_id": ""}


def _profile():
    return alarm_mod.profile(str(ALARM_CFG.get("profile") or "generic_ipc"))


def _media_channels():
    """采集路数：列表按实际通道数，单路摄像头返回 0 沿用报警配置。"""
    try:
        with open(os.path.join(paths.CONFIG_DIR, "onvif.json"),
                  "r", encoding="utf-8-sig") as f:
            src = (json.load(f) or {}).get("source") or {}
    except (OSError, ValueError):
        return 0
    raw = src.get("channels")
    if isinstance(raw, list):
        return max(1, min(8, len(raw)))
    try:
        count = int(raw or 1)
    except (TypeError, ValueError):
        count = 1
    if count > 1:
        return min(8, count)
    if str(src.get("type") or "camera").lower() == "camera":
        return 0
    return 1


def _global_channel_count():
    """整机通道数。

    channel.items 是设备声明的通道表，NVR 的通道数应固定为表里的条数
    （没接摄像头也保留这条通道）；表比实际采集少时再按采集路数补足。
    这样删过采集通道但通道表没同步时，平台仍能看到完整通道列表。
    """
    media = _media_channels()
    items = (CH or {}).get("items") or []
    count = len(items) if isinstance(items, list) else 0
    count = max(count, media or 0)
    if count:
        return max(1, min(64, count))
    prof = _profile()
    try:
        count = int(ALARM_CFG.get("channels") or 0)
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        count = int(prof.get("channels", 1))
    return max(1, min(64, count))


def channel_count():
    """本进程负责的通道数：IPC 形态每台设备只有一个通道。"""
    return 1 if IPC_MODE else _global_channel_count()


def _default_channel_ids(count):
    """基础通道号按末四位递增。"""
    if count <= 1:
        return [BASE_CHANNEL_ID]
    prefix = BASE_CHANNEL_ID[:-4]
    try:
        base = int(BASE_CHANNEL_ID[-4:])
    except ValueError:
        base = 1
    return [f"{prefix}{base + i:04d}" for i in range(count)]


def _global_channel_ids():
    """整机通道号：通道表里的 ID 优先，缺的位置按基础通道号递增补足。"""
    count = _global_channel_count()
    ids = _default_channel_ids(count)
    items = (CH or {}).get("items") or []
    if isinstance(items, list):
        for index, item in enumerate(items[:count]):
            cid = str((item or {}).get("id") or "").strip()
            if cid:
                ids[index] = cid
    return ids


def channel_ids():
    """本进程对外声明的通道号：IPC 形态就是设备自己的 ID。"""
    return [DEVICE_ID] if IPC_MODE else _global_channel_ids()


def _global_channel_items():
    """目录里每个通道的 ID、名称、厂商、型号、安装地址、经纬度。"""
    ids = _global_channel_ids()
    overrides = (CH or {}).get("items") or []
    manufacturer, model, _firmware = _device_identity()
    device_lon = DEV.get("longitude")
    device_lat = DEV.get("latitude")
    out = []
    for index, cid in enumerate(ids):
        over = {}
        if isinstance(overrides, list) and index < len(overrides):
            over = overrides[index] or {}
        name = str(over.get("name") or "").strip()
        if not name:
            name = (BASE_CHANNEL_NAME if len(ids) == 1
                    else f"{BASE_CHANNEL_NAME} {index + 1}")
        # 通道没单独设位置时跟随设备位置，和真实 NVR 一致
        try:
            lon = float(over.get("longitude", device_lon))
            lat = float(over.get("latitude", device_lat))
        except (TypeError, ValueError):
            lon = float(device_lon or 0)
            lat = float(device_lat or 0)
        out.append({
            "id": cid,
            "name": name,
            "manufacturer": str(over.get("manufacturer") or manufacturer),
            "model": str(over.get("model") or model),
            "address": str(over.get("address") or "Address"),
            "longitude": lon,
            "latitude": lat,
        })
    return out


def channel_items():
    """本进程要上目录的通道：IPC 形态只有自己这一条。"""
    items = _global_channel_items()
    if IPC_MODE:
        return [items[min(IPC_INDEX, len(items) - 1)]]
    return items


def _channel_from_request(msg, media):
    """从 INVITE 的 Request-URI 或 SDP u= 识别点播的是哪个通道。"""
    ids = channel_ids()
    text = f"{msg.get('start') or ''} {media.get('url') or ''}"
    for cid in ids:
        if cid and cid in text:
            return cid
    return ids[0]


def _capture_reuse(index):
    """采集侧画面复用链：返回该通道真正使用的采集索引。

    复用只影响取哪一路流，通道号、名称、厂商、型号、位置仍按本通道的
    目录项上报，平台侧看到的是两类独立通道。
    """
    try:
        with open(os.path.join(paths.CONFIG_DIR, "onvif.json"),
                  "r", encoding="utf-8-sig") as f:
            channels = ((json.load(f) or {}).get("source") or {}).get("channels")
    except (OSError, ValueError):
        return index
    if not isinstance(channels, list):
        return index
    seen = set()
    while 0 <= index < len(channels) and index not in seen:
        seen.add(index)
        try:
            reuse = int((channels[index] or {}).get("reuse"))
        except (TypeError, ValueError):
            break
        if not 0 <= reuse < len(channels):
            break
        index = reuse
    return index


def _channel_stream_path(channel_id):
    """通道对应的 MediaMTX 路径；第一路沿用 live。

    IPC 形态下每台设备只管自己那一路，必须用全局索引找流；
    用本进程的单通道列表会永远算出 live。
    """
    if IPC_MODE:
        index = IPC_INDEX
    else:
        ids = _global_channel_ids()
        try:
            index = ids.index(channel_id)
        except ValueError:
            index = 0
    index = _capture_reuse(index)
    return "live" if index <= 0 else f"live_{index + 1}"


def alarm_channel(device_id=""):
    """报警归属通道：显式指定优先，否则第一个通道。"""
    ids = channel_ids()
    if device_id and device_id in ids:
        return device_id
    return ids[0]


def save_alarm_state():
    _write_runtime("alarm_state.json", {
        "enabled": ALARM_STATE["enabled"],
        "armed": ALARM_STATE["armed"],
        "sent": ALARM_STATE["sent"],
        "last": ALARM_STATE["last"],
        "channels": channel_ids(),
        "profile": ALARM_CFG.get("profile", "generic_ipc"),
        "loop": dict(ALARM_LOOP),
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })

MEDIA = CFG["media"]
RTSP_URL_CFG = MEDIA.get("rtsp_url", "auto")
PAYLOAD_TYPE = int(MEDIA.get("payload_type", 96))
# 共享推流源：同一路流被多个通道或多个客户端同时点播时，只拉一次 RTSP、
# 只做一次 PS 封装，各会话只负责按自己的 SSRC 打 RTP。关掉退回每会话
# 一个 ffmpeg 的旧行为，便于对比排查。
SHARED_SOURCE = bool(MEDIA.get("shared_source", True))
# 可选：平台 SDP 里的收流地址不可达时（多网卡/NAT），强制改写媒体目标 IP
TARGET_IP_OVERRIDE = MEDIA.get("target_ip") or None
# RTP 负载大小。VPN / 隧道 MTU 较小时需调低（1200 可适配 1430 MTU 的隧道）
RTP_PAYLOAD = int(MEDIA.get("rtp_payload_size", 1200))
# 点播前等待该路出发布者的最长时间（秒）。采集刚重启时 MediaMTX 端口
# 已经通了但 live_N 还没有推流，直接回 200 OK 会变成 0 包退出。
try:
    MEDIA_READY_TIMEOUT = max(0.0, float(MEDIA.get("ready_timeout", 2.0)))
except (TypeError, ValueError):
    MEDIA_READY_TIMEOUT = 2.0
# 共享源断流后的自动重连窗口：指数退避，总时长约 40 秒，覆盖采集重启
try:
    SRC_RESTART_LIMIT = max(1, int(MEDIA.get("source_restarts", 10)))
except (TypeError, ValueError):
    SRC_RESTART_LIMIT = 10
SRC_RETRY_MAX = 5.0
# 协议版本：2016 / 2022
PROTOCOL_VERSION = str(MEDIA.get("protocol_version", "2016"))
GB_VER = "3.0" if PROTOCOL_VERSION == "2022" else "2.0"
# 2022 使用 GB18030（GB2312 超集），2016 设备同样可解析
XML_CHARSET = "GB18030" if PROTOCOL_VERSION == "2022" else "GB2312"
XML_HEAD = f'<?xml version="1.0" encoding="{XML_CHARSET}"?>\r\n'

UA = "CamSimGBS/1.0"

# GB28181 平台下发云台时与本地控制口共用同一个状态机。
# IPC 形态每台设备一份，避免多进程互相覆盖。
_PTZ_NAME = "gb_ptz.json"
if IPC_MODE:
    _PTZ_NAME = f"gb_ptz_{IPC_INDEX + 1}.json"
PTZ = PtzController(os.path.join(RUNTIME_DIR, _PTZ_NAME))
RECORD_DIR = os.path.join(RUNTIME_DIR, "records")


def _record_dir():
    """录像目录与客户端保持一致（recording.json 的 dir 可指向其他磁盘）。"""
    try:
        with open(os.path.join(paths.CONFIG_DIR, "recording.json"),
                  "r", encoding="utf-8-sig") as f:
            path = str((json.load(f) or {}).get("dir") or "").strip()
    except (OSError, ValueError):
        path = ""
    if not path:
        return RECORD_DIR
    if not os.path.isabs(path):
        path = os.path.join(paths.APP_DIR, path)
    return os.path.normpath(path)
CONTROL_PORT = int(os.environ.get("USB_SIM_GB_CONTROL_PORT")
                   or DEV.get("control_port", 15091))


def detect_ip():
    """SIP 身份地址：network.json 指定优先，否则取到平台的实际出网地址。

    多网卡 / VPN 时到平台的路由和默认路由往往不是同一张网卡，
    和设备用自身网卡地址对接平台的行为一致。
    """
    try:
        with open(os.path.join(paths.CONFIG_DIR, "network.json"),
                  "r", encoding="utf-8-sig") as f:
            ip = str((json.load(f) or {}).get("ip") or "").strip()
        if ip and ip.lower() != "auto":
            return ip
    except (OSError, ValueError):
        pass
    for target in ((SERVER_IP, SERVER_PORT), ("8.8.8.8", 80)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(target)
            return s.getsockname()[0]
        except OSError:
            continue
        finally:
            s.close()
    return "127.0.0.1"


def _rtsp_url(path="live"):
    """媒体源地址；auto 时按 onvif.json 的 RTSP 认证配置拼凭据。

    path 对应多路模拟的 MediaMTX 路径：live / live_2 / live_3 …
    """
    if RTSP_URL_CFG not in ("auto", "", None):
        return RTSP_URL_CFG
    userinfo = ""
    try:
        with open(os.path.join(paths.CONFIG_DIR, "onvif.json"),
                  "r", encoding="utf-8-sig") as f:
            auth = (json.load(f) or {}).get("rtsp_auth") or {}
        if auth.get("enabled") and auth.get("username"):
            user = urllib.parse.quote(str(auth["username"]), safe="")
            pwd = urllib.parse.quote(str(auth.get("password", "")), safe="")
            userinfo = f"{user}:{pwd}@"
    except (OSError, ValueError):
        pass
    return f"rtsp://{userinfo}127.0.0.1:8554/{path}"


LOCAL_IP = detect_ip()
RTSP_URL = _rtsp_url()

# 传输层：UDP 监听本机端口，TCP 主动连平台并复用长连接
TRANSPORT = sip_transport.create(SIP_TRANSPORT, "0.0.0.0", LOCAL_PORT,
                                 SERVER_IP, SERVER_PORT, log=log)


def sent_by():
    """Via/Contact 的 sent-by。

    TCP 下本地端口由系统分配，必须用实际连接的端口，不能写配置里的
    UDP 监听端口，否则平台按 Contact 回送请求会打到错的端口。
    """
    return f"{LOCAL_IP}:{TRANSPORT.local_port() or LOCAL_PORT}"


def via_value(branch=None):
    branch = branch or f"z9hG4bK{uuid.uuid4().hex[:12]}"
    if SIP_TRANSPORT == "tcp":
        return f"SIP/2.0/TCP {sent_by()};rport;branch={branch};transport=tcp"
    return f"SIP/2.0/UDP {sent_by()};rport;branch={branch}"


def contact_value():
    if SIP_TRANSPORT == "tcp":
        return f"<sip:{DEVICE_ID}@{sent_by()};transport=tcp>"
    return f"<sip:{DEVICE_ID}@{sent_by()}>"

TAG = uuid.uuid4().hex[:10]
CALL_ID = uuid.uuid4().hex + "@" + LOCAL_IP
CSEQ = [1]
SN = [1]
registered = False
nonce = ""
realm = DOMAIN
qop = ""

# 每路点播一个独立流实例：Call-ID 为主键，通道用于同通道替换。
# 真实设备一个通道同一时间只推一路，但不同通道可以并发推流。
STREAMS = {}             # call_id -> {"call_id","channel","stop","proc","mode","target"}
STREAMS_LOCK = threading.Lock()

TRAFFIC_LOCK = threading.Lock()
TRAFFIC = {
    "tx_bytes": 0,
    "rx_bytes": 0,
    "sip_tx": 0,
    "sip_rx": 0,
    "rtp_bytes": 0,
    "rtp_packets": 0,
}


def _traffic_add(tx=0, rx=0, rtp=0, packets=0):
    with TRAFFIC_LOCK:
        TRAFFIC["tx_bytes"] += tx
        TRAFFIC["rx_bytes"] += rx
        if rtp:
            TRAFFIC["rtp_bytes"] += rtp
            TRAFFIC["rtp_packets"] += packets


def send_sip(data, addr=None):
    """发送一条信令。TCP 下 addr 忽略，统一走平台长连接。"""
    try:
        ok = TRANSPORT.send(data, addr)
    except OSError as exc:
        target = f"{addr[0]}:{addr[1]}" if addr else "平台"
        log(f"[SIP] 发送失败 -> {target}: {exc}")
        return False
    if not ok:
        if SIP_TRANSPORT == "tcp":
            log("[SIP] TCP 未连接，本次发送丢弃，下一次请求会重连")
        return False
    _traffic_add(tx=len(data), rx=0)
    with TRAFFIC_LOCK:
        TRAFFIC["sip_tx"] += len(data)
    return True


# --------------------------------------------------------------------------
# SIP 客户端事务：UDP 重传（RFC 3261 T1/T2/Timer F）
# --------------------------------------------------------------------------

T1 = 0.5
T2 = 4.0
TIMER_F = 32.0
TXN_LOCK = threading.Lock()
TXNS = {}
SEEN_LOCK = threading.Lock()
SEEN = {}
SEEN_TTL = 40.0
REPLY_DATA = [None]


def _branch_of(text: str) -> str:
    m = re.search(r"branch=(z9hG4bK[^\s;]+)", text)
    return m.group(1) if m else ""


def send_request(data, addr, name="SIP", on_timeout=None):
    """发送请求并按事务重传；返回是否发出。"""
    branch = _branch_of(data.decode("utf-8", "ignore"))
    now = time.time()
    if not send_sip(data, addr):
        # 没发出去就不该挂在事务表里等 32 秒超时；TCP 未连上时由主循环
        # 用 5 秒间隔重试
        return False
    if branch:
        with TXN_LOCK:
            if len(TXNS) > 200:
                oldest = min(TXNS, key=lambda k: TXNS[k]["at"])
                TXNS.pop(oldest, None)
            TXNS[branch] = {"data": data, "addr": addr, "name": name,
                            "at": now, "interval": T1,
                            "deadline": now + TIMER_F,
                            "on_timeout": on_timeout}
    return True


def _txn_resolve(msg):
    branch = _branch_of(msg["headers"].get("via", ""))
    if not branch:
        return
    with TXN_LOCK:
        TXNS.pop(branch, None)


def txn_tick():
    """主循环调用：重传未应答的请求，超时后回调。

    TCP 是可靠传输，不重传；但 Timer F 的超时语义保留，
    注册/点播失败仍要能降级。
    """
    now = time.time()
    reliable = SIP_TRANSPORT == "tcp"
    retry, expired = [], []
    with TXN_LOCK:
        for branch, txn in list(TXNS.items()):
            if now >= txn["deadline"]:
                del TXNS[branch]
                expired.append(txn)
            elif not reliable and now - txn["at"] >= txn["interval"]:
                txn["at"] = now
                txn["interval"] = min(txn["interval"] * 2, T2)
                retry.append(txn)
    for txn in retry:
        send_sip(txn["data"], txn["addr"])
    for txn in expired:
        log(f"[SIP] {txn['name']} 超时（{int(TIMER_F)}s 无响应）")
        callback = txn.get("on_timeout")
        if callback:
            callback()


def _request_key(msg) -> str:
    h = msg["headers"]
    return (f"{h.get('call-id', '')}|{h.get('cseq', '')}|"
            f"{_branch_of(h.get('via', ''))}")


def _seen_get(key, now):
    with SEEN_LOCK:
        entry = SEEN.get(key)
        if entry and now - entry["at"] < SEEN_TTL:
            return entry
        if entry:
            SEEN.pop(key, None)
    return None


def _seen_put(key, data, now):
    with SEEN_LOCK:
        SEEN[key] = {"data": data, "at": now}
        if len(SEEN) > 200:
            for old in sorted(SEEN, key=lambda k: SEEN[k]["at"])[:50]:
                SEEN.pop(old, None)


# --------------------------------------------------------------------------
# SIP 基础
# --------------------------------------------------------------------------

def md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def next_cseq() -> int:
    CSEQ[0] += 1
    return CSEQ[0]


def parse_sip(data: bytes):
    head_raw, _sep, body_raw = data.partition(b"\r\n\r\n")
    text = head_raw.decode("utf-8", "ignore")
    lines = text.split("\r\n")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    # 平台下发多为 GB2312/GB18030，按 XML 声明解码，否则中文会乱码
    charset = "utf-8"
    m = re.search(rb'encoding="([A-Za-z0-9_-]+)"', body_raw[:200])
    if m:
        charset = m.group(1).decode("ascii", "ignore")
    try:
        body = body_raw.decode(charset, "ignore")
    except LookupError:
        body = body_raw.decode("utf-8", "ignore")
    return {"start": lines[0] if lines else "", "headers": headers, "body": body}


def build_register(cseq: int, auth: str = None) -> bytes:
    uri = f"sip:{DOMAIN}@{SERVER_ID}"
    lines = [
        f"REGISTER {uri} SIP/2.0",
        f"Via: {via_value()}",
        f"From: <sip:{DEVICE_ID}@{DOMAIN}>;tag={TAG}",
        f"To: <sip:{DEVICE_ID}@{DOMAIN}>",
        f"Call-ID: {CALL_ID}",
        f"CSeq: {cseq} REGISTER",
        f"Contact: {contact_value()}",
        "Max-Forwards: 70",
        f"User-Agent: {UA}",
        f"X-GB-Ver: {GB_VER}",
        f"Expires: {REGISTER_EXPIRE}",
    ]
    if auth:
        lines.append(f"Authorization: {auth}")
    lines += ["Content-Length: 0", "", ""]
    return "\r\n".join(lines).encode("utf-8")


def _register_timeout():
    """注册事务 32 秒无响应：按真实设备行为降为未注册，进入重试。"""
    global registered
    if registered:
        registered = False
        save_reg_state(False, "register timeout")


def send_register(auth: str = None):
    cseq = next_cseq()
    log(f"[SIP] REGISTER -> {SERVER_IP}:{SERVER_PORT} (CSeq {cseq})")
    send_request(build_register(cseq, auth), (SERVER_IP, SERVER_PORT),
                 "REGISTER", _register_timeout)


def handle_401(headers):
    global nonce, realm, qop
    www = headers.get("www-authenticate", "")
    m = re.search(r'realm="([^"]*)"', www)
    if m:
        realm = m.group(1)
    m = re.search(r'nonce="([^"]*)"', www)
    if m:
        nonce = m.group(1)
    qop = "auth" if "qop=" in www and "auth" in www else ""
    log(f"[SIP] 401 质询 realm={realm} qop={qop or '-'}")

    uri = f"sip:{DOMAIN}@{SERVER_ID}"
    ha1 = md5(f"{DEVICE_ID}:{realm}:{PASSWORD}")
    ha2 = md5(f"REGISTER:{uri}")
    if qop:
        cnonce = uuid.uuid4().hex[:8]
        nc = "00000001"
        resp = md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}")
        auth = (f'Digest username="{DEVICE_ID}", realm="{realm}", nonce="{nonce}", '
                f'uri="{uri}", response="{resp}", algorithm=MD5, '
                f'cnonce="{cnonce}", qop={qop}, nc={nc}')
    else:
        resp = md5(f"{ha1}:{nonce}:{ha2}")
        auth = (f'Digest username="{DEVICE_ID}", realm="{realm}", nonce="{nonce}", '
                f'uri="{uri}", response="{resp}", algorithm=MD5')
    send_register(auth)


def build_message(body: str, cseq: int, to_id: str = None) -> bytes:
    to_id = to_id or SERVER_ID
    uri = f"sip:{to_id}@{DOMAIN}"
    # XML 声明是 GB2312/GB18030，正文必须按声明编码，否则平台按声明解码会乱码。
    # GB18030 是 GB2312 的超集，双字节部分字节一致，两种声明下都能正确解码。
    payload = body.encode("gb18030", "ignore")
    lines = [
        f"MESSAGE {uri} SIP/2.0",
        f"Via: {via_value()}",
        f"From: <sip:{DEVICE_ID}@{DOMAIN}>;tag={TAG}",
        f"To: <sip:{to_id}@{DOMAIN}>",
        f"Call-ID: {CALL_ID}",
        f"CSeq: {cseq} MESSAGE",
        f"Contact: {contact_value()}",
        "Max-Forwards: 70",
        f"User-Agent: {UA}",
        "Content-Type: Application/MANSCDP+xml",
        f"Content-Length: {len(payload)}",
        "",
        "",
    ]
    return "\r\n".join(lines).encode("utf-8") + payload


def send_message(body: str, name="MESSAGE"):
    send_request(build_message(body, next_cseq()), (SERVER_IP, SERVER_PORT),
                 name)


def send_keepalive():
    SN[0] += 1
    body = (XML_HEAD
            + f"<Notify><CmdType>Keepalive</CmdType><SN>{SN[0]}</SN>"
            f"<DeviceID>{DEVICE_ID}</DeviceID><Status>OK</Status></Notify>")
    send_message(body)
    log("[SIP] Keepalive")


def build_response(req, code: int, reason: str, body: str = "",
                   content_type: str = None, extra_headers=None) -> bytes:
    h = req["headers"]
    lines = [f"SIP/2.0 {code} {reason}"]
    if "via" in h:
        lines.append(f"Via: {h['via']}")
    if "from" in h:
        lines.append(f"From: {h['from']}")
    to = h.get("to", "")
    if "tag=" not in to:
        to = to + f";tag={TAG}"
    lines.append(f"To: {to}")
    if "call-id" in h:
        lines.append(f"Call-ID: {h['call-id']}")
    if "cseq" in h:
        lines.append(f"CSeq: {h['cseq']}")
    lines.append(f"Contact: {contact_value()}")
    lines.append(f"User-Agent: {UA}")
    for item in (extra_headers or []):
        lines.append(item)
    if body:
        # XML 声明是 GB2312/GB18030，正文必须按声明编码，否则中文报警描述会乱码
        payload = body.encode("gb18030", "ignore")
        if content_type:
            lines.append(f"Content-Type: {content_type}")
        lines.append(f"Content-Length: {len(payload)}")
        lines += ["", ""]
        return "\r\n".join(lines).encode("utf-8") + payload
    lines += ["Content-Length: 0", "", ""]
    return "\r\n".join(lines).encode("utf-8")


def reply(addr, req, code=200, reason="OK", body="", content_type=None,
          extra_headers=None):
    data = build_response(req, code, reason, body, content_type,
                          extra_headers)
    send_sip(data, addr)
    # 平台重发同一请求（同 Call-ID/CSeq/branch）时直接重发这条响应
    REPLY_DATA[0] = data


# --------------------------------------------------------------------------
# MANSCDP 应答
# --------------------------------------------------------------------------

def cmd_type_of(body: str) -> str:
    m = re.search(r"<CmdType>(.*?)</CmdType>", body)
    return m.group(1) if m else ""


def sn_of(body: str) -> str:
    m = re.search(r"<SN>(.*?)</SN>", body)
    return m.group(1) if m else "1"


def _device_identity():
    """品牌画像优先；通用画像沿用配置文件里的厂商型号。"""
    key = str(ALARM_CFG.get("profile") or "generic_ipc")
    prof = alarm_mod.profile(key)
    if key in alarm_mod.PROFILES and key != "generic_ipc":
        return (prof["manufacturer"], prof["model"], prof["firmware"])
    if IPC_MODE:
        # 独立设备形态下每台设备可以用通道表里自己的厂商/型号
        items = CH.get("items") or []
        over = items[IPC_INDEX] if 0 <= IPC_INDEX < len(items) else {}
        return (str((over or {}).get("manufacturer") or DEV.get("manufacturer", "USB")),
                str((over or {}).get("model") or DEV.get("model", "USB-CAM-1080P")),
                str(DEV.get("firmware", "1.0.0")))
    return (DEV.get("manufacturer", "USB"),
            DEV.get("model", "USB-CAM-1080P"),
            DEV.get("firmware", "1.0.0"))


def _channel_xml(item):
    return (
        f"<Item><DeviceID>{item['id']}</DeviceID>"
        f"<Name>{item['name']}</Name>"
        f"<Manufacturer>{item['manufacturer']}</Manufacturer>"
        f"<Model>{item['model']}</Model><Owner>Owner</Owner>"
        f"<CivilCode>{DEV.get('civil_code', '340200')}</CivilCode>"
        f"<Address>{item['address']}</Address>"
        f"<Parental>0</Parental><ParentID>{DEVICE_ID}</ParentID>"
        "<SafetyWay>0</SafetyWay><RegisterWay>1</RegisterWay><Secrecy>0</Secrecy>"
        f"<Status>ON</Status>"
        f"<Longitude>{item['longitude']:.6f}</Longitude>"
        f"<Latitude>{item['latitude']:.6f}</Latitude>"
        f"<Position>{POSITION_CAPABILITY}</Position></Item>"
    )


def _catalog_body(sn, total, items):
    return (
        XML_HEAD
        + f"<Response><CmdType>Catalog</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{DEVICE_ID}</DeviceID><SumNum>{total}</SumNum>"
        f'<DeviceList Num="{len(items)}">'
        f'{"".join(_channel_xml(item) for item in items)}</DeviceList></Response>'
    )


def on_catalog(sn):
    """目录应答按整包字节分片：SumNum 是总数，Num 是本包条数。

    平台按 SumNum 判断收齐，分片后语义不变；每片独立 branch / CSeq。
    """
    items_list = channel_items()
    total = len(items_list)
    batches, current = [], []
    for item in items_list:
        over_items = (CATALOG_BATCH_ITEMS
                      and len(current) + 1 > CATALOG_BATCH_ITEMS)
        over_bytes = (CATALOG_BATCH_BYTES and current
                      and len(build_message(
                          _catalog_body(sn, total, current + [item]), 1))
                      > CATALOG_BATCH_BYTES)
        if current and (over_items or over_bytes):
            batches.append(current)
            current = [item]
        else:
            current.append(item)
    batches.append(current)

    for index, batch in enumerate(batches, 1):
        body = _catalog_body(sn, total, batch)
        size = len(build_message(body, 1))
        send_message(body)
        over = (CATALOG_BATCH_BYTES and size > CATALOG_BATCH_BYTES)
        log(f"[SIP] Catalog 应答 第 {index}/{len(batches)} 包，"
            f"本包 {len(batch)}/{total} 通道，{size} 字节"
            + ("（单通道超限）" if over else ""))
        if index < len(batches):
            # 间隔留足：走隧道时连续 UDP 突发容易丢包
            time.sleep(0.1)


def _own_position():
    """本进程上报的位置：IPC 形态用自己通道的位置，NVR 用设备位置。"""
    if IPC_MODE:
        item = channel_items()[0]
        return float(item["longitude"]), float(item["latitude"])
    return float(LONGITUDE or 0), float(LATITUDE or 0)


def on_device_info(sn):
    manufacturer, model, firmware = _device_identity()
    lon, lat = _own_position()
    body = (
        XML_HEAD
        + f"<Response><CmdType>DeviceInfo</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{DEVICE_ID}</DeviceID><Result>OK</Result>"
        f"<DeviceName>{CHANNEL_NAME}</DeviceName>"
        f"<Manufacturer>{manufacturer}</Manufacturer>"
        f"<Model>{model}</Model>"
        f"<Firmware>{firmware}</Firmware>"
        f"<Channel>{channel_count()}</Channel>"
        f"<PositionCapability>{POSITION_CAPABILITY}</PositionCapability>"
        f"<Longitude>{lon}</Longitude><Latitude>{lat}</Latitude>"
        f"</Response>"
    )
    send_message(body)
    log("[SIP] DeviceInfo 应答")


def on_config_download(sn, body=""):
    """ConfigDownload 应答：部分平台从 BasicParam 读取位置能力等参数。"""
    device_id = _text_of(body, "DeviceID") or DEVICE_ID
    payload = (
        XML_HEAD
        + f"<Response><CmdType>ConfigDownload</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{device_id}</DeviceID><Result>OK</Result>"
        "<BasicParam>"
        f"<HeartBeatInterval>{HEARTBEAT}</HeartBeatInterval>"
        f"<HeartBeatCount>{HEARTBEAT_COUNT}</HeartBeatCount>"
        f"<PositionCapability>{POSITION_CAPABILITY}</PositionCapability>"
        "</BasicParam>"
        "</Response>"
    )
    send_message(payload)
    log(f"[SIP] ConfigDownload 应答 BasicParam PositionCapability="
        f"{POSITION_CAPABILITY}")


def on_preset_query(sn, body=""):
    """预置位查询应答；没有预置位时返回空列表，平台不应再等到超时。"""
    device_id = _text_of(body, "DeviceID") or CHANNEL_ID
    presets = (PTZ.snapshot().get("presets") or {})
    items = []
    for key in sorted(presets, key=lambda x: int(x) if str(x).isdigit() else 0):
        try:
            index = int(key)
        except ValueError:
            continue
        items.append(
            f"<Item><PresetID>{index}</PresetID>"
            f"<PresetName>预置位{index}</PresetName></Item>")
    payload = (
        XML_HEAD
        + f"<Response><CmdType>PresetQuery</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{device_id}</DeviceID>"
        f"<SumNum>{len(items)}</SumNum>"
        f'<PresetList Num="{len(items)}">{"".join(items)}</PresetList>'
        f"</Response>"
    )
    send_message(payload)
    log(f"[SIP] PresetQuery 应答，共 {len(items)} 个预置位")


def on_device_status(sn):
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    body = (
        XML_HEAD
        + f"<Response><CmdType>DeviceStatus</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{DEVICE_ID}</DeviceID><Result>OK</Result>"
        f"<Online>ONLINE</Online><Status>OK</Status><Encode>ON</Encode>"
        f"<Record>OFF</Record><DeviceTime>{now}</DeviceTime></Response>"
    )
    send_message(body)
    log("[SIP] DeviceStatus 应答")


def _text_of(body, tag):
    m = re.search(rf"<{tag}>(.*?)</{tag}>", body, re.S)
    return m.group(1).strip() if m else ""


def _parse_time(text, default):
    text = (text or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return default


def _write_runtime(name, data):
    # IPC 形态多进程并存，每个进程写自己那份，避免互相覆盖
    if IPC_MODE:
        stem, ext = os.path.splitext(name)
        name = f"{stem}_{IPC_INDEX + 1}{ext}"
    try:
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        path = os.path.join(RUNTIME_DIR, name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass


def _record_files():
    """本地录像分片：[(start, end, path)]，按开始时间排序。"""
    target = _record_dir()
    try:
        names = os.listdir(target)
    except OSError:
        return []
    now = datetime.now()
    items = []
    for name in names:
        if not name.lower().endswith((".ts", ".ps")):
            continue
        path = os.path.join(target, name)
        try:
            start = datetime.strptime(name[:-3], "%Y%m%d-%H%M%S")
            mtime = datetime.fromtimestamp(os.path.getmtime(path))
        except (OSError, ValueError):
            continue
        items.append([start, min(mtime, now), path])
    items.sort(key=lambda item: item[0])
    for idx, item in enumerate(items[:-1]):
        nxt = items[idx + 1][0]
        if item[0] < nxt < item[1]:
            item[1] = nxt
    return [tuple(item) for item in items]


def _record_segments(body=""):
    """按查询时间段裁剪本地录像目录，返回真实存在的录像段。"""
    now = datetime.now()
    default_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = _parse_time(_text_of(body, "StartTime"), default_start)
    end = _parse_time(_text_of(body, "EndTime"), now)
    if end <= start:
        start, end = default_start, now

    segments = []
    for seg_start, seg_end, _path in _record_files():
        s = max(seg_start, start)
        e = min(seg_end, end)
        if e - s < timedelta(seconds=1):
            continue
        if segments and (s - segments[-1][1]) <= timedelta(seconds=2):
            segments[-1] = (segments[-1][0], e)
        else:
            segments.append((s, e))
        if len(segments) >= 100:
            break
    return segments


def _parse_playback_range(url):
    """解析回放 SDP 的 u= 行，兼容 channel:start:end 和 start:end。"""
    if not url:
        return None, None
    stamps = [int(part) for part in url.split(":")
              if part.isdigit() and len(part) >= 10]
    if len(stamps) >= 2:
        try:
            return (datetime.fromtimestamp(stamps[0]),
                    datetime.fromtimestamp(stamps[1]))
        except (OverflowError, OSError, ValueError):
            pass
    return None, None


def _epoch_range(start, end):
    """t= 行里的 NTP 秒数；不是有效时间范围时返回空。"""
    try:
        s, e = int(start), int(end)
    except (TypeError, ValueError):
        return None, None
    if s > 1000000000 and e > s:
        return datetime.fromtimestamp(s), datetime.fromtimestamp(e)
    return None, None


def _playback_segments(start, end):
    """回放请求对应的文件及文件内偏移、时长。"""
    files = _record_files()
    if not files:
        return []
    if start is None or end is None:
        last = files[-1]
        duration = max(1.0, (last[1] - last[0]).total_seconds())
        return [(last[2], 0.0, duration)]
    result = []
    for file_start, file_end, path in files:
        if file_end <= start or file_start >= end:
            continue
        offset = max(0.0, (start - file_start).total_seconds())
        duration = (min(file_end, end)
                    - max(file_start, start)).total_seconds()
        if duration <= 0.5:
            continue
        result.append((path, offset, duration))
    return result


def on_record_info(sn, body=""):
    segments = _record_segments(body)
    matched = re.search(r"<DeviceID>(\d+)</DeviceID>", body or "")
    channel = channel_items()
    info = next((c for c in channel if c["id"] == (matched.group(1)
                                                  if matched else "")),
                channel[0])
    # 真实设备按条数分包发送，避免录像多时一条 UDP 超过 MTU 被分片丢弃
    def record_body(block):
        return (
            XML_HEAD
            + f"<Response><CmdType>RecordInfo</CmdType><SN>{sn}</SN>"
            f"<DeviceID>{info['id']}</DeviceID><Name>{info['name']}</Name>"
            f"<SumNum>{len(segments)}</SumNum>"
            f'<RecordList Num="{len(block)}">{"".join(block)}</RecordList>'
            "</Response>"
        )

    blocks, current = [], []
    for start, end in segments:
        item = (
            f"<Item><DeviceID>{info['id']}</DeviceID>"
            f"<Name>{info['name']}</Name>"
            f"<StartTime>{start:%Y-%m-%dT%H:%M:%S}</StartTime>"
            f"<EndTime>{end:%Y-%m-%dT%H:%M:%S}</EndTime>"
            "<Secrecy>0</Secrecy><Type>time</Type></Item>"
        )
        if current and len(build_message(
                record_body(current + [item]), 1)) > RECORD_BATCH_BYTES:
            blocks.append(current)
            current = []
        current.append(item)
    if current or not blocks:
        blocks.append(current)

    for block in blocks:
        send_message(record_body(block), "RecordInfo")
    _write_runtime("gb_records.json", {
        "segments": [
            {"start": s.strftime("%Y-%m-%dT%H:%M:%S"),
             "end": e.strftime("%Y-%m-%dT%H:%M:%S")}
            for s, e in segments
        ],
        "updated": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
    })
    log(f"[SIP] RecordInfo 应答（{len(segments)} 段，{len(blocks)} 包）")


def _update_alarm_config(**changes):
    """布防状态属于设备配置，平台改了要落盘，重启后保持。"""
    ALARM_CFG.update(changes)
    try:
        os.makedirs(paths.CONFIG_DIR, exist_ok=True)
        tmp = ALARM_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ALARM_CFG, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ALARM_PATH)
    except OSError as exc:
        log(f"[ALARM] 保存报警配置失败: {exc}")


def trigger_alarm(kind, priority=1, description="", device_id=""):
    """发送一条报警；撤防或未启用时不上报（真实设备行为）。

    IPC 形态下报警命令会广播给所有设备，只处理属于自己通道的那条。
    """
    if IPC_MODE and device_id and device_id != DEVICE_ID:
        return False, "不属于本设备"
    if not ALARM_STATE["enabled"]:
        return False, "报警上报未启用"
    if not ALARM_STATE["armed"]:
        return False, "设备已撤防"
    spec = ALARM_KINDS.get(kind)
    if not spec:
        return False, f"未知报警类型 {kind}"
    try:
        priority = int(priority)
    except (TypeError, ValueError):
        priority = 1
    if priority not in alarm_mod.PRIORITIES:
        priority = 1

    SN[0] += 1
    sn = SN[0]
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    if spec[0] == "video":
        alarm_type, name = spec[1], spec[2]
        target = alarm_channel(device_id)
        lon, lat = _own_position()
        body = alarm_mod.video_alarm_xml(
            XML_HEAD, sn, target, alarm_type, priority, stamp,
            description or name, lon, lat)
    else:
        method, alarm_type, name = spec[1], spec[2], spec[3]
        target = DEVICE_ID
        body = alarm_mod.device_alarm_xml(
            XML_HEAD, sn, target, method, alarm_type, priority, stamp,
            description or name)

    send_message(body, "Alarm")
    info = {"kind": kind, "name": name, "priority": priority,
            "device_id": target, "time": stamp,
            "description": description or name}
    ALARM_STATE["last"] = info
    ALARM_STATE["sent"] = int(ALARM_STATE.get("sent", 0)) + 1
    save_alarm_state()
    log(f"[ALARM] 上报 {name} 级别={priority} 通道={target}")
    return True, f"{name} 已上报"


def on_device_control(sn, body):
    device_id = _text_of(body, "DeviceID") or DEVICE_ID
    ptz_cmd = _text_of(body, "PTZCmd")
    if ptz_cmd:
        parsed = parse_ptz_cmd(ptz_cmd)
        desc = PTZ.handle_command(parsed)
        log(f"[CTRL] PTZCmd {ptz_cmd} -> {desc}")
    elif "TeleBoot" in body:
        log("[CTRL] TeleBoot（模拟设备忽略重启）")
    elif "RecordCmd" in body:
        log(f"[CTRL] RecordCmd {_text_of(body, 'RecordCmd')}")
    elif "GuardCmd" in body:
        log(f"[CTRL] GuardCmd {_text_of(body, 'GuardCmd')}")
    elif "AlarmCmd" in body:
        cmd = _text_of(body, "AlarmCmd").strip()
        if cmd == "1":
            ALARM_STATE["armed"] = True
            _update_alarm_config(armed=True)
            desc = "布防"
        elif cmd == "2":
            ALARM_STATE["armed"] = False
            _update_alarm_config(armed=False)
            desc = "撤防"
        elif cmd == "3":
            desc = "报警复位"
        else:
            desc = f"AlarmCmd {cmd}"
        save_alarm_state()
        log(f"[CTRL] {desc}")
    elif "IFameCmd" in body:
        log(f"[CTRL] IFameCmd {_text_of(body, 'IFameCmd')}")
    elif "DragZoom" in body:
        log("[CTRL] DragZoom")
    else:
        log("[CTRL] DeviceControl 未识别指令")

    resp = (
        XML_HEAD
        + f"<Response><CmdType>DeviceControl</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{device_id}</DeviceID><Result>OK</Result></Response>"
    )
    send_message(resp)


# --------------------------------------------------------------------------
# 媒体推流
# --------------------------------------------------------------------------

def parse_sdp(sdp: str):
    ip = None
    port = None
    pt = PAYLOAD_TYPE
    ssrc = None
    tcp = False
    session = ""
    t_start = t_end = None
    url = ""
    for line in sdp.splitlines():
        line = line.strip()
        if line.startswith("c=IN IP4 "):
            ip = line.split()[-1]
        elif line.startswith("m=video "):
            parts = line.split()
            if len(parts) >= 2:
                port = int(parts[1])
            if "TCP/RTP/AVP" in line:
                tcp = True
        elif line.startswith("a=rtpmap:"):
            m = re.match(r"a=rtpmap:(\d+)\s+PS/", line)
            if m:
                pt = int(m.group(1))
        elif line.startswith("y="):
            ssrc = line[2:].strip()
        elif line.startswith("a=setup:"):
            if "passive" in line:
                tcp = True
        elif line.startswith("s="):
            session = line[2:].strip()
        elif line.startswith("t="):
            parts = line[2:].split()
            if len(parts) >= 2:
                t_start, t_end = parts[0], parts[1]
        elif line.startswith("u="):
            url = line[2:].strip()
    if ssrc:
        try:
            ssrc_int = int(ssrc, 10) if ssrc.isdigit() else int(ssrc, 16)
        except ValueError:
            ssrc_int = random.randint(1, 0xFFFFFFFF)
    else:
        ssrc_int = random.randint(1, 0xFFFFFFFF)
    return {
        "ip": ip,
        "port": port,
        "pt": pt,
        "ssrc": ssrc_int & 0xFFFFFFFF,
        "tcp": tcp,
        "session": session,
        "start": t_start,
        "end": t_end,
        "url": url,
    }


class TsPsMuxer:
    """把 MPEG-TS 重新封装成 MPEG-PS，一帧一个 PES。

    ffmpeg 的 vob muxer 会把多帧塞进同一个 2048 字节 pack / PES，
    平台按 PES 取时间戳时多帧共用同一个 PTS，EasyNVR 这类严格实现
    会出现 dts 不递增、花屏、反复断流。真实 IPC/NVR 的 PS 是每帧
    一个 PES、每个 PES 带自己的 PTS，这里按同样的结构输出。

    输入用 `-f mpegts`：TS 里 ffmpeg 已经按帧切好 PES 且带 PTS，
    这里只做 TS → PS 的容器转换，不重新编码。
    """

    # MPEG-2 pack header / system header（声明一路 0xE0 视频流）。
    # SCR 固定为 0，平台只按 pack 边界定位 PES，不依赖 SCR。
    _PACK = bytes.fromhex("000001BA44001572C4018666CFF8")
    _SYS = bytes.fromhex("000001BB0009C333670021FFE0E0E6")

    def __init__(self):
        self.buf = b""
        self.pes = bytearray()
        self.video_pid = None
        self.header_done = False

    def _wrap(self, pes: bytes):
        """给一个完整 PES 补 pack / system header，修正 stream_id 与长度。"""
        if len(pes) < 9 or pes[:3] != b"\x00\x00\x01":
            return None
        body = bytearray(pes)
        body[3] = 0xE0
        size = len(body) - 6
        # 超过 16 位上限时按规范写 0（长度未定，到下一个 PES 为止）
        body[4:6] = size.to_bytes(2, "big") if size <= 0xFFFF else b"\x00\x00"
        data = bytearray(self._PACK)
        if not self.header_done:
            data += self._SYS
            self.header_done = True
        data += body
        return bytes(data)

    def _split(self, data):
        """按 TS 包解析出整帧 PES，产出 (PS 包, 是否视频包)。"""
        self.buf += data
        out = []
        while len(self.buf) >= 188:
            pkt = self.buf[:188]
            self.buf = self.buf[188:]
            if pkt[0] != 0x47:
                # 失步：丢掉半个包，重新找同步字节
                j = self.buf.find(b"\x47")
                self.buf = self.buf[j:] if j >= 0 else b""
                continue
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            pusi = pkt[1] & 0x40
            afc = (pkt[3] >> 4) & 0x3
            off = 4
            if afc & 0x2:
                off += 1 + pkt[4]
            if not (afc & 0x1) or off >= 188:
                continue
            payload = pkt[off:]
            if self.video_pid is None:
                if (pusi and len(payload) >= 4
                        and payload[:3] == b"\x00\x00\x01"
                        and 0xE0 <= payload[3] <= 0xEF):
                    self.video_pid = pid
                else:
                    continue
            if pid != self.video_pid:
                continue
            if pusi:
                # 新 PES 起点：上一帧已经完整
                if self.pes:
                    ps = self._wrap(bytes(self.pes))
                    if ps:
                        out.append((ps, True))
                self.pes = bytearray(payload)
            elif self.pes:
                self.pes += payload
        return out

    def feed(self, data: bytes) -> bytes:
        return b"".join(pkt for pkt, _video in self._split(data))

    def feed_packets(self, data: bytes):
        """返回 [(包字节, 是否视频包)]，共享源用它做 GOP 对齐。"""
        return self._split(data)


# H.264 / H.265 关键帧起始（IDR / SPS / VPS）。只看 PES 开头一段，
# 避免在整帧数据里逐字节搜索。
_KEY_MARKS = (
    b"\x00\x00\x01\x65", b"\x00\x00\x01\x67",   # H.264 IDR / SPS
    b"\x00\x00\x01\x26", b"\x00\x00\x01\x42",   # H.265 IDR / SPS
    b"\x00\x00\x01\x40",                        # H.265 VPS
)


def _is_key(pkt):
    """视频 PES 里是否带关键帧起始。"""
    head = pkt[:2048]
    return any(mark in head for mark in _KEY_MARKS)


STREAM_LOG = os.path.join(LOG_DIR, "gb_stream.log")


def _stream_log_file():
    """ffmpeg 的 stderr 落到独立日志，推流异常时能查到原因。"""
    try:
        if os.path.getsize(STREAM_LOG) > 2 * 1024 * 1024:
            os.remove(STREAM_LOG)
    except OSError:
        pass
    try:
        return open(STREAM_LOG, "ab", buffering=0)
    except OSError:
        return subprocess.DEVNULL


def _pkt_pts(pkt):
    """取 PS 包里视频 PES 的 PTS（90kHz）；没有则返回 None。"""
    i = pkt.find(b"\x00\x00\x01\xe0", 14)
    if i < 0 or len(pkt) < i + 14:
        return None
    h = pkt[i:i + 14]
    if not (h[7] & 0x80):
        return None
    return (((h[9] >> 1) & 0x07) << 30) | (h[10] << 22) | \
           (((h[11] >> 1) & 0x7F) << 15) | (h[12] << 7) | \
           ((h[13] >> 1) & 0x7F)


def _rtp_ts(state, pts):
    """RTP 时间戳跟随 PES 的 PTS。

    EasyNVR 这类平台直接用 RTP 时间戳给转封装流打时间，按墙钟取整会让
    相邻帧落到同一毫秒，出现 dts 不递增。PTS 回退（回放换段、源重连）
    时重新锚定，避免时间戳倒退。
    """
    if pts is None:
        return state.get("ts", 0)
    last = state.get("last_pts")
    if last is None or pts < last - 45000:
        state["pts_base"] = pts
        state["ts_base"] = state.get("ts", 0)
    state["last_pts"] = pts
    ts = (state["ts_base"] + (pts - state["pts_base"])) & 0xFFFFFFFF
    state["ts"] = ts
    return ts


def _ps_pump(cmd, snd, ip, port, pt, ssrc, tcp, state, stream):
    """启动 ffmpeg 读 PS，切片后作为 RTP 发送。

    返回结束原因：stop（收到停止）、source（视频源结束）、send（RTP 发送失败）。
    停止标志和进程句柄都在 stream 里，各通道互不影响。
    """
    stop = stream["stop"]
    err_file = _stream_log_file()
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=err_file,
            bufsize=0, creationflags=CREATE_NO_WINDOW)
    except OSError as exc:
        log(f"[MEDIA] 无法启动 ffmpeg: {exc}")
        if hasattr(err_file, "close"):
            err_file.close()
        return "source"
    with STREAMS_LOCK:
        stream["proc"] = proc

    fixer = TsPsMuxer()
    reason = "source"
    try:
        while not stop.is_set():
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            packets = fixer.feed_packets(chunk)
            if not packets:
                continue
            for pkt, _video in packets:
                ts = _rtp_ts(state, _pkt_pts(pkt))
                for off in range(0, len(pkt), RTP_PAYLOAD):
                    data = pkt[off:off + RTP_PAYLOAD]
                    rtp = struct.pack("!BBHII", 0x80, pt, state["seq"],
                                      ts, ssrc) + data
                    try:
                        if tcp:
                            frame = struct.pack("!H", len(rtp)) + rtp
                            snd.sendall(frame)
                            sent_bytes = len(frame)
                        else:
                            snd.sendto(rtp, (ip, port))
                            sent_bytes = len(rtp)
                    except OSError as exc:
                        log(f"[MEDIA] RTP 发送中断（平台关闭连接或网络不可达）: {exc}")
                        reason = "send"
                        break
                    _traffic_add(tx=sent_bytes, rtp=len(rtp), packets=1)
                    state["seq"] = (state["seq"] + 1) & 0xFFFF
                    state["sent"] += 1
                if reason == "send":
                    break
            if reason == "send":
                break
            if state["sent"] - state["last_log"] >= 200:
                state["last_log"] = state["sent"]
                log(f"[MEDIA] 通道 {stream.get('channel') or '-'} "
                    f"已发送 {state['sent']} 个 RTP 包")
    finally:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            code = proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = proc.wait()
        with STREAMS_LOCK:
            if stream.get("proc") is proc:
                stream["proc"] = None
        if reason != "send" and not stop.is_set() and code != 0:
            log(f"[MEDIA] 通道 {stream.get('channel') or '-'} "
                f"ffmpeg 提前退出 code={code}，详见 logs/gb_stream.log")
        if hasattr(err_file, "close"):
            err_file.close()
    return "stop" if stop.is_set() else reason


# 共享源会话队列里用哨兵对象通知「源已结束」，避免和 PS 数据混淆
_SENTINEL = object()


class PsSource:
    """一路流的共享 PS 源。

    同一路流被多个通道或多个客户端点播时，不再每个会话起一个 ffmpeg：
    只拉一次 RTSP、只做一次 PS 封装，各会话订阅同一份数据，自己按
    SSRC / 端口打 RTP。新会话从最近的关键帧开始，起播行为和真实设备一致。
    """

    GOP_LIMIT = 8 * 1024 * 1024   # 从关键帧开始的最大缓存
    QUEUE_LIMIT = 4096            # 每个会话最多积压的 PS 包数
    PRE_LIMIT = 64 * 1024         # pack / system header 缓存上限

    def __init__(self, key, cmd):
        self.key = key
        self.cmd = cmd
        self.refs = 0
        self.subs = []
        self.lock = threading.Lock()
        self.stop_flag = threading.Event()
        self.dead = False
        self.gop = b""
        self.pre = b""
        self.ready = False
        self.proc = None
        self.thread = None

    def start(self):
        self.thread = threading.Thread(
            target=self._run, daemon=True, name=f"ps-src-{self.key}")
        self.thread.start()
        log(f"[MEDIA] 共享源启动 {self.key}")

    def stop(self):
        self.stop_flag.set()
        self._kill()
        with self.lock:
            subs = list(self.subs)
            self.subs.clear()
        for sub in subs:
            try:
                sub["queue"].put_nowait(_SENTINEL)
            except queue.Full:
                pass
        thread = self.thread
        if (thread and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=3)

    def subscribe(self):
        q = queue.Queue(maxsize=self.QUEUE_LIMIT)
        with self.lock:
            if self.gop:
                # 从最近一个 GOP 起点开始，新点播不用等下一个 I 帧
                try:
                    q.put_nowait(self.gop)
                except queue.Full:
                    pass
                sub = {"queue": q, "resync": False}
            else:
                sub = {"queue": q, "resync": True}
            self.subs.append(sub)
        return sub

    def unsubscribe(self, sub):
        with self.lock:
            if sub in self.subs:
                self.subs.remove(sub)

    def _kill(self):
        proc = self.proc
        self.proc = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass

    def _run(self):
        fixer = TsPsMuxer()
        err_file = _stream_log_file()
        restarts = 0
        while not self.stop_flag.is_set():
            try:
                self.proc = subprocess.Popen(
                    self.cmd, stdout=subprocess.PIPE, stderr=err_file,
                    bufsize=0, creationflags=CREATE_NO_WINDOW)
            except OSError as exc:
                log(f"[MEDIA] 共享源无法启动 {self.key}: {exc}")
                break
            while not self.stop_flag.is_set():
                chunk = self.proc.stdout.read(65536)
                if not chunk:
                    break
                # 出过数据说明源已正常，重连计数从头算
                restarts = 0
                self._publish(fixer.feed_packets(chunk))
            self._kill()
            if self.stop_flag.is_set():
                break
            restarts += 1
            if restarts > SRC_RESTART_LIMIT:
                log(f"[MEDIA] 共享源连续中断 {restarts - 1} 次，"
                    f"放弃 {self.key}")
                break
            # 采集重启时 live_N 可能十几秒后才推上来，用指数退避等它，
            # 不要 3 秒就放弃导致会话 0 包退出。
            delay = min(0.5 * (2 ** (restarts - 1)), SRC_RETRY_MAX)
            log(f"[MEDIA] 共享源中断，第 {restarts} 次重启"
                f"（{delay:.1f}s 后） {self.key}")
            if self.stop_flag.wait(delay):
                break
        self.dead = True
        with self.lock:
            subs = list(self.subs)
        for sub in subs:
            try:
                sub["queue"].put_nowait(_SENTINEL)
            except queue.Full:
                pass
        if hasattr(err_file, "close"):
            err_file.close()

    def _publish(self, packets):
        if not packets:
            return
        pre = bytearray(self.pre)
        gop = bytearray(self.gop)
        ready = self.ready
        marks = []
        key_pre = b""
        for pkt, video in packets:
            key = video and _is_key(pkt)
            marks.append((pkt, key))
            if not video:
                pre += pkt
                if len(pre) > self.PRE_LIMIT:
                    pre = pre[-self.PRE_LIMIT:]
                continue
            if key:
                # 关键帧连同前面的 pack / system header 一起作为新 GOP 起点
                key_pre = bytes(pre)
                gop = bytearray(pre) + pkt
                pre = bytearray()
                ready = True
            elif ready:
                gop += pre + pkt
                pre = bytearray()
            if len(gop) > self.GOP_LIMIT:
                gop = bytearray()
                ready = False
        with self.lock:
            self.pre = bytes(pre)
            self.gop = bytes(gop)
            self.ready = ready
            subs = list(self.subs)
            for sub in subs:
                q = sub["queue"]
                for pkt, key in marks:
                    if key:
                        # 关键帧强制对齐：丢掉旧 GOP 积压，补上 pack header
                        drained = False
                        try:
                            while True:
                                q.get_nowait()
                                drained = True
                        except queue.Empty:
                            pass
                        if drained and key_pre:
                            try:
                                q.put_nowait(key_pre)
                            except queue.Full:
                                pass
                        try:
                            q.put_nowait(pkt)
                        except queue.Full:
                            pass
                        sub["resync"] = False
                    elif sub["resync"]:
                        continue
                    else:
                        try:
                            q.put_nowait(pkt)
                        except queue.Full:
                            # 消费者跟不上，丢积压等下一个关键帧重新对齐
                            sub["resync"] = True


SOURCES = {}
SOURCES_LOCK = threading.Lock()


def _acquire_source(path):
    """按 RTSP 地址共享一路 PS 源；同一路的多个会话共用一次拉流。"""
    url = _rtsp_url(path)
    stale = None
    with SOURCES_LOCK:
        src = SOURCES.get(url)
        if src is not None and src.dead:
            SOURCES.pop(url, None)
            stale = src
            src = None
        if src is None:
            src = PsSource(url, _live_cmd(path))
            SOURCES[url] = src
            src.start()
        src.refs += 1
    if stale is not None:
        stale.stop()
    return src


def _release_source(src):
    stop_it = False
    with SOURCES_LOCK:
        src.refs -= 1
        if src.refs <= 0 and SOURCES.get(src.key) is src:
            SOURCES.pop(src.key, None)
            stop_it = True
    if stop_it:
        src.stop()


def _run_shared(src, snd, ip, port, pt, ssrc, tcp, state, stream):
    """订阅共享 PS 源，按本会话的 SSRC / 端口打 RTP。"""
    sub = src.subscribe()
    try:
        while not stream["stop"].is_set() and not src.dead:
            try:
                block = sub["queue"].get(timeout=0.5)
            except queue.Empty:
                continue
            if block is _SENTINEL:
                break
            ts = _rtp_ts(state, _pkt_pts(block))
            for off in range(0, len(block), RTP_PAYLOAD):
                data = block[off:off + RTP_PAYLOAD]
                rtp = (struct.pack("!BBHII", 0x80, pt, state["seq"],
                                   ts, ssrc) + data)
                try:
                    if tcp:
                        snd.sendall(struct.pack("!H", len(rtp)) + rtp)
                        sent_bytes = len(rtp) + 2
                    else:
                        snd.sendto(rtp, (ip, port))
                        sent_bytes = len(rtp)
                except OSError as exc:
                    log(f"[MEDIA] RTP 发送中断（平台关闭连接或网络不可达）: {exc}")
                    return "send"
                _traffic_add(tx=sent_bytes, rtp=len(rtp), packets=1)
                state["seq"] = (state["seq"] + 1) & 0xFFFF
                state["sent"] += 1
            if state["sent"] - state["last_log"] >= 200:
                state["last_log"] = state["sent"]
                log(f"[MEDIA] 通道 {stream.get('channel') or '-'} "
                    f"已发送 {state['sent']} 个 RTP 包")
    finally:
        src.unsubscribe(sub)
    return "stop" if stream["stop"].is_set() else "source"


def _media_ready():
    """点播前探测媒体源；真实设备无源时回 488，而不是让平台等到超时。"""
    m = re.match(r"rtsp://(?:[^@/]*@)?([^:/]+)(?::(\d+))?", RTSP_URL)
    if not m:
        return True
    host = m.group(1)
    port = int(m.group(2) or 554)
    try:
        socket.create_connection((host, port), timeout=1.0).close()
        return True
    except OSError:
        return False


def _path_ready(path):
    """MediaMTX 里该路是否已有推流发布者。

    返回 True / False；查询不了（外部 RTSP 源、API 未开）返回 None，
    调用方按「无法判断」处理，保持旧行为。
    """
    if RTSP_URL_CFG not in ("auto", "", None):
        return None
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:9997/v3/paths/get/"
                + urllib.parse.quote(str(path), safe=""),
                timeout=0.8) as r:
            data = json.load(r)
    except urllib.error.HTTPError as exc:
        # path 还没被创建/发布，MediaMTX 返回 404，就是明确的「未就绪」
        return False if exc.code == 404 else None
    except (OSError, ValueError):
        return None
    return bool(data.get("ready"))


def _wait_path_ready(path, timeout=None):
    """等该路出发布者：刚重启的采集需要几秒才能推上来。

    返回 True / False / None（无法判断）。超时仍未就绪返回 False，
    由 INVITE 决定是回 480 还是继续延迟启动。
    """
    limit = MEDIA_READY_TIMEOUT if timeout is None else timeout
    deadline = time.time() + max(0.0, limit)
    state = _path_ready(path)
    while state is False and time.time() < deadline:
        time.sleep(0.2)
        state = _path_ready(path)
    return state


def _live_cmd(path="live"):
    return [
        paths.ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
        "-rtsp_transport", "tcp", "-i", _rtsp_url(path),
        "-c:v", "copy", "-an", "-f", "mpegts", "-",
    ]


def _stream_list():
    """当前活跃推流快照，供 runtime 和流量页使用。"""
    with STREAMS_LOCK:
        return [dict(s) for s in STREAMS.values() if not s["stop"].is_set()]


def _refresh_playback_state():
    """把活跃推流写进 runtime；多路并发时不能再互相覆盖成 idle。"""
    active = _stream_list()
    stamp = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    if not active:
        _write_runtime("gb_playback.json", {
            "active": False, "mode": "idle", "count": 0,
            "updated": stamp,
        })
        return
    first = active[0]
    _write_runtime("gb_playback.json", {
        "active": True,
        "mode": first.get("mode") or "live",
        "target": first.get("target") or "",
        "url": first.get("url") or "",
        "start": first.get("start") or None,
        "end": first.get("end") or None,
        "count": len(active),
        "channels": [s.get("channel") or "" for s in active],
        "streams": [
            {"channel": s.get("channel") or "",
             "mode": s.get("mode") or "live",
             "target": s.get("target") or "",
             "call_id": s.get("call_id") or ""}
            for s in active
        ],
        "updated": stamp,
    })


def _stream_summary():
    """流量页显示用的聚合状态。"""
    active = _stream_list()
    if not active:
        return {"mode": "idle", "target": ""}
    modes = {s.get("mode") or "live" for s in active}
    mode = "live" if "live" in modes else next(iter(modes))
    if len(active) > 1:
        return {"mode": mode, "target": f"{len(active)} 路"}
    return {"mode": mode, "target": active[0].get("target") or ""}


def stream_worker(ip, port, pt, ssrc, tcp=False, mode="live",
                  start=None, end=None, path="live", stream=None):
    label = "回放" if mode == "playback" else "实时"
    channel = stream.get("channel") or "-"
    log(f"[MEDIA] 开始{label}推流 通道 {channel} -> {ip}:{port} "
        f"{'TCP' if tcp else 'UDP'} PT={pt} SSRC={ssrc:08X}")

    segments = []
    if mode == "playback":
        segments = _playback_segments(start, end)
        if segments:
            log(f"[MEDIA] 回放 {len(segments)} 个本地录像分段")
        else:
            log("[MEDIA] 没有匹配的录像文件，回退实时流")
            mode = "live"
            stream["mode"] = "live"

    # 一次 INVITE 对应一次推流；媒体连接断开即结束，等待平台重新 INVITE
    state = {"t0": time.time(), "seq": random.randint(0, 65535),
             "sent": 0, "last_log": 0, "ts": 0, "last_pts": None,
             "pts_base": 0, "ts_base": 0}
    # 结束原因：source（媒体源没了）/ stop（平台停止）/ send（RTP 发不出去）
    reason = "source"
    try:
        if tcp:
            try:
                snd = socket.create_connection((ip, port), timeout=5)
                snd.settimeout(10)
            except OSError as exc:
                log(f"[MEDIA] 连接平台失败: {exc}")
                reason = "send"
                return
        else:
            snd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if mode == "playback":
                for path, offset, duration in segments:
                    if stream["stop"].is_set():
                        break
                    cmd = [paths.ffmpeg_exe(), "-hide_banner",
                           "-loglevel", "error"]
                    if offset > 0:
                        cmd += ["-ss", f"{offset:.3f}"]
                    fmt = ("mpegts" if path.lower().endswith(".ts")
                           else "mpeg")
                    cmd += ["-re", "-f", fmt, "-i", path,
                            "-t", f"{duration:.3f}",
                            "-c:v", "copy", "-an", "-f", "mpegts", "-"]
                    reason = _ps_pump(cmd, snd, ip, port, pt, ssrc,
                                      tcp, state, stream)
                    if reason in ("stop", "send"):
                        break
            elif SHARED_SOURCE:
                src = None
                try:
                    src = _acquire_source(path)
                    reason = _run_shared(src, snd, ip, port, pt, ssrc,
                                         tcp, state, stream)
                except Exception as exc:  # noqa: BLE001
                    log(f"[MEDIA] 共享源不可用，回退独立拉流: {exc}")
                    reason = _ps_pump(_live_cmd(path), snd, ip, port, pt,
                                      ssrc, tcp, state, stream)
                finally:
                    if src is not None:
                        _release_source(src)
            else:
                reason = _ps_pump(_live_cmd(path), snd, ip, port, pt, ssrc,
                                  tcp, state, stream)
        finally:
            try:
                snd.close()
            except OSError:
                pass
    finally:
        # 推流自己结束（源断了/回放推完）而不是平台叫停时，主动结束会话，
        # 否则平台会一直挂着 dialog 等超时。
        if reason == "source" and not stream["stop"].is_set():
            _send_bye(stream)
        with STREAMS_LOCK:
            if STREAMS.get(stream["call_id"]) is stream:
                STREAMS.pop(stream["call_id"], None)
        log(f"[MEDIA] {label}推流结束 通道 {channel}"
            f"（已发送 {state['sent']} 个 RTP 包）")
        _refresh_playback_state()


def start_stream(ip, port, pt, ssrc, tcp=False, mode="live",
                 start=None, end=None, path="live", call_id="", channel="",
                 dialog=None):
    """启动一路推流。

    同一通道重复点播会替换旧流；不同通道各起一个线程、一个 ffmpeg，
    互不干扰。Call-ID 是 BYE 精确停止的依据。
    """
    call_id = call_id or f"local-{uuid.uuid4().hex}"
    replaced = stop_stream(channel=channel) if channel else 0
    if replaced:
        log(f"[MEDIA] 通道 {channel} 重复点播，替换旧流（{replaced} 路）")

    stream = {
        "call_id": call_id,
        "channel": channel,
        "stop": threading.Event(),
        "proc": None,
        "mode": mode,
        "target": f"{ip}:{port}",
        "url": "",
        "dialog": dict(dialog or {}),
        "start": (start.strftime("%Y-%m-%dT%H:%M:%S")
                  if hasattr(start, "strftime") else None),
        "end": (end.strftime("%Y-%m-%dT%H:%M:%S")
                if hasattr(end, "strftime") else None),
    }
    with STREAMS_LOCK:
        STREAMS[call_id] = stream
    _refresh_playback_state()
    threading.Thread(
        target=stream_worker,
        args=(ip, port, pt, ssrc, tcp, mode, start, end, path, stream),
        daemon=True).start()


def stop_stream(call_id=None, channel=None):
    """停止推流；不传参数时停全部。

    BYE 用 Call-ID 精确停止；同通道替换用 channel。返回实际停止的路数。
    """
    with STREAMS_LOCK:
        if call_id:
            targets = [s for k, s in STREAMS.items() if k == call_id]
        elif channel:
            targets = [s for s in STREAMS.values()
                       if s.get("channel") == channel]
        else:
            targets = list(STREAMS.values())
    for stream in targets:
        stream["stop"].set()
        with STREAMS_LOCK:
            proc = stream.get("proc")
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
    if targets:
        _refresh_playback_state()
    return len(targets)


def _send_bye(stream):
    """媒体源彻底不可用时主动结束 SIP 会话。

    平台 BYE、同通道替换、正常停止都不发；只有推流已经无法恢复时才发，
    避免平台一直挂着会话等 3 分钟才自己清理。
    """
    d = stream.get("dialog") or {}
    call_id = d.get("call_id") or stream.get("call_id")
    if not call_id:
        return False
    to_hdr = d.get("from") or f"<sip:{SERVER_ID}@{SERVER_IP}:{SERVER_PORT}>"
    from_hdr = d.get("to") or f"<sip:{DEVICE_ID}@{DOMAIN}>"
    if "tag=" not in from_hdr:
        from_hdr = f"{from_hdr};tag={TAG}"
    m = re.match(r"\s*(\d+)", str(d.get("cseq") or ""))
    cseq = (int(m.group(1)) if m else CSEQ[0]) + 1
    lines = [
        f"BYE sip:{SERVER_ID}@{SERVER_IP}:{SERVER_PORT} SIP/2.0",
        f"Via: {via_value()}",
        f"From: {from_hdr}",
        f"To: {to_hdr}",
        f"Call-ID: {call_id}",
        f"CSeq: {cseq} BYE",
        f"Contact: {contact_value()}",
        "Max-Forwards: 70",
        f"User-Agent: {UA}",
        "Content-Length: 0", "", "",
    ]
    addr = d.get("addr") or (SERVER_IP, SERVER_PORT)
    ok = send_request("\r\n".join(lines).encode("utf-8"), addr, name="BYE")
    log(f"[SIP] 主动发送 BYE 结束会话 通道 {stream.get('channel') or '-'}"
        "（媒体源不可用）")
    return ok


# --------------------------------------------------------------------------
# 移动位置订阅（MobilePosition）
# --------------------------------------------------------------------------

MOBILE_SUB = {"addr": None, "until": 0.0, "to": "", "call_id": "",
              "event": "presence", "cseq": 1}
MOBILE_SUB_LOCK = threading.Lock()


def _parse_expires(value, default=3600):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def mobile_subscribe(addr, headers):
    """处理 SUBSCRIBE：记录订阅方，后续周期推送 MobilePosition。"""
    expires = _parse_expires(headers.get("expires"), 3600)
    event = headers.get("event", "presence")
    if expires <= 0:
        with MOBILE_SUB_LOCK:
            MOBILE_SUB["addr"] = None
        log("[SIP] 取消移动位置订阅")
        return
    with MOBILE_SUB_LOCK:
        MOBILE_SUB.update({
            "addr": addr,
            "until": time.time() + expires,
            "to": (headers.get("from")
                   or f"<sip:{SERVER_ID}@{SERVER_IP}:{SERVER_PORT}>"),
            "call_id": headers.get("call-id") or uuid.uuid4().hex,
            "event": event,
            "cseq": 1,
        })
    log(f"[SIP] 已订阅移动位置：{expires}s，Event={event}")


def send_mobile_position():
    with MOBILE_SUB_LOCK:
        addr = MOBILE_SUB["addr"]
        if not addr:
            return
        if time.time() > MOBILE_SUB["until"]:
            MOBILE_SUB["addr"] = None
            log("[SIP] 移动位置订阅到期")
            return
        MOBILE_SUB["cseq"] += 1
        cseq = MOBILE_SUB["cseq"]
        to_hdr = MOBILE_SUB["to"]
        call_id = MOBILE_SUB["call_id"]
        event = MOBILE_SUB["event"]
        remain = max(0, int(MOBILE_SUB["until"] - time.time()))

    state = PTZ.snapshot()
    base_lon, base_lat = _own_position()
    longitude = base_lon + state.get("pan", 0.0) * 0.0002
    latitude = base_lat + state.get("tilt", 0.0) * 0.0002
    sn = SN[0]
    SN[0] += 1
    body = (
        XML_HEAD
        + f"<Notify><CmdType>MobilePosition</CmdType><SN>{sn}</SN>"
        # 平台按通道编号查找通道，这里必须上报通道 ID 而不是设备 ID
        f"<DeviceID>{CHANNEL_ID}</DeviceID>"
        f"<Time>{time.strftime('%Y-%m-%dT%H:%M:%S')}</Time>"
        f"<Longitude>{longitude:.6f}</Longitude>"
        f"<Latitude>{latitude:.6f}</Latitude>"
        "<Speed>0.00</Speed><Direction>0.00</Direction></Notify>"
    )
    payload = body.encode("gb18030", "ignore")
    lines = [
        f"NOTIFY sip:{SERVER_IP}:{SERVER_PORT} SIP/2.0",
        f"Via: {via_value()}",
        f"From: <sip:{DEVICE_ID}@{DOMAIN}>;tag={TAG}",
        f"To: {to_hdr}",
        f"Call-ID: {call_id}",
        f"CSeq: {cseq} NOTIFY",
        f"Contact: {contact_value()}",
        "Max-Forwards: 70",
        f"Event: {event}",
        f"Subscription-State: active;expires={remain}",
        f"User-Agent: {UA}",
        "Content-Type: Application/MANSCDP+xml",
        f"Content-Length: {len(payload)}",
        "", "",
    ]
    send_sip("\r\n".join(lines).encode("utf-8") + payload, addr)


# --------------------------------------------------------------------------
# SIP 请求处理
# --------------------------------------------------------------------------

def handle_request(msg, addr):
    start = msg["start"]
    h = msg["headers"]
    method = start.split(" ")[0] if start else ""
    source = f"{addr[0]}:{addr[1]}" if addr else "?"

    if method == "MESSAGE":
        ctype = cmd_type_of(msg["body"])
        # 入向命令留痕：平台查询没回应时可以确认请求是否真的到达设备
        log(f"[SIP] 收到 {ctype or 'unknown'} MESSAGE from {source} "
            f"({len(msg['body'])} 字节)")
        sn = sn_of(msg["body"])
        if ctype == "Catalog":
            on_catalog(sn)
        elif ctype == "DeviceInfo":
            on_device_info(sn)
        elif ctype == "DeviceStatus":
            on_device_status(sn)
        elif ctype == "RecordInfo":
            on_record_info(sn, msg["body"])
        elif ctype == "PresetQuery":
            on_preset_query(sn, msg["body"])
        elif ctype == "ConfigDownload":
            on_config_download(sn, msg["body"])
        elif ctype == "DeviceControl":
            on_device_control(sn, msg["body"])
        else:
            log(f"[SIP] MESSAGE {ctype or 'unknown'}")
        reply(addr, msg)

    elif method == "INVITE":
        sdp = msg["body"]
        media = parse_sdp(sdp)
        ip, port = media["ip"], media["port"]
        pt, ssrc, tcp = media["pt"], media["ssrc"], media["tcp"]
        playback = media["session"].lower() == "playback" or "s=playback" in sdp.lower()
        pb_start = pb_end = None
        if playback:
            pb_start, pb_end = _parse_playback_range(media.get("url"))
            if not pb_start:
                pb_start, pb_end = _epoch_range(media.get("start"),
                                                media.get("end"))
            fmt = "%Y-%m-%d %H:%M:%S"
            log("[SIP] 回放时间段 "
                f"{pb_start.strftime(fmt) if pb_start else '未指定'} ~ "
                f"{pb_end.strftime(fmt) if pb_end else '未指定'}")
        if TARGET_IP_OVERRIDE and ip != TARGET_IP_OVERRIDE:
            log(f"[SIP] SDP 收流地址 {ip} 改写为 {TARGET_IP_OVERRIDE}")
            ip = TARGET_IP_OVERRIDE
        label = "回放" if playback else "点播"
        channel = _channel_from_request(msg, media)
        stream_path = _channel_stream_path(channel)
        log(f"[SIP] INVITE {label} 通道 {channel} -> 目标 {ip}:{port} "
            f"({'TCP' if tcp else 'UDP'})")
        if not ip or not port:
            reply(addr, msg, 488, "Not Acceptable Here")
            return
        if not playback and not _media_ready():
            log("[SIP] 媒体源不可用（RTSP/采集未运行），回 488")
            reply(addr, msg, 488, "Not Acceptable Here")
            return
        if not playback:
            # MediaMTX 端口通了不代表这一路已经有发布者：采集重启期间
            # live_N 还要几秒才推上来，此时回 200 OK 会 0 包退出。
            ready = _wait_path_ready(stream_path)
            if ready is False:
                log(f"[SIP] 通道 {channel} 媒体源 {stream_path} 未就绪，"
                    f"回 480（等待 {MEDIA_READY_TIMEOUT:g}s）")
                reply(addr, msg, 480, "Temporarily Unavailable")
                return
        m_line = f"m=video {LOCAL_PORT} {'TCP/RTP/AVP' if tcp else 'RTP/AVP'} {pt}"
        answer_lines = [
            "v=0",
            f"o={CHANNEL_ID} 0 0 IN IP4 {LOCAL_IP}",
            f"s={'Playback' if playback else 'Play'}",
            f"c=IN IP4 {LOCAL_IP}",
            "t=0 0",
            m_line,
            "a=sendonly",
        ]
        if PROTOCOL_VERSION == "2022":
            answer_lines.append("a=streamnumber:0")
        answer_lines.append(f"a=rtpmap:{pt} PS/90000")
        if tcp:
            answer_lines += ["a=setup:active", "a=connection:new"]
        answer_lines.append(f"y={ssrc:010d}")
        answer = "\r\n".join(answer_lines) + "\r\n"
        reply(addr, msg, 200, "OK", answer, "application/sdp")

        start_stream(ip, port, pt, ssrc, tcp,
                     mode="playback" if playback else "live",
                     start=pb_start, end=pb_end, path=stream_path,
                     call_id=h.get("call-id", ""), channel=channel,
                     dialog={"to": h.get("to", ""),
                             "from": h.get("from", ""),
                             "call_id": h.get("call-id", ""),
                             "cseq": h.get("cseq", ""),
                             "addr": addr})

    elif method == "CANCEL":
        call_id = h.get("call-id", "")
        stopped = stop_stream(call_id=call_id)
        log(f"[SIP] CANCEL 取消点播（停止 {stopped} 路）")
        reply(addr, msg)

    elif method == "ACK":
        log("[SIP] ACK")

    elif method == "BYE":
        call_id = h.get("call-id", "")
        if call_id:
            # 只认 Call-ID：同一通道重复点播时，旧 dialog 的 BYE 晚到，
            # 按通道兜底会误停刚建立的新流
            stopped = stop_stream(call_id=call_id)
            if stopped:
                log(f"[SIP] BYE 停止 {stopped} 路推流")
            else:
                log("[SIP] BYE 的 Call-ID 没有对应推流，忽略")
        else:
            channel = _channel_from_request(msg, {})
            stopped = stop_stream(channel=channel)
            log(f"[SIP] BYE 缺少 Call-ID，按通道 {channel} 停止 {stopped} 路推流")
        reply(addr, msg)

    elif method == "OPTIONS":
        reply(addr, msg)

    elif method == "SUBSCRIBE":
        expires = _parse_expires(h.get("expires"), 3600)
        mobile_subscribe(addr, h)
        reply(addr, msg, extra_headers=[
            f"Event: {h.get('event', 'presence')}",
            f"Expires: {expires}",
        ])

    else:
        log(f"[SIP] 未处理请求 {method}")
        reply(addr, msg, 405, "Method Not Allowed")


def save_reg_state(ok, reason=""):
    """把注册状态写进 runtime，客户端据此显示真实的在线状态。"""
    _write_runtime("gb_state.json", {
        "registered": bool(ok),
        "server": f"{SERVER_IP}:{SERVER_PORT}",
        "local_ip": LOCAL_IP,
        "local_port": TRANSPORT.local_port() or LOCAL_PORT,
        "transport": SIP_TRANSPORT,
        "device_id": DEVICE_ID,
        "mode": "ipc" if IPC_MODE else "nvr",
        "channel_index": IPC_INDEX,
        "at": time.time(),
        "expires": register_expires,
        "reason": reason,
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })


def handle_response(msg):
    global registered, register_expires
    _txn_resolve(msg)
    start = msg["start"]
    m = re.match(r"SIP/2\.0\s+(\d+)", start)
    if not m:
        return
    code = int(m.group(1))
    cseq = msg["headers"].get("cseq", "")
    if code == 401 and "REGISTER" in cseq:
        handle_401(msg["headers"])
    elif code == 200 and "REGISTER" in cseq:
        if not registered:
            log("[SIP] 注册成功，设备在线")
        # 平台给出的有效期优先，和真实设备一致
        try:
            value = int(float(msg["headers"].get("expires", "") or 0))
        except (TypeError, ValueError):
            value = 0
        if 60 <= value <= 86400:
            register_expires = value
        registered = True
        save_reg_state(True)
    elif code >= 400:
        log(f"[SIP] 收到 {code}: {start}")
        if "REGISTER" in cseq:
            registered = False
            save_reg_state(False, str(code))


# --------------------------------------------------------------------------
# 本地控制口（桌面客户端用，不经过上级平台）
# --------------------------------------------------------------------------

def _control_reply(conn, payload):
    try:
        conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    except OSError:
        pass


def _control_conn(conn):
    with conn:
        conn.settimeout(3)
        data = b""
        while b"\n" not in data and len(data) < 65536:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        if not data:
            return
        try:
            payload = json.loads(data.split(b"\n")[0].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            _control_reply(conn, {"ok": False, "error": "invalid json"})
            return

        cmd = payload.get("cmd")
        if cmd == "ptz":
            direction = str(payload.get("direction") or "stop")
            if direction == "stop":
                PTZ.stop()
                desc = "停止"
            else:
                try:
                    speed = int(payload.get("speed", 128))
                except (TypeError, ValueError):
                    speed = 128
                PTZ.move(direction, speed)
                desc = f"{direction} speed={speed}"
            log(f"[CTRL] 本地 {desc}")
            _control_reply(conn, {"ok": True, "result": desc,
                                  "state": PTZ.snapshot()})
        elif cmd == "preset":
            action = str(payload.get("action") or "")
            try:
                index = int(payload.get("index", 1))
            except (TypeError, ValueError):
                index = 1
            if action == "set":
                PTZ.set_preset(index)
                desc = f"设置预置位 {index}"
            elif action == "remove":
                PTZ.remove_preset(index)
                desc = f"删除预置位 {index}"
            elif action == "goto":
                ok = PTZ.goto_preset(index)
                desc = f"调用预置位 {index}" if ok else f"预置位 {index} 不存在"
                log(f"[CTRL] 本地 {desc}")
                _control_reply(conn, {"ok": ok, "result": desc,
                                      "state": PTZ.snapshot()})
                return
            else:
                _control_reply(conn, {"ok": False,
                                      "error": f"unknown action {action}"})
                return
            log(f"[CTRL] 本地 {desc}")
            _control_reply(conn, {"ok": True, "result": desc,
                                  "state": PTZ.snapshot()})
        elif cmd == "alarm":
            ok, message = trigger_alarm(
                str(payload.get("type") or "motion"),
                payload.get("priority", 1),
                str(payload.get("description") or ""),
                str(payload.get("device_id") or ""))
            log(f"[CTRL] 手动报警: {message}")
            _control_reply(conn, {"ok": ok, "result": message,
                                  "alarm": ALARM_STATE})
        elif cmd == "alarm_config":
            changes = {}
            if "enabled" in payload:
                ALARM_STATE["enabled"] = bool(payload["enabled"])
                changes["enabled"] = ALARM_STATE["enabled"]
            if "armed" in payload:
                ALARM_STATE["armed"] = bool(payload["armed"])
                changes["armed"] = ALARM_STATE["armed"]
            if payload.get("profile"):
                changes["profile"] = str(payload["profile"])
            for key, limit in (("channels", 64), ("loop_interval", 3600)):
                if key in payload:
                    try:
                        changes[key] = max(0, min(limit, int(payload[key])))
                    except (TypeError, ValueError):
                        pass
            if changes:
                _update_alarm_config(**changes)
            save_alarm_state()
            log(f"[CTRL] 报警配置 {changes}")
            _control_reply(conn, {"ok": True, "alarm": ALARM_STATE,
                                  "channels": channel_ids()})
        elif cmd == "alarm_loop":
            ALARM_LOOP["enabled"] = bool(payload.get("enabled"))
            if payload.get("type"):
                ALARM_LOOP["type"] = str(payload["type"])
            if payload.get("priority") is not None:
                try:
                    ALARM_LOOP["priority"] = max(
                        1, min(4, int(payload["priority"])))
                except (TypeError, ValueError):
                    pass
            if payload.get("interval") is not None:
                try:
                    ALARM_LOOP["interval"] = max(
                        5, min(3600, int(payload["interval"])))
                except (TypeError, ValueError):
                    pass
            log(f"[CTRL] 循环报警 {'开启' if ALARM_LOOP['enabled'] else '停止'}"
                f" 间隔 {ALARM_LOOP['interval']}s")
            _control_reply(conn, {"ok": True, "loop": ALARM_LOOP})
        elif cmd == "alarm_status":
            _control_reply(conn, {
                "ok": True, "alarm": ALARM_STATE, "loop": ALARM_LOOP,
                "channels": channel_ids(),
                "profile": ALARM_CFG.get("profile", "generic_ipc"),
            })
        elif cmd == "status":
            _control_reply(conn, {"ok": True, "state": PTZ.snapshot(),
                                  "alarm": ALARM_STATE})
        else:
            _control_reply(conn, {"ok": False, "error": f"unknown cmd {cmd}"})


def control_worker():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("127.0.0.1", CONTROL_PORT))
        srv.listen(8)
    except OSError as exc:
        log(f"[CTRL] 本地控制口 {CONTROL_PORT} 不可用: {exc}")
        return
    srv.settimeout(1.0)
    log(f"[CTRL] 本地控制口 127.0.0.1:{CONTROL_PORT}")
    while True:
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        threading.Thread(target=_control_conn, args=(conn,), daemon=True).start()
    srv.close()


def traffic_worker():
    last_tx = last_rx = 0
    last = time.time()
    while True:
        time.sleep(1)
        now = time.time()
        dt = max(0.2, now - last)
        last = now
        with TRAFFIC_LOCK:
            snapshot = dict(TRAFFIC)
        tx = snapshot["tx_bytes"]
        rx = snapshot["rx_bytes"]
        summary = _stream_summary()
        snapshot.update({
            "up_bps": max(0.0, (tx - last_tx) / dt),
            "down_bps": max(0.0, (rx - last_rx) / dt),
            "mode": summary["mode"],
            "target": summary["target"],
            "updated": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        })
        last_tx, last_rx = tx, rx
        _write_runtime("gb_traffic.json", snapshot)


# --------------------------------------------------------------------------
# 主循环
# --------------------------------------------------------------------------

def main():
    global registered
    log("=" * 60)
    log(" GB28181 设备端模拟器")
    log(f" 平台     : {SERVER_IP}:{SERVER_PORT}  域 {DOMAIN}  服务ID {SERVER_ID}")
    log(f" 设备 ID  : {DEVICE_ID}  本地 {LOCAL_IP}:{TRANSPORT.local_port() or LOCAL_PORT}")
    log(f" 通道 ID  : {CHANNEL_ID}")
    log(f" 媒体源   : {RTSP_URL}")
    log(f" 信令传输 : {SIP_TRANSPORT.upper()}"
        + ("（主动连接平台并保持长连接）" if SIP_TRANSPORT == "tcp"
           else f"（本地端口 {LOCAL_PORT}）"))
    log(f" 接入形态 : "
        + (f"IPC 独立设备（第 {IPC_INDEX + 1} 路）" if IPC_MODE
           else f"NVR 多通道（{channel_count()} 路）"))
    log(f" 协议版本 : GB/T 28181-{PROTOCOL_VERSION}  (X-GB-Ver {GB_VER})")
    log(f" 云台控制 : 平台 PTZCmd + 本地 127.0.0.1:{CONTROL_PORT}")
    log("=" * 60)

    threading.Thread(target=control_worker, daemon=True).start()
    threading.Thread(target=traffic_worker, daemon=True).start()
    save_reg_state(False, "starting")
    save_alarm_state()
    send_register()

    last_keepalive = 0.0
    last_register = time.time()
    last_position = 0.0
    last_alarm_loop = 0.0
    tcp_seen = TRANSPORT.connected()
    while True:
        try:
            data, addr = TRANSPORT.recv()
        except (ConnectionResetError, ConnectionAbortedError):
            # Windows 下对端端口不可达时 UDP socket 会收到 ICMP，不能因此退出
            data = None
            addr = None
        except OSError as exc:
            log(f"[SIP] 传输层错误: {exc}，继续运行")
            time.sleep(0.5)
            data = None
            addr = None

        if data:
            _traffic_add(rx=len(data))
            with TRAFFIC_LOCK:
                TRAFFIC["sip_rx"] += len(data)
            msg = parse_sip(data)
            if msg["start"].startswith("SIP/2.0"):
                handle_response(msg)
            else:
                method = msg["start"].split(" ")[0] if msg["start"] else "?"
                now = time.time()
                key = _request_key(msg)
                cached = _seen_get(key, now)
                if cached:
                    # 同一事务的重发：只重发上次响应，不重复执行
                    if cached["data"]:
                        send_sip(cached["data"], addr)
                    log(f"[SIP] {method} 重发，回缓存响应")
                else:
                    REPLY_DATA[0] = None
                    try:
                        handle_request(msg, addr)
                    except Exception as exc:  # noqa: BLE001
                        log(f"[SIP] 处理 {method} 出错: {exc}")
                        reply(addr, msg, 500, "Server Internal Error")
                    _seen_put(key, REPLY_DATA[0], now)

        now = time.time()
        txn_tick()
        # TCP 断开时平台已经丢了设备状态，本地也要降级并尽快重连重注册
        if SIP_TRANSPORT == "tcp" and not TRANSPORT.connected():
            if registered:
                registered = False
                save_reg_state(False, "tcp disconnected")
            if tcp_seen:
                tcp_seen = False
                last_register = 0.0
                log("[SIP] TCP 已断开，准备重新注册")
        elif SIP_TRANSPORT == "tcp":
            tcp_seen = True
        if registered and now - last_keepalive >= HEARTBEAT:
            send_keepalive()
            last_keepalive = now
        # 未注册时 60 秒重试一次；已注册时按平台给的有效期提前刷新
        interval = max(60, register_expires - 60) if registered else 60
        if SIP_TRANSPORT == "tcp" and not TRANSPORT.connected():
            # 平台还没起来或暂时不可达，短间隔重试，别等 60 秒
            interval = 5
        if now - last_register >= interval:
            send_register()
            last_register = now
        if now - last_position >= POSITION_INTERVAL:
            send_mobile_position()
            last_position = now
        if (ALARM_LOOP["enabled"]
                and now - last_alarm_loop >= ALARM_LOOP["interval"]):
            trigger_alarm(ALARM_LOOP["type"], ALARM_LOOP["priority"],
                          "", ALARM_LOOP.get("device_id", ""))
            last_alarm_loop = now


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        stop_stream()
        save_reg_state(False, "stopped")
        log("退出")
