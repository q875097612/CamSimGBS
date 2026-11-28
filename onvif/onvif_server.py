#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CamSimGBS - ONVIF Profile S 设备端

把 MediaMTX 的 RTSP 流包装成一台标准 ONVIF 网络摄像机：
  - HTTP SOAP:  /onvif/device_service , /onvif/media_service
  - WS-Discovery: UDP 239.255.255.250:3702 (Probe / Resolve / Hello)

零第三方依赖，Python 3.9+。
"""
import base64
import hashlib
import hmac
import inspect
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import paths  # noqa: E402

ROOT = paths.APP_DIR
CONFIG_PATH = os.path.join(paths.CONFIG_DIR, "onvif.json")
LOG_DIR = paths.LOG_DIR
RUNTIME_DIR = paths.RUNTIME_DIR

paths.ensure_config()

# pythonw 与打包后的无窗口进程里，子进程不能弹控制台
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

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
    try:
        with open(os.path.join(paths.CONFIG_DIR, "network.json"),
                  "r", encoding="utf-8-sig") as f:
            ip = str((json.load(f) or {}).get("ip") or "").strip()
        if ip and ip.lower() != "auto":
            return ip
    except (OSError, ValueError):
        pass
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
PTZ_SERVICE = f"{BASE}/onvif/ptz_service"
EVENTS_SERVICE = f"{BASE}/onvif/events_service"
EVENTS_SUB_SERVICE = f"{BASE}/onvif/events_service/subscription"

# ONVIF 客户端可能通过 NAT、VPN 或反向代理访问本机，用网卡 IP 拼对外地址
# 会让它拿着这个地址去连一个根本不通的 host。默认按请求的 Host 头生成，
# 这样返回的地址一定是客户端刚刚访问成功的那个；public_host 显式配置优先，
# 用于 Host 被代理改写或客户端不带 Host 的场景。
_REQ = threading.local()
_HOST_RE = re.compile(r"[A-Za-z0-9.\-:\[\]]{1,255}")


def _public_parts():
    """返回 (host, port)，用于拼 HTTP 对外地址。

    显式 public_host 优先，其次按请求的 Host 头，最后回退网卡 IP。
    """
    raw = str(CFG.get("public_host") or "").strip()
    if not raw:
        raw = getattr(_REQ, "host", "") or ""
    raw = raw.split("://", 1)[-1].rstrip("/")
    if not raw:
        return IP, str(HTTP_PORT)
    if raw.startswith("["):  # [::1]:8000
        host, _, rest = raw.partition("]")
        return host + "]", rest.lstrip(":") or str(HTTP_PORT)
    host, sep, port = raw.rpartition(":")
    if sep and port.isdigit():
        return host, port
    return raw, str(HTTP_PORT)


def _public_host():
    host, port = _public_parts()
    return f"{host}:{port}"


def _rtsp_host():
    """RTSP 端口固定 8554，只需请求 Host 里的主机部分。"""
    return _public_parts()[0]


def _public_base():
    return f"http://{_public_host()}"


def _service_url(name):
    return f"{_public_base()}/onvif/{name}"

RTSP_CFG = CFG.get("rtsp_url", "auto")
RTSP_URL = f"rtsp://{IP}:8554/live" if RTSP_CFG in ("auto", "", None) else RTSP_CFG

def _capture_geometry():
    """采集端降级后（设备默认分辨率）以 runtime 记录为准。"""
    try:
        with open(os.path.join(RUNTIME_DIR, "capture.json"),
                  "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    try:
        return (int(data["width"]), int(data["height"]),
                bool(data.get("audio")))
    except (KeyError, TypeError, ValueError):
        return None


WIDTH = int(CFG.get("width", 1920))
HEIGHT = int(CFG.get("height", 1080))
FPS = int(CFG.get("fps", 30))
BITRATE = int(CFG.get("bitrate", 3000))

# 采集设备不支持配置分辨率、或没有麦克风时，采集端会把实际参数写进
# runtime/capture.json，ONVIF 这里跟随，避免声明与实际流不一致。
_ACTUAL = _capture_geometry()
if _ACTUAL:
    WIDTH, HEIGHT = _ACTUAL[0], _ACTUAL[1]

# 编码：h264 / h265，仅影响声明与 ffmpeg 出流
CODEC = str(CFG.get("codec", "h264")).lower()
if CODEC not in ("h264", "h265"):
    CODEC = "h264"

# 子码流：ONVIF 第二个 Profile，对应 MediaMTX 的 live_sub
_SUB = CFG.get("sub_stream") or {}
SUB_ENABLED = bool(_SUB.get("enabled", False))
SUB_WIDTH = int(_SUB.get("width", 640))
SUB_HEIGHT = int(_SUB.get("height", 360))
SUB_FPS = int(_SUB.get("fps", 15))
SUB_BITRATE = int(_SUB.get("bitrate", 800))

# 音频：是否在 Profile 中声明 AAC 音轨
_AUDIO = CFG.get("audio") or {}
AUDIO_ENABLED = bool(_AUDIO.get("enabled", True))
# 采集端没有可用麦克风时不再声明音轨
if _ACTUAL and not _ACTUAL[2]:
    AUDIO_ENABLED = False
AUDIO_SAMPLE_RATE = int(_AUDIO.get("sample_rate", 44100))
AUDIO_BITRATE = int(_AUDIO.get("bitrate", 64))

# ONVIF 账号认证
_AUTH = CFG.get("auth") or {}
AUTH_ENABLED = bool(_AUTH.get("enabled", True))
AUTH_USER = str(_AUTH.get("username", "admin"))
AUTH_PASS = str(_AUTH.get("password", "admin123"))
AUTH_REQUIRE = bool(_AUTH.get("require", False))

# RTSP 取流认证（与 MediaMTX 配置保持一致）
_RTSP_AUTH = CFG.get("rtsp_auth") or {}
RTSP_AUTH_ENABLED = bool(_RTSP_AUTH.get("enabled", False))
RTSP_AUTH_USER = str(_RTSP_AUTH.get("username", "admin"))
RTSP_AUTH_PASS = str(_RTSP_AUTH.get("password", "admin123"))


def _rtsp_url(path, host=None):
    """拼接 RTSP 地址，按需带上取流账号。"""
    userinfo = ""
    if RTSP_AUTH_ENABLED:
        userinfo = (f"{urllib.parse.quote(RTSP_AUTH_USER, safe='')}:"
                    f"{urllib.parse.quote(RTSP_AUTH_PASS, safe='')}@")
    return f"rtsp://{userinfo}{host or IP}:8554/{path}"


if RTSP_CFG in ("auto", "", None):
    RTSP_URL = _rtsp_url("live")
SUB_RTSP_URL = _rtsp_url("live_sub")

# 固定 UUID：同一台设备重启后保持不变，平台不会重复添加
_serial = str(DEV.get("serial", "USB-CAM-0001"))
DEVICE_UUID = "urn:uuid:" + str(uuid.uuid5(uuid.NAMESPACE_OID, _serial))
WS_UUID = DEVICE_UUID.replace("urn:uuid:", "")

PROFILE_TOKEN = "Profile_Main"
PROFILE_SUB_TOKEN = "Profile_Sub"
VSC_TOKEN = "VideoSourceConfig_Main"
VENC_TOKEN = "VideoEncoderConfig_Main"
VENC_SUB_TOKEN = "VideoEncoderConfig_Sub"
VSRC_TOKEN = "VideoSource_Main"
ASRC_TOKEN = "AudioSource_Main"
ASC_TOKEN = "AudioSourceConfig_Main"
AENC_TOKEN = "AudioEncoderConfig_Main"
PTZ_NODE_TOKEN = "PTZNode_Main"
PTZ_CONFIG_TOKEN = "PTZConfig_Main"

PTZ_PAN_SPACE = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace"
PTZ_PAN_VELOCITY = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace"
PTZ_PAN_TRANSLATION = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationGenericSpace"
PTZ_ZOOM_SPACE = "http://www.onvif.org/ver10/tptz/ZoomSpaces/PositionGenericSpace"
PTZ_ZOOM_VELOCITY = "http://www.onvif.org/ver10/tptz/ZoomSpaces/VelocityGenericSpace"
PTZ_ZOOM_TRANSLATION = "http://www.onvif.org/ver10/tptz/ZoomSpaces/TranslationGenericSpace"

ONVIF_MAX_CHANNELS = 8


def channel_profiles():
    """每通道一套 Profile / 编码配置 / 取流路径。"""
    src = CFG.get("source") or {}
    raw = src.get("channels")
    if isinstance(raw, list):
        entries = [item or {} for item in raw[:ONVIF_MAX_CHANNELS]]
    else:
        try:
            count = max(1, min(ONVIF_MAX_CHANNELS, int(raw or 1)))
        except (TypeError, ValueError):
            count = 1
        entries = [src] * count
    if not entries:
        entries = [src]

    def _source_index(index):
        """跟随画面复用链，返回真正采集的那一路。"""
        seen = set()
        while 0 <= index < len(entries) and index not in seen:
            seen.add(index)
            try:
                reuse = int((entries[index] or {}).get("reuse"))
            except (TypeError, ValueError):
                break
            if not 0 <= reuse < len(entries):
                break
            index = reuse
        return index

    profiles = []
    for index, entry in enumerate(entries):
        n = index + 1
        src = _source_index(index)
        # 复用通道只共享画面：Profile、通道名和 VideoSource 仍是自己的，
        # 编码参数和取流路径跟随源通道。
        media = entries[src] or {}
        if index == 0:
            tokens = {
                "profile": PROFILE_TOKEN, "sub": PROFILE_SUB_TOKEN,
                "vsc": VSC_TOKEN, "venc": VENC_TOKEN,
                "venc_sub": VENC_SUB_TOKEN, "vsrc": VSRC_TOKEN,
                "name": "MainStream", "name_sub": "SubStream",
                "path": "live", "path_sub": "live_sub",
            }
        else:
            tokens = {
                "profile": f"Profile_Ch{n}", "sub": f"Profile_Ch{n}_Sub",
                "vsc": f"VideoSourceConfig_Ch{n}",
                "venc": f"VideoEncoderConfig_Ch{n}",
                "venc_sub": f"VideoEncoderConfig_Ch{n}_Sub",
                "vsrc": f"VideoSource_Ch{n}",
                "name": f"Channel {n}", "name_sub": f"Channel {n} Sub",
                "path": f"live_{n}", "path_sub": f"live_sub_{n}",
            }
        tokens["path"] = "live" if src == 0 else f"live_{src + 1}"
        tokens["path_sub"] = ("live_sub" if src == 0
                              else f"live_sub_{src + 1}")
        codec = str(media.get("codec") or CODEC).lower()
        if codec not in ("h264", "h265"):
            codec = CODEC
        tokens.update({
            "index": index,
            "width": int(media.get("width") or WIDTH),
            "height": int(media.get("height") or HEIGHT),
            "fps": int(media.get("fps") or FPS),
            "bitrate": int(media.get("bitrate") or BITRATE),
            "codec": codec,
        })
        profiles.append(tokens)
    return profiles


def _profile_url(profile, sub=False, host=None):
    """通道取流地址；显式配置的 RTSP 源只对第一路生效。"""
    if RTSP_CFG not in ("auto", "", None) and profile["index"] == 0:
        return SUB_RTSP_URL if sub else RTSP_URL
    return _rtsp_url(profile["path_sub"] if sub else profile["path"], host)


def envelope(body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<env:Envelope xmlns:env="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:tt="http://www.onvif.org/ver10/schema" '
        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
        'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
        'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" '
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
        f"<tt:XAddr>{_service_url('device_service')}</tt:XAddr>"
        "<tt:Network><tt:IPFilter>false</tt:IPFilter><tt:ZeroConfiguration>false</tt:ZeroConfiguration>"
        "<tt:IPVersion6>false</tt:IPVersion6><tt:DynDNS>false</tt:DynDNS></tt:Network>"
        "<tt:System><tt:DiscoveryResolve>true</tt:DiscoveryResolve><tt:DiscoveryBye>true</tt:DiscoveryBye>"
        "<tt:RemoteDiscovery>false</tt:RemoteDiscovery><tt:SystemBackup>false</tt:SystemBackup>"
        "<tt:SystemLogging>false</tt:SystemLogging><tt:FirmwareUpgrade>false</tt:FirmwareUpgrade>"
        "<tt:SupportedVersions><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tt:SupportedVersions></tt:System>"
        "</tt:Device>"
        "<tt:Media>"
        f"<tt:XAddr>{_service_url('media_service')}</tt:XAddr>"
        "<tt:StreamingCapabilities><tt:RTPMulticast>false</tt:RTPMulticast><tt:RTP_TCP>true</tt:RTP_TCP>"
        "<tt:RTP_RTSP_TCP>true</tt:RTP_RTSP_TCP></tt:StreamingCapabilities>"
        "</tt:Media>"
        "<tt:PTZ>"
        f"<tt:XAddr>{_service_url('ptz_service')}</tt:XAddr>"
        "</tt:PTZ>"
        "<tt:Events>"
        f"<tt:XAddr>{_service_url('events_service')}</tt:XAddr>"
        "<tt:WSSubscriptionPolicySupport>true</tt:WSSubscriptionPolicySupport>"
        "<tt:WSPullPointSupport>true</tt:WSPullPointSupport>"
        "<tt:WSPausableSubscriptionManagerInterfaceSupport>false"
        "</tt:WSPausableSubscriptionManagerInterfaceSupport>"
        "</tt:Events>"
        "</tds:Capabilities></tds:GetCapabilitiesResponse>"
    )


def r_get_services():
    return envelope(
        "<tds:GetServicesResponse>"
        "<tds:Service><tds:Namespace>http://www.onvif.org/ver10/device/wsdl</tds:Namespace>"
        f"<tds:XAddr>{_service_url('device_service')}</tds:XAddr>"
        "<tds:Version><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tds:Version></tds:Service>"
        "<tds:Service><tds:Namespace>http://www.onvif.org/ver10/media/wsdl</tds:Namespace>"
        f"<tds:XAddr>{_service_url('media_service')}</tds:XAddr>"
        "<tds:Version><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tds:Version></tds:Service>"
        "<tds:Service><tds:Namespace>http://www.onvif.org/ver20/ptz/wsdl</tds:Namespace>"
        f"<tds:XAddr>{_service_url('ptz_service')}</tds:XAddr>"
        "<tds:Version><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tds:Version></tds:Service>"
        "<tds:Service><tds:Namespace>http://www.onvif.org/ver10/events/wsdl</tds:Namespace>"
        f"<tds:XAddr>{_service_url('events_service')}</tds:XAddr>"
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
    body = "<trt:GetVideoSourcesResponse>"
    for profile in channel_profiles():
        body += (
            f'<trt:VideoSources token="{profile["vsrc"]}">'
            f"<tt:Framerate>{profile['fps']}</tt:Framerate>"
            f"<tt:Resolution><tt:Width>{profile['width']}</tt:Width>"
            f"<tt:Height>{profile['height']}</tt:Height></tt:Resolution>"
            "<tt:Imaging><tt:Brightness>50</tt:Brightness>"
            "<tt:ColorSaturation>50</tt:ColorSaturation>"
            "<tt:Contrast>50</tt:Contrast>"
            "<tt:Sharpness>50</tt:Sharpness></tt:Imaging>"
            "</trt:VideoSources>"
        )
    return envelope(body + "</trt:GetVideoSourcesResponse>")


def r_get_video_source_configurations():
    body = "<trt:GetVideoSourceConfigurationsResponse>"
    for profile in channel_profiles():
        body += (
            f'<trt:Configurations token="{profile["vsc"]}">'
            f"<tt:Name>VideoSourceConfig_{profile['index'] + 1}</tt:Name>"
            f"<tt:UseCount>{2 if SUB_ENABLED else 1}</tt:UseCount>"
            f"<tt:SourceToken>{profile['vsrc']}</tt:SourceToken>"
            f'<tt:Bounds x="0" y="0" width="{profile["width"]}"'
            f' height="{profile["height"]}"/>'
            "</trt:Configurations>"
        )
    return envelope(
        body + "</trt:GetVideoSourceConfigurationsResponse>")


def _encoder_xml(token, name, width, height, fps, bitrate, codec=None):
    codec = (codec or CODEC).upper()
    if codec == "H265":
        codec_xml = (
            f"<tt:H265><tt:GovLength>{fps * 2}</tt:GovLength>"
            "<tt:H265Profile>Main</tt:H265Profile></tt:H265>")
        encoding = "H265"
    else:
        codec_xml = (
            f"<tt:H264><tt:GovLength>{fps * 2}</tt:GovLength>"
            "<tt:H264Profile>Main</tt:H264Profile></tt:H264>")
        encoding = "H264"
    return (
        f'<trt:Configurations token="{token}">'
        f"<tt:Name>{name}</tt:Name><tt:UseCount>1</tt:UseCount>"
        f"<tt:Encoding>{encoding}</tt:Encoding>"
        f"<tt:Resolution><tt:Width>{width}</tt:Width><tt:Height>{height}</tt:Height></tt:Resolution>"
        "<tt:Quality>4</tt:Quality>"
        f"<tt:RateControl><tt:FrameRateLimit>{fps}</tt:FrameRateLimit>"
        "<tt:EncodingInterval>1</tt:EncodingInterval>"
        f"<tt:BitrateLimit>{bitrate}</tt:BitrateLimit></tt:RateControl>"
        f"{codec_xml}"
        "<tt:Multicast><tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>"
        "<tt:Port>0</tt:Port><tt:TTL>1</tt:TTL><tt:AutoStart>false</tt:AutoStart></tt:Multicast>"
        "<tt:SessionTimeout>PT60S</tt:SessionTimeout>"
        "</trt:Configurations>"
    )


def _audio_source_xml():
    return (
        f'<trt:AudioSources token="{ASRC_TOKEN}">'
        f"<tt:Channels>2</tt:Channels>"
        f"<tt:SampleRate>{AUDIO_SAMPLE_RATE}</tt:SampleRate>"
        f"<tt:Bitrate>{AUDIO_BITRATE}</tt:Bitrate>"
        "</trt:AudioSources>"
    )


def _audio_encoder_xml(token, name):
    return (
        f'<trt:Configurations token="{token}">'
        f"<tt:Name>{name}</tt:Name><tt:UseCount>1</tt:UseCount>"
        f"<tt:Encoding>AAC</tt:Encoding>"
        f"<tt:Bitrate>{AUDIO_BITRATE}</tt:Bitrate>"
        f"<tt:SampleRate>{AUDIO_SAMPLE_RATE}</tt:SampleRate>"
        "<tt:Multicast><tt:Address><tt:Type>IPv4</tt:Type>"
        "<tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>"
        "<tt:Port>0</tt:Port><tt:TTL>1</tt:TTL><tt:AutoStart>false</tt:AutoStart></tt:Multicast>"
        "<tt:SessionTimeout>PT60S</tt:SessionTimeout>"
        "</trt:Configurations>"
    )


def _encoder_list(p):
    return _encoder_xml(p["venc"], f"VideoEncoder_{p['name']}",
                        p["width"], p["height"], p["fps"], p["bitrate"],
                        p["codec"])


def r_get_video_encoder_configurations():
    body = "<trt:GetVideoEncoderConfigurationsResponse>"
    for profile in channel_profiles():
        body += _encoder_list(profile)
        if SUB_ENABLED:
            body += _encoder_xml(
                profile["venc_sub"],
                f"VideoEncoder_{profile['name']}_Sub",
                SUB_WIDTH, SUB_HEIGHT, SUB_FPS, SUB_BITRATE, profile["codec"])
    return envelope(body + "</trt:GetVideoEncoderConfigurationsResponse>")


def _profile_xml(profile):
    xml = (
        f'<trt:Profiles token="{profile["profile"]}" fixed="true">'
        f"<tt:Name>{profile['name']}</tt:Name>"
        f'<tt:VideoSourceConfiguration token="{profile["vsc"]}">'
        "<tt:Name>VideoSourceConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
        f"<tt:SourceToken>{profile['vsrc']}</tt:SourceToken>"
        f'<tt:Bounds x="0" y="0" width="{profile["width"]}"'
        f' height="{profile["height"]}"/>'
        "</tt:VideoSourceConfiguration>"
        + _encoder_xml(profile["venc"],
                       f"VideoEncoder_{profile['name']}",
                       profile["width"], profile["height"],
                       profile["fps"], profile["bitrate"],
                       profile["codec"]).replace(
            "<trt:Configurations ", "<tt:VideoEncoderConfiguration ", 1
        ).replace("</trt:Configurations>", "</tt:VideoEncoderConfiguration>")
    )
    if AUDIO_ENABLED and profile["index"] == 0:
        xml += (
            f'<tt:AudioSourceConfiguration token="{ASC_TOKEN}">'
            "<tt:Name>AudioSourceConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
            f"<tt:SourceToken>{ASRC_TOKEN}</tt:SourceToken>"
            "</tt:AudioSourceConfiguration>"
            f'<tt:AudioEncoderConfiguration token="{AENC_TOKEN}">'
            "<tt:Name>AudioEncoderConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
            "<tt:Encoding>AAC</tt:Encoding>"
            f"<tt:Bitrate>{AUDIO_BITRATE}</tt:Bitrate>"
            f"<tt:SampleRate>{AUDIO_SAMPLE_RATE}</tt:SampleRate>"
            "<tt:Multicast><tt:Address><tt:Type>IPv4</tt:Type>"
            "<tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>"
            "<tt:Port>0</tt:Port><tt:TTL>1</tt:TTL>"
            "<tt:AutoStart>false</tt:AutoStart></tt:Multicast>"
            "<tt:SessionTimeout>PT60S</tt:SessionTimeout>"
            "</tt:AudioEncoderConfiguration>"
        )
    if profile["index"] == 0:
        xml += (
            f'<tt:PTZConfiguration token="{PTZ_CONFIG_TOKEN}">'
            "<tt:Name>PTZConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
            f"<tt:NodeToken>{PTZ_NODE_TOKEN}</tt:NodeToken>"
            f"<tt:DefaultAbsolutePantTiltPositionSpace>{PTZ_PAN_SPACE}</tt:DefaultAbsolutePantTiltPositionSpace>"
            f"<tt:DefaultAbsoluteZoomPositionSpace>{PTZ_ZOOM_SPACE}</tt:DefaultAbsoluteZoomPositionSpace>"
            f"<tt:DefaultRelativePanTiltTranslationSpace>{PTZ_PAN_TRANSLATION}</tt:DefaultRelativePanTiltTranslationSpace>"
            f"<tt:DefaultRelativeZoomTranslationSpace>{PTZ_ZOOM_TRANSLATION}</tt:DefaultRelativeZoomTranslationSpace>"
            f"<tt:DefaultContinuousPanTiltVelocitySpace>{PTZ_PAN_VELOCITY}</tt:DefaultContinuousPanTiltVelocitySpace>"
            f"<tt:DefaultContinuousZoomVelocitySpace>{PTZ_ZOOM_VELOCITY}</tt:DefaultContinuousZoomVelocitySpace>"
            "<tt:DefaultPTZSpeed>"
            f'<tt:PanTilt x="0.5" y="0.5" space="{PTZ_PAN_VELOCITY}"/>'
            f'<tt:Zoom x="0.5" space="{PTZ_ZOOM_VELOCITY}"/>'
            "</tt:DefaultPTZSpeed>"
            "<tt:DefaultPTZTimeout>PT10S</tt:DefaultPTZTimeout>"
            "</tt:PTZConfiguration>"
        )
    return xml + "</trt:Profiles>"


def _profile_sub_xml(profile):
    return (
        f'<trt:Profiles token="{profile["sub"]}" fixed="true">'
        f"<tt:Name>{profile['name_sub']}</tt:Name>"
        f'<tt:VideoSourceConfiguration token="{profile["vsc"]}_Sub">'
        "<tt:Name>VideoSourceConfig_Sub</tt:Name><tt:UseCount>1</tt:UseCount>"
        f"<tt:SourceToken>{profile['vsrc']}</tt:SourceToken>"
        f'<tt:Bounds x="0" y="0" width="{profile["width"]}"'
        f' height="{profile["height"]}"/>'
        "</tt:VideoSourceConfiguration>"
        + _encoder_xml(profile["venc_sub"],
                       f"VideoEncoder_{profile['name']}_Sub",
                       SUB_WIDTH, SUB_HEIGHT, SUB_FPS, SUB_BITRATE,
                       profile["codec"]).replace(
            "<trt:Configurations ", "<tt:VideoEncoderConfiguration ", 1
        ).replace("</trt:Configurations>", "</tt:VideoEncoderConfiguration>")
        + "</trt:Profiles>"
    )


def r_get_profiles():
    body = "<trt:GetProfilesResponse>"
    for profile in channel_profiles():
        body += _profile_xml(profile)
        if SUB_ENABLED:
            body += _profile_sub_xml(profile)
    return envelope(body + "</trt:GetProfilesResponse>")


def r_get_stream_uri(body=""):
    token = _text(body, "ProfileToken") or PROFILE_TOKEN
    url = (RTSP_URL if RTSP_CFG not in ("auto", "", None)
           else _rtsp_url("live", _rtsp_host()))
    for profile in channel_profiles():
        if token == profile["profile"]:
            url = _profile_url(profile, host=_rtsp_host())
            break
        if token == profile["sub"]:
            url = _profile_url(profile, sub=True, host=_rtsp_host())
            break
    return envelope(
        "<trt:GetStreamUriResponse><trt:MediaUri>"
        f"<tt:Uri>{url}</tt:Uri>"
        "<tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>"
        "<tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>"
        "<tt:Timeout>PT0S</tt:Timeout>"
        "</trt:MediaUri></trt:GetStreamUriResponse>"
    )


def r_get_snapshot_uri(body=""):
    return envelope(
        "<trt:GetSnapshotUriResponse><trt:MediaUri>"
        f"<tt:Uri>{_public_base()}/snapshot.jpg</tt:Uri>"
        "<tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>"
        "<tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>"
        "<tt:Timeout>PT0S</tt:Timeout>"
        "</trt:MediaUri></trt:GetSnapshotUriResponse>"
    )


def r_get_audio_sources():
    if not AUDIO_ENABLED:
        return envelope("<trt:GetAudioSourcesResponse/>")
    return envelope(
        "<trt:GetAudioSourcesResponse>" + _audio_source_xml()
        + "</trt:GetAudioSourcesResponse>")


def r_get_audio_source_configurations():
    if not AUDIO_ENABLED:
        return envelope("<trt:GetAudioSourceConfigurationsResponse/>")
    return envelope(
        "<trt:GetAudioSourceConfigurationsResponse>"
        f'<trt:Configurations token="{ASC_TOKEN}">'
        "<tt:Name>AudioSourceConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
        f"<tt:SourceToken>{ASRC_TOKEN}</tt:SourceToken>"
        "</trt:Configurations></trt:GetAudioSourceConfigurationsResponse>")


def r_get_audio_encoder_configurations():
    if not AUDIO_ENABLED:
        return envelope("<trt:GetAudioEncoderConfigurationsResponse/>")
    return envelope(
        "<trt:GetAudioEncoderConfigurationsResponse>"
        + _audio_encoder_xml(AENC_TOKEN, "AudioEncoderConfig")
        + "</trt:GetAudioEncoderConfigurationsResponse>")


# --------------------------------------------------------------------------
# 流量统计
# --------------------------------------------------------------------------

TRAFFIC_LOCK = threading.Lock()
TRAFFIC = {"rx_bytes": 0, "tx_bytes": 0, "requests": 0,
           "snapshots": 0, "last_action": "", "last_at": 0.0}


def _traffic_add(rx=0, tx=0, request=False, snapshot=False, action=""):
    with TRAFFIC_LOCK:
        TRAFFIC["rx_bytes"] += rx
        TRAFFIC["tx_bytes"] += tx
        if request:
            TRAFFIC["requests"] += 1
            TRAFFIC["last_at"] = time.time()
        if snapshot:
            TRAFFIC["snapshots"] += 1
        if action:
            TRAFFIC["last_action"] = action


def _traffic_worker():
    while True:
        time.sleep(1)
        with TRAFFIC_LOCK:
            data = dict(TRAFFIC)
            data["active"] = 1 if time.time() - TRAFFIC["last_at"] < 3 else 0
        data["updated"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        try:
            os.makedirs(RUNTIME_DIR, exist_ok=True)
            path = os.path.join(RUNTIME_DIR, "onvif_traffic.json")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError:
            pass


# --------------------------------------------------------------------------
# PTZ
# --------------------------------------------------------------------------

PTZ_PATH = os.path.join(RUNTIME_DIR, "onvif_ptz.json")
PTZ_LOCK = threading.Lock()
PTZ_MOVE = {"pan": 0.0, "tilt": 0.0, "zoom": 0.0}
PTZ_TICKER = {"thread": None}


def _clamp(value, low=-1.0, high=1.0):
    return max(low, min(high, value))


def _load_ptz():
    try:
        with open(PTZ_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    presets = {}
    for token, item in (data.get("presets") or {}).items():
        if not isinstance(item, dict):
            continue
        presets[str(token)] = {
            "name": item.get("name") or f"预置位 {token}",
            "pan": _clamp(float(item.get("pan", 0))),
            "tilt": _clamp(float(item.get("tilt", 0))),
            "zoom": _clamp(float(item.get("zoom", 0)), 0.0, 1.0),
        }
    return {
        "pan": _clamp(float(data.get("pan", 0))),
        "tilt": _clamp(float(data.get("tilt", 0))),
        "zoom": _clamp(float(data.get("zoom", 0)), 0.0, 1.0),
        "presets": presets,
        "action": "idle",
    }


PTZ = _load_ptz()


def _save_ptz():
    try:
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        with PTZ_LOCK:
            data = {
                "pan": round(PTZ["pan"], 3),
                "tilt": round(PTZ["tilt"], 3),
                "zoom": round(PTZ["zoom"], 3),
                "presets": PTZ["presets"],
                "action": PTZ["action"],
                "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        path = PTZ_PATH + ".tmp"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(path, PTZ_PATH)
    except OSError:
        pass


def _ptz_ticker():
    last = time.time()
    started = last
    last_save = 0.0
    while True:
        time.sleep(0.05)
        now = time.time()
        dt = min(0.2, now - last)
        last = now
        with PTZ_LOCK:
            vx = PTZ_MOVE["pan"]
            vy = PTZ_MOVE["tilt"]
            vz = PTZ_MOVE["zoom"]
            if not (vx or vy or vz):
                PTZ["action"] = "idle"
                break
            PTZ["pan"] = _clamp(PTZ["pan"] + vx * dt)
            PTZ["tilt"] = _clamp(PTZ["tilt"] + vy * dt)
            PTZ["zoom"] = _clamp(PTZ["zoom"] + vz * dt, 0.0, 1.0)
            PTZ["action"] = "moving"
            if now - started > 15:
                PTZ_MOVE["pan"] = PTZ_MOVE["tilt"] = PTZ_MOVE["zoom"] = 0.0
                PTZ["action"] = "idle"
                break
        if now - last_save > 0.4:
            last_save = now
            _save_ptz()
    with PTZ_LOCK:
        PTZ_MOVE["pan"] = PTZ_MOVE["tilt"] = PTZ_MOVE["zoom"] = 0.0
        PTZ["action"] = "idle"
        PTZ_TICKER["thread"] = None
    _save_ptz()
    print("[ptz] 停止，位置已保存")


def _set_velocity(vx, vy, vz):
    with PTZ_LOCK:
        PTZ_MOVE["pan"] = _clamp(vx)
        PTZ_MOVE["tilt"] = _clamp(vy)
        PTZ_MOVE["zoom"] = _clamp(vz)
        moving = bool(vx or vy or vz)
        if moving:
            PTZ["action"] = "moving"
            thread = PTZ_TICKER["thread"]
            if thread is None or not thread.is_alive():
                thread = threading.Thread(target=_ptz_ticker, daemon=True)
                PTZ_TICKER["thread"] = thread
                thread.start()
    _save_ptz()


def _stop_move():
    with PTZ_LOCK:
        PTZ_MOVE["pan"] = PTZ_MOVE["tilt"] = PTZ_MOVE["zoom"] = 0.0
        PTZ["action"] = "idle"
    _save_ptz()


def _moving():
    with PTZ_LOCK:
        return {
            "pan_tilt": bool(PTZ_MOVE["pan"] or PTZ_MOVE["tilt"]),
            "zoom": bool(PTZ_MOVE["zoom"]),
        }


def _element(body, name):
    m = re.search(rf"<(?:\w+:)?{name}\b([^>]*?)/?>", body)
    return m.group(1) if m else ""


def _inner(body, name):
    m = re.search(
        rf"<(?:\w+:)?{name}\b[^>]*>(.*?)</(?:\w+:)?{name}>", body, re.S)
    return m.group(1) if m else ""


def _text(body, name):
    m = re.search(
        rf"<(?:\w+:)?{name}\b[^>]*>(.*?)</(?:\w+:)?{name}>", body, re.S)
    return m.group(1).strip() if m else ""


def _attr(attrs, name, default=0.0):
    m = re.search(rf'{name}\s*=\s*"([^"]+)"', attrs)
    if not m:
        return default
    try:
        return float(m.group(1))
    except ValueError:
        return default


def _position_xml(tag="Position"):
    with PTZ_LOCK:
        pan, tilt, zoom = PTZ["pan"], PTZ["tilt"], PTZ["zoom"]
    return (
        f"<tt:{tag}>"
        f'<tt:PanTilt x="{pan:.4f}" y="{tilt:.4f}" space="{PTZ_PAN_SPACE}"/>'
        f'<tt:Zoom x="{zoom:.4f}" space="{PTZ_ZOOM_SPACE}"/>'
        f"</tt:{tag}>"
    )


def _ptz_spaces_xml(tag="SupportedPTZSpaces"):
    return (
        f"<tt:{tag}>"
        f"<tt:AbsolutePanTiltPositionSpace><tt:URI>{PTZ_PAN_SPACE}</tt:URI>"
        "<tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>"
        "<tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>"
        "</tt:AbsolutePanTiltPositionSpace>"
        f"<tt:RelativePanTiltTranslationSpace><tt:URI>{PTZ_PAN_TRANSLATION}</tt:URI>"
        "<tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>"
        "<tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>"
        "</tt:RelativePanTiltTranslationSpace>"
        f"<tt:ContinuousPanTiltVelocitySpace><tt:URI>{PTZ_PAN_VELOCITY}</tt:URI>"
        "<tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>"
        "<tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>"
        "</tt:ContinuousPanTiltVelocitySpace>"
        f"<tt:AbsoluteZoomPositionSpace><tt:URI>{PTZ_ZOOM_SPACE}</tt:URI>"
        "<tt:XRange><tt:Min>0</tt:Min><tt:Max>1</tt:Max></tt:XRange>"
        "</tt:AbsoluteZoomPositionSpace>"
        f"<tt:RelativeZoomTranslationSpace><tt:URI>{PTZ_ZOOM_TRANSLATION}</tt:URI>"
        "<tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>"
        "</tt:RelativeZoomTranslationSpace>"
        f"<tt:ContinuousZoomVelocitySpace><tt:URI>{PTZ_ZOOM_VELOCITY}</tt:URI>"
        "<tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>"
        "</tt:ContinuousZoomVelocitySpace>"
        f"</tt:{tag}>"
    )


def _ptz_config_xml():
    return (
        f'<tptz:PTZConfiguration token="{PTZ_CONFIG_TOKEN}">'
        "<tt:Name>PTZConfig</tt:Name><tt:UseCount>1</tt:UseCount>"
        f"<tt:NodeToken>{PTZ_NODE_TOKEN}</tt:NodeToken>"
        f"<tt:DefaultAbsolutePantTiltPositionSpace>{PTZ_PAN_SPACE}</tt:DefaultAbsolutePantTiltPositionSpace>"
        f"<tt:DefaultAbsoluteZoomPositionSpace>{PTZ_ZOOM_SPACE}</tt:DefaultAbsoluteZoomPositionSpace>"
        f"<tt:DefaultRelativePanTiltTranslationSpace>{PTZ_PAN_TRANSLATION}</tt:DefaultRelativePanTiltTranslationSpace>"
        f"<tt:DefaultRelativeZoomTranslationSpace>{PTZ_ZOOM_TRANSLATION}</tt:DefaultRelativeZoomTranslationSpace>"
        f"<tt:DefaultContinuousPanTiltVelocitySpace>{PTZ_PAN_VELOCITY}</tt:DefaultContinuousPanTiltVelocitySpace>"
        f"<tt:DefaultContinuousZoomVelocitySpace>{PTZ_ZOOM_VELOCITY}</tt:DefaultContinuousZoomVelocitySpace>"
        "<tt:DefaultPTZSpeed>"
        f'<tt:PanTilt x="0.5" y="0.5" space="{PTZ_PAN_VELOCITY}"/>'
        f'<tt:Zoom x="0.5" space="{PTZ_ZOOM_VELOCITY}"/>'
        "</tt:DefaultPTZSpeed>"
        "<tt:DefaultPTZTimeout>PT10S</tt:DefaultPTZTimeout>"
        "<tt:PanTiltLimits><tt:Range>"
        f"<tt:URI>{PTZ_PAN_SPACE}</tt:URI>"
        "<tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>"
        "<tt:YRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:YRange>"
        "</tt:Range></tt:PanTiltLimits>"
        "<tt:ZoomLimits><tt:Range>"
        f"<tt:URI>{PTZ_ZOOM_SPACE}</tt:URI>"
        "<tt:XRange><tt:Min>0</tt:Min><tt:Max>1</tt:Max></tt:XRange>"
        "</tt:Range></tt:ZoomLimits>"
        "</tptz:PTZConfiguration>"
    )


def r_ptz_get_service_capabilities(body=""):
    return envelope(
        "<tptz:GetServiceCapabilitiesResponse>"
        '<tptz:Capabilities EFlip="false" Reverse="false" '
        'GetCompatibleConfigurations="true" MoveStatus="true" '
        'StatusPosition="true"/>'
        "</tptz:GetServiceCapabilitiesResponse>"
    )


def r_ptz_get_nodes(body=""):
    return envelope(
        "<tptz:GetNodesResponse>"
        f'<tptz:PTZNode token="{PTZ_NODE_TOKEN}" FixedHomePosition="true">'
        "<tt:Name>PTZNode</tt:Name>"
        f"{_ptz_spaces_xml()}"
        "<tt:MaximumNumberOfPresets>16</tt:MaximumNumberOfPresets>"
        "<tt:HomeSupported>false</tt:HomeSupported>"
        "</tptz:PTZNode></tptz:GetNodesResponse>"
    )


def r_ptz_get_node(body=""):
    return envelope(
        "<tptz:GetNodeResponse>"
        f'<tptz:PTZNode token="{PTZ_NODE_TOKEN}" FixedHomePosition="true">'
        "<tt:Name>PTZNode</tt:Name>"
        f"{_ptz_spaces_xml()}"
        "<tt:MaximumNumberOfPresets>16</tt:MaximumNumberOfPresets>"
        "<tt:HomeSupported>false</tt:HomeSupported>"
        "</tptz:PTZNode></tptz:GetNodeResponse>"
    )


def r_ptz_get_configurations(body=""):
    return envelope(
        "<tptz:GetConfigurationsResponse>"
        f"{_ptz_config_xml()}"
        "</tptz:GetConfigurationsResponse>"
    )


def r_ptz_get_configuration(body=""):
    return envelope(
        "<tptz:GetConfigurationResponse>"
        f"{_ptz_config_xml()}"
        "</tptz:GetConfigurationResponse>"
    )


def r_ptz_get_configuration_options(body=""):
    return envelope(
        "<tptz:GetConfigurationOptionsResponse>"
        "<tptz:PTZConfigurationOptions>"
        f"{_ptz_spaces_xml('Spaces')}"
        "<tt:PTZTimeout><tt:Min>PT1S</tt:Min><tt:Max>PT60S</tt:Max></tt:PTZTimeout>"
        "</tptz:PTZConfigurationOptions>"
        "</tptz:GetConfigurationOptionsResponse>"
    )


def r_ptz_get_compatible_configurations(body=""):
    return envelope(
        "<tptz:GetCompatibleConfigurationsResponse>"
        f"{_ptz_config_xml()}"
        "</tptz:GetCompatibleConfigurationsResponse>"
    )


def r_ptz_get_status(body=""):
    moving = _moving()
    return envelope(
        "<tptz:GetStatusResponse><tptz:PTZStatus>"
        f"{_position_xml('Position')}"
        "<tt:MoveStatus>"
        f"<tt:PanTilt>{'MOVING' if moving['pan_tilt'] else 'IDLE'}</tt:PanTilt>"
        f"<tt:Zoom>{'MOVING' if moving['zoom'] else 'IDLE'}</tt:Zoom>"
        "</tt:MoveStatus>"
        f"<tt:UtcTime>{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}</tt:UtcTime>"
        "</tptz:PTZStatus></tptz:GetStatusResponse>"
    )


def r_ptz_continuous_move(body=""):
    pt = _element(body, "PanTilt")
    zm = _element(body, "Zoom")
    vx = _attr(pt, "x", 0.0)
    vy = _attr(pt, "y", 0.0)
    vz = _attr(zm, "x", 0.0)
    print(f"[ptz] ContinuousMove x={vx:.2f} y={vy:.2f} zoom={vz:.2f}")
    _set_velocity(vx, vy, vz)
    return envelope("<tptz:ContinuousMoveResponse/>")


def r_ptz_stop(body=""):
    print("[ptz] Stop")
    _stop_move()
    return envelope("<tptz:StopResponse/>")


def r_ptz_absolute_move(body=""):
    pos = _inner(body, "Position")
    pt = _element(pos, "PanTilt")
    zm = _element(pos, "Zoom")
    with PTZ_LOCK:
        if pt:
            PTZ["pan"] = _clamp(_attr(pt, "x", PTZ["pan"]))
            PTZ["tilt"] = _clamp(_attr(pt, "y", PTZ["tilt"]))
        if zm:
            PTZ["zoom"] = _clamp(_attr(zm, "x", PTZ["zoom"]), 0.0, 1.0)
        PTZ["action"] = "idle"
    _save_ptz()
    print(f"[ptz] AbsoluteMove {pos[:120]}")
    return envelope("<tptz:AbsoluteMoveResponse/>")


def r_ptz_relative_move(body=""):
    tr = _inner(body, "Translation")
    pt = _element(tr, "PanTilt")
    zm = _element(tr, "Zoom")
    with PTZ_LOCK:
        if pt:
            PTZ["pan"] = _clamp(PTZ["pan"] + _attr(pt, "x", 0.0))
            PTZ["tilt"] = _clamp(PTZ["tilt"] + _attr(pt, "y", 0.0))
        if zm:
            PTZ["zoom"] = _clamp(PTZ["zoom"] + _attr(zm, "x", 0.0), 0.0, 1.0)
        PTZ["action"] = "idle"
    _save_ptz()
    print(f"[ptz] RelativeMove {tr[:120]}")
    return envelope("<tptz:RelativeMoveResponse/>")


def r_ptz_get_presets(body=""):
    with PTZ_LOCK:
        presets = dict(PTZ["presets"])
    items = []
    for token in sorted(presets, key=lambda x: int(x) if x.isdigit() else 0):
        item = presets[token]
        items.append(
            f'<tptz:Preset token="{token}">'
            f"<tt:Name>{item['name']}</tt:Name>"
            "<tt:PTZPosition>"
            f'<tt:PanTilt x="{item["pan"]:.4f}" y="{item["tilt"]:.4f}" '
            f'space="{PTZ_PAN_SPACE}"/>'
            f'<tt:Zoom x="{item["zoom"]:.4f}" space="{PTZ_ZOOM_SPACE}"/>'
            "</tt:PTZPosition>"
            "</tptz:Preset>"
        )
    print(f"[ptz] GetPresets -> {len(items)} 个")
    return envelope(
        "<tptz:GetPresetsResponse>" + "".join(items)
        + "</tptz:GetPresetsResponse>"
    )


def r_ptz_set_preset(body=""):
    token = _text(body, "PresetToken")
    name = _text(body, "PresetName")
    with PTZ_LOCK:
        if not token:
            used = [int(k) for k in PTZ["presets"] if k.isdigit()]
            token = str(max(used + [0]) + 1)
        if token not in PTZ["presets"] and len(PTZ["presets"]) >= 16:
            return fault("预设位已满（最多 16 个）")
        PTZ["presets"][token] = {
            "name": name or f"预置位 {token}",
            "pan": round(PTZ["pan"], 4),
            "tilt": round(PTZ["tilt"], 4),
            "zoom": round(PTZ["zoom"], 4),
        }
    _save_ptz()
    print(f"[ptz] SetPreset {token} {name or ''}".rstrip())
    return envelope(
        "<tptz:SetPresetResponse>"
        f"<tptz:PresetToken>{token}</tptz:PresetToken>"
        "</tptz:SetPresetResponse>"
    )


def r_ptz_goto_preset(body=""):
    token = _text(body, "PresetToken")
    with PTZ_LOCK:
        item = PTZ["presets"].get(token)
        if not item:
            return fault(f"Preset not found: {token or '-'}")
        PTZ_MOVE["pan"] = PTZ_MOVE["tilt"] = PTZ_MOVE["zoom"] = 0.0
        PTZ["pan"] = item["pan"]
        PTZ["tilt"] = item["tilt"]
        PTZ["zoom"] = item["zoom"]
        PTZ["action"] = "idle"
    _save_ptz()
    print(f"[ptz] GotoPreset {token}")
    return envelope("<tptz:GotoPresetResponse/>")


def r_ptz_remove_preset(body=""):
    token = _text(body, "PresetToken")
    with PTZ_LOCK:
        PTZ["presets"].pop(token, None)
    _save_ptz()
    print(f"[ptz] RemovePreset {token}")
    return envelope("<tptz:RemovePresetResponse/>")


def r_ptz_send_auxiliary_command(body=""):
    command = _text(body, "AuxiliaryData")
    print(f"[ptz] AuxiliaryCommand {command}")
    return envelope(
        "<tptz:SendAuxiliaryCommandResponse>"
        f"<tptz:AuxiliaryCommandResponse>{command}</tptz:AuxiliaryCommandResponse>"
        "</tptz:SendAuxiliaryCommandResponse>"
    )


def _codec_options_xml(width, height, fps):
    res = (f"<tt:ResolutionsAvailable><tt:Width>{width}</tt:Width>"
           f"<tt:Height>{height}</tt:Height></tt:ResolutionsAvailable>")
    rate = (f"<tt:FrameRateRange><tt:Min>1</tt:Min><tt:Max>{fps}</tt:Max>"
            "</tt:FrameRateRange>"
            "<tt:EncodingIntervalRange><tt:Min>1</tt:Min><tt:Max>1</tt:Max>"
            "</tt:EncodingIntervalRange>")
    xml = ""
    if CODEC == "h265":
        xml += (f"<tt:H265>{res}{rate}"
                "<tt:H265ProfilesSupported>Main</tt:H265ProfilesSupported>"
                "</tt:H265>")
    else:
        xml += (f"<tt:H264>{res}{rate}"
                "<tt:H264ProfilesSupported>Main</tt:H264ProfilesSupported>"
                "</tt:H264>")
    return xml


def r_get_video_encoder_configuration_options(body=""):
    token = _text(body, "ConfigurationToken")
    if token == VENC_SUB_TOKEN:
        options = _codec_options_xml(SUB_WIDTH, SUB_HEIGHT, SUB_FPS)
    else:
        options = _codec_options_xml(WIDTH, HEIGHT, FPS)
    return envelope(
        "<trt:GetVideoEncoderConfigurationOptionsResponse>"
        f"<trt:Options>"
        "<tt:QualityRange><tt:Min>1</tt:Min><tt:Max>5</tt:Max></tt:QualityRange>"
        f"{options}"
        "</trt:Options></trt:GetVideoEncoderConfigurationOptionsResponse>")


def r_get_video_encoder_configuration(body=""):
    token = _text(body, "ConfigurationToken")
    inner = None
    for profile in channel_profiles():
        if token == profile["venc"]:
            inner = _encoder_list(profile)
            break
        if token == profile["venc_sub"]:
            inner = _encoder_xml(
                profile["venc_sub"],
                f"VideoEncoder_{profile['name']}_Sub",
                SUB_WIDTH, SUB_HEIGHT, SUB_FPS, SUB_BITRATE,
                profile["codec"])
            break
    if inner is None:
        inner = _encoder_list(channel_profiles()[0])
    inner = inner.replace("<trt:Configurations ",
                          "<trt:Configuration ", 1)
    inner = inner.replace("</trt:Configurations>", "</trt:Configuration>")
    return envelope(
        "<trt:GetVideoEncoderConfigurationResponse>"
        f"{inner}</trt:GetVideoEncoderConfigurationResponse>")


# --------------------------------------------------------------------------
# 事件服务（最小可订阅实现）
# --------------------------------------------------------------------------

EVENTS_NS = ('xmlns:tev="http://www.onvif.org/ver10/events/wsdl" '
             'xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2" '
             'xmlns:wsa="http://www.w3.org/2005/08/addressing"')


def _event_time(seconds=60):
    now = datetime.now(timezone.utc)
    end = datetime.fromtimestamp(now.timestamp() + seconds, timezone.utc)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return now.strftime(fmt), end.strftime(fmt)


def r_events_get_service_capabilities(body=""):
    return envelope(
        f"<tev:GetServiceCapabilitiesResponse {EVENTS_NS}>"
        '<tev:Capabilities WSSubscriptionPolicySupport="true" '
        'WSPullPointSupport="true" WSPausableSubscriptionManagerInterfaceSupport="false" '
        'MaxNotificationProducers="4" MaxPullPoints="4" '
        'PersistentNotificationStorage="false"/>'
        "</tev:GetServiceCapabilitiesResponse>")


def r_events_get_event_properties(body=""):
    return envelope(
        f"<tev:GetEventPropertiesResponse {EVENTS_NS}>"
        "<tev:TopicNamespaceLocation>"
        "http://www.onvif.org/onvif/ver10/topics/topicns.xml"
        "</tev:TopicNamespaceLocation>"
        "<wsnt:TopicExpressionDialect>"
        "http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet"
        "</wsnt:TopicExpressionDialect>"
        "<tev:MessageDescription IsProperty=\"false\">"
        "<tt:Source><tt:SimpleItemDescription Name=\"Source\" "
        "Type=\"tt:ReferenceToken\"/></tt:Source>"
        "<tt:Data><tt:SimpleItemDescription Name=\"State\" "
        "Type=\"xs:boolean\"/></tt:Data>"
        "</tev:MessageDescription>"
        "</tev:GetEventPropertiesResponse>")


def r_events_create_pull_point_subscription(body=""):
    now, end = _event_time(60)
    return envelope(
        f"<tev:CreatePullPointSubscriptionResponse {EVENTS_NS}>"
        "<tev:SubscriptionReference>"
        f"<wsa:Address>{_service_url('events_service/subscription')}</wsa:Address>"
        "</tev:SubscriptionReference>"
        f"<wsnt:CurrentTime>{now}</wsnt:CurrentTime>"
        f"<wsnt:TerminationTime>{end}</wsnt:TerminationTime>"
        "</tev:CreatePullPointSubscriptionResponse>")


def r_events_pull_messages(body=""):
    now, end = _event_time(60)
    return envelope(
        f"<tev:PullMessagesResponse {EVENTS_NS}>"
        f"<tev:CurrentTime>{now}</tev:CurrentTime>"
        f"<tev:TerminationTime>{end}</tev:TerminationTime>"
        "</tev:PullMessagesResponse>")


def r_events_unsubscribe(body=""):
    return envelope(
        f"<tev:UnsubscribeResponse {EVENTS_NS}/>")


def r_events_renew(body=""):
    now, end = _event_time(60)
    return envelope(
        f"<tev:RenewResponse {EVENTS_NS}>"
        f"<wsnt:CurrentTime>{now}</wsnt:CurrentTime>"
        f"<wsnt:TerminationTime>{end}</wsnt:TerminationTime>"
        "</tev:RenewResponse>")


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
    "GetVideoEncoderConfiguration": r_get_video_encoder_configuration,
    "GetProfiles": r_get_profiles,
    "GetStreamUri": r_get_stream_uri,
    "GetSnapshotUri": r_get_snapshot_uri,
    "GetAudioSources": r_get_audio_sources,
    "GetAudioSourceConfigurations": r_get_audio_source_configurations,
    "GetAudioEncoderConfigurations": r_get_audio_encoder_configurations,
    # 写操作直接返回成功，避免客户端因不支持而放弃设备
    "SetVideoEncoderConfiguration": lambda: envelope(
        "<trt:SetVideoEncoderConfigurationResponse/>"),
    "SetVideoSourceConfiguration": lambda: envelope(
        "<trt:SetVideoSourceConfigurationResponse/>"),
    "GetVideoEncoderConfigurationOptions": r_get_video_encoder_configuration_options,
    # PTZ 服务
    "GetNodes": r_ptz_get_nodes,
    "GetNode": r_ptz_get_node,
    "GetConfigurations": r_ptz_get_configurations,
    "GetConfiguration": r_ptz_get_configuration,
    "GetConfigurationOptions": r_ptz_get_configuration_options,
    "GetCompatibleConfigurations": r_ptz_get_compatible_configurations,
    "GetStatus": r_ptz_get_status,
    "ContinuousMove": r_ptz_continuous_move,
    "Stop": r_ptz_stop,
    "AbsoluteMove": r_ptz_absolute_move,
    "RelativeMove": r_ptz_relative_move,
    "GetPresets": r_ptz_get_presets,
    "SetPreset": r_ptz_set_preset,
    "GotoPreset": r_ptz_goto_preset,
    "RemovePreset": r_ptz_remove_preset,
    "SendAuxiliaryCommand": r_ptz_send_auxiliary_command,
    # Events 服务
    "GetEventProperties": r_events_get_event_properties,
    "CreatePullPointSubscription": r_events_create_pull_point_subscription,
    "PullMessages": r_events_pull_messages,
    "Unsubscribe": r_events_unsubscribe,
    "Renew": r_events_renew,
}


def r_device_get_service_capabilities():
    return envelope(
        "<tds:GetServiceCapabilitiesResponse>"
        f'<tds:Capabilities Network="true" '
        f'Security="{"true" if AUTH_ENABLED else "false"}" System="true" '
        'AuxiliaryCommands="false"/>'
        "</tds:GetServiceCapabilitiesResponse>"
    )


# 这些查询按 ONVIF 惯例允许匿名
PUBLIC_ACTIONS = {
    "GetSystemDateAndTime", "GetCapabilities", "GetServices",
    "GetDeviceInformation", "GetNetworkInterfaces",
}


def _b64decode(text):
    try:
        return base64.b64decode((text or "").strip())
    except (ValueError, TypeError):
        return b""


def _user_token(body):
    """解析 WS-Security UsernameToken。"""
    m = re.search(
        r"<(?:\w+:)?UsernameToken\b[^>]*>(.*?)</(?:\w+:)?UsernameToken>",
        body, re.S)
    if not m:
        return None
    inner = m.group(1)
    user = _text(inner, "Username")
    if not user:
        return None
    attrs = _element(inner, "Password")
    password = _text(inner, "Password")
    if "PasswordDigest" in attrs:
        return {
            "user": user, "password": password, "mode": "digest",
            "nonce": _b64decode(_text(inner, "Nonce")),
            "created": _text(inner, "Created"),
        }
    return {"user": user, "password": password, "mode": "text"}


def _basic_token(headers):
    auth = headers.get("Authorization") or ""
    if not auth.lower().startswith("basic "):
        return None
    try:
        raw = base64.b64decode(auth.split(None, 1)[1]).decode("utf-8", "ignore")
    except (ValueError, TypeError):
        return None
    if ":" not in raw:
        return None
    user, password = raw.split(":", 1)
    return {"user": user, "password": password, "mode": "text"}


def _same(left, right):
    """常量时间比较；转字节以支持非 ASCII 账号密码。"""
    return hmac.compare_digest(
        str(left).encode("utf-8"), str(right).encode("utf-8"))


def _credentials_ok(token):
    if not _same(token["user"].strip(), AUTH_USER):
        return False
    if token["mode"] == "digest":
        raw = hashlib.sha1(
            token["nonce"] + token["created"].encode("utf-8")
            + AUTH_PASS.encode("utf-8")).digest()
        expected = base64.b64encode(raw).decode("ascii")
        return _same(token["password"].strip(), expected)
    return _same(token["password"].strip(), AUTH_PASS)


def authorize(body, headers, action):
    """返回 ok / deny / anonymous。

    只要请求带了凭据就必须校验，错误密码一律拒绝；
    没带凭据时按 auth.require 决定是否放行。
    """
    token = _user_token(body) or _basic_token(headers)
    if token:
        return "ok" if _credentials_ok(token) else "deny"
    if AUTH_ENABLED and "<UsernameToken" in body:
        # 有 UsernameToken 但缺用户名，按认证失败处理，避免绕过
        return "deny"
    if AUTH_ENABLED and AUTH_REQUIRE and action not in PUBLIC_ACTIONS:
        return "deny"
    return "anonymous"


def dispatch(action: str, body: str, path: str = "") -> str:
    name = action.rsplit("/", 1)[-1] if "/" in action else action
    if name == "GetServiceCapabilities":
        if "events" in path:
            return r_events_get_service_capabilities(body)
        if "media" in path:
            return envelope(
                "<trt:GetServiceCapabilitiesResponse>"
                '<trt:Capabilities SnapshotUri="true" Rotation="false" '
                'VideoSourceMode="false" OSD="false" TemporaryOSDText="false" '
                'EXICompression="false"/>'
                "</trt:GetServiceCapabilitiesResponse>")
        if "device_service" in path or not path:
            return r_device_get_service_capabilities()
        return r_ptz_get_service_capabilities(body)
    fn = HANDLERS.get(name)
    if not fn:
        return fault(f"Action not supported: {name}")
    try:
        if inspect.signature(fn).parameters:
            return fn(body)
        return fn()
    except Exception as exc:  # noqa: BLE001
        return fault(f"Internal error: {exc}")


class Handler(BaseHTTPRequestHandler):
    server_version = "CamSimGBS-ONVIF/1.0"
    protocol_version = "HTTP/1.1"

    def _read_body(self) -> str:
        length = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(length).decode("utf-8", "ignore") if length else ""

    def do_POST(self):  # noqa: N802
        # 记下客户端实际访问用的地址，GetCapabilities/GetStreamUri 按它拼对外 URL
        host = (self.headers.get("Host") or "").strip()
        _REQ.host = host if _HOST_RE.fullmatch(host) else ""
        body = self._read_body()
        _traffic_add(rx=len(body), request=True)
        action = (self.headers.get("SOAPAction") or "").strip('"')
        if not action:
            m = re.search(r"<(?:\w+:)?Body>\s*<(?:\w+:)?([A-Za-z0-9_]+)", body)
            action = m.group(1) if m else ""
        name = action.rsplit("/", 1)[-1]
        print(f"[onvif] {self.client_address[0]} -> {name}")
        _traffic_add(action=name)

        decision = authorize(body, self.headers, name)
        if decision == "deny":
            print(f"[onvif] {name} 认证失败，返回 401")
            self._send_unauthorized()
            return
        if decision == "anonymous":
            print(f"[onvif] {name} 匿名访问")

        xml = dispatch(action, body, self.path)
        data = xml.encode("utf-8")
        _traffic_add(tx=len(data))
        self.send_response(200)
        self.send_header("Content-Type", "application/soap+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_unauthorized(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<env:Envelope xmlns:env="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:ter="http://www.onvif.org/ver10/error">'
            "<env:Body><env:Fault>"
            "<env:Code><env:Value>env:Sender</env:Value>"
            "<env:Subcode><env:Value>ter:NotAuthorized</env:Value></env:Subcode>"
            "</env:Code>"
            '<env:Reason><env:Text xml:lang="en">Sender not authorized</env:Text>'
            "</env:Reason></env:Fault></env:Body></env:Envelope>"
        )
        data = xml.encode("utf-8")
        _traffic_add(tx=len(data))
        self.send_response(401)
        self.send_header(
            "WWW-Authenticate",
            'Basic realm="CamSimGBS ONVIF", '
            'WSSE profile="UsernameToken"')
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
            f"PTZ service    : {PTZ_SERVICE}\n"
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
                [paths.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
                 "-rtsp_transport", "tcp", "-i", RTSP_URL, "-frames:v", "1", "-q:v", "3", path],
                timeout=8, check=False, creationflags=CREATE_NO_WINDOW,
            )
            with open(path, "rb") as f:
                data = f.read()
            _traffic_add(tx=len(data), snapshot=True)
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
    print(" CamSimGBS ONVIF Simulator (Profile S)")
    print(f" 设备      : {DEV.get('name', 'USB Camera')} / {DEV.get('model', 'USB-CAM-1080P')}")
    print(f" 本机 IP   : {IP}")
    print(f" 设备服务  : {DEVICE_SERVICE}")
    print(f" 媒体服务  : {MEDIA_SERVICE}")
    print(f" 云台服务  : {PTZ_SERVICE}")
    print(f" 视频流    : {RTSP_URL}")
    print("=" * 62)
    threading.Thread(target=discovery_worker, daemon=True).start()
    threading.Thread(target=_traffic_worker, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    print(f"[http] 监听 0.0.0.0:{HTTP_PORT}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[onvif] 退出")
        httpd.server_close()


if __name__ == "__main__":
    main()
