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
import random
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(HERE)
for _p in (HERE, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:  # 包导入（打包后与 --service 分流）
    from .ptz import PtzController, parse_ptz_cmd  # noqa: F401
except ImportError:  # 直接运行脚本
    from ptz import PtzController, parse_ptz_cmd  # noqa: F401,E402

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
LOCAL_PORT = int(DEV.get("local_port", 15090))
REGISTER_EXPIRE = int(DEV.get("register_expire", 3600))
HEARTBEAT = int(DEV.get("heartbeat", 60))
# wvp 只在心跳参数与库中默认值（60s/3 次）不同时，才把 BasicParam 里的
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

MEDIA = CFG["media"]
RTSP_URL_CFG = MEDIA.get("rtsp_url", "auto")
PAYLOAD_TYPE = int(MEDIA.get("payload_type", 96))
# 可选：平台 SDP 里的收流地址不可达时（多网卡/NAT），强制改写媒体目标 IP
TARGET_IP_OVERRIDE = MEDIA.get("target_ip") or None
# RTP 负载大小。VPN / 隧道 MTU 较小时需调低（1200 可适配 1430 MTU 的隧道）
RTP_PAYLOAD = int(MEDIA.get("rtp_payload_size", 1200))
# 协议版本：2016 / 2022
PROTOCOL_VERSION = str(MEDIA.get("protocol_version", "2016"))
GB_VER = "3.0" if PROTOCOL_VERSION == "2022" else "2.0"
# 2022 使用 GB18030（GB2312 超集），2016 设备同样可解析
XML_CHARSET = "GB18030" if PROTOCOL_VERSION == "2022" else "GB2312"
XML_HEAD = f'<?xml version="1.0" encoding="{XML_CHARSET}"?>\r\n'

UA = "CamSimGBS/1.0"

# GB28181 平台下发云台时与本地控制口共用同一个状态机
PTZ = PtzController(os.path.join(RUNTIME_DIR, "gb_ptz.json"))
PLAYBACK_PATH = os.path.join(RUNTIME_DIR, "gb_playback.json")
CONTROL_PORT = int(DEV.get("control_port", 15091))

current_session = {"mode": "idle", "start": None, "end": None,
                   "started_at": None, "target": None}


def detect_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def _rtsp_url():
    """媒体源地址；auto 时按 onvif.json 的 RTSP 认证配置拼凭据。"""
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
    return f"rtsp://{userinfo}127.0.0.1:8554/live"


LOCAL_IP = detect_ip()
RTSP_URL = _rtsp_url()

sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.bind(("0.0.0.0", LOCAL_PORT))
sock.settimeout(1.0)

TAG = uuid.uuid4().hex[:10]
CALL_ID = uuid.uuid4().hex + "@" + LOCAL_IP
CSEQ = [1]
SN = [1]
registered = False
nonce = ""
realm = DOMAIN
qop = ""

stop_event = threading.Event()
stream_thread = None
stream_proc = None
stream_lock = threading.Lock()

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


def send_sip(data, addr):
    try:
        sock.sendto(data, addr)
        _traffic_add(tx=len(data), rx=0)
        with TRAFFIC_LOCK:
            TRAFFIC["sip_tx"] += len(data)
    except OSError:
        pass


# --------------------------------------------------------------------------
# SIP 基础
# --------------------------------------------------------------------------

def md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def next_cseq() -> int:
    CSEQ[0] += 1
    return CSEQ[0]


def parse_sip(data: bytes):
    text = data.decode("utf-8", "ignore")
    head, sep, body = text.partition("\r\n\r\n")
    lines = head.split("\r\n")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return {"start": lines[0] if lines else "", "headers": headers, "body": body}


def build_register(cseq: int, auth: str = None) -> bytes:
    uri = f"sip:{DOMAIN}@{SERVER_ID}"
    lines = [
        f"REGISTER {uri} SIP/2.0",
        f"Via: SIP/2.0/UDP {LOCAL_IP}:{LOCAL_PORT};rport;branch=z9hG4bK{uuid.uuid4().hex[:12]}",
        f"From: <sip:{DEVICE_ID}@{DOMAIN}>;tag={TAG}",
        f"To: <sip:{DEVICE_ID}@{DOMAIN}>",
        f"Call-ID: {CALL_ID}",
        f"CSeq: {cseq} REGISTER",
        f"Contact: <sip:{DEVICE_ID}@{LOCAL_IP}:{LOCAL_PORT}>",
        "Max-Forwards: 70",
        f"User-Agent: {UA}",
        f"X-GB-Ver: {GB_VER}",
        f"Expires: {REGISTER_EXPIRE}",
    ]
    if auth:
        lines.append(f"Authorization: {auth}")
    lines += ["Content-Length: 0", "", ""]
    return "\r\n".join(lines).encode("utf-8")


def send_register(auth: str = None):
    cseq = next_cseq()
    log(f"[SIP] REGISTER -> {SERVER_IP}:{SERVER_PORT} (CSeq {cseq})")
    send_sip(build_register(cseq, auth), (SERVER_IP, SERVER_PORT))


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
    payload = body.encode("utf-8")
    lines = [
        f"MESSAGE {uri} SIP/2.0",
        f"Via: SIP/2.0/UDP {LOCAL_IP}:{LOCAL_PORT};rport;branch=z9hG4bK{uuid.uuid4().hex[:12]}",
        f"From: <sip:{DEVICE_ID}@{DOMAIN}>;tag={TAG}",
        f"To: <sip:{to_id}@{DOMAIN}>",
        f"Call-ID: {CALL_ID}",
        f"CSeq: {cseq} MESSAGE",
        f"Contact: <sip:{DEVICE_ID}@{LOCAL_IP}:{LOCAL_PORT}>",
        "Max-Forwards: 70",
        f"User-Agent: {UA}",
        "Content-Type: Application/MANSCDP+xml",
        f"Content-Length: {len(payload)}",
        "",
        "",
    ]
    return "\r\n".join(lines).encode("utf-8") + payload


def send_message(body: str):
    send_sip(build_message(body, next_cseq()), (SERVER_IP, SERVER_PORT))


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
    lines.append(f"Contact: <sip:{DEVICE_ID}@{LOCAL_IP}:{LOCAL_PORT}>")
    lines.append(f"User-Agent: {UA}")
    for item in (extra_headers or []):
        lines.append(item)
    if body:
        payload = body.encode("utf-8")
        if content_type:
            lines.append(f"Content-Type: {content_type}")
        lines.append(f"Content-Length: {len(payload)}")
        lines += ["", ""]
        return "\r\n".join(lines).encode("utf-8") + payload
    lines += ["Content-Length: 0", "", ""]
    return "\r\n".join(lines).encode("utf-8")


def reply(addr, req, code=200, reason="OK", body="", content_type=None,
          extra_headers=None):
    send_sip(build_response(req, code, reason, body, content_type,
                            extra_headers), addr)


# --------------------------------------------------------------------------
# MANSCDP 应答
# --------------------------------------------------------------------------

def cmd_type_of(body: str) -> str:
    m = re.search(r"<CmdType>(.*?)</CmdType>", body)
    return m.group(1) if m else ""


def sn_of(body: str) -> str:
    m = re.search(r"<SN>(.*?)</SN>", body)
    return m.group(1) if m else "1"


def on_catalog(sn):
    body = (
        XML_HEAD
        + f"<Response><CmdType>Catalog</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{DEVICE_ID}</DeviceID><SumNum>1</SumNum>"
        f'<DeviceList Num="1"><Item>'
        f"<DeviceID>{CHANNEL_ID}</DeviceID><Name>{CHANNEL_NAME}</Name>"
        f"<Manufacturer>{DEV.get('manufacturer', 'USB')}</Manufacturer>"
        f"<Model>{DEV.get('model', 'USB-CAM-1080P')}</Model><Owner>Owner</Owner>"
        f"<CivilCode>{DEV.get('civil_code', '340200')}</CivilCode><Address>Address</Address>"
        f"<Parental>0</Parental><ParentID>{DEVICE_ID}</ParentID>"
        f"<SafetyWay>0</SafetyWay><RegisterWay>1</RegisterWay><Secrecy>0</Secrecy>"
        f"<Status>ON</Status><Position>{POSITION_CAPABILITY}</Position>"
        f"</Item></DeviceList></Response>"
    )
    send_message(body)
    log("[SIP] Catalog 应答")


def on_device_info(sn):
    body = (
        XML_HEAD
        + f"<Response><CmdType>DeviceInfo</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{DEVICE_ID}</DeviceID><Result>OK</Result>"
        f"<DeviceName>{CHANNEL_NAME}</DeviceName>"
        f"<Manufacturer>{DEV.get('manufacturer', 'USB')}</Manufacturer>"
        f"<Model>{DEV.get('model', 'USB-CAM-1080P')}</Model>"
        f"<Firmware>{DEV.get('firmware', '1.0.0')}</Firmware>"
        f"<Channel>1</Channel>"
        f"<PositionCapability>{POSITION_CAPABILITY}</PositionCapability>"
        f"<Longitude>{LONGITUDE}</Longitude><Latitude>{LATITUDE}</Latitude>"
        f"</Response>"
    )
    send_message(body)
    log("[SIP] DeviceInfo 应答")


def on_config_download(sn, body=""):
    """ConfigDownload 应答：wvp 从 BasicParam 读取位置能力等参数。"""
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
    try:
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        path = os.path.join(RUNTIME_DIR, name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass


def _record_segments(body=""):
    """按查询时间段生成假录像段，最多 8 段、每段 2 小时。"""
    now = datetime.now()
    default_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = _parse_time(_text_of(body, "StartTime"), default_start)
    end = _parse_time(_text_of(body, "EndTime"), now)
    if end <= start:
        start, end = default_start, now
    if end - start > timedelta(hours=24):
        start = end - timedelta(hours=24)
    segments = []
    cursor = start
    step = timedelta(hours=2)
    while cursor < end and len(segments) < 8:
        seg_end = min(cursor + step, end)
        if seg_end - cursor >= timedelta(minutes=5):
            segments.append((cursor, seg_end))
        cursor = seg_end
    return segments


def on_record_info(sn, body=""):
    segments = _record_segments(body)
    items = "".join(
        f"<Item><DeviceID>{CHANNEL_ID}</DeviceID><Name>{CHANNEL_NAME}</Name>"
        f"<StartTime>{start:%Y-%m-%dT%H:%M:%S}</StartTime>"
        f"<EndTime>{end:%Y-%m-%dT%H:%M:%S}</EndTime>"
        "<Secrecy>0</Secrecy><Type>time</Type></Item>"
        for start, end in segments
    )
    resp = (
        XML_HEAD
        + f"<Response><CmdType>RecordInfo</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{CHANNEL_ID}</DeviceID><Name>{CHANNEL_NAME}</Name>"
        f"<SumNum>{len(segments)}</SumNum>"
        f'<RecordList Num="{len(segments)}">{items}</RecordList></Response>'
    )
    send_message(resp)
    _write_runtime("gb_records.json", {
        "segments": [
            {"start": s.strftime("%Y-%m-%dT%H:%M:%S"),
             "end": e.strftime("%Y-%m-%dT%H:%M:%S")}
            for s, e in segments
        ],
        "updated": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
    })
    log(f"[SIP] RecordInfo 应答（{len(segments)} 段）")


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
        log(f"[CTRL] AlarmCmd {_text_of(body, 'AlarmCmd')}")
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


class PSFixer:
    """
    ffmpeg 的 mpeg muxer 会把 H.264 的 PES stream_id 写成 0xE2，
    而 GB28181 / ZLMediaKit / EasyNVR 的 PS 解析通常只认 0xE0。
    这里按 PS 包边界解析并统一改成 0xE0。
    """

    def __init__(self):
        self.buf = b""

    def feed(self, data: bytes) -> bytes:
        self.buf += data
        out = bytearray()
        while True:
            j = self.buf.find(b"\x00\x00\x01")
            if j < 0:
                if len(self.buf) > 2:
                    out += self.buf[:-2]
                    self.buf = self.buf[-2:]
                break
            if j > 0:
                out += self.buf[:j]
                self.buf = self.buf[j:]
            if len(self.buf) < 6:
                break
            sid = self.buf[3]
            if sid == 0xBA:                       # pack header
                # MPEG-2: 14 bytes, MPEG-1: 12 bytes
                n = 14 if (self.buf[4] & 0xC0) == 0x40 else 12
            elif sid in (0xBB, 0xBE, 0xBF):       # system header / padding / private2
                n = 6 + ((self.buf[4] << 8) | self.buf[5])
            elif sid == 0xB9:                     # program end
                n = 4
            elif 0xE0 <= sid <= 0xEF:             # video PES
                ln = (self.buf[4] << 8) | self.buf[5]
                if ln:
                    n = 6 + ln
                else:
                    nxt = self.buf.find(b"\x00\x00\x01", 6)
                    n = nxt if nxt > 0 else len(self.buf)
            else:
                out += self.buf[:3]
                self.buf = self.buf[3:]
                continue
            if len(self.buf) < n:
                break
            pkt = bytearray(self.buf[:n])
            if 0xE0 <= sid <= 0xEF:
                pkt[3] = 0xE0
            out += pkt
            self.buf = self.buf[n:]
        return bytes(out)


def stream_worker(ip, port, pt, ssrc, tcp=False, mode="live"):
    global stream_proc
    label = "回放" if mode == "playback" else "实时"
    log(f"[MEDIA] 开始{label}推流 -> {ip}:{port} "
        f"{'TCP' if tcp else 'UDP'} PT={pt} SSRC={ssrc:08X}")
    cmd = [
        paths.ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
        "-rtsp_transport", "tcp", "-i", RTSP_URL,
        "-c:v", "copy", "-an", "-f", "vob", "-",
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                                creationflags=CREATE_NO_WINDOW)
    except OSError as exc:
        log(f"[MEDIA] 无法启动 ffmpeg: {exc}")
        return
    with stream_lock:
        stream_proc = proc

    if tcp:
        try:
            snd = socket.create_connection((ip, port), timeout=5)
            snd.settimeout(10)
        except OSError as exc:
            log(f"[MEDIA] TCP 连接平台失败: {exc}")
            proc.terminate()
            with stream_lock:
                stream_proc = None
            return
    else:
        snd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    seq = random.randint(0, 65535)
    start = time.time()
    sent = 0
    last_log = 0
    fixer = PSFixer()
    try:
        while not stop_event.is_set():
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            ps = fixer.feed(chunk)
            if not ps:
                continue
            for off in range(0, len(ps), RTP_PAYLOAD):
                data = ps[off:off + RTP_PAYLOAD]
                ts = int((time.time() - start) * 90000) & 0xFFFFFFFF
                pkt = struct.pack("!BBHII", 0x80, pt, seq, ts, ssrc) + data
                try:
                    if tcp:
                        frame = struct.pack("!H", len(pkt)) + pkt
                        snd.sendall(frame)
                        sent_bytes = len(frame)
                    else:
                        snd.sendto(pkt, (ip, port))
                        sent_bytes = len(pkt)
                except OSError:
                    break
                _traffic_add(tx=sent_bytes, rtp=len(pkt), packets=1)
                seq = (seq + 1) & 0xFFFF
                sent += 1
            if sent - last_log >= 500:
                last_log = sent
                log(f"[MEDIA] 已发送 {sent} 个 RTP 包")
    finally:
        try:
            snd.close()
        except OSError:
            pass
        try:
            proc.terminate()
        except OSError:
            pass
        with stream_lock:
            stream_proc = None
        log(f"[MEDIA] {label}推流结束")


def start_stream(ip, port, pt, ssrc, tcp=False, mode="live"):
    global stream_thread
    stop_stream()
    stop_event.clear()
    stream_thread = threading.Thread(
        target=stream_worker, args=(ip, port, pt, ssrc, tcp, mode), daemon=True)
    stream_thread.start()


def stop_stream():
    global stream_proc
    stop_event.set()
    with stream_lock:
        proc = stream_proc
    if proc:
        try:
            proc.terminate()
        except OSError:
            pass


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
    longitude = float(LONGITUDE) + state.get("pan", 0.0) * 0.0002
    latitude = float(LATITUDE) + state.get("tilt", 0.0) * 0.0002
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
        f"Via: SIP/2.0/UDP {LOCAL_IP}:{LOCAL_PORT};rport;branch=z9hG4bK{uuid.uuid4().hex[:12]}",
        f"From: <sip:{DEVICE_ID}@{DOMAIN}>;tag={TAG}",
        f"To: {to_hdr}",
        f"Call-ID: {call_id}",
        f"CSeq: {cseq} NOTIFY",
        f"Contact: <sip:{DEVICE_ID}@{LOCAL_IP}:{LOCAL_PORT}>",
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

    if method == "MESSAGE":
        ctype = cmd_type_of(msg["body"])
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
        if TARGET_IP_OVERRIDE and ip != TARGET_IP_OVERRIDE:
            log(f"[SIP] SDP 收流地址 {ip} 改写为 {TARGET_IP_OVERRIDE}")
            ip = TARGET_IP_OVERRIDE
        label = "回放" if playback else "点播"
        log(f"[SIP] INVITE {label} -> 目标 {ip}:{port} ({'TCP' if tcp else 'UDP'})")
        if not ip or not port:
            reply(addr, msg, 488, "Not Acceptable Here")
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

        current_session.update({
            "mode": "playback" if playback else "live",
            "start": media["start"],
            "end": media["end"],
            "url": media["url"],
            "started_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "target": f"{ip}:{port}",
        })
        _write_runtime("gb_playback.json",
                       dict(current_session, active=True))
        start_stream(ip, port, pt, ssrc, tcp,
                     mode="playback" if playback else "live")

    elif method == "ACK":
        log("[SIP] ACK")

    elif method == "BYE":
        log("[SIP] BYE 停止推流")
        stop_stream()
        current_session.update({"mode": "idle", "start": None, "end": None,
                                "url": "", "target": None})
        _write_runtime("gb_playback.json", {
            "active": False, "mode": "idle",
            "updated": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        })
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
        "device_id": DEVICE_ID,
        "at": time.time(),
        "expires": REGISTER_EXPIRE,
        "reason": reason,
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })


