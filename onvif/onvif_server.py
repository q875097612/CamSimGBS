#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
USB Camera Simulator - ONVIF Profile S 设备端

把 MediaMTX 的 RTSP 流包装成一台标准 ONVIF 网络摄像机：
  - HTTP SOAP:  /onvif/device_service , /onvif/media_service
  - WS-Discovery: UDP 239.255.255.250:3702 (Probe / Resolve / Hello)

零第三方依赖，Python 3.9+。
"""
import json
import os
import re
import socket
import struct
import sys
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config", "onvif.json")
LOG_DIR = os.path.join(ROOT, "logs")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
        return json.load(f)


CFG = load_config()
DEV = CFG["device"]


def detect_ip():
    """取到外部路由所用的本机 IP"""
    if CFG.get("bind_ip"):
        return CFG["bind_ip"]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


IP = detect_ip()
HTTP_PORT = int(CFG.get("http_port", 8000))
BASE = f"http://{IP}:{HTTP_PORT}"
DEVICE_SERVICE = f"{BASE}/onvif/device_service"
MEDIA_SERVICE = f"{BASE}/onvif/media_service"

RTSP_CFG = CFG.get("rtsp_url", "auto")
RTSP_URL = f"rtsp://{IP}:8554/live" if RTSP_CFG in ("auto", "", None) else RTSP_CFG

WIDTH = int(CFG.get("width", 1920))
HEIGHT = int(CFG.get("height", 1080))
FPS = int(CFG.get("fps", 30))
BITRATE = int(CFG.get("bitrate", 3000))

# 固定 UUID：同一台设备重启后保持不变，平台不会重复添加
_serial = str(DEV.get("serial", "USB-CAM-0001"))
DEVICE_UUID = "urn:uuid:" + str(uuid.uuid5(uuid.NAMESPACE_OID, _serial))
WS_UUID = DEVICE_UUID.replace("urn:uuid:", "")

PROFILE_TOKEN = "Profile_Main"
VSC_TOKEN = "VideoSourceConfig_Main"
VENC_TOKEN = "VideoEncoderConfig_Main"
VSRC_TOKEN = "VideoSource_Main"


def envelope(body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<env:Envelope xmlns:env="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:tt="http://www.onvif.org/ver10/schema" '
        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
        'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
        'xmlns:tdv="http://www.onvif.org/ver10/deviceIO/wsdl">'
        f"<env:Body>{body}</env:Body></env:Envelope>"
    )


def fault(reason: str) -> str:
    return envelope(
        '<env:Fault><env:Code><env:Value>env:Sender</env:Value></env:Code>'
        f"<env:Reason><env:Text xml:lang=\"zh\">{reason}</env:Text></env:Reason></env:Fault>"
    )


# --------------------------------------------------------------------------
# SOAP 服务实现
# --------------------------------------------------------------------------

def r_get_system_date_and_time():
    now = datetime.now(timezone.utc)
    return envelope(
        "<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime>"
        "<tt:DateTimeType>NTP</tt:DateTimeType>"
        "<tt:DaylightSavings>false</tt:DaylightSavings>"
        "<tt:UTCDateTime>"
        f"<tt:Time><tt:Hour>{now.hour}</tt:Hour><tt:Minute>{now.minute}</tt:Minute><tt:Second>{now.second}</tt:Second></tt:Time>"
        f"<tt:Date><tt:Year>{now.year}</tt:Year><tt:Month>{now.month}</tt:Month><tt:Day>{now.day}</tt:Day></tt:Date>"
        "</tt:UTCDateTime></tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>"
    )


def r_get_device_information():
    return envelope(
        "<tds:GetDeviceInformationResponse>"
        f"<tds:Manufacturer>{DEV.get('manufacturer', 'USB')}</tds:Manufacturer>"
        f"<tds:Model>{DEV.get('model', 'USB-CAM-1080P')}</tds:Model>"
        f"<tds:FirmwareVersion>{DEV.get('firmware', '1.0.0')}</tds:FirmwareVersion>"
        f"<tds:SerialNumber>{DEV.get('serial', 'USB-CAM-0001')}</tds:SerialNumber>"
        f"<tds:HardwareId>{DEV.get('hardware_id', '1')}</tds:HardwareId>"
        "</tds:GetDeviceInformationResponse>"
    )


def r_get_capabilities():
    return envelope(
        "<tds:GetCapabilitiesResponse><tds:Capabilities>"
        "<tt:Device>"
        f"<tt:XAddr>{DEVICE_SERVICE}</tt:XAddr>"
        "<tt:Network><tt:IPFilter>false</tt:IPFilter><tt:ZeroConfiguration>false</tt:ZeroConfiguration>"
        "<tt:IPVersion6>false</tt:IPVersion6><tt:DynDNS>false</tt:DynDNS></tt:Network>"
        "<tt:System><tt:DiscoveryResolve>true</tt:DiscoveryResolve><tt:DiscoveryBye>true</tt:DiscoveryBye>"
        "<tt:RemoteDiscovery>false</tt:RemoteDiscovery><tt:SystemBackup>false</tt:SystemBackup>"
        "<tt:SystemLogging>false</tt:SystemLogging><tt:FirmwareUpgrade>false</tt:FirmwareUpgrade>"
        "<tt:SupportedVersions><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tt:SupportedVersions></tt:System>"
        "</tt:Device>"
        "<tt:Media>"
        f"<tt:XAddr>{MEDIA_SERVICE}</tt:XAddr>"
        "<tt:StreamingCapabilities><tt:RTPMulticast>false</tt:RTPMulticast><tt:RTP_TCP>true</tt:RTP_TCP>"
        "<tt:RTP_RTSP_TCP>true</tt:RTP_RTSP_TCP></tt:StreamingCapabilities>"
        "</tt:Media>"
        "</tds:Capabilities></tds:GetCapabilitiesResponse>"
    )


def r_get_services():
    return envelope(
        "<tds:GetServicesResponse>"
        "<tds:Service><tds:Namespace>http://www.onvif.org/ver10/device/wsdl</tds:Namespace>"
        f"<tds:XAddr>{DEVICE_SERVICE}</tds:XAddr>"
        "<tds:Version><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tds:Version></tds:Service>"
        "<tds:Service><tds:Namespace>http://www.onvif.org/ver10/media/wsdl</tds:Namespace>"
        f"<tds:XAddr>{MEDIA_SERVICE}</tds:XAddr>"
        "<tds:Version><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tds:Version></tds:Service>"
        "</tds:GetServicesResponse>"
    )


def r_get_network_interfaces():
    return envelope(
        "<tds:GetNetworkInterfacesResponse>"
        '<tds:NetworkInterfaces token="eth0">'
        "<tt:Enabled>true</tt:Enabled>"
        "<tt:Info><tt:Name>eth0</tt:Name><tt:HwAddress>00:11:22:33:44:55</tt:HwAddress>"
        "<tt:MTU>1500</tt:MTU></tt:Info>"
        "<tt:IPv4><tt:Enabled>true</tt:Enabled><tt:Config><tt:Manual>"
        f"<tt:Address>{IP}</tt:Address><tt:PrefixLength>24</tt:PrefixLength>"
        "</tt:Manual><tt:DHCP>false</tt:DHCP></tt:Config></tt:IPv4>"
        "</tds:NetworkInterfaces></tds:GetNetworkInterfacesResponse>"
    )


def r_get_video_sources():
    return envelope(
        "<trt:GetVideoSourcesResponse>"
        f'<trt:VideoSources token="{VSRC_TOKEN}">'
        f"<tt:Framerate>{FPS}</tt:Framerate>"
        f"<tt:Resolution><tt:Width>{WIDTH}</tt:Width><tt:Height>{HEIGHT}</tt:Height></tt:Resolution>"
        "<tt:Imaging><tt:Brightness>50</tt:Brightness><tt:ColorSaturation>50</tt:ColorSaturation>"
        "<tt:Contrast>50</tt:Contrast><tt:Sharpness>50</tt:Sharpness></tt:Imaging>"
        "</trt:VideoSources></trt:GetVideoSourcesResponse>"
    )


def r_get_video_source_configurations():
    return envelope(
        "<trt:GetVideoSourceConfigurationsResponse>"
        f'<trt:Configurations token="{VSC_TOKEN}">'
        "<tt:Name>VideoSourceConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
        f"<tt:SourceToken>{VSRC_TOKEN}</tt:SourceToken>"
        f'<tt:Bounds x="0" y="0" width="{WIDTH}" height="{HEIGHT}"/>'
        "</trt:Configurations></trt:GetVideoSourceConfigurationsResponse>"
    )


def r_get_video_encoder_configurations():
    return envelope(
        "<trt:GetVideoEncoderConfigurationsResponse>"
        f'<trt:Configurations token="{VENC_TOKEN}">'
        "<tt:Name>VideoEncoderConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
        "<tt:Encoding>H264</tt:Encoding>"
        f"<tt:Resolution><tt:Width>{WIDTH}</tt:Width><tt:Height>{HEIGHT}</tt:Height></tt:Resolution>"
        "<tt:Quality>4</tt:Quality>"
        f"<tt:RateControl><tt:FrameRateLimit>{FPS}</tt:FrameRateLimit>"
        "<tt:EncodingInterval>1</tt:EncodingInterval>"
        f"<tt:BitrateLimit>{BITRATE}</tt:BitrateLimit></tt:RateControl>"
        f"<tt:H264><tt:GovLength>{FPS * 2}</tt:GovLength><tt:H264Profile>Main</tt:H264Profile></tt:H264>"
        "<tt:Multicast><tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>"
        "<tt:Port>0</tt:Port><tt:TTL>1</tt:TTL><tt:AutoStart>false</tt:AutoStart></tt:Multicast>"
        "<tt:SessionTimeout>PT60S</tt:SessionTimeout>"
        "</trt:Configurations></trt:GetVideoEncoderConfigurationsResponse>"
    )


def r_get_profiles():
    return envelope(
        "<trt:GetProfilesResponse>"
        f'<trt:Profiles token="{PROFILE_TOKEN}" fixed="true">'
        "<tt:Name>MainStream</tt:Name>"
        f'<tt:VideoSourceConfiguration token="{VSC_TOKEN}">'
        "<tt:Name>VideoSourceConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
        f"<tt:SourceToken>{VSRC_TOKEN}</tt:SourceToken>"
        f'<tt:Bounds x="0" y="0" width="{WIDTH}" height="{HEIGHT}"/>'
        "</tt:VideoSourceConfiguration>"
        f'<tt:VideoEncoderConfiguration token="{VENC_TOKEN}">'
        "<tt:Name>VideoEncoderConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
        "<tt:Encoding>H264</tt:Encoding>"
        f"<tt:Resolution><tt:Width>{WIDTH}</tt:Width><tt:Height>{HEIGHT}</tt:Height></tt:Resolution>"
        "<tt:Quality>4</tt:Quality>"
        f"<tt:RateControl><tt:FrameRateLimit>{FPS}</tt:FrameRateLimit>"
        "<tt:EncodingInterval>1</tt:EncodingInterval>"
        f"<tt:BitrateLimit>{BITRATE}</tt:BitrateLimit></tt:RateControl>"
        f"<tt:H264><tt:GovLength>{FPS * 2}</tt:GovLength><tt:H264Profile>Main</tt:H264Profile></tt:H264>"
        "<tt:Multicast><tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>"
        "<tt:Port>0</tt:Port><tt:TTL>1</tt:TTL><tt:AutoStart>false</tt:AutoStart></tt:Multicast>"
        "<tt:SessionTimeout>PT60S</tt:SessionTimeout>"
        "</tt:VideoEncoderConfiguration>"
        "</trt:Profiles></trt:GetProfilesResponse>"
    )


def r_get_stream_uri():
    return envelope(
        "<trt:GetStreamUriResponse><trt:MediaUri>"
        f"<tt:Uri>{RTSP_URL}</tt:Uri>"
        "<tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>"
        "<tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>"
        "<tt:Timeout>PT0S</tt:Timeout>"
        "</trt:MediaUri></trt:GetStreamUriResponse>"
    )


def r_get_snapshot_uri():
    return envelope(
        "<trt:GetSnapshotUriResponse><trt:MediaUri>"
        f"<tt:Uri>{BASE}/snapshot.jpg</tt:Uri>"
        "<tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>"
        "<tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>"
        "<tt:Timeout>PT0S</tt:Timeout>"
        "</trt:MediaUri></trt:GetSnapshotUriResponse>"
    )


# action 名称 -> 处理函数
HANDLERS = {
    "GetSystemDateAndTime": r_get_system_date_and_time,
    "GetDeviceInformation": r_get_device_information,
    "GetCapabilities": r_get_capabilities,
    "GetServices": r_get_services,
    "GetNetworkInterfaces": r_get_network_interfaces,
    "GetVideoSources": r_get_video_sources,
    "GetVideoSourceConfigurations": r_get_video_source_configurations,
    "GetVideoEncoderConfigurations": r_get_video_encoder_configurations,
    "GetProfiles": r_get_profiles,
    "GetStreamUri": r_get_stream_uri,
    "GetSnapshotUri": r_get_snapshot_uri,
    # 写操作直接返回成功，避免客户端因不支持而放弃设备
    "SetVideoEncoderConfiguration": lambda: envelope(
        "<trt:SetVideoEncoderConfigurationResponse/>"),
    "SetVideoSourceConfiguration": lambda: envelope(
        "<trt:SetVideoSourceConfigurationResponse/>"),
    "GetVideoEncoderConfigurationOptions": lambda: envelope(
        "<trt:GetVideoEncoderConfigurationOptionsResponse>"
        "<trt:Options>"
        f"<tt:QualityRange><tt:Min>1</tt:Min><tt:Max>5</tt:Max></tt:QualityRange>"
        f"<tt:H264><tt:ResolutionsAvailable><tt:Width>{WIDTH}</tt:Width><tt:Height>{HEIGHT}</tt:Height>"
        "</tt:ResolutionsAvailable>"
        f"<tt:FrameRateRange><tt:Min>1</tt:Min><tt:Max>{FPS}</tt:Max></tt:FrameRateRange>"
        "<tt:EncodingIntervalRange><tt:Min>1</tt:Min><tt:Max>1</tt:Max></tt:EncodingIntervalRange>"
        "<tt:H264ProfilesSupported>Main</tt:H264ProfilesSupported></tt:H264>"
        "</trt:Options></trt:GetVideoEncoderConfigurationOptionsResponse>"),
}

# 这些查询不需要认证
PUBLIC_ACTIONS = {
    "GetSystemDateAndTime", "GetCapabilities", "GetServices",
    "GetDeviceInformation", "GetNetworkInterfaces",
}


def dispatch(action: str, body: str) -> str:
    name = action.rsplit("/", 1)[-1] if "/" in action else action
    fn = HANDLERS.get(name)
    if not fn:
        return fault(f"Action not supported: {name}")
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return fault(f"Internal error: {exc}")


class Handler(BaseHTTPRequestHandler):
    server_version = "USBCam-ONVIF/1.0"
    protocol_version = "HTTP/1.1"

    def _read_body(self) -> str:
        length = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(length).decode("utf-8", "ignore") if length else ""

    def do_POST(self):  # noqa: N802
        body = self._read_body()
        action = (self.headers.get("SOAPAction") or "").strip('"')
        if not action:
            m = re.search(r"<(?:\w+:)?Body>\s*<(?:\w+:)?([A-Za-z0-9_]+)", body)
            action = m.group(1) if m else ""
        name = action.rsplit("/", 1)[-1]
        print(f"[onvif] {self.client_address[0]} -> {name}")
        xml = dispatch(action, body)
        data = xml.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/soap+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/snapshot.jpg"):
            self._send_snapshot()
            return
        info = (
            f"ONVIF device: {DEV.get('name', 'USB Camera')}\n"
            f"Device service : {DEVICE_SERVICE}\n"
            f"Media service  : {MEDIA_SERVICE}\n"
            f"RTSP           : {RTSP_URL}\n"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(info)))
        self.end_headers()
        self.wfile.write(info)

    def _send_snapshot(self):
        path = os.path.join(LOG_DIR, "snapshot.jpg")
        try:
            import subprocess
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-rtsp_transport", "tcp", "-i", RTSP_URL, "-frames:v", "1", "-q:v", "3", path],
                timeout=8, check=False,
            )
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            self.send_error(503, "snapshot unavailable")

    def log_message(self, fmt, *args):
        pass


# --------------------------------------------------------------------------
# WS-Discovery
# --------------------------------------------------------------------------

DISCOVERY_GROUP = "239.255.255.250"
DISCOVERY_PORT = 3702


def probe_match_xml(relates_to: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:wsdd="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        "<SOAP-ENV:Header>"
        f"<wsa:MessageID>uuid:{uuid.uuid4()}</wsa:MessageID>"
        f"<wsa:RelatesTo>{relates_to}</wsa:RelatesTo>"
        "<wsa:To>http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous</wsa:To>"
        "<wsa:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/ProbeMatches</wsa:Action>"
        "</SOAP-ENV:Header>"
        "<SOAP-ENV:Body><wsdd:ProbeMatches><wsdd:ProbeMatch>"
        f"<wsa:EndpointReference><wsa:Address>{DEVICE_UUID}</wsa:Address></wsa:EndpointReference>"
        "<wsdd:Types>dn:NetworkVideoTransmitter</wsdd:Types>"
        "<wsdd:Scopes>onvif://www.onvif.org/type/video_encoder "
        "onvif://www.onvif.org/Profile/Streaming "
        f"onvif://www.onvif.org/name/{DEV.get('name', 'USB-Camera').replace(' ', '_')} "
        f"onvif://www.onvif.org/hardware/{DEV.get('model', 'USB-CAM-1080P')}</wsdd:Scopes>"
        f"<wsdd:XAddrs>{DEVICE_SERVICE}</wsdd:XAddrs>"
        "<wsdd:MetadataVersion>1</wsdd:MetadataVersion>"
        "</wsdd:ProbeMatch></wsdd:ProbeMatches></SOAP-ENV:Body>"
        "</SOAP-ENV:Envelope>"
    )


def resolve_match_xml(relates_to: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:wsdd="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing">'
        "<SOAP-ENV:Header>"
        f"<wsa:MessageID>uuid:{uuid.uuid4()}</wsa:MessageID>"
        f"<wsa:RelatesTo>{relates_to}</wsa:RelatesTo>"
        "<wsa:To>http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous</wsa:To>"
        "<wsa:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/ResolveMatches</wsa:Action>"
        "</SOAP-ENV:Header>"
        "<SOAP-ENV:Body><wsdd:ResolveMatches><wsdd:ResolveMatch>"
        f"<wsa:EndpointReference><wsa:Address>{DEVICE_UUID}</wsa:Address></wsa:EndpointReference>"
        "<wsdd:Types>dn:NetworkVideoTransmitter</wsdd:Types>"
        "<wsdd:Scopes>onvif://www.onvif.org/type/video_encoder onvif://www.onvif.org/Profile/Streaming</wsdd:Scopes>"
        f"<wsdd:XAddrs>{DEVICE_SERVICE}</wsdd:XAddrs>"
        "<wsdd:MetadataVersion>1</wsdd:MetadataVersion>"
        "</wsdd:ResolveMatch></wsdd:ResolveMatches></SOAP-ENV:Body>"
        "</SOAP-ENV:Envelope>"
    )


def discovery_worker():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", DISCOVERY_PORT))
    except OSError as exc:
        print(f"[discovery] 绑定 3702 失败: {exc}（可能被其他 ONVIF 服务占用）")
        return
    mreq = struct.pack("4s4s", socket.inet_aton(DISCOVERY_GROUP), socket.inet_aton("0.0.0.0"))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    sock.settimeout(1.0)
    print(f"[discovery] 监听 {DISCOVERY_GROUP}:{DISCOVERY_PORT}")
    while True:
        try:
            data, addr = sock.recvfrom(65535)
        except socket.timeout:
            continue
        except OSError:
            break
        text = data.decode("utf-8", "ignore")
        if "ProbeMatches" in text or "ResolveMatches" in text:
            continue
        m = re.search(r"<(?:\w+:)?MessageID>(.*?)</(?:\w+:)?MessageID>", text)
        relates_to = m.group(1) if m else ""
        try:
            if "<wsdd:Probe" in text or ":Probe>" in text:
                sock.sendto(probe_match_xml(relates_to).encode("utf-8"), addr)
                print(f"[discovery] Probe 来自 {addr[0]} -> 已响应")
            elif "<wsdd:Resolve" in text or ":Resolve>" in text:
                sock.sendto(resolve_match_xml(relates_to).encode("utf-8"), addr)
                print(f"[discovery] Resolve 来自 {addr[0]} -> 已响应")
        except OSError as exc:
            print(f"[discovery] 响应失败: {exc}")


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    print("=" * 62)
    print(" USB Camera ONVIF Simulator (Profile S)")
    print(f" 设备      : {DEV.get('name', 'USB Camera')} / {DEV.get('model', 'USB-CAM-1080P')}")
    print(f" 本机 IP   : {IP}")
    print(f" 设备服务  : {DEVICE_SERVICE}")
    print(f" 媒体服务  : {MEDIA_SERVICE}")
    print(f" 视频流    : {RTSP_URL}")
    print("=" * 62)
    threading.Thread(target=discovery_worker, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    print(f"[http] 监听 0.0.0.0:{HTTP_PORT}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[onvif] 退出")
        httpd.server_close()


if __name__ == "__main__":
    main()
