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
import hashlib
import json
import os
import re
import shutil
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

# 静态图源预缩放缓存：2848x1600 的 PNG 每帧解码 + swscale 能吃掉一个多核，
# 先转成目标尺寸的 JPEG 再喂给采集 ffmpeg，CPU 可降到原来的十分之一。
IMAGE_CACHE_DIR = os.path.join(RUNTIME_DIR, "source_cache")
IMAGE_CACHE_VERSION = 2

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


def _selected_ip():
    """config/network.json 里指定的网卡地址；auto 或缺失返回 None。"""
    try:
        with open(os.path.join(CONFIG_DIR, "network.json"),
                  "r", encoding="utf-8-sig") as f:
            ip = str((json.load(f) or {}).get("ip") or "").strip()
    except (OSError, ValueError):
        return None
    if ip and ip.lower() != "auto":
        return ip
    return None


def detect_ip():
    ip = _selected_ip()
    if ip:
        return ip
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


IP = detect_ip()


def list_ipv4():
    """枚举本机 IPv4 网卡：[{"name": 别名, "ip": 地址}]。"""
    ps = (
        "Get-NetIPAddress -AddressFamily IPv4 | "
        "Where-Object { $_.IPAddress -notlike '127.*' -and "
        "$_.IPAddress -notlike '169.254.*' } | "
        "Select-Object InterfaceAlias,IPAddress | "
        "ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=10,
            creationflags=CREATE_NO_WINDOW)
        text = _decode_console(proc.stdout).strip()
        data = json.loads(text) if text else []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    if isinstance(data, dict):
        data = [data]
    result = []
    for item in data:
        ip = str(item.get("IPAddress") or "").strip()
        if ip:
            result.append({
                "name": str(item.get("InterfaceAlias") or "").strip(),
                "ip": ip,
            })
    return result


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


def alarm_state():
    """报警状态：IPC 形态汇总各设备，任一台撤防才算整体撤防。"""
    cfg = load_json("gb28181.json", {}) or {}
    if str(cfg.get("device_mode") or "nvr").lower() != "ipc":
        return read_runtime("alarm_state.json") or {}
    states = []
    for i in range(1, len(source_channels()) + 1):
        st = read_runtime(f"alarm_state_{i}.json") or {}
        if st:
            states.append(st)
    if not states:
        return {}
    merged = dict(states[0])
    merged["armed"] = all(s.get("armed", True) for s in states)
    merged["enabled"] = all(s.get("enabled", True) for s in states)
    merged["device_count"] = len(states)
    last = [s.get("last") for s in states if s.get("last")]
    if last:
        merged["last"] = max(last, key=lambda x: str(x.get("time") or ""))
    return merged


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
    """只找监听该端口的进程。

    不能把 ESTABLISHED / TIME_WAIT 的连接也算进来：客户端自己探测端口时会
    留下连接记录，按记录杀进程会把客户端或联调工具一起杀掉。
    """
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", proto],
            capture_output=True, text=True, encoding="gbk", errors="ignore",
            timeout=5, creationflags=CREATE_NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    me = os.getpid()
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        if proto.upper() == "TCP":
            if parts[0].upper() != "TCP" or parts[3].upper() != "LISTENING":
                continue
        elif parts[0].upper() != "UDP":
            continue
        if not parts[1].endswith(f":{port}"):
            continue
        if not parts[-1].isdigit():
            continue
        pid = int(parts[-1])
        if pid > 0 and pid != me:
            pids.add(pid)
    return list(pids)


