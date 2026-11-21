#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三协议模拟器的服务管理核心。

不提供 HTTP 服务，桌面客户端直接 import 使用：

    import core
    core.start_service("rtsp")
    data = core.status()

职责：
  - 启动 / 停止 RTSP、ONVIF、GB28181
  - 服务状态探测（端口 + MediaMTX + 国标注册日志）
  - 配置读写、日志读取
"""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

import paths

ROOT = paths.APP_DIR
CONFIG_DIR = paths.CONFIG_DIR
LOG_DIR = paths.LOG_DIR
RUNTIME_DIR = paths.RUNTIME_DIR
BIN_DIR = paths.BIN_DIR

paths.ensure_config()

# pythonw 下启动子进程时禁止弹控制台窗口
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

PROCS = {}
PROCS_LOCK = threading.Lock()


def log(*args):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "shell.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} "
                    + " ".join(str(a) for a in args) + "\n")
    except OSError:
        pass


def detect_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


IP = detect_ip()


# --------------------------------------------------------------------------
# 配置文件
# --------------------------------------------------------------------------

def config_path(name):
    return os.path.join(CONFIG_DIR, name)


def load_json(name, default=None):
    try:
        with open(config_path(name), "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(name, data):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    path = config_path(name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def read_runtime(name, default=None):
    try:
        with open(os.path.join(RUNTIME_DIR, name), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def write_runtime(name, data):
    try:
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        path = os.path.join(RUNTIME_DIR, name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass


# --------------------------------------------------------------------------
# 端口与进程探测
# --------------------------------------------------------------------------

def tcp_open(port, host="127.0.0.1", timeout=0.4):
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


def udp_listening(port):
    """用 bind 探测端口是否被占用，避免每次轮询都拉起 netstat。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind(("0.0.0.0", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


_MEDIAMTX_CACHE = {"at": 0.0, "ready": False}


def mediamtx_ready():
    now = time.time()
    if now - _MEDIAMTX_CACHE["at"] < 2.0:
        return _MEDIAMTX_CACHE["ready"]
    ready = False
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:9997/v3/paths/list", timeout=0.2) as r:
            data = json.load(r)
        ready = any(i.get("name") == "live" and i.get("ready")
                    for i in data.get("items", []))
    except (OSError, ValueError):
        ready = False
    _MEDIAMTX_CACHE["at"] = now
    _MEDIAMTX_CACHE["ready"] = ready
    return ready


def pids_on_port(port, proto="TCP"):
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", proto],
            capture_output=True, text=True, encoding="gbk", errors="ignore",
            timeout=5, creationflags=CREATE_NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = set()
    for line in out.splitlines():
        if re.search(rf":{port}\s", line):
            parts = line.split()
            if parts and parts[-1].isdigit() and int(parts[-1]) > 0:
                pids.add(int(parts[-1]))
    return list(pids)


def kill_pid(pid):
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, timeout=5,
                       creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        pass


def kill_port(port, proto="TCP"):
    for pid in pids_on_port(port, proto):
        kill_pid(pid)


def _ffmpeg_capture_pids():
    """只找采集推流用的 ffmpeg，不碰预览流和其他项目的 ffmpeg。"""
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
        "Where-Object { $_.CommandLine -match 'dshow' -and "
        "$_.CommandLine -match '8554/live' } | "
        "ForEach-Object { $_.ProcessId }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=12,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(x) for x in re.findall(r"\d+", out)]


def ffmpeg_capture_running():
    return bool(_ffmpeg_capture_pids())


def kill_ffmpeg_capture():
    for pid in _ffmpeg_capture_pids():
        kill_pid(pid)


# --------------------------------------------------------------------------
# 启动 / 停止
# --------------------------------------------------------------------------

def camera_name():
    cfg = load_json("onvif.json", {}) or {}
    return cfg.get("camera") or "1080P USB Camera"


def ffmpeg_exe():
    """优先用随包的 bin/ffmpeg/ffmpeg.exe，没有则回退到系统 PATH。"""
    return paths.ffmpeg_exe()


def onvif_config():
    return load_json("onvif.json", {}) or {}


def rtsp_auth_config():
    return onvif_config().get("rtsp_auth") or {}


def rtsp_publish_url(path):
    """推流地址；开启 RTSP 认证时带上发布账号。"""
    auth = rtsp_auth_config()
    userinfo = ""
    if auth.get("enabled") and auth.get("username"):
        user = urllib.parse.quote(str(auth["username"]), safe="")
        pwd = urllib.parse.quote(str(auth.get("password", "")), safe="")
        userinfo = f"{user}:{pwd}@"
    return f"rtsp://{userinfo}127.0.0.1:8554/{path}"


def _video_args(fps, bitrate, codec="h264"):
    gop = fps * 2
    args = ["-pix_fmt", "yuv420p"]
    if codec == "h265":
        args += [
            "-c:v", "libx265", "-preset", "ultrafast", "-tune", "zerolatency",
            "-x265-params",
            f"bframes=0:keyint={gop}:min-keyint={gop}:scenecut=0:repeat-headers=1",
        ]
    else:
        args += [
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-profile:v", "main",
            "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
        ]
    args += [
        "-b:v", f"{bitrate}k", "-maxrate", f"{int(bitrate * 1.2)}k",
        "-bufsize", f"{int(bitrate * 1.5)}k",
    ]
    return args


def ffmpeg_cmd():
    cfg = onvif_config()
    cam = cfg.get("camera") or "1080P USB Camera"
    mic = cfg.get("microphone") or "麦克风 (1080P USB Camera-Audio)"
    w = int(cfg.get("width", 1920))
    h = int(cfg.get("height", 1080))
    fps = int(cfg.get("fps", 30))
    bitrate = int(cfg.get("bitrate", 3000))
    codec = str(cfg.get("codec", "h264")).lower()
    if codec not in ("h264", "h265"):
        codec = "h264"

    sub = cfg.get("sub_stream") or {}
    sub_on = bool(sub.get("enabled", True))
    sw = int(sub.get("width", 640))
    sh = int(sub.get("height", 360))
    sfps = int(sub.get("fps", 15))
    sbitrate = int(sub.get("bitrate", 800))

    cmd = [
        ffmpeg_exe(), "-hide_banner", "-loglevel", "warning",
        "-f", "dshow", "-rtbufsize", "256M", "-vcodec", "mjpeg",
        "-video_size", f"{w}x{h}", "-framerate", str(fps),
        "-i", f"video={cam}",
        "-f", "dshow", "-rtbufsize", "64M", "-i", f"audio={mic}",
    ]
    audio_args = ["-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "2"]

    # 主码流
    cmd += ["-map", "0:v:0", "-map", "1:a:0"]
    cmd += _video_args(fps, bitrate, codec)
    cmd += audio_args + ["-f", "rtsp", "-rtsp_transport", "tcp",
                         rtsp_publish_url("live")]

    # 子码流：同一采集源缩放后单独编码，平台可验证主辅切换
    if sub_on:
        cmd += ["-map", "0:v:0", "-map", "1:a:0",
                "-vf", f"scale={sw}:{sh}", "-r", str(sfps)]
        cmd += _video_args(sfps, sbitrate, codec)
        cmd += audio_args + ["-f", "rtsp", "-rtsp_transport", "tcp",
                             rtsp_publish_url("live_sub")]
    return cmd


def service_cmd(name):
    """服务进程启动命令。

    源码运行时用解释器执行脚本；打包后 exe 以 --service 自调，
    避免 sys.executable 指向客户端自身导致递归启动。
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--service", name]
    script = {
        "onvif": os.path.join("onvif", "onvif_server.py"),
        "gb28181": os.path.join("gb28181", "device.py"),
    }[name]
    return [sys.executable, "-u", script]


def spawn(name, cmd, cwd=ROOT):
    with PROCS_LOCK:
        old = PROCS.get(name)
        if old and old.poll() is None:
            return old
        os.makedirs(LOG_DIR, exist_ok=True)
        logf = open(os.path.join(LOG_DIR, f"{name}.log"), "ab")
        PROCS[name] = subprocess.Popen(
            cmd, cwd=cwd, stdout=logf, stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )
        pid = PROCS[name].pid
    log(f"[{name}] started pid={pid}")
    return PROCS[name]


AUTH_BEGIN = "# >>> camsimgbs-rtsp-auth"
AUTH_END = "# <<< camsimgbs-rtsp-auth"


def _yaml_str(value):
    return "'" + str(value).replace("'", "''") + "'"


def write_mediamtx_config():
    """生成 MediaMTX 配置：源码配置 + 可选的 RTSP 认证块。

    输出到 runtime/mediamtx.yml，不覆盖仓库里的模板。
    """
    base = os.path.join(CONFIG_DIR, "mediamtx.yml")
    with open(base, "r", encoding="utf-8-sig") as f:
        text = f.read()

    head, _, rest = text.partition(AUTH_BEGIN)
    if rest:
        _, _, tail = rest.partition(AUTH_END)
        text = head.rstrip() + "\n" + tail.lstrip()
    text = text.rstrip() + "\n"

    auth = rtsp_auth_config()
    if auth.get("enabled"):
        user = _yaml_str(auth.get("username", ""))
        pwd = _yaml_str(auth.get("password", ""))
        text += (
            f"\n{AUTH_BEGIN}\n"
            "pathDefaults:\n"
            f"  readUser: {user}\n  readPass: {pwd}\n"
            f"  publishUser: {user}\n  publishPass: {pwd}\n"
            f"{AUTH_END}\n"
        )

    os.makedirs(RUNTIME_DIR, exist_ok=True)
    out = os.path.join(RUNTIME_DIR, "mediamtx.yml")
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    return out


def ensure_mediamtx():
    if tcp_open(8554):
        return
    exe = os.path.join(BIN_DIR, "mediamtx", "mediamtx.exe")
    if not os.path.exists(exe):
        raise FileNotFoundError(f"缺少 {exe}")
    cfg = write_mediamtx_config()
    os.makedirs(LOG_DIR, exist_ok=True)
    logf = open(os.path.join(LOG_DIR, "mediamtx.log"), "ab")
    subprocess.Popen(
        [exe, cfg], cwd=os.path.dirname(exe),
        stdout=logf, stderr=subprocess.STDOUT,
        creationflags=CREATE_NO_WINDOW)
    for _ in range(20):
        if tcp_open(8554):
            return
        time.sleep(0.25)


def start_service(name):
    if name == "rtsp":
        ensure_mediamtx()
        if not ffmpeg_capture_running():
            spawn("ffmpeg", ffmpeg_cmd())
    elif name == "onvif":
        if not tcp_open(8000):
            spawn("onvif", service_cmd("onvif"))
    elif name == "gb28181":
        # 15090 被残留进程占用但没有本地控制口时，先清理再启动
        if udp_listening(15090) and not tcp_open(15091, timeout=0.2):
            kill_port(15090, "UDP")
            time.sleep(0.3)
        if not udp_listening(15090):
            write_runtime("gb_state.json", {
                "registered": False, "reason": "starting",
                "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            spawn("gb28181", service_cmd("gb28181"))
    else:
        raise ValueError(name)


def _terminate(name):
    with PROCS_LOCK:
        proc = PROCS.pop(name, None)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            kill_pid(proc.pid)


def stop_service(name):
    _terminate(name)
    if name == "rtsp":
        kill_port(8554)
        kill_ffmpeg_capture()
    elif name == "onvif":
        kill_port(8000)
    elif name == "gb28181":
        kill_port(15090, "UDP")
        write_runtime("gb_state.json", {
            "registered": False, "reason": "stopped",
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
    else:
        raise ValueError(name)
    log(f"[{name}] stopped")


def restart_service(name):
    stop_service(name)
    time.sleep(0.6)
    start_service(name)


# --------------------------------------------------------------------------
# 日志
# --------------------------------------------------------------------------

LOG_ALIASES = {
    "rtsp": ["ffmpeg.log", "mediamtx.log"],
    "onvif": ["onvif.log"],
    "gb28181": ["gb28181.log"],
    "shell": ["shell.log"],
}


def tail_log(name, lines=160):
    out = []
    for fn in LOG_ALIASES.get(name, [f"{name}.log"]):
        path = os.path.join(LOG_DIR, fn)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 96 * 1024))
                data = f.read().decode("utf-8", "ignore")
            out.extend([f"== {fn} =="] + data.splitlines()[-lines:])
        except OSError:
            pass
    return "\n".join(out[-lines * 2:])


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------

_STATUS_CACHE = {"at": 0.0, "data": None}


def status(force=False):
    now = time.time()
    if (not force and _STATUS_CACHE["data"] is not None
            and now - _STATUS_CACHE["at"] < 1.0):
        return _STATUS_CACHE["data"]

    gb_cfg = load_json("gb28181.json", {}) or {}
    server = gb_cfg.get("server", {})
    dev = gb_cfg.get("device", {})
    ch = gb_cfg.get("channel", {})
    media = gb_cfg.get("media", {})

    gb_running = (udp_listening(15090)
                  and tcp_open(15091, timeout=0.2))
    # 注册状态由 GB 进程写入 runtime，带有效期，不再靠日志猜测
    registered = False
    state = read_runtime("gb_state.json") or {}
    if state and gb_running:
        try:
            at = float(state.get("at") or 0)
            expires = float(state.get("expires") or 0)
        except (TypeError, ValueError):
            at = expires = 0.0
        if state.get("registered") and not (
                expires and at and now - at > expires):
            registered = True

    data = {
        "ip": IP,
        "camera": camera_name(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "services": {
            "rtsp": {
                "running": tcp_open(8554) and mediamtx_ready(),
                "port": 8554,
                "url": f"rtsp://{IP}:8554/live",
            },
            "onvif": {
                "running": tcp_open(8000),
                "port": 8000,
                "url": f"http://{IP}:8000/onvif/device_service",
            },
            "gb28181": {
                "running": gb_running,
                "registered": registered,
                "local_port": dev.get("local_port", 15090),
                "server": f"{server.get('ip', '')}:{server.get('port', '')}",
                "device_id": dev.get("id", ""),
                "channel_id": ch.get("id", ""),
                "version": media.get("protocol_version", "2016"),
            },
        },
        "ptz": {
            "onvif": read_runtime("onvif_ptz.json"),
            "gb28181": read_runtime("gb_ptz.json"),
        },
        "playback": read_runtime("gb_playback.json"),
    }
    _STATUS_CACHE["data"] = data
    _STATUS_CACHE["at"] = now
    return data


def invalidate_status():
    _STATUS_CACHE["at"] = 0.0
    _STATUS_CACHE["data"] = None


# --------------------------------------------------------------------------
# 链路流量
# --------------------------------------------------------------------------

_TRAFFIC_CACHE = {"at": 0.0, "data": None, "raw": {}}


def _mediamtx_stats():
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:9997/v3/paths/get/live", timeout=0.2) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def _rate(key, total, prev, elapsed):
    old = prev.get(key)
    prev[key] = total
    if old is None or total < old:
        return 0.0
    return (total - old) / elapsed


def traffic(force=False):
    """按设备视角汇总各通路的上下行。

    上行 = 设备发出，下行 = 设备接收。速率单位 byte/s。
    """
    now = time.time()
    cache = _TRAFFIC_CACHE
    if (not force and cache["data"] is not None
            and now - cache["at"] < 1.0):
        return cache["data"]

    prev = cache["raw"]
    elapsed = max(0.25, now - cache["at"]) if cache["at"] else 1.0

    live = _mediamtx_stats() or {}
    inbound = int(live.get("inboundBytes") or live.get("bytesReceived") or 0)
    outbound = int(live.get("outboundBytes") or live.get("bytesSent") or 0)
    readers = len(live.get("readers") or [])
    online = bool(live.get("online"))
    tracks = live.get("tracks2") or []
    video = next((t for t in tracks if t.get("codec") == "H264"), {})
    props = video.get("codecProps") or {}
    resolution = (f"{props.get('width')}x{props.get('height')}"
                  if props.get("width") else "")

    capture_up = _rate("capture", inbound, prev, elapsed)
    rtsp_up = _rate("rtsp", outbound, prev, elapsed)

    onvif = read_runtime("onvif_traffic.json", {}) or {}
    onvif_tx = int(onvif.get("tx_bytes", 0))
    onvif_rx = int(onvif.get("rx_bytes", 0))
    onvif_up = _rate("onvif_tx", onvif_tx, prev, elapsed)
    onvif_down = _rate("onvif_rx", onvif_rx, prev, elapsed)

    gb = read_runtime("gb_traffic.json", {}) or {}
    gb_tx = int(gb.get("tx_bytes", 0))
    gb_rx = int(gb.get("rx_bytes", 0))
    gb_up = _rate("gb_tx", gb_tx, prev, elapsed)
    gb_down = _rate("gb_rx", gb_rx, prev, elapsed)

    links = [
        {
            "key": "capture",
            "name": "摄像头采集",
            "route": "USB → MediaMTX",
            "running": online,
            "active": capture_up > 0,
            "up_bps": capture_up,
            "down_bps": 0.0,
            "up_total": inbound,
            "down_total": 0,
            "conns": 1 if online else 0,
            "detail": f"H264 {resolution}".strip() if online else "未采集",
        },
        {
            "key": "rtsp",
            "name": "RTSP 下发",
            "route": "MediaMTX → 播放端",
            "running": tcp_open(8554) and online,
            "active": rtsp_up > 0 or readers > 0,
            "up_bps": rtsp_up,
            "down_bps": 0.0,
            "up_total": outbound,
            "down_total": 0,
            "conns": readers,
            "detail": f"{readers} 个读者" if readers else "无读者",
        },
        {
            "key": "onvif",
            "name": "ONVIF",
            "route": "HTTP / SOAP",
            "running": tcp_open(8000),
            "active": onvif_up > 0 or onvif_down > 0 or int(onvif.get("active", 0)) > 0,
            "up_bps": onvif_up,
            "down_bps": onvif_down,
            "up_total": onvif_tx,
            "down_total": onvif_rx,
            "conns": int(onvif.get("active", 0)),
            "detail": (
                f"{int(onvif.get('requests', 0))} 次请求 · "
                f"{int(onvif.get('snapshots', 0))} 张快照"
                if onvif else "尚未收到请求"
            ),
        },
        {
            "key": "gb28181",
            "name": "GB28181",
            "route": "SIP + PS/RTP",
            "running": udp_listening(15090) and tcp_open(15091, timeout=0.2),
            "active": gb_up > 0 or gb_down > 0,
            "up_bps": gb_up,
            "down_bps": gb_down,
            "up_total": gb_tx,
            "down_total": gb_rx,
            "conns": 1 if (gb_up or gb_down) else 0,
            "detail": (
                f"{gb.get('mode', 'idle')} → {gb.get('target') or '-'}"
                if gb else "未推流"
            ),
        },
    ]

    data = {
        "at": time.strftime("%H:%M:%S"),
        "up_bps": sum(l["up_bps"] for l in links),
        "down_bps": sum(l["down_bps"] for l in links),
        "active": sum(1 for l in links if l["active"]),
        "links": links,
    }
    cache["at"] = now
    cache["data"] = data
    return data
