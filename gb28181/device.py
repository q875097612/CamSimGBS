#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
USB Camera Simulator - GB/T 28181 设备端（IPC 模拟）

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
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config", "gb28181.json")
LOG_DIR = os.path.join(ROOT, "logs")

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

UA = "USB-Camera-Simulator/1.0"


def detect_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


LOCAL_IP = detect_ip()
RTSP_URL = f"rtsp://127.0.0.1:8554/live" if RTSP_URL_CFG in ("auto", "", None) else RTSP_URL_CFG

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
    sock.sendto(build_register(cseq, auth), (SERVER_IP, SERVER_PORT))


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
    sock.sendto(build_message(body, next_cseq()), (SERVER_IP, SERVER_PORT))


def send_keepalive():
    SN[0] += 1
    body = (XML_HEAD
            + f"<Notify><CmdType>Keepalive</CmdType><SN>{SN[0]}</SN>"
            f"<DeviceID>{DEVICE_ID}</DeviceID><Status>OK</Status></Notify>")
    send_message(body)
    log("[SIP] Keepalive")


def build_response(req, code: int, reason: str, body: str = "", content_type: str = None) -> bytes:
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
    if body:
        payload = body.encode("utf-8")
        if content_type:
            lines.append(f"Content-Type: {content_type}")
        lines.append(f"Content-Length: {len(payload)}")
        lines += ["", ""]
        return "\r\n".join(lines).encode("utf-8") + payload
    lines += ["Content-Length: 0", "", ""]
    return "\r\n".join(lines).encode("utf-8")


def reply(addr, req, code=200, reason="OK", body="", content_type=None):
    sock.sendto(build_response(req, code, reason, body, content_type), addr)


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
        f"<Status>ON</Status></Item></DeviceList></Response>"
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
        f"<Channel>1</Channel></Response>"
    )
    send_message(body)
    log("[SIP] DeviceInfo 应答")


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


def on_record_info(sn):
    # 模拟设备无本地录像，返回空列表，避免平台等待超时
    body = (
        XML_HEAD
        + f"<Response><CmdType>RecordInfo</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{CHANNEL_ID}</DeviceID><Name>{CHANNEL_NAME}</Name>"
        f"<SumNum>0</SumNum><RecordList Num=\"0\"></RecordList></Response>"
    )
    send_message(body)
    log("[SIP] RecordInfo 应答（无录像）")


# --------------------------------------------------------------------------
# 媒体推流
# --------------------------------------------------------------------------

def parse_sdp(sdp: str):
    ip = None
    port = None
    pt = PAYLOAD_TYPE
    ssrc = None
    tcp = False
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
    if ssrc:
        try:
            ssrc_int = int(ssrc, 10) if ssrc.isdigit() else int(ssrc, 16)
        except ValueError:
            ssrc_int = random.randint(1, 0xFFFFFFFF)
    else:
        ssrc_int = random.randint(1, 0xFFFFFFFF)
    return ip, port, pt, ssrc_int & 0xFFFFFFFF, tcp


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


def stream_worker(ip, port, pt, ssrc, tcp=False):
    global stream_proc
    log(f"[MEDIA] 开始推流 -> {ip}:{port} {'TCP' if tcp else 'UDP'} PT={pt} SSRC={ssrc:08X}")
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-rtsp_transport", "tcp", "-i", RTSP_URL,
        "-c:v", "copy", "-an", "-f", "vob", "-",
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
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
                        snd.sendall(struct.pack("!H", len(pkt)) + pkt)
                    else:
                        snd.sendto(pkt, (ip, port))
                except OSError:
                    break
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
        log("[MEDIA] 推流结束")


def start_stream(ip, port, pt, ssrc, tcp=False):
    global stream_thread
    stop_stream()
    stop_event.clear()
    stream_thread = threading.Thread(
        target=stream_worker, args=(ip, port, pt, ssrc, tcp), daemon=True)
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
            on_record_info(sn)
        else:
            log(f"[SIP] MESSAGE {ctype or 'unknown'}")
        reply(addr, msg)

    elif method == "INVITE":
        sdp = msg["body"]
        ip, port, pt, ssrc, tcp = parse_sdp(sdp)
        if TARGET_IP_OVERRIDE and ip != TARGET_IP_OVERRIDE:
            log(f"[SIP] SDP 收流地址 {ip} 改写为 {TARGET_IP_OVERRIDE}")
            ip = TARGET_IP_OVERRIDE
        log(f"[SIP] INVITE 点播 -> 目标 {ip}:{port} ({'TCP' if tcp else 'UDP'})")
        if not ip or not port:
            reply(addr, msg, 488, "Not Acceptable Here")
            return
        m_line = f"m=video {LOCAL_PORT} {'TCP/RTP/AVP' if tcp else 'RTP/AVP'} {pt}"
        answer_lines = [
            "v=0",
            f"o={CHANNEL_ID} 0 0 IN IP4 {LOCAL_IP}",
            "s=Play",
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
        start_stream(ip, port, pt, ssrc, tcp)

    elif method == "ACK":
        log("[SIP] ACK")

    elif method == "BYE":
        log("[SIP] BYE 停止推流")
        stop_stream()
        reply(addr, msg)

    elif method == "OPTIONS":
        reply(addr, msg)

    elif method == "SUBSCRIBE":
        reply(addr, msg)

    else:
        log(f"[SIP] 未处理请求 {method}")
        reply(addr, msg, 405, "Method Not Allowed")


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
    elif code >= 400:
        log(f"[SIP] 收到 {code}: {start}")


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
    log("=" * 60)

    send_register()

    last_keepalive = 0.0
    last_register = time.time()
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


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        stop_stream()
        log("退出")