def kill_pid(pid):
    """结束指定进程；永不结束自己。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    if pid <= 0 or pid == os.getpid():
        return
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, timeout=5,
                       creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        pass


def kill_port(port, proto="TCP"):
    for pid in pids_on_port(port, proto):
        kill_pid(pid)


def _capture_ffmpeg_processes():
    """推本机 8554 采集流的 ffmpeg：[(pid, 可执行文件路径)]。"""
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
        "Where-Object { $_.CommandLine -match '8554/live' -and "
        "$_.CommandLine -match '-f rtsp' } | "
        "Select-Object ProcessId,ExecutablePath | ConvertTo-Json -Compress"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=12,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    out = (out or "").strip()
    if not out:
        return []
    try:
        data = json.loads(out)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    found = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            pid = int(item.get("ProcessId") or 0)
        except (TypeError, ValueError):
            continue
        if pid:
            found.append((pid, str(item.get("ExecutablePath") or "")))
    return found


def _under_dir(path, root):
    if not path or not root:
        return False
    path = os.path.normcase(os.path.abspath(path))
    root = os.path.normcase(os.path.abspath(root))
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _ffmpeg_capture_pids(foreign=False):
    """只找采集推流用的 ffmpeg。

    默认只认本安装目录的进程：同时放着旧版本时，新版本不能把旧版残留
    当成自己的采集来接管，否则一直跑的是旧进程。foreign=True 反过来，
    用于启动前清理其他安装目录抢占同一路流的残留。
    """
    bundled = os.path.join(BIN_DIR, "ffmpeg")
    own_only = os.path.isdir(bundled)
    pids = []
    for pid, exe in _capture_ffmpeg_processes():
        mine = (not own_only) or _under_dir(exe, bundled)
        if mine != bool(foreign):
            pids.append(pid)
    return pids


def ffmpeg_capture_running():
    return bool(_ffmpeg_capture_pids())


def kill_ffmpeg_capture():
    for pid in _ffmpeg_capture_pids():
        kill_pid(pid)


def kill_foreign_capture():
    """清掉其他安装目录残留的采集 ffmpeg（切版本后旧进程没退干净）。"""
    pids = _ffmpeg_capture_pids(foreign=True)
    for pid in pids:
        kill_pid(pid)
    if pids:
        log(f"[capture] 清理其他安装目录残留的采集进程 {len(pids)} 个")
    return pids


# --------------------------------------------------------------------------
# 采集守护：ffmpeg 异常退出时按通道限次重启
# --------------------------------------------------------------------------

MAX_CAPTURE_RESTART = 3      # 单路最多连续重启次数
CAPTURE_RESTART_GAP = 5.0    # 两次重启之间的最小间隔（秒）
FREEZE_CHECK_INTERVAL = 20.0  # 画面冻结检测周期（秒）
FREEZE_STRIKES = 3            # 连续多少次画面不变判定为卡死

_CAP_LOCK = threading.Lock()
_CAP_SPEC = {}               # 进程名 -> {"index","profile","pid","type","path"}
_CAP_FAIL = {}               # 进程名 -> {"count": 次数, "at": 上次尝试, "exhausted": 放弃}
_CAP_RESTARTS = 0
_CAP_STOPPING = True         # 采集没有启动时不开自动恢复
_CAP_FREEZE = {}             # 进程名 -> {"at","sig","same"}
_SUP_THREAD = None
_SUP_STOP = threading.Event()


def mark_capture_stopping(flag=True):
    global _CAP_STOPPING
    with _CAP_LOCK:
        _CAP_STOPPING = bool(flag)


def reset_capture_guard():
    """重新开始采集前清空守护状态。"""
    global _CAP_RESTARTS
    with _CAP_LOCK:
        _CAP_SPEC.clear()
        _CAP_FAIL.clear()
        _CAP_RESTARTS = 0


def _guard_register(name, index, profile=None, pid=None, kind=None, path=""):
    with _CAP_LOCK:
        _CAP_SPEC[name] = {
            "index": int(index),
            "profile": profile,
            "pid": int(pid or 0),
            "type": kind or "camera",
            "path": path or _stream_path(int(index)),
        }
        _CAP_FAIL.pop(name, None)
        _CAP_FREEZE.pop(name, None)


def _stream_path(index):
    """通道对应的 MediaMTX 路径；复用通道跟随源通道。"""
    return capture_paths(index)[0]


def capture_health():
    """采集各路状态，供界面显示。"""
    with _CAP_LOCK:
        spec = {k: dict(v) for k, v in _CAP_SPEC.items()}
        fail = {k: dict(v) for k, v in _CAP_FAIL.items()}
        stopping = _CAP_STOPPING
        restarts = _CAP_RESTARTS
    with PROCS_LOCK:
        procs = dict(PROCS)

    channels = []
    for name in sorted(spec, key=lambda n: spec[n]["index"]):
        channels.append({
            "name": name,
            "index": spec[name]["index"],
            "running": _channel_alive(spec[name], procs.get(name)),
            "restarts": int((fail.get(name) or {}).get("count") or 0),
            "stopped": bool((fail.get(name) or {}).get("exhausted")),
        })
    return {
        "stopping": stopping,
        "total": len(channels),
        "running": sum(1 for c in channels if c["running"]),
        "restarts": restarts,
        "channels": channels,
        "down": [c for c in channels if not c["running"]],
    }


def _channel_alive(spec, proc):
    """判断一路采集是否还活着。

    有 Popen 句柄时直接看进程状态；GUI 接管别人启动的采集时没有句柄，
    只能按记录的 PID 查，否则守护会把活着的通道当成已退出。
    """
    if proc is not None:
        return proc.poll() is None
    pid = int((spec or {}).get("pid") or 0)
    return bool(pid and pid_exe(pid))


def _sync_capture_pid(name, pid):
    """把重启后的 PID 写回 runtime，其他进程接管时才能继续守护。"""
    data = read_runtime("capture.json") or {}
    changed = False
    for channel in data.get("channels") or []:
        if _channel_name(int(channel.get("index") or 1) - 1) == name:
            channel["pid"] = int(pid)
            changed = True
    if changed:
        write_runtime("capture.json", data)


def _restart_capture(name, spec):
    """按原通道配置重启一路采集，复用启动时的降级逻辑。"""
    index = int(spec["index"])
    channels = source_channels()
    if not (0 <= index < len(channels)):
        return False
    # 画面冻结时旧进程还活着：必须先结束，否则 spawn 会直接复用旧进程；
    # 接管场景没有 Popen 句柄，按记录的 PID 杀。
    _terminate(name)
    pid = int((spec or {}).get("pid") or 0)
    if pid:
        kill_pid(pid)
    # 刚退出的进程可能还占着摄像头，等句柄释放再打开
    time.sleep(1.5)
    proc, profile, _cam, _mic = _start_channel(
        name, index, channels[index], onvif_config())
    with _CAP_LOCK:
        if name in _CAP_SPEC:
            _CAP_SPEC[name]["profile"] = profile
            _CAP_SPEC[name]["pid"] = proc.pid
    _sync_capture_pid(name, proc.pid)
    return True


def supervise_capture():
    """检查采集进程，异常退出或画面冻结时按通道限次重启。"""
    global _CAP_RESTARTS
    with _CAP_LOCK:
        if _CAP_STOPPING:
            return None
        spec = {k: dict(v) for k, v in _CAP_SPEC.items()}
    if not spec:
        return None

    now = time.time()
    with PROCS_LOCK:
        procs = dict(PROCS)

    for name, item in spec.items():
        proc = procs.get(name)
        if _channel_alive(item, proc):
            # 稳定运行一段时间后清零计数，间歇性崩溃不该累计到放弃
            with _CAP_LOCK:
                info = _CAP_FAIL.get(name)
                if info and now - info["at"] > 60:
                    _CAP_FAIL.pop(name, None)
            continue
        code = proc.returncode if proc is not None else -1
        if not _restart_guarded(name, item, now, f"异常退出 code={code}"):
            continue
    _check_frozen(spec)
    return capture_health()


def _restart_guarded(name, item, now, reason):
    """带次数限制的重启；返回是否真的执行了重启。"""
    global _CAP_RESTARTS
    with _CAP_LOCK:
        info = _CAP_FAIL.setdefault(
            name, {"count": 0, "at": 0.0, "exhausted": False})
        if info["exhausted"]:
            # 放弃后冷却一段时间再给一次机会，避免一次瞬时占用导致永久放弃
            if now - info.get("exhausted_at", 0.0) < 120:
                return False
            info.update(count=0, exhausted=False, exhausted_at=0.0)
            log(f"[capture] {name} 冷却结束，恢复自动重启")
        if now - info["at"] < CAPTURE_RESTART_GAP:
            return False
        info["at"] = now
        info["count"] += 1
        count = info["count"]
        if count > MAX_CAPTURE_RESTART:
            info["exhausted"] = True
            info["exhausted_at"] = now
            log(f"[capture] {name} 连续 {MAX_CAPTURE_RESTART} 次恢复失败，"
                "停止自动重启")
            return False

    log(f"[capture] {name} {reason}，第 {count} 次重启")
    try:
        ok = _restart_capture(name, item)
    except Exception as exc:  # noqa: BLE001
        log(f"[capture] {name} 重启失败：{exc}")
        ok = False
    if ok:
        with _CAP_LOCK:
            _CAP_RESTARTS += 1
            _CAP_FREEZE.pop(name, None)
        log(f"[capture] {name} 已恢复")
    else:
        log(f"[capture] {name} 重启未成功")
    return True


def _frame_signature(path):
    """从 RTSP 抓一帧缩略图取指纹；取不到返回 None。"""
    url = f"rtsp://127.0.0.1:8554/{path}"
    cmd = [ffmpeg_exe(), "-hide_banner", "-v", "error", "-nostdin",
           "-rtsp_transport", "tcp", "-i", url,
           "-frames:v", "1", "-vf", "scale=96:54",
           "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=8,
                             creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout:
        return None
    return hashlib.md5(out.stdout).hexdigest()


def _check_frozen(spec):
    """摄像头进程活着但长时间输出同一帧时重启该路。

    图片/视频通道本来就是静态画面，不参与检测。
    """
    now = time.time()
    for name, item in spec.items():
        if item.get("type") != "camera":
            continue
        with _CAP_LOCK:
            state = _CAP_FREEZE.setdefault(
                name, {"at": 0.0, "sig": None, "same": 0})
            if now - state["at"] < FREEZE_CHECK_INTERVAL:
                continue
            state["at"] = now
        sig = _frame_signature(item.get("path") or _stream_path(item["index"]))
        with _CAP_LOCK:
            if not sig:
                state["same"] += 1
            elif sig == state["sig"]:
                state["same"] += 1
            else:
                state["sig"] = sig
                state["same"] = 0
            strikes = state["same"]
        if strikes >= FREEZE_STRIKES:
            log(f"[capture] {name} 画面 {int(FREEZE_CHECK_INTERVAL * strikes)} "
                "秒没有变化，判定采集卡住")
            with _CAP_LOCK:
                state["sig"] = None
                state["same"] = 0
            _restart_guarded(name, item, now, "画面冻结")


def _capture_sup_loop():
    while not _SUP_STOP.wait(5.0):
        try:
            supervise_capture()
        except Exception as exc:  # noqa: BLE001
            log("[capture] 守护线程异常", exc)


def start_capture_supervisor():
    global _SUP_THREAD
    if _SUP_THREAD and _SUP_THREAD.is_alive():
        return
    _SUP_STOP.clear()
    _SUP_THREAD = threading.Thread(
        target=_capture_sup_loop, daemon=True, name="capture-supervisor")
    _SUP_THREAD.start()


def stop_capture_supervisor():
    _SUP_STOP.set()


def adopt_capture():
    """接管上次残留的采集，重新登记守护与状态。

    capture.json 里带安装目录：不同版本的残留进程不能接管，否则新版
    会以为采集正常、一直跑旧代码。旧格式（没有 install）也按重新启动处理。
    """
    if not tcp_open(8554):
        return False
    with _CAP_LOCK:
        if _CAP_SPEC:
            return False
    data = read_runtime("capture.json") or {}
    channels = data.get("channels") or []
    if not channels:
        return False
    install = str(data.get("install") or "")
    if os.path.normcase(os.path.abspath(install or ".")) != os.path.normcase(
            os.path.abspath(ROOT)):
        log("[capture] 采集状态不属于当前安装目录，重新启动采集")
        return False
    if not all(channel.get("pid") for channel in channels):
        log("[capture] 采集状态缺少 PID，重新启动采集")
        kill_ffmpeg_capture()
        reset_capture_guard()
        mark_capture_stopping(False)
        try:
            start_capture()
        except Exception as exc:  # noqa: BLE001
            log(f"[capture] 接管失败：{exc}")
            return False
        return True
    log("[capture] 接管已运行的采集，重新登记守护")
    for channel in channels:
        index = int(channel.get("index") or 1) - 1
        _guard_register(_channel_name(index), index, None,
                        channel.get("pid"), channel.get("type"),
                        _stream_path(index))
    mark_capture_stopping(False)
    return True


# --------------------------------------------------------------------------
# 启动 / 停止
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# 采集设备（兼容 USB / 内置 / 虚拟 / 无线摄像头与各种麦克风）
# --------------------------------------------------------------------------

# 配置留空或写 auto 时自动选择本机设备
AUTO_DEVICES = {"", "auto", "default"}
DISABLE_VALUES = {"none", "off", "disabled", "false", "0"}
# 虚拟摄像头排后：优先真实 USB / 内置设备，只有它们不存在时才退回虚拟设备
VIRTUAL_KEYWORDS = (
    "virtual", "vcam", "obs", "manycam", "xsplit", "e2esoft", "droidcam",
    "iriun", "youcam", "snap camera", "screen capture", "虚拟",
)

_DSHOW_CACHE = {"at": 0.0, "video": [], "audio": [], "error": ""}


def ffmpeg_exe():
    """优先用随包的 bin/ffmpeg/ffmpeg.exe，没有则回退到系统 PATH。"""
    return paths.ffmpeg_exe()


def _decode_console(raw):
    """ffmpeg 的控制台输出在不同语言/版本下可能是 UTF-8 或 GBK。"""
    raw = raw or b""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _parse_dshow_devices(text):
    """从 `ffmpeg -list_devices` 输出里拆出视频和音频设备名。

    兼容两种格式：
      FFmpeg 4/5：按 "DirectShow video devices" 分节 + 引号设备名；
      FFmpeg 6+：每行 "设备名" (video|audio|none)，不再有分节标题。
    """
    video, audio, unknown = [], [], []
    section = None
    for line in text.splitlines():
        low = line.lower()
        if "directshow video devices" in low:
            section = video
            continue
        if "directshow audio devices" in low:
            section = audio
            continue
        if "alternative name" in low:
            continue

        tagged = re.search(
            r'\]\s+"([^"]+)"\s*\((video|audio|none)\)', line, re.I)
        if tagged:
            name = tagged.group(1).strip()
            kind = tagged.group(2).lower()
            target = {"video": video, "audio": audio}.get(kind, unknown)
            if name and name not in target:
                target.append(name)
            continue

        if section is None:
            continue
        found = re.search(r'\]\s+"([^"]+)"', line)
        if not found:
            found = re.search(r"\]\s{2,}(\S.*?)\s*$", line)
        name = (found.group(1) if found else "").strip()
        if not name or name.lower().startswith(
                ("alternative", "directshow", "could not", "error")):
            continue
        if name not in section:
            section.append(name)

    # 没有输入/输出引脚的设备标成 (none)，通常是虚拟摄像头，仍可作为视频源
    for name in unknown:
        if name not in video:
            video.append(name)
    return video, audio


def list_dshow_devices(refresh=False, timeout=20):
    """枚举 DirectShow 视频/音频设备。

    返回 (video, audio, error)。结果缓存 30 秒，避免频繁拉起 ffmpeg。
    """
    now = time.time()
    if (not refresh and _DSHOW_CACHE["at"]
            and now - _DSHOW_CACHE["at"] < 30):
        return (_DSHOW_CACHE["video"], _DSHOW_CACHE["audio"],
                _DSHOW_CACHE["error"])

    video, audio, error = [], [], ""
    try:
        proc = subprocess.run(
            [ffmpeg_exe(), "-hide_banner", "-list_devices", "true",
             "-f", "dshow", "-i", "dummy"],
            capture_output=True, timeout=timeout,
            creationflags=CREATE_NO_WINDOW)
        video, audio = _parse_dshow_devices(
            _decode_console(proc.stderr))
        if not video and not audio:
            error = "ffmpeg 未返回任何 DirectShow 设备"
    except FileNotFoundError:
        error = "找不到 ffmpeg，请放到 bin/ffmpeg 或加入 PATH"
    except (OSError, subprocess.SubprocessError) as exc:
        error = f"枚举摄像头失败：{exc}"

    _DSHOW_CACHE.update(at=now, video=video, audio=audio, error=error)
    if error:
        log("[dshow]", error)
    return video, audio, error


def _norm_name(value):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", str(value or "").lower())


def _is_virtual(name):
    low = str(name or "").lower()
    return any(key in low for key in VIRTUAL_KEYWORDS)


def _preferred_names(name, devices):
    """按名字找设备：先精确匹配，再忽略大小写/空格的模糊匹配。"""
    want = str(name or "").strip()
    if not want or want.lower() in AUTO_DEVICES:
        return []
    exact = [d for d in devices if d.lower() == want.lower()]
    if exact:
        return exact
    norm = _norm_name(want)
    if not norm:
        return []
    return [d for d in devices if norm in _norm_name(d)]


def pick_video_device(preferred, devices):
    """按配置选择摄像头：精确名 > 模糊名 > 真实设备 > 虚拟设备。"""
    if not devices:
        return None
    matched = _preferred_names(preferred, devices)
    if matched:
        return matched[0]

    real = [d for d in devices if not _is_virtual(d)]
    pool = real or devices
    # 配置里的旧默认值（1080P USB Camera）在别的机器上不存在时，按常见优先级兜底
    for key in ("usb", "integrated", "内置", "camera", "摄像"):
        for name in pool:
            if key in name.lower():
                return name
    return pool[0]


def pick_audio_device(preferred, devices, video=None):
    """选择麦克风：显式 none 关闭；否则精确/模糊匹配，最后同系列或第一个。"""
    want = str(preferred or "").strip()
    if want.lower() in DISABLE_VALUES:
        return None
    if not devices:
        return None

    matched = _preferred_names(want, devices)
    if matched:
        return matched[0]

    # 摄像头自带麦克风名字通常与视频设备同系列
    if video:
        tokens = [t for t in re.findall(r"[0-9a-z]+", video.lower())
                  if len(t) > 2]
        for name in devices:
            low = name.lower()
            if any(t in low for t in tokens):
                return name

    real = [d for d in devices if not _is_virtual(d)]
    return (real or devices)[0]


def capture_devices(refresh=False):
    """解析实际使用的 (摄像头, 麦克风)。

    配置里的设备名不存在时自动退回本机可用设备；麦克风不可用返回 None。
    """
    cfg = onvif_config()
    video, audio, error = list_dshow_devices(refresh=refresh)
    if not video and not audio:
        if error:
            log("[dshow]", error)
        return None, None
    cam = pick_video_device(cfg.get("camera"), video)
    mic = pick_audio_device(cfg.get("microphone"), audio, cam)
    return cam, mic


def camera_name():
    """当前实际使用的摄像头（配置留空或 auto 时自动发现）。"""
    cfg = load_json("onvif.json", {}) or {}
    channels = source_channels()
    cam_index = next(
        (i for i, ch in enumerate(channels) if ch["type"] == "camera"), None)
    if cam_index is None:
        kinds = {ch["type"] for ch in channels}
        if kinds == {"image"}:
            return "模拟图片"
        if kinds == {"video"}:
            return "模拟视频"
        return f"模拟画面 {len(channels)} 路"
    cam, _ = capture_devices()
    return cam or cfg.get("camera") or "未发现摄像头"


SOURCE_TYPES = ("camera", "image", "video")
MAX_CHANNELS = 8


def default_source_image():
    """没有指定文件时的默认画面（随包内置）。"""
    return os.path.join(paths.ASSETS_DIR, "media", "virtual-camera.jpg")


def _norm_channel(item, index):
    """单通道来源，缺字段按默认值补齐。"""
    item = item or {}
    kind = str(item.get("type") or "camera").lower()
    if kind not in SOURCE_TYPES:
        kind = "camera"
    # DirectShow 摄像头独占，同一时刻只能一路用真设备
    if index > 0 and kind == "camera":
        kind = "image"
    path = str(item.get("path") or "").strip()
    if kind != "camera":
        # 空路径或文件已不存在（例如指向旧版本 release 目录）时回退内置画面，
        # 否则采集 ffmpeg 会直接退出，平台侧看到的就是这一路没流。
        if not path or not os.path.isfile(path):
            if path:
                log(f"[capture] 模拟源文件不存在，改用内置画面：{path}")
            path = default_source_image()
    out = {
        "type": kind,
        "path": path,
        "loop": bool(item.get("loop", True)),
        "audio": bool(item.get("audio", False)),
    }
    for key in ("width", "height", "fps", "bitrate"):
        try:
            value = int(item.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            out[key] = value
    codec = str(item.get("codec") or "").lower()
    if codec in ("h264", "h265"):
        out["codec"] = codec
    enc = str(item.get("encoder") or "").lower()
    if enc in ("auto", "cpu", "nvenc", "qsv", "amf", "mf"):
        out["encoder"] = enc
    # 画面复用：只共享采集流，通道号 / 名称 / 厂商 / 位置等目录信息仍独立。
    # 只允许指向排在前面的通道，天然避免互相引用和成环。
    try:
        reuse = int(item.get("reuse"))
    except (TypeError, ValueError):
        reuse = -1
    if 0 <= reuse < index:
        out["reuse"] = reuse
    return out


def source_channels():
    """每通道来源；旧配置（channels 为数字）自动展开成列表。"""
    src = onvif_config().get("source") or {}
    raw = src.get("channels")
    if isinstance(raw, list):
        items = [_norm_channel(item, i)
                 for i, item in enumerate(raw[:MAX_CHANNELS])]
        return items or [_norm_channel({}, 0)]
    try:
        count = max(1, min(MAX_CHANNELS, int(raw or 1)))
    except (TypeError, ValueError):
        count = 1
    base = {
        "type": src.get("type") or "camera",
        "path": src.get("path") or "",
        "loop": src.get("loop", True),
        "audio": src.get("audio", False),
    }
    channels = []
    for index in range(count):
        item = dict(base)
        if index and _norm_channel(item, 0)["type"] == "camera":
            item = {"type": "image", "path": "", "loop": True, "audio": False}
        channels.append(_norm_channel(item, index))
    return channels


def capture_source():
    """第一路来源，保留单路调用方式。"""
    return source_channels()[0]


def stream_index(index, channels=None):
    """跟随画面复用链，返回真正采集的那一路索引。"""
    channels = source_channels() if channels is None else channels
    seen = set()
    while 0 <= index < len(channels) and index not in seen:
        seen.add(index)
        reuse = channels[index].get("reuse")
        if reuse is None or not 0 <= reuse < len(channels):
            break
        index = reuse
    return index


def capture_paths(index=0):
    """每路一个 MediaMTX path；第一路沿用 live，保持既有配置兼容。

    复用通道不单独推流，路径跟随被复用的通道。
    """
    index = stream_index(index)
    if index <= 0:
        return "live", "live_sub"
    return f"live_{index + 1}", f"live_sub_{index + 1}"


def _fit_filter(width, height):
    """等比缩放后补黑边，和真实摄像头不变形一致。"""
    return (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1")


def image_cache_key(path, width, height):
    """源图 + 目标尺寸 + 修改时间决定缓存文件，源图不变就一直复用。"""
    try:
        st = os.stat(path)
        stamp = f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        stamp = "0:0"
    raw = "|".join(str(x) for x in (
        IMAGE_CACHE_VERSION, os.path.abspath(path), stamp, width, height))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def prescaled_image(src, width, height):
    """把静态图源一次性缩放到目标尺寸并缓存成 JPEG。

    采集 ffmpeg 用 -loop 1 读图时每一帧都要重新解码原图再走软件缩放，
    图越大越费 CPU；换成同尺寸 JPEG 后基本只剩读取和解码的开销。
    失败时返回 None，调用方回退原图，不能因为加速让采集起不来。
    """
    if src.get("type") != "image":
        return None
    path = src.get("path") or ""
    if not path or not os.path.isfile(path):
        return None
    width, height = int(width), int(height)
    target = os.path.join(IMAGE_CACHE_DIR,
                          image_cache_key(path, width, height) + ".jpg")
    if os.path.isfile(target) and os.path.getsize(target) > 0:
        return target
    tmp = f"{target}.{os.getpid()}.tmp.jpg"
    try:
        os.makedirs(IMAGE_CACHE_DIR, exist_ok=True)
        cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
               "-i", path, "-frames:v", "1",
               "-vf", _fit_filter(width, height),
               "-q:v", "3", "-pix_fmt", "yuvj420p", "-f", "mjpeg", tmp]
        subprocess.run(cmd, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60,
                       creationflags=CREATE_NO_WINDOW)
        if os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, target)
            _prune_image_cache()
            return target
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return None


def _prune_image_cache(keep=64):
    """换图或换分辨率会留下旧缓存，只保留最近用到的若干份。"""
    try:
        items = []
        for name in os.listdir(IMAGE_CACHE_DIR):
            if not name.endswith(".jpg"):
                continue
            path = os.path.join(IMAGE_CACHE_DIR, name)
            items.append((os.path.getmtime(path), path))
    except OSError:
        return
    for _, path in sorted(items, reverse=True)[keep:]:
        try:
            os.remove(path)
        except OSError:
            pass


def _virtual_input_args(src, cfg, prescaled=None):
    fps = int(cfg.get("fps", 30))
    path = src["path"]
    if not os.path.isfile(path):
        raise RuntimeError(f"模拟源文件不存在：{path}")
    if src["type"] == "image":
        return ["-re", "-loop", "1", "-framerate", str(fps),
                "-i", prescaled or path]
    args = []
    if src["loop"]:
        args += ["-stream_loop", "-1"]
    args += ["-fflags", "+genpts", "-re", "-i", path]
    return args


def onvif_config():
    return load_json("onvif.json", {}) or {}


def sub_stream_enabled(cfg=None):
    """是否同时推送子码流；旧配置缺字段时按关闭处理。"""
    cfg = cfg if cfg is not None else onvif_config()
    return bool((cfg.get("sub_stream") or {}).get("enabled", False))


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


# --------------------------------------------------------------------------
# 视频编码器：优先硬件编码，失败自动回退 CPU
# --------------------------------------------------------------------------

HW_ENCODERS = {
    "nvenc": {"h264": "h264_nvenc", "h265": "hevc_nvenc"},
    "qsv": {"h264": "h264_qsv", "h265": "hevc_qsv"},
    "amf": {"h264": "h264_amf", "h265": "hevc_amf"},
    "mf": {"h264": "h264_mf", "h265": "hevc_mf"},
}
HW_ORDER = ("nvenc", "qsv", "amf", "mf")
ENCODER_CHOICES = [
    ("自动", "auto"), ("CPU", "cpu"), ("NVIDIA", "nvenc"),
    ("Intel", "qsv"), ("AMD", "amf"), ("系统", "mf"),
]

_ENCODER_PROBE = {}
_ENCODER_LOCK = threading.Lock()


def cpu_encoder(codec="h264"):
    return "libx265" if str(codec).lower() == "h265" else "libx264"


def _encoder_cache_path():
    return os.path.join(RUNTIME_DIR, "encoder.json")


def _read_encoder_cache():
    try:
        with open(_encoder_cache_path(), "r", encoding="utf-8-sig") as f:
            data = json.load(f) or {}
        return {str(k): bool(v)
                for k, v in (data.get("available") or {}).items()}
    except (OSError, ValueError):
        return {}


def _write_encoder_cache(values):
    try:
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        with open(_encoder_cache_path(), "w", encoding="utf-8") as f:
            json.dump({"available": values,
                       "updated": time.strftime("%Y-%m-%dT%H:%M:%S")},
                      f, indent=2)
    except OSError:
        pass


def probe_encoder(name, timeout=12):
    """编码 0.2 秒黑帧，确认驱动和编码器真的能用。"""
    if name in ("libx264", "libx265"):
        return True
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
           "-f", "lavfi", "-i", "color=black:s=256x144:r=10:d=0.2",
           "-c:v", name, "-f", "null", "-"]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout,
                                creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def encoder_available(name, refresh=False):
    if name in ("libx264", "libx265"):
        return True
    with _ENCODER_LOCK:
        if not refresh and name in _ENCODER_PROBE:
            return _ENCODER_PROBE[name]
        cache = _read_encoder_cache()
        if not refresh and name in cache:
            ok = cache[name]
        else:
            ok = probe_encoder(name)
            cache[name] = ok
            _write_encoder_cache(cache)
        _ENCODER_PROBE[name] = ok
        return ok


def resolve_encoder(codec="h264", want=None):
    """按配置和本机硬件选编码器，不可用时回退 CPU。"""
    codec = "h265" if str(codec).lower() == "h265" else "h264"
    if want is None:
        want = onvif_config().get("encoder")
    want = str(want or "auto").strip().lower()
    if want == "cpu":
        return cpu_encoder(codec)
    order = [want] if want in HW_ENCODERS else list(HW_ORDER)
    for key in order:
        name = HW_ENCODERS[key].get(codec)
        if name and encoder_available(name):
            return name
    return cpu_encoder(codec)


def encoder_status():
    """当前生效的编码器，供界面显示。"""
    cfg = onvif_config()
    codec = str(cfg.get("codec") or "h264").lower()
    return resolve_encoder(codec)


def _video_args(fps, bitrate, codec="h264", encoder=None):
    gop = max(1, int(fps) * 2)
    enc = encoder or resolve_encoder(codec)
    args = ["-pix_fmt", "yuv420p"]
    if enc == "libx265":
        args += [
            "-c:v", "libx265", "-preset", "ultrafast", "-tune", "zerolatency",
            "-x265-params",
            f"bframes=0:keyint={gop}:min-keyint={gop}:scenecut=0:repeat-headers=1",
        ]
    elif enc == "libx264":
        args += [
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-profile:v", "main",
            "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
        ]
    elif enc.endswith("_nvenc"):
        args += [
            "-c:v", enc, "-preset", "p1", "-tune", "ll", "-rc", "cbr",
            "-g", str(gop), "-forced-idr", "1",
        ]
    elif enc.endswith("_qsv"):
        args += ["-c:v", enc, "-preset", "veryfast", "-g", str(gop)]
    elif enc.endswith("_amf"):
        args += [
            "-c:v", enc, "-usage", "ultralowlatency", "-quality", "speed",
            "-rc", "cbr", "-g", str(gop),
        ]
    else:
        args += ["-c:v", enc, "-g", str(gop)]
    args += [
        "-b:v", f"{bitrate}k", "-maxrate", f"{int(bitrate * 1.2)}k",
        "-bufsize", f"{int(bitrate * 1.5)}k",
    ]
    return args


def capture_profiles(cfg, has_audio):
    """采集参数候选，从最贴配置到最保守，启动失败时逐级降级。

    USB / 内置 / 虚拟 / 无线摄像头支持的格式和分辨率差别很大：
    有的不支持 MJPG，有的不支持配置的 1080p30，有的麦克风被其他程序占用。
    """
    w = int(cfg.get("width", 1920))
    h = int(cfg.get("height", 1080))
    fps = int(cfg.get("fps", 30))
    profiles = [
        # 首选：配置的分辨率 + MJPG（USB 摄像头高帧率常用）
        {"size": (w, h), "fps": fps, "mjpeg": True, "audio": has_audio},
        # 格式交给 dshow 自动协商
        {"size": (w, h), "fps": fps, "mjpeg": False, "audio": has_audio},
        # 分辨率/帧率也交给设备默认值
        {"mjpeg": False, "audio": has_audio},
        # 最后放弃音频（麦克风缺失或被独占）
        {"mjpeg": False, "audio": False},
    ]
    seen, out = set(), []
    for item in profiles:
        key = (item.get("size"), item.get("fps"),
               item.get("mjpeg"), item.get("audio"))
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def ffmpeg_cmd(profile=None, index=0, device=None):
    cfg = onvif_config()
    channels = source_channels()
    src = channels[min(index, len(channels) - 1)]
    # 每通道可覆盖分辨率/帧率/码率/编码，未填的跟随全局
    merged = dict(cfg)
    for key in ("width", "height", "fps", "bitrate", "codec", "encoder"):
        if src.get(key):
            merged[key] = src[key]
    cfg = merged

    virtual = src["type"] != "camera"
    if virtual:
        cam, mic = "", ""
    else:
        cam, mic = device or capture_devices()
        if not cam:
            raise RuntimeError(
                "未找到可用的摄像头。请确认设备已连接、未被其他程序独占，"
                "并在配置页把“摄像头”留空或填 auto，或填写设备名。")

    fps = int(cfg.get("fps", 30))
    bitrate = int(cfg.get("bitrate", 3000))
    codec = str(cfg.get("codec", "h264")).lower()
    if codec not in ("h264", "h265"):
        codec = "h264"

    sub = cfg.get("sub_stream") or {}
    # 默认只推主码流：模拟多路时每路主+子就是双份编码，
    # 子码流和平台确认要用时再在配置页打开。
    sub_on = sub_stream_enabled(cfg)
    sw = int(sub.get("width", 640))
    sh = int(sub.get("height", 360))
    sfps = int(sub.get("fps", 15))
    sbitrate = int(sub.get("bitrate", 800))
    encoder = resolve_encoder(codec, cfg.get("encoder"))

    if profile is None:
        profile = capture_profiles(cfg, bool(mic))[0]
    size = profile.get("size")
    # 降级候选里不带 fps 时表示交给设备默认值，不要强行加 -framerate
    grab_fps = profile["fps"] if "fps" in profile else None
    audio_cfg = cfg.get("audio") or {}
    audio_on = bool(audio_cfg.get("enabled", True))
    if virtual:
        use_audio = audio_on and src["type"] == "video" and src["audio"]
    else:
        use_audio = (audio_on and bool(mic)
                     and bool(profile.get("audio", True)))

    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "warning"]
    main_w = int(cfg.get("width", 1920))
    main_h = int(cfg.get("height", 1080))
    # 静态图源优先用预缩放缓存，省掉每帧解码大图和软件缩放
    prescaled = prescaled_image(src, main_w, main_h) if virtual else None
    if virtual:
        cmd += _virtual_input_args(src, cfg, prescaled)
    else:
        cmd += ["-f", "dshow", "-thread_queue_size", "512",
                "-rtbufsize", "256M"]
        if profile.get("mjpeg", True):
            cmd += ["-vcodec", "mjpeg"]
        if size:
            cmd += ["-video_size", f"{size[0]}x{size[1]}"]
        if grab_fps:
            cmd += ["-framerate", str(grab_fps)]
        cmd += ["-i", f"video={cam}"]
        if use_audio:
            cmd += ["-f", "dshow", "-thread_queue_size", "256",
                    "-rtbufsize", "64M", "-i", f"audio={mic}"]

    sample_rate = int(audio_cfg.get("sample_rate") or 44100)
    a_bitrate = int(audio_cfg.get("bitrate") or 64)
    audio_args = ["-c:a", "aac", "-b:a", f"{a_bitrate}k",
                  "-ar", str(sample_rate), "-ac", "2"]
    audio_map = "0:a:0?" if virtual else "1:a:0"
    maps = ["-map", "0:v:0"] + (["-map", audio_map] if use_audio else ["-an"])
    main_path, sub_path = capture_paths(index)

    # 主码流
    cmd += maps
    if virtual:
        if prescaled:
            # 缓存图是 JPEG（full range），不做 range 转换画面会整体偏亮
            cmd += ["-vf", "scale=in_range=pc:out_range=tv"]
        else:
            cmd += ["-vf", _fit_filter(main_w, main_h)]
        cmd += ["-r", str(fps)]
    cmd += _video_args(fps, bitrate, codec, encoder)
    if use_audio:
        cmd += audio_args
    cmd += ["-f", "rtsp", "-rtsp_transport", "tcp",
            rtsp_publish_url(main_path)]

    # 子码流：同一采集源缩放后单独编码，平台可验证主辅切换
    if sub_on:
        cmd += maps
        if virtual:
            if prescaled:
                cmd += ["-vf",
                        f"scale={sw}:{sh}:in_range=pc:out_range=tv"]
            else:
                cmd += ["-vf", _fit_filter(sw, sh)]
        else:
            cmd += ["-vf", f"scale={sw}:{sh}"]
        cmd += ["-r", str(sfps)]
        cmd += _video_args(sfps, sbitrate, codec, encoder)
        if use_audio:
            cmd += audio_args
        cmd += ["-f", "rtsp", "-rtsp_transport", "tcp",
                rtsp_publish_url(sub_path)]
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


# --------------------------------------------------------------------------
# 本地录像（模拟 NVR）
# --------------------------------------------------------------------------

RECORD_DIR = os.path.join(RUNTIME_DIR, "records")

_RECORD_FILES_CACHE = {"at": 0.0, "data": []}
_RECORDER_PIDS_CACHE = {"at": 0.0, "pids": []}


def record_config():
    return load_json("recording.json", {}) or {}


def record_dir():
    """录像目录：可在 recording.json 的 dir 里指定绝对路径。"""
    path = str(record_config().get("dir") or "").strip()
    if not path:
        return RECORD_DIR
    if not os.path.isabs(path):
        path = os.path.join(ROOT, path)
    return os.path.normpath(path)


def disk_free_gb(path=None):
    target = path or record_dir()
    while target and not os.path.exists(target):
        parent = os.path.dirname(target)
        if parent == target:
            break
        target = parent
    try:
        return shutil.disk_usage(target).free / 1024 ** 3
    except OSError:
        return 0.0


def _scan_records():
    """扫描录像分片，返回 [(start, end, path, size)]，按开始时间排序。"""
    target = record_dir()
    try:
        names = os.listdir(target)
    except OSError:
        return []
    now = time.time()
    items = []
    for name in names:
        if not name.lower().endswith((".ts", ".ps")):
            continue
        path = os.path.join(target, name)
        try:
            start = time.mktime(time.strptime(name[:-3], "%Y%m%d-%H%M%S"))
            stat = os.stat(path)
        except (OSError, ValueError):
            continue
        # 分片时长以最后写入时间为准；正在录制的文件随 mtime 增长
        end = min(stat.st_mtime, now)
        if end < start:
            end = start
        items.append((start, end, path, stat.st_size))
    items.sort(key=lambda item: item[0])
    # 用下一段的开始时间修正上一段结束时间，避免 ffmpeg 写 mtime 滞后
    fixed = []
    for idx, (start, end, path, size) in enumerate(items):
        if idx + 1 < len(items):
            nxt = items[idx + 1][0]
            if start < nxt < end:
                end = nxt
        fixed.append((start, end, path, size))
    return fixed


def record_files(force=False):
    now = time.time()
    if (not force and _RECORD_FILES_CACHE["at"]
            and now - _RECORD_FILES_CACHE["at"] < 2.0):
        return _RECORD_FILES_CACHE["data"]
    data = _scan_records()
    _RECORD_FILES_CACHE.update(at=now, data=data)
    return data


def _recorder_pids_now():
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
        "Where-Object { $_.CommandLine -match 'records' -and "
        "$_.CommandLine -match 'segment' } | "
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


def recorder_pids(force=False):
    now = time.time()
    if (not force and _RECORDER_PIDS_CACHE["at"]
            and now - _RECORDER_PIDS_CACHE["at"] < 4.0):
        return _RECORDER_PIDS_CACHE["pids"]
    pids = _recorder_pids_now()
    _RECORDER_PIDS_CACHE.update(at=now, pids=pids)
    return pids


def recording_active():
    proc = PROCS.get("recorder")
    if proc is not None and proc.poll() is None:
        return True
    return bool(recorder_pids())


def recorder_cmd():
    cfg = record_config()
    minutes = int(cfg.get("segment_minutes", 5) or 5)
    seconds = max(60, minutes * 60)
    stream = "live_sub" if str(cfg.get("stream", "main")) == "sub" else "live"
    target = record_dir()
    os.makedirs(target, exist_ok=True)
    pattern = os.path.join(target, "%Y%m%d-%H%M%S.ts")
    try:
        kbps = int(cfg.get("bitrate_kbps", 0) or 0)
    except (TypeError, ValueError):
        kbps = 0
    if kbps > 0:
        video = _video_args(30, kbps, "h264")
    else:
        video = ["-c:v", "copy"]
    return [
        ffmpeg_exe(), "-hide_banner", "-loglevel", "warning",
        "-rtsp_transport", "tcp", "-i", rtsp_publish_url(stream),
        "-map", "0:v:0", "-an",
    ] + video + [
        "-f", "segment", "-segment_time", str(seconds),
        "-segment_format", "mpegts", "-reset_timestamps", "1",
        "-strftime", "1", pattern,
    ]


def _record_limit_bytes():
    try:
        return float(record_config().get("max_gb", 0) or 0) * 1024 ** 3
    except (TypeError, ValueError):
        return 0.0


def _record_overwrite():
    value = str(record_config().get("overwrite", "true")).lower()
    return value not in ("false", "0", "no", "off")


def cleanup_records():
    """按保留天数、容量上限和磁盘剩余空间清理；满盘时覆盖或停止。"""
    cfg = record_config()
    files = record_files(force=True)
    now = time.time()

    try:
        days = int(cfg.get("retention_days", 0) or 0)
    except (TypeError, ValueError):
        days = 0
    if days > 0:
        kept = []
        for item in files:
            if now - item[1] > days * 86400:
                try:
                    os.remove(item[2])
                    continue
                except OSError:
                    pass
            kept.append(item)
        files = kept

    limit = _record_limit_bytes()
    if limit > 0:
        total = sum(item[3] for item in files)
        if total > limit:
            if not _record_overwrite():
                if recording_active():
                    stop_recording()
                    log("[recorder] 容量已满，按配置停止录像")
            else:
                # 正在写的最后一个分片不能删
                deletable = (files[:-1]
                             if recording_active() and files else files)
                for _start, _end, path, size in deletable:
                    if total <= limit:
                        break
                    try:
                        os.remove(path)
                        total -= size
                    except OSError:
                        continue

    try:
        min_free = float(cfg.get("min_free_gb", 2) or 0)
    except (TypeError, ValueError):
        min_free = 0
    if min_free > 0 and disk_free_gb() < min_free:
        if recording_active():
            stop_recording()
            log(f"[recorder] 磁盘剩余不足 {min_free:g} GB，停止录像")


def start_recording():
    if recording_active():
        return
    if not tcp_open(8554):
        raise RuntimeError("RTSP 未在运行，请先启动 RTSP 服务")
    cfg = record_config()
    try:
        min_free = float(cfg.get("min_free_gb", 2) or 0)
    except (TypeError, ValueError):
        min_free = 0
    target = record_dir()
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"录像目录不可用：{exc}") from exc
    if min_free > 0 and disk_free_gb(target) < min_free:
        raise RuntimeError(
            f"磁盘剩余空间不足 {min_free:g} GB"
            f"（当前 {disk_free_gb(target):.1f} GB）")
    cleanup_records()
    spawn("recorder", recorder_cmd())
    write_runtime("recording.json", {
        "active": True,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "segment_minutes": int(cfg.get("segment_minutes", 5) or 5),
        "stream": str(cfg.get("stream", "main")),
    })
    log("[recorder] started")


def stop_recording():
    _terminate("recorder")
    for pid in recorder_pids(force=True):
        kill_pid(pid)
    _RECORDER_PIDS_CACHE.update(at=0.0, pids=[])
    write_runtime("recording.json", {
        "active": False,
        "stopped": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    log("[recorder] stopped")


def ensure_recording():
    """全天录像模式下，RTSP 就绪时自动开始录像。"""
    cfg = record_config()
    if str(cfg.get("mode", "manual")) != "always":
        return False
    if recording_active():
        return False
    try:
        start_recording()
        return True
    except RuntimeError:
        return False


def _delayed_ensure_recording():
    time.sleep(6)
    ensure_recording()


def recording_status():
    cfg = record_config()
    files = record_files()
    total_bytes = sum(item[3] for item in files)
    total_seconds = sum(max(0.0, item[1] - item[0]) for item in files)
    state = read_runtime("recording.json") or {}
    try:
        max_gb = float(cfg.get("max_gb", 0) or 0)
    except (TypeError, ValueError):
        max_gb = 0.0
    try:
        retention_days = int(cfg.get("retention_days", 0) or 0)
    except (TypeError, ValueError):
        retention_days = 0
    try:
        min_free_gb = float(cfg.get("min_free_gb", 2) or 0)
    except (TypeError, ValueError):
        min_free_gb = 0.0
    try:
        rec_kbps = int(cfg.get("bitrate_kbps", 0) or 0)
    except (TypeError, ValueError):
        rec_kbps = 0
    onvif = load_json("onvif.json", {}) or {}
    if str(cfg.get("stream", "main")) == "sub":
        source_kbps = int((onvif.get("sub_stream") or {}).get("bitrate", 800))
    else:
        source_kbps = int(onvif.get("bitrate", 3000))
    effective = rec_kbps or source_kbps
    est_hours = (max_gb * 1024 * 1024 * 8 / effective / 3600
                 if max_gb > 0 and effective > 0 else 0.0)
    return {
        "active": recording_active(),
        "segments": len(files),
        "bytes": total_bytes,
        "seconds": int(total_seconds),
        "started": state.get("started", ""),
        "dir": record_dir(),
        "disk_free_gb": disk_free_gb(),
        "mode": str(cfg.get("mode", "manual")),
        "stream": str(cfg.get("stream", "main")),
        "max_gb": max_gb,
        "retention_days": retention_days,
        "overwrite": _record_overwrite(),
        "min_free_gb": min_free_gb,
        "bitrate_kbps": rec_kbps,
        "source_kbps": source_kbps,
        "est_hours": est_hours,
    }


def spawn(name, cmd, cwd=ROOT, env=None):
    with PROCS_LOCK:
        old = PROCS.get(name)
        if old and old.poll() is None:
            return old
        os.makedirs(LOG_DIR, exist_ok=True)
        logf = open(os.path.join(LOG_DIR, f"{name}.log"), "ab")
        PROCS[name] = subprocess.Popen(
            cmd, cwd=cwd, stdout=logf, stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW, env=env,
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
        owner = pids_on_port(8554)
        exe_dir = os.path.join(BIN_DIR, "mediamtx")
        exe = pid_exe(owner[0]) if owner else ""
        # 其他安装目录的 mediamtx 会一直占着 8554，退出后也没人清理
        if (exe and os.path.isdir(exe_dir)
                and os.path.basename(exe).lower() == "mediamtx.exe"
                and not _under_dir(exe, exe_dir)):
            log(f"[rtsp] 8554 被其他安装的 mediamtx 占用，接管并重启：{exe}")
            for pid in owner:
                kill_pid(pid)
            time.sleep(0.5)
        else:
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


def _capture_alive(proc, seconds):
    """启动后观察一小段时间：进程还活着才认为采集成功。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        time.sleep(0.2)
    return proc.poll() is None


