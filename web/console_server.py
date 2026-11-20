#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
USB Camera Simulator - 本地 Web 控制台

提供：
  - 三协议运行状态
  - 启动 / 停止 / 重启
  - MJPEG 实时预览
  - 配置文件读写
  - 日志查看

默认地址 http://127.0.0.1:8090
"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_DIR = os.path.join(ROOT, "config")
LOG_DIR = os.path.join(ROOT, "logs")
WEB_DIR = os.path.join(ROOT, "web")
PORT = 8090

# pythonw 下启动子进程时禁止弹控制台窗口
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROCS = {}
PROCS_LOCK = threading.Lock()


def log(*args):
    print(time.strftime("%H:%M:%S"), *args)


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


def load_json(name, default=None):
    path = os.path.join(CONFIG_DIR, name)
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(name, data):
    path = os.path.join(CONFIG_DIR, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def tcp_open(port, host="127.0.0.1", timeout=0.4):
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


def udp_listening(port):
    """用 bind 探测端口是否被占用，避免每次轮询都拉起 netstat（慢且弹窗）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind(("0.0.0.0", port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def process_running(image_name):
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}"],
            capture_output=True, text=True, encoding="gbk", errors="ignore", timeout=5,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
        return image_name.lower() in out.lower()
    except (OSError, subprocess.SubprocessError):
        return False


def mediamtx_ready():
    try:
        with urllib.request.urlopen("http://127.0.0.1:9997/v3/paths/list", timeout=0.5) as r:
            data = json.load(r)
        return any(i.get("name") == "live" and i.get("ready") for i in data.get("items", []))
    except (OSError, ValueError):
        return False


def pids_on_port(port, proto="TCP"):
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", proto],
            capture_output=True, text=True, encoding="gbk", errors="ignore", timeout=5,
            creationflags=CREATE_NO_WINDOW,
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


def kill_ffmpeg_capture():
    """只杀采集推流用的 ffmpeg，不碰预览流和其他项目的 ffmpeg。"""
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
        "Where-Object { $_.CommandLine -match 'video=' -and $_.CommandLine -match '8554' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=12, creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def kill_pid(pid):
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, timeout=5, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        pass


def kill_port(port, proto="TCP"):
    for pid in pids_on_port(port, proto):
        kill_pid(pid)


def camera_name():
    cfg = load_json("onvif.json", {}) or {}
    return cfg.get("camera") or "1080P USB Camera"


def ffmpeg_cmd():
    cfg = load_json("onvif.json", {}) or {}
    cam = cfg.get("camera") or "1080P USB Camera"
    mic = cfg.get("microphone") or "麦克风 (1080P USB Camera-Audio)"
    w = cfg.get("width", 1920)
    h = cfg.get("height", 1080)
    fps = cfg.get("fps", 30)
    bitrate = cfg.get("bitrate", 3000)
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-f", "dshow", "-rtbufsize", "256M", "-vcodec", "mjpeg",
        "-video_size", f"{w}x{h}", "-framerate", str(fps),
        "-i", f"video={cam}",
        "-f", "dshow", "-rtbufsize", "64M", "-i", f"audio={mic}",
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
        "-profile:v", "main", "-pix_fmt", "yuv420p",
        "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
        "-b:v", f"{bitrate}k", "-maxrate", f"{int(bitrate * 1.2)}k", "-bufsize", f"{int(bitrate * 1.5)}k",
        "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "2",
        "-f", "rtsp", "-rtsp_transport", "tcp", "rtsp://127.0.0.1:8554/live",
    ]
    return cmd


def spawn(name, cmd, cwd=ROOT):
    with PROCS_LOCK:
        old = PROCS.get(name)
        if old and old.poll() is None:
            return
        logf = open(os.path.join(LOG_DIR, f"{name}.log"), "ab")
        PROCS[name] = subprocess.Popen(
            cmd, cwd=cwd, stdout=logf, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        log(f"[{name}] started pid={PROCS[name].pid}")


def ensure_mediamtx():
    if tcp_open(8554):
        return
    exe = os.path.join(ROOT, "bin", "mediamtx", "mediamtx.exe")
    cfg = os.path.join(CONFIG_DIR, "mediamtx.yml")
    logf = open(os.path.join(LOG_DIR, "mediamtx.log"), "ab")
    subprocess.Popen([exe, cfg], cwd=os.path.join(ROOT, "bin", "mediamtx"),
                     stdout=logf, stderr=subprocess.STDOUT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for _ in range(20):
        if tcp_open(8554):
            return
        time.sleep(0.25)


def start_service(name):
    if name == "rtsp":
        ensure_mediamtx()
        if not process_running("ffmpeg.exe"):
            spawn("ffmpeg", ffmpeg_cmd())
    elif name == "onvif":
        if not tcp_open(8000):
            spawn("onvif", [sys.executable, "-u", "onvif/onvif_server.py"])
    elif name == "gb28181":
        if not udp_listening(15090):
            spawn("gb28181", [sys.executable, "-u", "gb28181/device.py"])
    else:
        raise ValueError(name)


def stop_service(name):
    with PROCS_LOCK:
        proc = PROCS.pop(name, None)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            kill_pid(proc.pid)

    if name == "rtsp":
        kill_port(8554)
        kill_ffmpeg_capture()
    elif name == "onvif":
        kill_port(8000)
    elif name == "gb28181":
        kill_port(15090, "UDP")


def tail_log(name, lines=120):
    aliases = {
        "rtsp": ["ffmpeg.log", "mediamtx.log"],
        "onvif": ["onvif.log"],
        "gb28181": ["gb28181.log"],
        "console": ["console.log"],
    }
    out = []
    for fn in aliases.get(name, [f"{name}.log"]):
        path = os.path.join(LOG_DIR, fn)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 64 * 1024))
                data = f.read().decode("utf-8", "ignore")
            out.extend([f"== {fn} =="] + data.splitlines()[-lines:])
        except OSError:
            pass
    return "\n".join(out[-lines * 2:])


_STATUS_CACHE = {"at": 0.0, "data": None}


def status():
    now = time.time()
    if _STATUS_CACHE["data"] is not None and now - _STATUS_CACHE["at"] < 1.0:
        return _STATUS_CACHE["data"]

    gb_cfg = load_json("gb28181.json", {}) or {}
    server = gb_cfg.get("server", {})
    dev = gb_cfg.get("device", {})
    ch = gb_cfg.get("channel", {})
    gb_running = udp_listening(15090)
    registered = False
    log_path = os.path.join(LOG_DIR, "gb28181.log")
    if os.path.exists(log_path):
        try:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()[-200:]
            registered = any("注册成功" in ln for ln in lines)
        except OSError:
            pass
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
                "version": (gb_cfg.get("media") or {}).get("protocol_version", "2016"),
            },
        },
    }
    _STATUS_CACHE["data"] = data
    _STATUS_CACHE["at"] = now
    return data


class Handler(BaseHTTPRequestHandler):
    server_version = "USBCamConsole/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            file_path = os.path.join(WEB_DIR, "index.html")
            try:
                with open(file_path, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                self.send_error(404)
            return

        if path == "/api/status":
            self._json(status())
            return

        if path == "/api/config":
            qs = urllib.parse.parse_qs(parsed.query)
            name = qs.get("name", ["gb28181.json"])[0]
            self._json(load_json(name, {}))
            return

        if path == "/api/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            name = qs.get("name", ["gb28181"])[0]
            self._json({"log": tail_log(name)})
            return

        if path == "/api/snapshot":
            self._snapshot()
            return

        if path == "/api/stream.mjpg":
            self._stream()
            return

        self.send_error(404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._body()

        if path == "/api/start":
            name = body.get("service")
            try:
                start_service(name)
                time.sleep(0.8)
                self._json({"ok": True, "status": status()})
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/stop":
            name = body.get("service")
            try:
                stop_service(name)
                time.sleep(0.8)
                self._json({"ok": True, "status": status()})
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/restart":
            name = body.get("service")
            try:
                stop_service(name)
                time.sleep(0.8)
                start_service(name)
                time.sleep(0.8)
                self._json({"ok": True, "status": status()})
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/config":
            name = body.get("name", "gb28181.json")
            data = body.get("data")
            if not isinstance(data, dict):
                self._json({"ok": False, "error": "invalid data"}, 400)
                return
            try:
                save_json(name, data)
                self._json({"ok": True})
            except OSError as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        self.send_error(404)

    def _snapshot(self):
        try:
            r = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
                 "-i", f"rtsp://127.0.0.1:8554/live", "-frames:v", "1", "-q:v", "3", "-f", "image2pipe", "-"],
                capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW,
            )
            data = r.stdout
            if not data:
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (OSError, subprocess.SubprocessError):
            self.send_error(503)

    def _stream(self):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            proc = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
                 "-i", "rtsp://127.0.0.1:8554/live", "-an",
                 "-vf", "scale=960:-2", "-f", "mjpeg", "-q:v", "6", "-r", "12", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            buf = b""
            try:
                while True:
                    chunk = proc.stdout.read(8192)
                    if not chunk:
                        break
                    buf += chunk
                    while True:
                        start = buf.find(b"\xff\xd8")
                        end = buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
                        if start < 0 or end < 0:
                            break
                        jpg = buf[start:end + 2]
                        buf = buf[end + 2:]
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n")
                        self.wfile.write(f"Content-Length: {len(jpg)}\r\n\r\n".encode())
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
            finally:
                try:
                    proc.terminate()
                except OSError:
                    pass
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    log(f"USB Camera Simulator console -> http://127.0.0.1:{PORT}")
    log(f"local IP: {IP}")
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