def handle_response(msg):
    global registered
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
        elif cmd == "status":
            _control_reply(conn, {"ok": True, "state": PTZ.snapshot()})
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
        snapshot.update({
            "up_bps": max(0.0, (tx - last_tx) / dt),
            "down_bps": max(0.0, (rx - last_rx) / dt),
            "mode": current_session.get("mode") or "idle",
            "target": current_session.get("target") or "",
            "updated": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        })
        last_tx, last_rx = tx, rx
        _write_runtime("gb_traffic.json", snapshot)


# --------------------------------------------------------------------------
# 主循环
# --------------------------------------------------------------------------

def main():
    log("=" * 60)
    log(" GB28181 设备端模拟器")
    log(f" 平台     : {SERVER_IP}:{SERVER_PORT}  域 {DOMAIN}  服务ID {SERVER_ID}")
    log(f" 设备 ID  : {DEVICE_ID}  本地 {LOCAL_IP}:{LOCAL_PORT}")
    log(f" 通道 ID  : {CHANNEL_ID}")
    log(f" 媒体源   : {RTSP_URL}")
    log(f" 协议版本 : GB/T 28181-{PROTOCOL_VERSION}  (X-GB-Ver {GB_VER})")
    log(f" 云台控制 : 平台 PTZCmd + 本地 127.0.0.1:{CONTROL_PORT}")
    log("=" * 60)

    threading.Thread(target=control_worker, daemon=True).start()
    threading.Thread(target=traffic_worker, daemon=True).start()
    save_reg_state(False, "starting")
    send_register()

    last_keepalive = 0.0
    last_register = time.time()
    last_position = 0.0
    while True:
        try:
            data, addr = sock.recvfrom(65535)
        except socket.timeout:
            data = None
            addr = None
        except (ConnectionResetError, ConnectionAbortedError):
            # Windows 下对端端口不可达时 UDP socket 会收到 ICMP，不能因此退出
            continue
        except OSError as exc:
            log(f"[SIP] socket 错误: {exc}，继续运行")
            time.sleep(0.5)
            continue

        if data:
            _traffic_add(rx=len(data))
            with TRAFFIC_LOCK:
                TRAFFIC["sip_rx"] += len(data)
            msg = parse_sip(data)
            if msg["start"].startswith("SIP/2.0"):
                handle_response(msg)
            else:
                handle_request(msg, addr)

        now = time.time()
        if registered and now - last_keepalive >= HEARTBEAT:
            send_keepalive()
            last_keepalive = now
        if now - last_register >= REGISTER_EXPIRE - 60:
            send_register()
            last_register = now
        if now - last_position >= POSITION_INTERVAL:
            send_mobile_position()
            last_position = now


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        stop_stream()
        save_reg_state(False, "stopped")
        log("退出")