def _live_geometry(timeout=3.0):
    """从 MediaMTX 取实际出流分辨率（降级到设备默认时配置值可能不准）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:9997/v3/paths/get/live",
                    timeout=0.5) as r:
                data = json.load(r)
            for track in data.get("tracks2") or []:
                props = track.get("codecProps") or {}
                if props.get("width") and props.get("height"):
                    return int(props["width"]), int(props["height"])
        except (OSError, ValueError):
            pass
        time.sleep(0.3)
    return None


def _channel_name(index):
    return "ffmpeg" if index == 0 else f"ffmpeg_{index + 1}"


def _channel_size(ch, profile, cfg):
    """该通道实际出流尺寸：优先取 MediaMTX 实测，其次降级参数，最后配置值。"""
    return (_live_geometry()
            or (profile or {}).get("size")
            or (int(ch.get("width") or cfg.get("width", 1920)),
                int(ch.get("height") or cfg.get("height", 1080))))


def _start_channel(name, index, ch, cfg):
    """启动一路采集；摄像头按降级候选重试，模拟源直接起。"""
    if ch["type"] != "camera":
        proc = spawn(name, ffmpeg_cmd(index=index))
        time.sleep(0.2)
        if not _capture_alive(proc, 1.5):
            _terminate(name)
            raise RuntimeError(
                f"模拟源无法播放（{os.path.basename(ch['path'])}），"
                "请检查文件是否可读")
        _guard_register(name, index, pid=proc.pid, kind=ch["type"],
                        path=_stream_path(index))
        return proc, None, "", ""

    cam, mic = capture_devices(refresh=True)
    if not cam:
        raise RuntimeError("未找到可用的摄像头")
    for profile in capture_profiles(cfg, bool(mic)):
        proc = spawn(name, ffmpeg_cmd(profile, index, (cam, mic)))
        if _capture_alive(proc, 2.5):
            _guard_register(name, index, profile, pid=proc.pid,
                            kind="camera", path=_stream_path(index))
            return proc, profile, cam, mic
        log(f"[ffmpeg] 通道 {index + 1} 启动失败，尝试降级 profile={profile}")
        _terminate(name)
    raise RuntimeError("摄像头被占用或参数不被支持，详见 logs/ffmpeg.log")


def start_capture():
    """按通道启动采集：每路可有独立来源与参数，复用通道不重复编码。"""
    cfg = onvif_config()
    channels = source_channels()
    started = []
    errors = []
    for index, ch in enumerate(channels):
        name = _channel_name(index)
        if ch.get("reuse") is not None:
            # 复用通道只跟随源通道，不单独起 ffmpeg；目录元数据仍各管各的
            src_index = stream_index(index, channels)
            src_item = next((s for s in started
                             if s["index"] == src_index + 1), None)
            if not src_item:
                errors.append(
                    f"通道 {index + 1}：复用的通道 {src_index + 1} 未启动")
                continue
            item = dict(src_item)
            item.update({
                "index": index + 1,
                "reuse": src_index + 1,
                "pid": 0,
            })
            started.append(item)
            log(f"[capture] 通道 {index + 1} 复用通道 {src_index + 1} 的画面，"
                "不单独编码")
            continue
        try:
            proc, profile, cam, mic = _start_channel(name, index, ch, cfg)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"通道 {index + 1}：{exc}")
            log(f"[ffmpeg] 通道 {index + 1} 启动失败：{exc}")
            continue
        size = _channel_size(ch, profile, cfg)
        started.append({
            "index": index + 1,
            "type": ch["type"],
            "path": ch["path"],
            "pid": proc.pid,
            "streaming": True,
            "camera": cam,
            "microphone": mic,
            "encoder": resolve_encoder(
                str(ch.get("codec") or cfg.get("codec") or "h264"),
                ch.get("encoder") or cfg.get("encoder")),
            "mjpeg": bool((profile or {}).get("mjpeg", True)),
            "audio": (bool((cfg.get("audio") or {}).get("enabled", True))
                      and (bool(ch["audio"]) and ch["type"] == "video"
                           if ch["type"] != "camera"
                           else bool(mic)
                           and bool((profile or {}).get("audio", True)))),
            "width": int(size[0]),
            "height": int(size[1]),
            "fps": int(ch.get("fps") or (profile or {}).get("fps")
                       or cfg.get("fps", 30)),
        })

    if not started:
        raise RuntimeError("采集启动失败：" + "；".join(errors))

    first = started[0]
    write_runtime("capture.json", {
        "install": ROOT,
        "source": first["type"],
        "path": first["path"],
        "count": len(started),
        "channels": started,
        "camera": first["camera"],
        "microphone": first["microphone"],
        "encoder": first["encoder"],
        "mjpeg": first["mjpeg"],
        "audio": first["audio"],
        "width": first["width"],
        "height": first["height"],
        "fps": first["fps"],
        "errors": errors,
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    mark_capture_stopping(False)
    for item in started:
        log(f"[ffmpeg] 通道 {item['index']} 已启动 "
            f"type={item['type']} {item['width']}x{item['height']}"
            f"@{item['fps']} encoder={item['encoder']}"
            + (f" camera={item['camera']!r}" if item["camera"] else ""))
    if errors:
        log("[ffmpeg] 部分通道未启动：" + "；".join(errors))
    return started


def _stop_proc(proc):
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass


def _service_owned(name):
    """这个服务是不是当前进程启动的（而不是上次残留）。"""
    with PROCS_LOCK:
        proc = PROCS.get(name)
    return bool(proc and proc.poll() is None)


def pid_exe(pid):
    """取进程可执行文件路径；取不到返回空字符串。"""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                     wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf,
                                               ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _same_install(pid):
    """端口上的进程是不是当前安装目录里的同一个程序。

    同版本复用：双击客户端时不要把自己刚拉起的服务杀掉重来，
    否则每次打开窗口都会丢一次 SIP 注册。不同目录（旧版本）仍要清理。
    """
    if not getattr(sys, "frozen", False):
        return False
    exe = os.path.normcase(os.path.abspath(sys.executable))
    other = os.path.normcase(pid_exe(pid))
    return bool(other) and other == exe


def start_service(name):
    if name == "rtsp":
        reset_capture_guard()
        mark_capture_stopping(False)
        # 旧版本残留的采集进程会抢同一路 stream，先清掉再判断是否在跑
        kill_foreign_capture()
        ensure_mediamtx()
        if not ffmpeg_capture_running():
            start_capture()
        # 全天录像模式：等 RTSP 出流后自动开始
        threading.Thread(target=_delayed_ensure_recording,
                         daemon=True).start()
    elif name == "onvif":
        if tcp_open(8000) and not _service_owned("onvif"):
            pids = pids_on_port(8000)
            if pids and all(_same_install(p) for p in pids):
                log("[onvif] 复用本版本已在运行的服务")
            else:
                log("[onvif] 8000 被其他进程占用，清理后重新启动")
                kill_port(8000)
                time.sleep(0.5)
        if not tcp_open(8000):
            spawn("onvif", service_cmd("onvif"))
    elif name == "gb28181":
        # 切换 NVR/IPC 形态后，旧进程可能还占着旧端口并继续注册，
        # 平台会同时看到旧设备和新设备；启动前先清掉本安装的所有 GB 进程。
        _gb_stop_all()
        # 真实设备的采集和 SIP 栈是一体的，点播必须有视频源
        if not (tcp_open(8554) and mediamtx_ready()):
            log("[gb28181] 采集服务未运行，先启动 RTSP")
            start_service("rtsp")
        cfg = load_json("gb28181.json", {}) or {}
        transport = gb_sip_transport(cfg)
        for slot in gb_device_slots(cfg):
            in_use = (udp_listening(slot["local_port"])
                      or tcp_open(slot["control_port"], timeout=0.2))
            if in_use and not _service_owned(slot["name"]):
                pids = (pids_on_port(slot["local_port"], "UDP")
                        + pids_on_port(slot["control_port"]))
                if pids and all(_same_install(p) for p in pids):
                    log(f"[gb28181] 复用已在运行的服务 {slot['name']}")
                else:
                    log(f"[gb28181] 端口 {slot['local_port']}/"
                        f"{slot['control_port']} 被其他进程占用，清理后重新启动")
                    kill_port(slot["local_port"], "UDP")
                    kill_port(slot["control_port"])
                    time.sleep(0.5)
            if not _slot_alive(slot, transport):
                write_runtime(slot["state"], {
                    "registered": False, "reason": "starting",
                    "mode": "ipc" if slot["index"] is not None else "nvr",
                    "channel_index": slot["index"],
                    "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                })
                spawn(slot["name"], service_cmd("gb28181"), env=_gb_env(slot))
    else:
        raise ValueError(name)


def gb_control(payload, timeout=3):
    """向 GB28181 进程的本地控制口发一条命令。

    IPC 形态有多台设备，报警/配置类命令广播给所有设备；
    每台设备只处理属于自己通道的请求。
    """
    slots = gb_device_slots()
    results = []
    for slot in slots:
        port = slot["control_port"]
        if not tcp_open(port, timeout=0.2):
            continue
        try:
            results.append(_gb_control_once(port, payload, timeout))
        except (OSError, ValueError) as exc:
            log(f"[gb28181] 控制口 {port} 请求失败：{exc}")
    if not results:
        raise OSError("GB28181 控制口未监听")
    if len(results) == 1:
        return results[0]
    # 多设备：保留每台明细，同时给出一个兼容单设备调用方的汇总
    merged = {"results": results, "ok": all(r.get("ok") for r in results)}
    for key in ("result", "error", "alarm", "state"):
        values = [r.get(key) for r in results if r.get(key) is not None]
        if values:
            merged[key] = values[0]
    return merged


def _gb_control_once(port, payload, timeout=3):
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        data = b""
        while b"\n" not in data:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.split(b"\n")[0].decode("utf-8"))


def _terminate(name):
    with PROCS_LOCK:
        proc = PROCS.pop(name, None)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            kill_pid(proc.pid)


def _gb_stop_all():
    """停掉所有 GB 进程，不依赖当前配置的形态。

    切换 NVR/IPC 或改了端口后，旧进程可能还占着「配置里已经没有」的端口，
    所以同时扫默认端口段和配置端口段，并清掉本进程登记过的所有 GB 句柄。
    """
    with PROCS_LOCK:
        names = [n for n in PROCS
                 if n == "gb28181" or n.startswith("gb28181-")]
    for n in names:
        _terminate(n)

    cfg = load_json("gb28181.json", {}) or {}
    dev = cfg.get("device") or {}
    base_local = int(dev.get("local_port", 15090))
    base_ctl = int(dev.get("control_port", 15091))
    local_ports = {15090 + i for i in range(MAX_CHANNELS)}
    ctl_ports = {15091 + i for i in range(MAX_CHANNELS)}
    for i in range(MAX_CHANNELS):
        local_ports.add(base_local + i)
        ctl_ports.add(base_ctl + i)
    for port in sorted(local_ports):
        for pid in pids_on_port(port, "UDP"):
            if _same_install(pid):
                kill_pid(pid)
    for port in sorted(ctl_ports):
        for pid in pids_on_port(port):
            if _same_install(pid):
                kill_pid(pid)

    for i in range(MAX_CHANNELS + 1):
        state = "gb_state.json" if i == 0 else f"gb_state_{i}.json"
        path = os.path.join(RUNTIME_DIR, state)
        if i > 0 and not os.path.exists(path):
            continue
        write_runtime(state, {
            "registered": False, "reason": "stopped",
            "mode": "nvr" if i == 0 else "ipc",
            "channel_index": None if i == 0 else i - 1,
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })


def stop_service(name):
    _terminate(name)
    if name == "rtsp":
        mark_capture_stopping(True)
        reset_capture_guard()
        stop_recording()
        kill_port(8554)
        kill_ffmpeg_capture()
    elif name == "onvif":
        kill_port(8000)
    elif name == "gb28181":
        _gb_stop_all()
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
    files = list(LOG_ALIASES.get(name, [f"{name}.log"]))
    if name == "gb28181":
        # IPC 形态每台设备一个进程、一份日志，日志页要能看到全部
        cfg = load_json("gb28181.json", {}) or {}
        if str(cfg.get("device_mode") or "nvr").lower() == "ipc":
            for i in range(1, len(source_channels()) + 1):
                fn = f"gb28181-{i}.log"
                if fn not in files:
                    files.append(fn)
    out = []
    per = max(20, lines // max(1, len(files)))
    for fn in files:
        path = os.path.join(LOG_DIR, fn)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 96 * 1024))
                data = f.read().decode("utf-8", "ignore")
            out.extend([f"== {fn} =="] + data.splitlines()[-per:])
        except OSError:
            pass
    return "\n".join(out[-lines * 2:])


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------

_STATUS_CACHE = {"at": 0.0, "data": None}


def gb_device_slots(cfg=None):
    """GB 进程槽位。

    NVR 形态只有 1 个进程、1 份 runtime；
    IPC 形态每个通道一个进程，端口按 local_port / control_port 递增，
    runtime 文件带 _1、_2 后缀，互不覆盖。
    """
    cfg = cfg if cfg is not None else (load_json("gb28181.json", {}) or {})
    dev = cfg.get("device") or {}
    base_local = int(dev.get("local_port", 15090))
    base_ctl = int(dev.get("control_port", 15091))
    if str(cfg.get("device_mode") or "nvr").lower() != "ipc":
        return [{"name": "gb28181", "index": None, "total": 1,
                 "local_port": base_local, "control_port": base_ctl,
                 "state": "gb_state.json", "traffic": "gb_traffic.json",
                 "ptz": "gb_ptz.json", "playback": "gb_playback.json"}]
    count = max(1, min(MAX_CHANNELS, len(source_channels())))
    slots = []
    for i in range(count):
        slots.append({
            "name": f"gb28181-{i + 1}",
            "index": i,
            "total": count,
            "local_port": base_local + i,
            "control_port": base_ctl + i,
            "state": f"gb_state_{i + 1}.json",
            "traffic": f"gb_traffic_{i + 1}.json",
            "ptz": f"gb_ptz_{i + 1}.json",
            "playback": f"gb_playback_{i + 1}.json",
        })
    return slots


def gb_sip_transport(cfg=None):
    cfg = cfg if cfg is not None else (load_json("gb28181.json", {}) or {})
    dev = cfg.get("device") or {}
    mode = str(dev.get("sip_transport") or "udp").lower()
    return mode if mode in ("udp", "tcp") else "udp"


def _slot_alive(slot, transport):
    """一个 GB 进程是否活着：控制口必须在；UDP 形态还要求信令端口在听。"""
    if not tcp_open(slot["control_port"], timeout=0.2):
        return False
    if transport == "tcp":
        return True
    return udp_listening(slot["local_port"])


def gb_alive(cfg=None):
    """GB 服务是否在运行（多设备形态要求所有设备进程都在）。"""
    cfg = cfg if cfg is not None else (load_json("gb28181.json", {}) or {})
    transport = gb_sip_transport(cfg)
    return all(_slot_alive(slot, transport) for slot in gb_device_slots(cfg))


def _first_runtime(slots, key, default=None):
    """多设备形态下取第一份有内容的 runtime（云台状态/回放状态）。"""
    for slot in slots:
        data = read_runtime(slot[key]) or {}
        if data:
            return data
    return default


def _gb_env(slot):
    """IPC 形态通过环境变量告诉子进程自己是哪一路、用哪个端口。"""
    if slot.get("index") is None:
        return None
    env = dict(os.environ)
    env["USB_SIM_GB_CHANNEL_INDEX"] = str(slot["index"])
    env["USB_SIM_GB_LOCAL_PORT"] = str(slot["local_port"])
    env["USB_SIM_GB_CONTROL_PORT"] = str(slot["control_port"])
    return env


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

    slots = gb_device_slots(gb_cfg)
    gb_running = gb_alive(gb_cfg)
    # 注册状态由 GB 进程写入 runtime，带有效期，不再靠日志猜测
    channels = []
    ok_devices = 0
    for slot in slots:
        st = read_runtime(slot["state"]) or {}
        try:
            at = float(st.get("at") or 0)
            expires = float(st.get("expires") or 0)
        except (TypeError, ValueError):
            at = expires = 0.0
        online = bool(st.get("registered")
                      and not (expires and at and now - at > expires))
        if online:
            ok_devices += 1
        channels.append({
            "index": slot["index"],
            "device_id": st.get("device_id") or dev.get("id", ""),
            "registered": online,
            "reason": st.get("reason", ""),
            "local_ip": st.get("local_ip", ""),
            "local_port": st.get("local_port", slot["local_port"]),
        })
    state = read_runtime(slots[0]["state"]) or {}
    registered = gb_running and channels and ok_devices == len(channels)
    ipc_mode = slots[0]["index"] is not None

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
                "local_ip": state.get("local_ip", ""),
                "local_port": state.get("local_port", slots[0]["local_port"]),
                "transport": state.get("transport",
                                       gb_sip_transport(gb_cfg)),
                "mode": "ipc" if ipc_mode else "nvr",
                "channels": channels,
                "device_count": len(channels),
                "registered_count": ok_devices,
                "server": f"{server.get('ip', '')}:{server.get('port', '')}",
                "device_id": (channels[0]["device_id"] if ipc_mode
                              else dev.get("id", "")),
                "channel_id": (channels[0]["device_id"] if ipc_mode
                               else ch.get("id", "")),
                "version": media.get("protocol_version", "2016"),
            },
        },
        "ptz": {
            "onvif": read_runtime("onvif_ptz.json"),
            "gb28181": _first_runtime(slots, "ptz"),
        },
        "playback": _first_runtime(slots, "playback"),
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

    gb_cfg = load_json("gb28181.json", {}) or {}
    gb_slots = gb_device_slots(gb_cfg)
    gb = _first_runtime(gb_slots, "traffic") or {}
    gb_tx = gb_rx = 0
    for slot in gb_slots:
        item = read_runtime(slot["traffic"]) or {}
        gb_tx += int(item.get("tx_bytes", 0))
        gb_rx += int(item.get("rx_bytes", 0))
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
            "running": gb_alive(gb_cfg),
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
