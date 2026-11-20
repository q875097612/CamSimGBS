#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""USB Camera Simulator 桌面客户端。

单一入口，承接 Web 控制台的全部日常操作：
  - 概览：三协议状态、单行启停、全部启停
  - 预览：RTSP 实时画面（纯 Tk 显示，不依赖浏览器）
  - 接入：RTSP / ONVIF / 快照 / GB28181 地址一键复制
  - 配置：ONVIF 与 GB28181 参数在线编辑
  - 日志：四路日志查看与自动刷新

只用标准库 tkinter，不引入第三方依赖。
"""

import ctypes
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
from tkinter import messagebox

try:
    from ui_tray import HAS_TRAY, Tray, make_icon
except Exception:  # noqa: BLE001
    HAS_TRAY = False
    Tray = None
    make_icon = None

ROOT = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(ROOT, "logs")
CONSOLE = "http://127.0.0.1:8090"
LOCK_PORT = 8091
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

DPI_SCALE = 1.0


def enable_dpi_awareness():
    """声明 DPI 感知，避免 Windows 把整个窗口按位图拉伸导致文字模糊。"""
    global DPI_SCALE
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass
    try:
        DPI_SCALE = ctypes.windll.user32.GetDpiForSystem() / 96.0
    except Exception:  # noqa: BLE001
        DPI_SCALE = 1.0


def S(value):
    return int(round(value * DPI_SCALE))

# 配色
BG = "#ffffff"
SIDEBAR = "#f6f7f9"
SIDEBAR_HOVER = "#eceef1"
SIDEBAR_ACTIVE = "#e8edf5"
LINE = "#e3e6ea"
TEXT = "#1f2328"
MUTED = "#6b7280"
ACCENT = "#2f6fb3"
OK = "#1f9d55"
BAD = "#d64545"
IDLE = "#9aa1a9"
CARD = "#ffffff"
BLACK = "#111417"

FONT = "Microsoft YaHei UI"
MONO = "Consolas"

SERVICE_META = {
    "rtsp": ("RTSP", "实时视频流"),
    "onvif": ("ONVIF", "设备发现与取流"),
    "gb28181": ("GB28181", "国标注册与推流"),
}

LOGS = [
    ("rtsp", "RTSP"),
    ("onvif", "ONVIF"),
    ("gb28181", "GB28181"),
    ("console", "控制台"),
]

GB_FIELDS = [
    ("平台 IP", "server.ip", "text"),
    ("平台端口", "server.port", "int"),
    ("平台 ID", "server.id", "text"),
    ("平台域", "server.domain", "text"),
    ("设备 ID", "device.id", "text"),
    ("设备名称", "device.name", "text"),
    ("接入密码", "device.password", "text"),
    ("本地端口", "device.local_port", "int"),
    ("注册有效期", "device.register_expire", "int"),
    ("心跳周期", "device.heartbeat", "int"),
    ("通道 ID", "channel.id", "text"),
    ("通道名称", "channel.name", "text"),
    ("协议版本", "media.protocol_version", "choice", ["2016", "2022"]),
    ("RTP 负载", "media.payload_type", "int"),
    ("RTSP 源", "media.rtsp_url", "text"),
]

ONVIF_FIELDS = [
    ("设备名称", "device.name", "text"),
    ("厂商", "device.manufacturer", "text"),
    ("型号", "device.model", "text"),
    ("固件", "device.firmware", "text"),
    ("序列号", "device.serial", "text"),
    ("HTTP 端口", "http_port", "int"),
    ("RTSP 源", "rtsp_url", "text"),
    ("宽度", "width", "int"),
    ("高度", "height", "int"),
    ("帧率", "fps", "int"),
    ("码率 kbps", "bitrate", "int"),
    ("摄像头", "camera", "text"),
    ("麦克风", "microphone", "text"),
]


def log(msg):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "shell.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def http_json(path, payload=None, timeout=20):
    url = CONSOLE + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url, data=data, headers=headers, method="POST" if data is not None else "GET"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def port_open(port, timeout=0.4):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def console_alive():
    if not port_open(8090):
        return False
    try:
        http_json("/api/status", timeout=4)
        return True
    except Exception:  # noqa: BLE001
        return False


def pids_on_port(port):
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True, text=True, errors="ignore", timeout=8,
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


def get_path(data, path):
    cur = data
    for key in path.split("."):
        if not isinstance(cur, dict):
            return ""
        cur = cur.get(key)
        if cur is None:
            return ""
    return cur


def set_path(data, path, value):
    keys = path.split(".")
    cur = data
    for key in keys[:-1]:
        if not isinstance(cur.get(key), dict):
            cur[key] = {}
        cur = cur[key]
    cur[keys[-1]] = value


class App:
    def __init__(self, root):
        self.root = root
        self.status = None
        self.busy = False
        self.row_busy = set()
        self.stopping = False
        self.console_proc = None
        self.page = "overview"

        self.forms = {}
        self.form_data = {}
        self.form_dirty = {"gb28181": False, "onvif": False}

        self.log_name = "gb28181"
        self.log_auto = True
        self.log_cache = ""
        self.log_seq = 0
        self.log_last_fetch = 0

        self.preview_proc = None
        self.preview_q = queue.Queue(maxsize=2)
        self.preview_img = None
        self.preview_on = False
        self.minimized = False

        root.title("USB Camera Simulator")
        root.configure(bg=BG)
        root.geometry(f"{S(920)}x{S(640)}")
        root.minsize(S(820), S(560))
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Unmap>", self._on_unmap)
        root.bind("<Map>", self._on_map)

        self._build()
        self._center()
        self._ensure_console()
        self._start_poll()
        self.root.after(200, self._tick)

        self.tray = None
        self._last_tip = ""
        self._tray_hint = False
        self._quitting = False
        self.root.after(300, self._init_tray)

    # ---------------- 布局 ----------------

    def _center(self):
        self.root.update_idletasks()
        w, h = S(920), S(640)
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        self.root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(20, (sh - h) // 3)}")

    def _on_unmap(self, event):
        if event.widget is self.root:
            self.minimized = True

    def _on_map(self, event):
        if event.widget is self.root:
            self.minimized = False
            self.root.after(120, self._repaint)

    def _repaint(self):
        """窗口从最小化恢复后强制重绘，避免残留黑块。"""
        try:
            self.root.update_idletasks()
            for child in self.root.winfo_children():
                child.update_idletasks()
        except tk.TclError:
            pass

    def _build(self):
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True)

        self.sidebar = tk.Frame(body, bg=SIDEBAR, width=S(180))
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        tk.Frame(body, bg=LINE, width=1).pack(side="left", fill="y")

        self.content = tk.Frame(body, bg=BG)
        self.content.pack(side="left", fill="both", expand=True)

        self._build_sidebar()
        self._build_pages()
        self.show_page("overview")

    def _build_sidebar(self):
        brand = tk.Frame(self.sidebar, bg=SIDEBAR)
        brand.pack(fill="x", padx=S(16), pady=(S(18), S(22)))

        size = S(22)
        k = size / 22.0
        icon = tk.Canvas(brand, width=size, height=size, bg=SIDEBAR,
                         highlightthickness=0, bd=0)
        icon.pack(side="left")
        line = max(1, S(1.6))
        icon.create_rectangle(1 * k, 6 * k, 14 * k, 17 * k, outline=TEXT, width=line)
        icon.create_polygon(14 * k, 9 * k, 20 * k, 5 * k, 20 * k, 18 * k,
                            14 * k, 14 * k, outline=TEXT, width=line, fill="")
        icon.create_oval(4 * k, 9 * k, 8 * k, 13 * k, outline=TEXT,
                         width=max(1, S(1.2)))

        tk.Label(brand, text="Camera Sim", bg=SIDEBAR, fg=TEXT,
                 font=(FONT, 11, "bold"), anchor="w").pack(side="left", padx=(S(8), S(0)))
        tk.Label(brand, text="v1.0", bg=SIDEBAR, fg=MUTED,
                 font=(FONT, 8)).pack(side="left", padx=(S(4), S(0)), pady=(S(3), S(0)))

        self.nav = {}
        nav_items = [
            ("overview", "概览"),
            ("preview", "预览"),
            ("access", "接入"),
            ("config", "配置"),
            ("logs", "日志"),
        ]
        for name, label in nav_items:
            item = tk.Frame(self.sidebar, bg=SIDEBAR)
            item.pack(fill="x")
            bar = tk.Frame(item, width=3, bg=SIDEBAR)
            bar.pack(side="left", fill="y")
            lbl = tk.Label(item, text=label, bg=SIDEBAR, fg=TEXT, anchor="w",
                           font=(FONT, 10), padx=S(14), pady=S(8), cursor="hand2")
            lbl.pack(side="left", fill="x", expand=True)
            for widget in (item, lbl):
                widget.bind("<Button-1>", lambda e, n=name: self.show_page(n))
                widget.bind("<Enter>", lambda e, n=name: self._nav_hover(n, True))
                widget.bind("<Leave>", lambda e, n=name: self._nav_hover(n, False))
            self.nav[name] = {"frame": item, "bar": bar, "label": lbl}

        footer = tk.Frame(self.sidebar, bg=SIDEBAR)
        footer.pack(side="bottom", fill="x", padx=S(16), pady=S(14))
        self.side_state = tk.Label(footer, text="连接中…", bg=SIDEBAR, fg=MUTED,
                                   font=(FONT, 8), anchor="w")
        self.side_state.pack(fill="x")
        self.side_ip = tk.Label(footer, text="", bg=SIDEBAR, fg=MUTED,
                                font=(MONO, 8), anchor="w")
        self.side_ip.pack(fill="x", pady=(S(2), S(0)))

    def _nav_hover(self, name, on):
        if name == self.page:
            return
        bg = SIDEBAR_HOVER if on else SIDEBAR
        self.nav[name]["frame"].config(bg=bg)
        self.nav[name]["label"].config(bg=bg)

    def _nav_active(self, name):
        for key, item in self.nav.items():
            active = key == name
            bg = SIDEBAR_ACTIVE if active else SIDEBAR
            item["frame"].config(bg=bg)
            item["label"].config(bg=bg, fg=ACCENT if active else TEXT,
                                 font=(FONT, 10, "bold" if active else "normal"))
            item["bar"].config(bg=ACCENT if active else bg)

    def _build_pages(self):
        self.pages = {
            "overview": self._page_overview(),
            "preview": self._page_preview(),
            "access": self._page_access(),
            "config": self._page_config(),
            "logs": self._page_logs(),
        }

    def show_page(self, name):
        if name not in self.pages:
            return
        if self.page == "preview" and name != "preview":
            self.stop_preview()
        for page in self.pages.values():
            page.pack_forget()
        self.pages[name].pack(fill="both", expand=True)
        self.page = name
        self._nav_active(name)
        if name == "preview":
            self.start_preview()
        if name == "config":
            self._load_config("gb28181")

    # ---------------- 通用组件 ----------------

    def _page(self):
        page = tk.Frame(self.content, bg=BG)
        inner = tk.Frame(page, bg=BG)
        inner.pack(fill="both", expand=True, padx=S(24), pady=S(20))
        page.inner = inner
        return page

    def _heading(self, parent, title, sub):
        tk.Label(parent, text=title, bg=BG, fg=TEXT, font=(FONT, 15, "bold"),
                 anchor="w").pack(fill="x")
        if sub:
            tk.Label(parent, text=sub, bg=BG, fg=MUTED, font=(FONT, 9),
                     anchor="w").pack(fill="x", pady=(S(3), S(0)))

    def _card(self, parent, pady=(14, 0)):
        card = tk.Frame(parent, bg=CARD, highlightbackground=LINE,
                        highlightthickness=1, bd=0)
        card.pack(fill="x", pady=(S(pady[0]), S(pady[1])))
        return card

    def _button(self, parent, text, cmd, primary=False, width=None):
        return tk.Button(
            parent, text=text, command=cmd, relief="flat", bd=0,
            bg=ACCENT if primary else "#ffffff",
            fg="#ffffff" if primary else TEXT,
            activebackground="#255a91" if primary else "#eef1f4",
            activeforeground="#ffffff" if primary else TEXT,
            highlightbackground=LINE, highlightthickness=0 if primary else 1,
            padx=S(14), pady=S(5), cursor="hand2", font=(FONT, 9),
            width=width,
        )

    # ---------------- 概览 ----------------

    def _page_overview(self):
        page = self._page()
        p = page.inner
        self._heading(p, "概览", "三个协议共用一路摄像头，可以整体启停，也可以单独控制。")

        card = self._card(p)
        grid = tk.Frame(card, bg=CARD)
        grid.pack(fill="x", padx=S(16), pady=S(12))
        grid.columnconfigure(3, weight=1)

        self.svc_rows = {}
        for idx, key in enumerate(("rtsp", "onvif", "gb28181")):
            if idx:
                tk.Frame(card, bg=LINE, height=1).pack(fill="x", padx=S(16))
            name, desc = SERVICE_META[key]
            dot = tk.Label(grid, text="●", bg=CARD, fg=IDLE, font=("Segoe UI", 11))
            dot.grid(row=idx, column=0, sticky="w", pady=S(7))

            box = tk.Frame(grid, bg=CARD)
            box.grid(row=idx, column=1, sticky="w", padx=(S(8), S(18)))
            tk.Label(box, text=name, bg=CARD, fg=TEXT, font=(FONT, 10, "bold"),
                     anchor="w").pack(anchor="w")
            tk.Label(box, text=desc, bg=CARD, fg=MUTED, font=(FONT, 8),
                     anchor="w").pack(anchor="w")

            state = tk.Label(grid, text="已停止", bg=CARD, fg=MUTED, width=9,
                             anchor="w", font=(FONT, 9))
            state.grid(row=idx, column=2, sticky="w")

            detail = tk.Label(grid, text="", bg=CARD, fg=MUTED, anchor="w",
                              font=(MONO, 8))
            detail.grid(row=idx, column=3, sticky="we", padx=(S(4), S(12)))

            btn = tk.Button(
                grid, text="启动", width=5, relief="flat", bd=0, bg=CARD,
                fg=TEXT, activebackground="#eef1f4", activeforeground=TEXT,
                highlightthickness=1, highlightbackground=LINE, cursor="hand2",
                font=(FONT, 8), command=lambda k=key: self.on_toggle(k),
            )
            btn.grid(row=idx, column=4, sticky="e")
            self.svc_rows[key] = {"dot": dot, "state": state, "detail": detail,
                                  "btn": btn}

        actions = tk.Frame(p, bg=BG)
        actions.pack(fill="x", pady=(S(14), S(0)))
        self.btn_start_all = self._button(actions, "启动全部", self.on_start_all, primary=True)
        self.btn_start_all.pack(side="left")
        self.btn_stop_all = self._button(actions, "停止全部", self.on_stop_all)
        self.btn_stop_all.pack(side="left", padx=S(8))
        self._button(actions, "打开网页控制台", lambda: self.open_url(CONSOLE)).pack(side="left")

        info = self._card(p, pady=(16, 0))
        row = tk.Frame(info, bg=CARD)
        row.pack(fill="x", padx=S(16), pady=S(12))
        self.info_ip = self._info_item(row, "本机地址", "-")
        self.info_run = self._info_item(row, "设备时间", "-")
        self.info_ver = self._info_item(row, "控制台", "-")

        self.hint = tk.Label(p, text="", bg=BG, fg=MUTED, font=(FONT, 8), anchor="w")
        self.hint.pack(fill="x", pady=(S(10), S(0)))
        tk.Label(p, text="关闭窗口会收进托盘，右键托盘图标可显示窗口或退出。",
                 bg=BG, fg=MUTED, font=(FONT, 8), anchor="w").pack(
            fill="x", pady=(S(4), S(0)))
        return page

    def _info_item(self, parent, title, value):
        box = tk.Frame(parent, bg=CARD)
        box.pack(side="left", padx=(S(0), S(40)))
        tk.Label(box, text=title, bg=CARD, fg=MUTED, font=(FONT, 8),
                 anchor="w").pack(anchor="w")
        val = tk.Label(box, text=value, bg=CARD, fg=TEXT, font=(MONO, 9),
                       anchor="w")
        val.pack(anchor="w", pady=(S(2), S(0)))
        return val

    # ---------------- 预览 ----------------

    def _page_preview(self):
        page = self._page()
        p = page.inner
        self._heading(p, "实时预览", "来自本机 RTSP，切换页面会自动停止拉流。")

        frame = tk.Frame(p, bg=BLACK, highlightbackground=LINE, highlightthickness=1)
        frame.pack(fill="both", expand=True, pady=(S(14), S(0)))

        self.preview_lbl = tk.Label(frame, text="无信号", bg=BLACK, fg="#6f7780",
                                    font=(FONT, 11))
        self.preview_lbl.pack(fill="both", expand=True)

        bar = tk.Frame(p, bg=BG)
        bar.pack(fill="x", pady=(S(10), S(0)))
        self.btn_preview = self._button(bar, "停止预览", self.toggle_preview)
        self.btn_preview.pack(side="left")
        self.preview_info = tk.Label(bar, text="", bg=BG, fg=MUTED, font=(MONO, 8))
        self.preview_info.pack(side="left", padx=S(12))
        return page

    def start_preview(self):
        if self.preview_on:
            return
        if not port_open(8554):
            self.preview_lbl.config(text="RTSP 未运行，先启动再预览")
            return
        self.preview_on = True
        self.btn_preview.config(text="停止预览")
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-rtsp_transport", "tcp", "-i", "rtsp://127.0.0.1:8554/live",
            "-an", "-vf", "scale=800:-2", "-r", "6",
            "-f", "image2pipe", "-vcodec", "png", "-",
        ]
        try:
            self.preview_proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self.preview_on = False
            self.preview_lbl.config(text=f"无法启动 ffmpeg：{exc}")
            return
        threading.Thread(target=self._preview_reader, daemon=True).start()
        self.root.after(50, self._preview_tick)

    def stop_preview(self):
        self.preview_on = False
        proc, self.preview_proc = self.preview_proc, None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
        self.preview_img = None
        if hasattr(self, "preview_lbl"):
            self.preview_lbl.config(image="", text="无信号")
        if hasattr(self, "btn_preview"):
            self.btn_preview.config(text="开始预览")

    def toggle_preview(self):
        if self.preview_on:
            self.stop_preview()
        else:
            self.start_preview()

    def _preview_reader(self):
        sig = b"\x89PNG\r\n\x1a\n"
        buf = b""
        proc = self.preview_proc
        if not proc or not proc.stdout:
            return
        while self.preview_on and proc.poll() is None:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 8 * 1024 * 1024:
                buf = buf[-1024 * 1024:]
            while True:
                start = buf.find(sig)
                if start < 0:
                    break
                end = buf.find(b"IEND", start)
                if end < 0:
                    break
                end += 12
                frame = buf[start:end]
                buf = buf[end:]
                try:
                    self.preview_q.put_nowait(frame)
                except queue.Full:
                    try:
                        self.preview_q.get_nowait()
                        self.preview_q.put_nowait(frame)
                    except queue.Empty:
                        pass

    def _preview_tick(self):
        if not self.preview_on:
            return
        if self.minimized:
            try:
                self.preview_q.get_nowait()
            except queue.Empty:
                pass
            self.root.after(200, self._preview_tick)
            return
        try:
            frame = self.preview_q.get_nowait()
        except queue.Empty:
            frame = None
        if frame:
            try:
                img = tk.PhotoImage(data=frame)
                self.preview_img = img
                self.preview_lbl.config(image=img, text="")
                self.preview_info.config(
                    text=f"{img.width()}×{img.height()} · {time.strftime('%H:%M:%S')}"
                )
            except tk.TclError:
                pass
        if self.preview_on:
            self.root.after(60, self._preview_tick)

    # ---------------- 接入信息 ----------------

    def _page_access(self):
        page = self._page()
        p = page.inner
        self._heading(p, "接入信息", "把地址填到上级平台，或直接复制给联调同事。")

        card = self._card(p)
        self.access_vars = {}
        rows = [
            ("rtsp", "RTSP", "rtsp://{ip}:8554/live"),
            ("onvif", "ONVIF", "http://{ip}:8000/onvif/device_service"),
            ("snapshot", "快照", "http://{ip}:8000/snapshot.jpg"),
        ]
        for idx, (key, label, tmpl) in enumerate(rows):
            if idx:
                tk.Frame(card, bg=LINE, height=1).pack(fill="x", padx=S(16))
            row = tk.Frame(card, bg=CARD)
            row.pack(fill="x", padx=S(16), pady=S(9))
            tk.Label(row, text=label, bg=CARD, fg=MUTED, width=8, anchor="w",
                     font=(FONT, 9)).pack(side="left")
            var = tk.StringVar()
            entry = tk.Entry(row, textvariable=var, relief="flat", bd=0,
                             bg="#f7f8fa", fg=TEXT, font=(MONO, 9),
                             highlightthickness=1, highlightbackground=LINE,
                             readonlybackground="#f7f8fa")
            entry.insert(0, tmpl.format(ip="-"))
            entry.config(state="readonly")
            entry.pack(side="left", fill="x", expand=True, ipady=S(4))
            self._button(row, "复制", lambda v=var: self.copy(v.get())).pack(side="left", padx=(S(8), S(0)))
            self.access_vars[key] = (var, entry, tmpl)

        gb = self._card(p, pady=(16, 0))
        head = tk.Frame(gb, bg=CARD)
        head.pack(fill="x", padx=S(16), pady=(S(12), S(4)))
        tk.Label(head, text="GB28181", bg=CARD, fg=TEXT, font=(FONT, 10, "bold"),
                 anchor="w").pack(side="left")
        self.gb_summary = tk.Label(head, text="", bg=CARD, fg=MUTED, font=(FONT, 8))
        self.gb_summary.pack(side="left", padx=S(10))

        body = tk.Frame(gb, bg=CARD)
        body.pack(fill="x", padx=S(16), pady=(S(4), S(12)))
        self.gb_items = {}
        for idx, (key, label) in enumerate([
            ("server", "上级平台"),
            ("device", "设备 ID"),
            ("channel", "通道 ID"),
            ("version", "协议版本"),
        ]):
            tk.Label(body, text=label, bg=CARD, fg=MUTED, width=8, anchor="w",
                     font=(FONT, 9)).grid(row=idx, column=0, sticky="w", pady=S(3))
            val = tk.Label(body, text="-", bg=CARD, fg=TEXT, font=(MONO, 9),
                           anchor="w")
            val.grid(row=idx, column=1, sticky="w", pady=S(3))
            self.gb_items[key] = val

        self._button(p, "复制国标接入参数", self.copy_gb, primary=True).pack(
            anchor="w", pady=(S(12), S(0)))

        tip = tk.Label(p, text="提示：ONVIF 用户名密码可不填；国标密码以配置页为准。",
                       bg=BG, fg=MUTED, font=(FONT, 8), anchor="w")
        tip.pack(fill="x", pady=(S(10), S(0)))
        return page

    def copy(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.hint.config(text=f"已复制：{text}")

    def copy_gb(self):
        s = self.status or {}
        svc = (s.get("services") or {}).get("gb28181") or {}
        text = (
            f"平台 {svc.get('server', '')}，"
            f"设备ID {svc.get('device_id', '')}，"
            f"通道ID {svc.get('channel_id', '')}"
        )
        self.copy(text)

    def open_url(self, url):
        import webbrowser
        webbrowser.open(url)

    # ---------------- 配置 ----------------

    def _page_config(self):
        page = self._page()
        p = page.inner
        self._heading(p, "配置", "修改后保存，部分参数需要重启对应服务才会生效。")

        seg = tk.Frame(p, bg=BG)
        seg.pack(fill="x", pady=(S(14), S(0)))
        self.cfg_tabs = {}
        for key, label in (("gb28181", "GB28181"), ("onvif", "ONVIF")):
            btn = tk.Button(seg, text=label, relief="flat", bd=0, bg="#f1f3f5",
                            fg=TEXT, activebackground="#e6e9ed",
                            font=(FONT, 9), padx=S(16), pady=S(5), cursor="hand2",
                            command=lambda k=key: self._load_config(k))
            btn.pack(side="left", padx=(S(0), S(6)))
            self.cfg_tabs[key] = btn

        wrap = tk.Frame(p, bg=BG)
        wrap.pack(fill="both", expand=True, pady=(S(12), S(0)))
        canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0, bd=0)
        scroll = tk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        holder = tk.Frame(canvas, bg=BG)
        holder.bind("<Configure>",
                    lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win = canvas.create_window((0, 0), window=holder, anchor="nw")
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        canvas.bind_all("<MouseWheel>",
                        lambda e: canvas.yview_scroll(int(-e.delta / 120), "units")
                        if self.page == "config" else None)
        self.config_holder = holder

        bottom = tk.Frame(p, bg=BG)
        bottom.pack(fill="x", pady=(S(10), S(0)))
        self.btn_save = self._button(bottom, "保存配置", self.save_config, primary=True)
        self.btn_save.pack(side="left")
        self.cfg_hint = tk.Label(bottom, text="", bg=BG, fg=MUTED, font=(FONT, 8))
        self.cfg_hint.pack(side="left", padx=S(12))
        return page

    def _load_config(self, which):
        for key, btn in self.cfg_tabs.items():
            active = key == which
            btn.config(bg="#e8edf5" if active else "#f1f3f5",
                       fg=ACCENT if active else TEXT,
                       font=(FONT, 9, "bold" if active else "normal"))
        self.current_cfg = which
        for child in self.config_holder.winfo_children():
            child.destroy()
        self.cfg_hint.config(text="加载中…")

        def work():
            try:
                data = http_json(f"/api/config?name={which}.json", timeout=6)
                self.root.after(0, lambda: self._render_form(which, data))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda: self.cfg_hint.config(text=f"加载失败：{exc}"))

        threading.Thread(target=work, daemon=True).start()

    def _render_form(self, which, data):
        if which != getattr(self, "current_cfg", None):
            return
        self.form_data[which] = data
        fields = GB_FIELDS if which == "gb28181" else ONVIF_FIELDS
        vars_ = {}
        for idx, spec in enumerate(fields):
            label, path, kind = spec[0], spec[1], spec[2]
            row = tk.Frame(self.config_holder, bg=BG)
            row.pack(fill="x", pady=S(5))
            tk.Label(row, text=label, bg=BG, fg=MUTED, width=12, anchor="w",
                     font=(FONT, 9)).pack(side="left")
            val = get_path(data, path)

            if kind == "choice":
                var = tk.StringVar(value=str(val))
                ttk_box = tk.OptionMenu(row, var, *spec[3])
                ttk_box.config(relief="flat", bd=0, bg="#ffffff", fg=TEXT,
                               activebackground="#eef1f4", highlightthickness=1,
                               highlightbackground="#d9dde2", highlightcolor=ACCENT,
                               font=(FONT, 9), anchor="w", padx=S(8))
                ttk_box.pack(side="left", fill="x", expand=True, ipady=S(2))
            else:
                var = tk.StringVar(value=str(val))
                entry = tk.Entry(row, textvariable=var, relief="flat", bd=0,
                                 bg="#ffffff", fg=TEXT, font=(MONO, 9),
                                 highlightthickness=1, highlightbackground="#d9dde2",
                                 highlightcolor=ACCENT, insertbackground=TEXT)
                entry.pack(side="left", fill="x", expand=True, ipady=S(4))

            vars_[path] = (var, kind)
        self.forms[which] = vars_
        self.cfg_hint.config(text=f"已加载 {which}.json")

    def save_config(self):
        which = getattr(self, "current_cfg", None)
        if not which or which not in self.forms:
            return
        data = json.loads(json.dumps(self.form_data.get(which) or {}))
        for path, (var, kind) in self.forms[which].items():
            raw = var.get().strip()
            if kind == "int":
                try:
                    value = int(raw) if raw else 0
                except ValueError:
                    self.cfg_hint.config(text=f"{path} 需要整数")
                    return
            else:
                value = raw
            set_path(data, path, value)

        self.btn_save.config(state="disabled")
        self.cfg_hint.config(text="保存中…")

        def work():
            try:
                http_json("/api/config", {"name": f"{which}.json", "data": data}, timeout=8)
                self.root.after(0, lambda: self.cfg_hint.config(
                    text="已保存。重启对应服务后生效。"))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda: self.cfg_hint.config(text=f"保存失败：{exc}"))
            finally:
                self.root.after(0, lambda: self.btn_save.config(state="normal"))

        threading.Thread(target=work, daemon=True).start()

    # ---------------- 日志 ----------------

    def _page_logs(self):
        page = self._page()
        p = page.inner
        self._heading(p, "日志", "只拉取当前查看的一路，默认自动刷新。")

        bar = tk.Frame(p, bg=BG)
        bar.pack(fill="x", pady=(S(14), S(0)))
        self.log_tabs = {}
        for key, label in LOGS:
            btn = tk.Button(bar, text=label, relief="flat", bd=0, bg="#f1f3f5",
                            fg=TEXT, activebackground="#e6e9ed",
                            font=(FONT, 9), padx=S(12), pady=S(5), cursor="hand2",
                            command=lambda k=key: self.set_log(k))
            btn.pack(side="left", padx=(S(0), S(6)))
            self.log_tabs[key] = btn

        self.auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text="自动刷新", variable=self.auto_var,
                       bg=BG, fg=TEXT, activebackground=BG, selectcolor="#ffffff",
                       font=(FONT, 9)).pack(side="left", padx=(S(8), S(0)))
        self._button(bar, "清空显示", self.clear_log).pack(side="right")

        box = tk.Frame(p, bg=BLACK)
        box.pack(fill="both", expand=True, pady=(S(10), S(0)))
        self.log_text = tk.Text(box, bg=BLACK, fg="#d6dae0", insertbackground="#d6dae0",
                                relief="flat", bd=0, font=(MONO, 8), wrap="none",
                                padx=S(10), pady=S(8))
        scroll = tk.Scrollbar(box, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.set_log("gb28181")
        return page

    def set_log(self, name):
        self.log_name = name
        self.log_cache = ""
        self.log_seq = 0
        for key, btn in self.log_tabs.items():
            active = key == name
            btn.config(bg="#e8edf5" if active else "#f1f3f5",
                       fg=ACCENT if active else TEXT,
                       font=(FONT, 9, "bold" if active else "normal"))

    def clear_log(self):
        self.log_cache = ""
        self.log_text.delete("1.0", "end")

    def _fetch_log(self):
        name = self.log_name
        try:
            data = http_json(f"/api/logs?name={name}", timeout=6)
            if name == self.log_name:
                self.log_cache = data.get("log", "")
                self.log_seq += 1
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 控制台生命周期 ----------------

    def _ensure_console(self):
        if console_alive():
            self._console_owned = False
            return
        os.makedirs(LOG_DIR, exist_ok=True)
        logf = open(os.path.join(LOG_DIR, "console.log"), "ab")
        try:
            self.console_proc = subprocess.Popen(
                [sys.executable, "-u", os.path.join("web", "console_server.py")],
                cwd=ROOT, stdout=logf, stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
            )
            self._console_owned = True
        except OSError as exc:
            log(f"console start failed: {exc}")
            self._console_owned = False
            return
        for _ in range(40):
            if port_open(8090):
                return
            time.sleep(0.25)

    # ---------------- 轮询 ----------------

    def _start_poll(self):
        def loop():
            while not self.stopping:
                try:
                    self.status = http_json("/api/status", timeout=4)
                except Exception:  # noqa: BLE001
                    self.status = None
                time.sleep(2)

        threading.Thread(target=loop, daemon=True).start()

    def _tick(self):
        if self.minimized:
            self.root.after(600, self._tick)
            return
        self._render_status()
        now = time.time()
        if self.page == "logs" and self.auto_var.get() and now - self.log_last_fetch > 1.5:
            self.log_last_fetch = now
            threading.Thread(target=self._fetch_log, daemon=True).start()
        if self.page == "logs" and self.log_cache:
            self._render_log()
        self.root.after(400, self._tick)

    def _render_status(self):
        s = self.status
        if not s:
            self.side_state.config(text="控制台未连接", fg=BAD)
            self.side_ip.config(text="")
            for key, row in self.svc_rows.items():
                row["dot"].config(fg=BAD)
                row["state"].config(text="未知", fg=MUTED)
                row["detail"].config(text="")
                row["btn"].config(state="disabled", text="—")
            return

        ip = s.get("ip", "127.0.0.1")
        services = s.get("services", {})
        running = sum(1 for k in self.svc_rows if (services.get(k) or {}).get("running"))

        self.side_state.config(text=f"{running}/3 运行中" if running else "全部已停止",
                               fg=OK if running == 3 else MUTED)
        self.side_ip.config(text=ip)
        self.root.title(f"USB Camera Simulator — {running}/3 运行中")
        if self.tray:
            tip = f"USB Camera Simulator — {running}/3 运行中"
            if tip != self._last_tip:
                self.tray.set_tip(tip)
                self._last_tip = tip
        self.info_ip.config(text=ip)
        self.info_run.config(text=s.get("time", "-"))
        self.info_ver.config(text="已连接")

        for key, row in self.svc_rows.items():
            svc = services.get(key) or {}
            on = bool(svc.get("running"))
            if key == "rtsp":
                detail = f"rtsp://{ip}:8554/live"
            elif key == "onvif":
                detail = f"http://{ip}:8000/onvif/device_service"
            else:
                detail = f"本地端口 {svc.get('local_port', 15090)}"
                if on and svc.get("registered"):
                    detail = f"已注册 → {svc.get('server', '')}"

            if key == "gb28181":
                text = "已停止" if not on else ("已注册" if svc.get("registered") else "未注册")
            else:
                text = "运行中" if on else "已停止"

            row["dot"].config(fg=OK if on else IDLE)
            row["state"].config(text=text, fg=TEXT if on else MUTED)
            row["detail"].config(text=detail)
            if key not in self.row_busy:
                row["btn"].config(text="停止" if on else "启动",
                                  fg="#b33a3a" if on else TEXT,
                                  state="disabled" if self.busy else "normal")

        for key, (var, entry, tmpl) in self.access_vars.items():
            text = tmpl.format(ip=ip)
            if var.get() != text:
                var.set(text)
        gb = services.get("gb28181") or {}
        self.gb_items["server"].config(text=gb.get("server", "-"))
        self.gb_items["device"].config(text=gb.get("device_id", "-"))
        self.gb_items["channel"].config(text=gb.get("channel_id", "-"))
        self.gb_items["version"].config(
            text=f"GB/T 28181-{gb.get('version', '2016')}")
        self.gb_summary.config(
            text="已注册" if gb.get("registered") else ("运行中" if gb.get("running") else "未运行"),
            fg=OK if gb.get("registered") else MUTED,
        )

    def _render_log(self):
        content = self.log_cache
        current = self.log_text.get("1.0", "end-1c")
        if content == current:
            return
        at_bottom = self.log_text.yview()[1] > 0.98
        self.log_text.delete("1.0", "end")
        self.log_text.insert("1.0", content)
        if at_bottom:
            self.log_text.see("end")

    # ---------------- 操作 ----------------

    def _set_busy(self, busy, hint=""):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.btn_start_all.config(state=state)
        self.btn_stop_all.config(state=state)
        for row in self.svc_rows.values():
            row["btn"].config(state=state)
        self.hint.config(text=hint)

    def _row_busy(self, key, busy, text="…"):
        if busy:
            self.row_busy.add(key)
            self.svc_rows[key]["btn"].config(text=text, state="disabled")
        else:
            self.row_busy.discard(key)
            self.svc_rows[key]["btn"].config(state="normal")

    def on_toggle(self, key):
        if self.busy or key in self.row_busy:
            return
        svc = ((self.status or {}).get("services") or {}).get(key) or {}
        running = bool(svc.get("running"))
        action = "停止" if running else "启动"
        self._row_busy(key, True)

        def work():
            try:
                if running:
                    http_json("/api/stop", {"service": key}, timeout=30)
                else:
                    http_json("/api/start", {"service": key}, timeout=40)
                time.sleep(1)
                self.status = http_json("/api/status", timeout=4)
            except Exception as exc:  # noqa: BLE001
                log(f"toggle {key} failed: {exc}")
                self.root.after(0, lambda e=exc: self.hint.config(text=f"操作失败：{e}"))
            finally:
                self.root.after(0, lambda: self._row_busy(key, False))

        self.hint.config(text=f"正在{action} {SERVICE_META[key][0]}…")
        threading.Thread(target=work, daemon=True).start()

    def _run_all(self, action):
        if self.busy:
            return
        self._set_busy(True, f"正在{action}全部服务…")

        def work():
            order = ("rtsp", "onvif", "gb28181") if action == "启动" else ("gb28181", "onvif", "rtsp")
            for key in order:
                try:
                    path = "/api/start" if action == "启动" else "/api/stop"
                    http_json(path, {"service": key}, timeout=40)
                except Exception as exc:  # noqa: BLE001
                    log(f"{action} {key} failed: {exc}")
                time.sleep(0.8)
            time.sleep(2)
            try:
                self.status = http_json("/api/status", timeout=4)
            except Exception:  # noqa: BLE001
                pass
            self.root.after(0, lambda: self._set_busy(False, ""))

        threading.Thread(target=work, daemon=True).start()

    def on_start_all(self):
        self._run_all("启动")

    def on_stop_all(self):
        self._run_all("停止")

    # ---------------- 托盘与退出 ----------------

    def _init_tray(self):
        if not HAS_TRAY or Tray is None:
            return
        try:
            icon = make_icon(os.path.join(ROOT, "assets", "icon.ico"))
            self.tray = Tray(self, self.root, icon)
            self.tray.add()
            log("tray ready")
        except Exception as exc:  # noqa: BLE001
            log(f"tray init failed: {exc}")
            self.tray = None

    def running_count(self):
        services = (self.status or {}).get("services") or {}
        return sum(1 for key in SERVICE_META
                   if (services.get(key) or {}).get("running"))

    def hide_window(self):
        self.root.withdraw()

    def restore_window(self):
        log(f"restore requested state={self.root.state()}")
        try:
            self.root.deiconify()
            self.root.update_idletasks()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(200, lambda: self.root.attributes("-topmost", False))
            self.root.focus_force()
            log(f"restored state={self.root.state()}")
        except Exception as exc:  # noqa: BLE001
            log(f"restore failed: {exc}")

    def on_close(self):
        if self.tray and not self._quitting:
            self.hide_window()
            if not self._tray_hint:
                self._tray_hint = True
                self.tray.balloon(
                    "已收进托盘",
                    "右键托盘图标可显示窗口、启停服务或退出",
                )
            return
        self.quit_app()

    def quit_app(self):
        if self._quitting:
            return
        self._quitting = True
        self._set_busy(True, "正在停止所有服务…")

        def work():
            self.stopping = True
            self.stop_preview()
            for key in ("gb28181", "onvif", "rtsp"):
                try:
                    http_json("/api/stop", {"service": key}, timeout=15)
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(0.8)
            for pid in pids_on_port(8090):
                try:
                    subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                                   capture_output=True, timeout=5,
                                   creationflags=CREATE_NO_WINDOW)
                except (OSError, subprocess.SubprocessError):
                    pass
            if self.console_proc and self.console_proc.poll() is None:
                try:
                    self.console_proc.terminate()
                except OSError:
                    pass
            if self.tray:
                try:
                    self.tray.remove()
                except Exception:  # noqa: BLE001
                    pass
            log("app exit, services stopped")
            self.root.after(0, self.root.destroy)

        threading.Thread(target=work, daemon=True).start()

    CONSOLE_URL = CONSOLE


def single_instance():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", LOCK_PORT))
        sock.listen(1)
        return sock
    except OSError:
        return None


def selftest():
    print("console alive:", console_alive())
    try:
        print(json.dumps(http_json("/api/status", timeout=3), ensure_ascii=False, indent=2))
    except Exception as exc:  # noqa: BLE001
        print("status failed:", exc)


def main():
    if "--selftest" in sys.argv:
        selftest()
        return

    lock = single_instance()
    if lock is None:
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo("USB Camera Simulator", "已有一个模拟器窗口在运行。")
        return

    enable_dpi_awareness()
    root = tk.Tk()
    app = App(root)
    for arg in sys.argv:
        if arg.startswith("--page="):
            app.show_page(arg.split("=", 1)[1])
    root.mainloop()


if __name__ == "__main__":
    main()
