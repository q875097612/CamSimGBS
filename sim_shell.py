#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""CamSimGBS 桌面客户端。

唯一入口，所有日常操作都在这里完成：
  - 概览：三协议状态、单行启停、全部启停
  - 预览：RTSP 实时画面（纯 Tk 显示，不依赖浏览器）
  - 云台：ONVIF / GB28181 方向控制与预置位
  - 接入：RTSP / ONVIF / 快照 / GB28181 地址一键复制
  - 配置：ONVIF 与 GB28181 参数在线编辑
  - 日志：四路日志查看与自动刷新

服务管理直接调用 core.py，不启动本地 Web 服务。
只用标准库 tkinter，不引入第三方依赖。
"""

import ctypes
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
from tkinter import messagebox

import core
import paths

try:
    from ui_tray import HAS_TRAY, Tray, make_icon
except Exception:  # noqa: BLE001
    HAS_TRAY = False
    Tray = None
    make_icon = None

ROOT = paths.APP_DIR
LOG_DIR = paths.LOG_DIR
ASSETS_DIR = paths.ASSETS_DIR
LOCK_PORT = 8091
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
ONVIF_PTZ_URL = "http://127.0.0.1:8000/onvif/ptz_service"
GB_CONTROL = ("127.0.0.1", 15091)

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

APP_VERSION = "0.1.0"

# 按钮样式：底色 / 文字 / 悬停 / 按下 / 边框 / 禁用文字
BUTTON_STYLES = {
    "primary": {
        "bg": ACCENT, "fg": "#ffffff", "hover": "#2a6399",
        "press": "#204d78", "border": ACCENT, "disabled": "#a9c2dc",
    },
    "secondary": {
        "bg": "#ffffff", "fg": TEXT, "hover": "#f2f5f8",
        "press": "#e6eaee", "border": LINE, "disabled": "#b3b9c1",
    },
    "danger": {
        "bg": "#ffffff", "fg": "#b33a3a", "hover": "#fdf4f4",
        "press": "#f8e6e6", "border": "#e6c9c9", "disabled": "#cfa5a5",
    },
    "segment": {
        "bg": "#ffffff", "fg": TEXT, "hover": "#f2f5f8",
        "press": "#e6eaee", "border": LINE, "disabled": "#b3b9c1",
    },
}
SELECTED_BG = "#e8edf5"


class FlatButton(tk.Frame):
    """带边框、悬停与按下反馈的按钮。

    tk.Button 在 Windows 的 flat 模式下边框几乎不可见，
    这里用外框做 1px 边框、内层 Label 做内容，保证按钮边界清晰。
    支持普通点击、按住持续动作、图标、选中态与加载动画。
    """

    def __init__(self, parent, text, command=None, kind="secondary",
                 width=None, font_size=9, padx=14, pady=5,
                 press_command=None, release_command=None,
                 icon=None, icon_color=None, icon_size=None):
        self._style = BUTTON_STYLES[kind]
        super().__init__(parent, bg=self._style["border"], bd=0,
                         highlightthickness=0)
        self.command = command
        self.press_command = press_command
        self.release_command = release_command
        self.enabled = True
        self.selected = False
        self._kind = kind
        self._font_size = font_size
        self._base_text = text
        self._width = width
        self._loading = False
        self._spin_frames = []
        self._spin_index = 0
        self._spin_job = None
        if icon:
            self._icon_image = load_ui_icon(
                icon,
                icon_color or ("white" if kind == "primary" else "dark"),
                icon_size or S(16))
        else:
            self._icon_image = None
        self._label = tk.Label(
            self, text=self._display_text(text), bg=self._style["bg"],
            fg=self._style["fg"], font=(FONT, font_size),
            padx=S(padx), pady=S(pady), cursor="hand2", anchor="center",
            image=self._icon_image,
            compound="left" if self._icon_image else "none")
        if width:
            self._label.config(width=width)
        self._label.pack(padx=1, pady=1, fill="both", expand=True)
        self._label.bind("<Button-1>", self._on_press)
        self._label.bind("<ButtonRelease-1>", self._on_release)
        self._label.bind("<Enter>", self._on_enter)
        self._label.bind("<Leave>", self._on_leave)

    def _display_text(self, text):
        return f"  {text}" if (self._icon_image and text) else text

    def _base_bg(self):
        return SELECTED_BG if self.selected else self._style["bg"]

    def _on_enter(self, _event=None):
        if self.enabled and not self.selected:
            self._label.config(bg=self._style["hover"])

    def _on_leave(self, _event=None):
        if self.enabled:
            self._label.config(bg=self._base_bg())

    def _on_press(self, _event=None):
        if not self.enabled:
            return
        self._label.config(bg=self._style["press"])
        if self.press_command:
            self.press_command()

    def _on_release(self, _event=None):
        if not self.enabled:
            return
        self._label.config(bg=self._style["hover"])
        if self.release_command:
            self.release_command()
        elif self.command:
            self.command()

    def set_selected(self, on):
        self.selected = bool(on)
        self._label.config(
            bg=self._base_bg(),
            fg=ACCENT if on else self._style["fg"],
            font=(FONT, self._font_size, "bold" if on else "normal"))
        super().config(bg=ACCENT if on else self._style["border"])

    def set_kind(self, kind):
        self._kind = kind
        self._style = BUTTON_STYLES[kind]
        super().config(bg=ACCENT if self.selected else self._style["border"])
        self._label.config(
            bg=self._base_bg(),
            fg=(self._style["disabled"] if not self.enabled
                else (ACCENT if self.selected else self._style["fg"])))

    def config(self, **kw):
        if "text" in kw:
            self._base_text = kw.pop("text")
            if not self._loading:
                self._label.config(text=self._display_text(self._base_text))
        if "state" in kw:
            state = kw.pop("state")
            self.enabled = state != "disabled"
            if not self._loading:
                self._label.config(
                    cursor="arrow" if not self.enabled else "hand2",
                    bg=self._base_bg(),
                    fg=(self._style["disabled"] if not self.enabled
                        else (ACCENT if self.selected else self._style["fg"])))
        if "command" in kw:
            self.command = kw.pop("command")
        if kw:
            super().config(**kw)

    configure = config

    # ---- 加载动画 ----
    def set_loading(self, text="处理中", color="muted"):
        self._loading = True
        self.enabled = False
        self._spin_text = text
        self._spin_index = 0
        if not self._spin_frames:
            self._spin_frames = load_spinner_frames(color, S(16))
        self._label.config(cursor="arrow", fg=self._style["fg"], width=0)
        self._spin_tick()

    def _spin_tick(self):
        if not self._loading or not self._spin_frames:
            return
        self._label.config(
            image=self._spin_frames[self._spin_index],
            text=f"  {self._spin_text}", compound="left")
        self._spin_index = (self._spin_index + 1) % len(self._spin_frames)
        self._spin_job = self._label.after(80, self._spin_tick)

    def stop_loading(self):
        if not self._loading:
            return
        self._loading = False
        self.enabled = True
        if self._spin_job is not None:
            try:
                self._label.after_cancel(self._spin_job)
            except tk.TclError:
                pass
            self._spin_job = None
        self._label.config(
            cursor="hand2", text=self._display_text(self._base_text),
            image=self._icon_image or "",
            compound="left" if self._icon_image else "none",
            width=self._width or 0)


class SelectBox(tk.Frame):
    """细边框下拉选择。

    tk.OptionMenu 在 Windows 高 DPI 下会露出系统指示器方块，
    这里用 1px 边框 + 自绘三角代替，菜单仍用系统弹出以保证
    点击外部能正常关闭。
    """

    def __init__(self, parent, value, options, font_size=9):
        super().__init__(parent, bg=LINE, bd=0, highlightthickness=0)
        self._items = [(str(label), str(val)) for label, val in options]
        self._labels = {val: label for label, val in self._items}
        self._var = tk.StringVar(value=str(value))
        self._body = tk.Frame(self, bg="#ffffff")
        self._body.pack(fill="both", expand=True, padx=1, pady=1)
        self._label = tk.Label(
            self._body, text=self._labels.get(str(value), str(value)),
            bg="#ffffff", fg=TEXT, font=(FONT, font_size), anchor="w",
            padx=S(8), pady=S(2), cursor="hand2")
        self._label.pack(side="left", fill="both", expand=True)
        self._arrow = tk.Canvas(
            self._body, width=S(20), height=S(20), bg="#ffffff",
            highlightthickness=0, bd=0, cursor="hand2")
        self._arrow.pack(side="right", padx=(0, S(2)))
        self._draw_arrow()

        self._font_size = font_size
        self._panel = None
        self._outside_bind = None
        for widget in (self._label, self._arrow):
            widget.bind("<Button-1>", self._popup)
            widget.bind("<Enter>", self._hover_on)
            widget.bind("<Leave>", self._hover_off)
        self.bind("<Destroy>", lambda e: self._close_panel())

    def _draw_arrow(self, color=MUTED):
        self._arrow.delete("all")
        cx, cy, half = S(10), S(10), S(4)
        self._arrow.create_polygon(
            cx - half, cy - half * 0.5,
            cx + half, cy - half * 0.5,
            cx, cy + half * 0.7,
            fill=color, outline="")

    def _hover_on(self, _event=None):
        self.config(bg=ACCENT)
        self._label.config(bg="#f7f9fc")
        self._arrow.config(bg="#f7f9fc")
        self._draw_arrow(ACCENT)

    def _hover_off(self, _event=None):
        self.config(bg=LINE)
        self._label.config(bg="#ffffff")
        self._arrow.config(bg="#ffffff")
        self._draw_arrow(MUTED)

    def _popup(self, _event=None):
        if self._panel is not None:
            self._close_panel()
            return
        panel = tk.Toplevel(self)
        panel.overrideredirect(True)
        panel.configure(bg=LINE)
        body = tk.Frame(panel, bg="#ffffff")
        body.pack(fill="both", expand=True, padx=1, pady=1)
        for label, val in self._items:
            row = tk.Label(
                body, text=label, bg="#ffffff", fg=TEXT, anchor="w",
                padx=S(10), pady=S(5), font=(FONT, self._font_size),
                cursor="hand2")
            row.pack(fill="x")
            row.bind("<Button-1>", lambda e, v=val: self._choose(v))
            row.bind("<Enter>", lambda e, w=row: w.config(bg=SELECTED_BG))
            row.bind("<Leave>", lambda e, w=row: w.config(bg="#ffffff"))

        panel.update_idletasks()
        width = max(self.winfo_width(), panel.winfo_reqwidth())
        height = panel.winfo_reqheight()
        x = self.winfo_rootx()
        y = self.winfo_rooty() + self.winfo_height()
        if y + height > self.winfo_screenheight():
            y = max(0, self.winfo_rooty() - height)
        panel.geometry(f"{width}x{height}+{x}+{y}")
        panel.lift()
        panel.focus_force()
        self._panel = panel
        panel.bind("<Escape>", lambda e: self._close_panel())
        panel.bind("<FocusOut>", lambda e: self._close_panel())
        self._outside_bind = self.winfo_toplevel().bind(
            "<Button-1>", lambda e: self._close_panel(), add="+")

    def _choose(self, value):
        self.set(value)
        self._close_panel()

    def _close_panel(self):
        panel = self._panel
        if panel is not None:
            self._panel = None
            try:
                panel.destroy()
            except tk.TclError:
                pass
        if self._outside_bind is not None:
            try:
                self.winfo_toplevel().unbind("<Button-1>", self._outside_bind)
            except tk.TclError:
                pass
            self._outside_bind = None

    def get(self):
        return self._var.get()

    def set(self, value):
        value = str(value)
        self._var.set(value)
        self._label.config(text=self._labels.get(value, value))


def draw_nav_icon(canvas, name, color, size=None):
    """侧栏矢量图标：16×16 线性绘制，颜色跟随传入色。"""
    size = size or S(16)
    canvas.delete("all")
    k = size / 16.0
    lw = max(1, int(round(S(1.4))))

    def ln(*coords):
        canvas.create_line(*[c * k for c in coords], fill=color, width=lw,
                           capstyle="round", joinstyle="round")

    def rect(x0, y0, x1, y1):
        canvas.create_rectangle(x0 * k, y0 * k, x1 * k, y1 * k,
                                outline=color, width=lw, fill="")

    def box(x0, y0, x1, y1):
        canvas.create_rectangle(x0 * k, y0 * k, x1 * k, y1 * k,
                                outline=color, fill=color, width=0)

    def circle(cx, cy, r):
        canvas.create_oval((cx - r) * k, (cy - r) * k,
                           (cx + r) * k, (cy + r) * k,
                           outline=color, width=lw)

    def dot(cx, cy, r):
        canvas.create_oval((cx - r) * k, (cy - r) * k,
                           (cx + r) * k, (cy + r) * k,
                           outline=color, fill=color, width=0)

    def poly(*coords, fill=""):
        canvas.create_polygon(*[c * k for c in coords], outline=color,
                              fill=fill, width=lw)

    if name == "overview":
        rect(2, 2, 7, 7)
        rect(9, 2, 14, 7)
        rect(2, 9, 7, 14)
        rect(9, 9, 14, 14)
    elif name == "preview":
        rect(1.5, 3, 14.5, 11)
        poly(6.5, 5.5, 6.5, 9, 10, 7.25, fill=color)
        ln(8, 11, 8, 13.4)
        ln(5.6, 13.8, 10.4, 13.8)
    elif name == "ptz":
        circle(8, 8, 3.1)
        ln(8, 1.4, 8, 4)
        ln(8, 12, 8, 14.6)
        ln(1.4, 8, 4, 8)
        ln(12, 8, 14.6, 8)
    elif name == "traffic":
        ln(1.5, 12.4, 5, 7.4, 8.5, 10, 14.5, 3.8)
        dot(5, 7.4, 1.1)
        dot(8.5, 10, 1.1)
    elif name == "access":
        rect(1.5, 4, 8, 12)
        ln(8.5, 8, 14.2, 8)
        poly(11.6, 5.8, 14.6, 8, 11.6, 10.2, fill=color)
    elif name == "config":
        ln(2, 4, 14, 4)
        box(5, 2.6, 8, 5.4)
        ln(2, 8, 14, 8)
        box(9, 6.6, 12, 9.4)
        ln(2, 12, 14, 12)
        box(3, 10.6, 6, 13.4)
    elif name == "logs":
        rect(3.5, 1.5, 12.5, 14.5)
        ln(6, 5, 10, 5)
        ln(6, 8, 10, 8)
        ln(6, 11, 9, 11)


SERVICE_META = {
    "rtsp": ("RTSP", "实时视频流"),
    "onvif": ("ONVIF", "设备发现与取流"),
    "gb28181": ("GB28181", "国标注册与推流"),
}

LOGS = [
    ("rtsp", "RTSP"),
    ("onvif", "ONVIF"),
    ("gb28181", "GB28181"),
    ("shell", "客户端"),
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
    ("位置能力", "device.position_capability", "bool"),
    ("经度", "device.longitude", "text"),
    ("纬度", "device.latitude", "text"),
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
    ("编码", "codec", "choice", ["h264", "h265"]),
    ("摄像头", "camera", "text"),
    ("麦克风", "microphone", "text"),
    ("音频", "audio.enabled", "bool"),
    ("认证开关", "auth.enabled", "bool"),
    ("认证账号", "auth.username", "text"),
    ("认证密码", "auth.password", "text"),
    ("强制认证", "auth.require", "bool"),
    ("子码流", "sub_stream.enabled", "bool"),
    ("子码流宽", "sub_stream.width", "int"),
    ("子码流高", "sub_stream.height", "int"),
    ("子码流帧率", "sub_stream.fps", "int"),
    ("子码流码率", "sub_stream.bitrate", "int"),
    ("RTSP 认证", "rtsp_auth.enabled", "bool"),
    ("RTSP 账号", "rtsp_auth.username", "text"),
    ("RTSP 密码", "rtsp_auth.password", "text"),
]


# 修改这些键需要重启 RTSP（采集/编码/认证）
RTSP_KEYS = (
    "rtsp_url", "width", "height", "fps", "bitrate", "codec",
    "sub_stream", "rtsp_auth", "camera", "microphone",
)


def log(msg):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "shell.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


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


def fmt_bps(value):
    if value >= 1024 * 1024:
        return f"{value / 1024 / 1024:.2f} MB/s"
    if value >= 1024:
        return f"{value / 1024:.1f} KB/s"
    return f"{value:.0f} B/s"


def fmt_bytes(value):
    value = float(value or 0)
    if value >= 1024 ** 3:
        return f"{value / 1024 ** 3:.2f} GB"
    if value >= 1024 ** 2:
        return f"{value / 1024 ** 2:.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.1f} KB"
    return f"{value:.0f} B"


def load_brand_logo(target):
    """按目标尺寸挑最接近的 logo PNG。"""
    best = None
    for size in (20, 24, 28, 32, 40, 64):
        path = os.path.join(ASSETS_DIR, f"logo-{size}.png")
        if not os.path.exists(path):
            continue
        if best is None or abs(size - target) < abs(best[0] - target):
            best = (size, path)
    if best is None:
        return None
    try:
        return tk.PhotoImage(file=best[1])
    except tk.TclError:
        return None


def load_nav_icon(name, color, target):
    """按目标尺寸挑最接近的菜单图标 PNG。"""
    best = None
    for size in (20, 24):
        path = os.path.join(ASSETS_DIR, "nav", f"{name}-{color}-{size}.png")
        if not os.path.exists(path):
            continue
        if best is None or abs(size - target) < abs(best[0] - target):
            best = (size, path)
    if best is None:
        return None
    try:
        return tk.PhotoImage(file=best[1])
    except tk.TclError:
        return None


def load_ui_icon(name, color, target):
    """按目标尺寸挑最接近的界面图标 PNG。"""
    best = None
    for size in (16, 20, 24, 32, 48):
        path = os.path.join(ASSETS_DIR, "ui", f"{name}-{color}-{size}.png")
        if not os.path.exists(path):
            continue
        if best is None or abs(size - target) < abs(best[0] - target):
            best = (size, path)
    if best is None:
        return None
    try:
        return tk.PhotoImage(file=best[1])
    except tk.TclError:
        return None


def load_spinner_frames(color, target):
    """加载 12 帧旋转动画。"""
    size = 20 if target <= 22 else 24
    frames = []
    for index in range(12):
        path = os.path.join(
            ASSETS_DIR, "ui", f"spinner-{color}-{size}-{index}.png")
        try:
            frames.append(tk.PhotoImage(file=path))
        except tk.TclError:
            break
    return frames


class App:
    def __init__(self, root):
        self.root = root
        self.status = None
        self.busy = False
        self.row_busy = set()
        self.stopping = False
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

        self.ptz_speed = 0.6
        self.ptz_preset = tk.StringVar(value="1")

        self.traffic = None
        self.traffic_hist = []

        root.title("CamSimGBS")
        icon_path = os.path.join(ASSETS_DIR, "icon.ico")
        if os.path.exists(icon_path):
            try:
                root.iconbitmap(default=icon_path)
            except tk.TclError:
                pass
        root.configure(bg=BG)
        root.geometry(f"{S(920)}x{S(640)}")
        root.minsize(S(820), S(600))
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Unmap>", self._on_unmap)
        root.bind("<Map>", self._on_map)

        self._build()
        self._center()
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
        brand.pack(fill="x", padx=(S(22), S(4)), pady=(S(18), S(22)))
        brow = tk.Frame(brand, bg=SIDEBAR)
        brow.pack(anchor="w")

        size = S(20)
        logo = load_brand_logo(size)
        if logo is not None:
            self.brand_logo = logo
            mark = tk.Label(brow, image=logo, bg=SIDEBAR, bd=0,
                            highlightthickness=0)
            mark.pack(side="left")
        else:
            k = size / 22.0
            icon = tk.Canvas(brow, width=size, height=size, bg=SIDEBAR,
                             highlightthickness=0, bd=0)
            icon.pack(side="left")
            line = max(1, S(1.6))
            icon.create_rectangle(1 * k, 6 * k, 14 * k, 17 * k,
                                  outline=TEXT, width=line)
            icon.create_polygon(14 * k, 9 * k, 20 * k, 5 * k, 20 * k, 18 * k,
                                14 * k, 14 * k, outline=TEXT, width=line, fill="")
            icon.create_oval(4 * k, 9 * k, 8 * k, 13 * k, outline=TEXT,
                             width=max(1, S(1.2)))

        tk.Label(brow, text="CamSimGBS", bg=SIDEBAR, fg=TEXT,
                 font=(FONT, 10, "bold"), anchor="w").pack(
            side="left", padx=(S(6), S(0)))
        tk.Label(brow, text=f"v{APP_VERSION}", bg=SIDEBAR, fg=MUTED,
                 font=(FONT, 8)).pack(side="left", padx=(S(4), S(0)),
                                      pady=(S(2), S(0)))

        self.nav = {}
        nav_items = [
            ("overview", "概览"),
            ("preview", "预览"),
            ("ptz", "云台"),
            ("traffic", "链路"),
            ("access", "接入"),
            ("config", "配置"),
            ("logs", "日志"),
        ]
        # 菜单铺满侧栏宽度，图标与文字左对齐，避免两侧大片空白
        navbox = tk.Frame(self.sidebar, bg=SIDEBAR)
        navbox.pack(fill="x")
        for name, label in nav_items:
            item = tk.Frame(navbox, bg=SIDEBAR)
            item.pack(fill="x")
            bar = tk.Frame(item, width=S(3), bg=SIDEBAR)
            bar.pack(side="left", fill="y")
            icon_size = S(16)
            dark = load_nav_icon(name, "dark", icon_size)
            accent = load_nav_icon(name, "accent", icon_size)
            if dark is not None:
                icon = tk.Label(item, image=dark, bg=SIDEBAR, bd=0,
                                highlightthickness=0)
                icon.pack(side="left", padx=(S(19), S(9)))
            else:
                icon = tk.Canvas(item, width=icon_size, height=icon_size,
                                 bg=SIDEBAR, highlightthickness=0, bd=0)
                icon.pack(side="left", padx=(S(19), S(9)))
                draw_nav_icon(icon, name, TEXT, icon_size)
            lbl = tk.Label(item, text=label, bg=SIDEBAR, fg=TEXT, anchor="w",
                           font=(FONT, 10), pady=S(8), cursor="hand2")
            lbl.pack(side="left", fill="x", expand=True)
            for widget in (item, icon, lbl):
                widget.bind("<Button-1>", lambda e, n=name: self.show_page(n))
                widget.bind("<Enter>", lambda e, n=name: self._nav_hover(n, True))
                widget.bind("<Leave>", lambda e, n=name: self._nav_hover(n, False))
            self.nav[name] = {"frame": item, "bar": bar, "label": lbl,
                              "icon": icon, "image": dark,
                              "icons": {"dark": dark, "accent": accent or dark}}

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
        item = self.nav[name]
        item["frame"].config(bg=bg)
        item["label"].config(bg=bg)
        item["icon"].config(bg=bg)

    def _nav_active(self, name):
        for key, item in self.nav.items():
            active = key == name
            bg = SIDEBAR_ACTIVE if active else SIDEBAR
            item["frame"].config(bg=bg)
            item["label"].config(bg=bg, fg=ACCENT if active else TEXT,
                                 font=(FONT, 10, "bold" if active else "normal"))
            item["icon"].config(
                bg=bg,
                image=item["icons"]["accent" if active else "dark"])
            item["bar"].config(bg=ACCENT if active else bg)

    def _build_pages(self):
        self.pages = {
            "overview": self._page_overview(),
            "preview": self._page_preview(),
            "ptz": self._page_ptz(),
            "traffic": self._page_traffic(),
            "access": self._page_access(),
            "config": self._page_config(),
            "logs": self._page_logs(),
        }

    def show_page(self, name):
        if name not in self.pages:
            return
        if self.page == "preview" and name != "preview":
            self.stop_preview()
        if self.page == "ptz" and name != "ptz":
            self.stop_ptz_move()
        for page in self.pages.values():
            page.pack_forget()
        self.pages[name].pack(fill="both", expand=True)
        self.page = name
        self._nav_active(name)
        if name == "preview":
            self.start_preview()
        if name == "traffic":
            self._render_traffic()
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

    def _button(self, parent, text, cmd, primary=False, width=None,
                kind=None, padx=14, pady=5,
                press_command=None, release_command=None, icon=None):
        return FlatButton(
            parent, text, cmd,
            kind=kind or ("primary" if primary else "secondary"),
            width=width, padx=padx, pady=pady,
            press_command=press_command,
            release_command=release_command,
            icon=icon,
        )

    # ---------------- 提示条 ----------------

    def _hint_bar(self, parent, pady=(10, 0)):
        bar = tk.Frame(parent, bg=BG)
        bar.pack(fill="x", pady=(S(pady[0]), S(pady[1])))
        icon = tk.Label(bar, bg=BG, bd=0, highlightthickness=0)
        icon.pack(side="left", padx=(S(0), S(6)))
        text = tk.Label(bar, text="", bg=BG, fg=MUTED, font=(FONT, 8),
                        anchor="w")
        text.pack(side="left", fill="x", expand=True)
        return {"frame": bar, "icon": icon, "text": text}

    def _set_hint(self, text, kind="info", bar=None):
        bar = bar or self.hint
        colors = {"info": MUTED, "ok": OK, "error": BAD}
        names = {"ok": ("check", "success"), "error": ("cross", "danger")}
        bar["text"].config(text=text, fg=colors.get(kind, MUTED))
        pair = names.get(kind)
        if pair:
            image = load_ui_icon(pair[0], pair[1], S(12))
            bar["icon"].config(image=image)
            bar["icon"].image = image
        else:
            bar["icon"].config(image="")
            bar["icon"].image = None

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

            btn = FlatButton(
                grid, "启动", command=lambda k=key: self.on_toggle(k),
                kind="secondary", width=5, font_size=8, padx=10, pady=3,
            )
            btn.grid(row=idx, column=4, sticky="e")
            self.svc_rows[key] = {"dot": dot, "state": state, "detail": detail,
                                  "btn": btn}

        actions = tk.Frame(p, bg=BG)
        actions.pack(fill="x", pady=(S(14), S(0)))
        self.btn_start_all = self._button(actions, "启动全部", self.on_start_all, primary=True)
        self.btn_start_all.pack(side="left")
        self.btn_stop_all = self._button(actions, "停止全部", self.on_stop_all,
                                         kind="danger")
        self.btn_stop_all.pack(side="left", padx=S(8))

        info = self._card(p, pady=(16, 0))
        row = tk.Frame(info, bg=CARD)
        row.pack(fill="x", padx=S(16), pady=S(12))
        self.info_ip = self._info_item(row, "本机地址", "-")
        self.info_run = self._info_item(row, "设备时间", "-")
        self.info_ver = self._info_item(row, "运行模式", "本地直连")

        self.hint = self._hint_bar(p, pady=(10, 0))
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

    # ---------------- 云台 ----------------

    def _page_ptz(self):
        page = self._page()
        p = page.inner
        self._heading(p, "云台控制", "先选协议，按住方向键连续转动，松开即停。")

        seg = tk.Frame(p, bg=BG)
        seg.pack(fill="x", pady=(S(12), S(0)))
        self.ptz_proto = "onvif"
        self.ptz_tabs = {}
        for key, label in (("onvif", "ONVIF"), ("gb28181", "GB28181")):
            btn = FlatButton(
                seg, label, kind="segment", padx=18, pady=5,
                command=lambda k=key: self.set_ptz_proto(k))
            btn.pack(side="left", padx=(S(0), S(6)))
            self.ptz_tabs[key] = btn
        self.ptz_state = tk.Label(seg, text="", bg=BG, fg=MUTED, font=(MONO, 8))
        self.ptz_state.pack(side="right")

        body = tk.Frame(p, bg=BG)
        body.pack(fill="both", expand=True, pady=(S(12), S(0)))
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=2)
        body.rowconfigure(0, weight=1)

        left = tk.Frame(body, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        left.grid(row=0, column=0, sticky="nsew", padx=(S(0), S(10)))
        pad = tk.Frame(left, bg=CARD)
        pad.pack(pady=(S(14), S(6)), expand=True)
        cells = [
            ("arrow-ul", -0.7, 0.7), ("arrow-u", 0.0, 1.0), ("arrow-ur", 0.7, 0.7),
            ("arrow-l", -1.0, 0.0), ("stop", 0.0, 0.0), ("arrow-r", 1.0, 0.0),
            ("arrow-dl", -0.7, -0.7), ("arrow-d", 0.0, -1.0), ("arrow-dr", 0.7, -0.7),
        ]
        for idx, (icon_name, dx, dy) in enumerate(cells):
            row, col = divmod(idx, 3)
            is_stop = icon_name == "stop"
            btn = FlatButton(
                pad, "", icon=icon_name,
                icon_color="danger" if is_stop else "dark",
                icon_size=S(20), padx=18, pady=8,
                kind="danger" if is_stop else "secondary",
                command=self.stop_ptz_move if is_stop else None,
                press_command=None if is_stop else (
                    lambda x=dx, y=dy: self.ptz_move(x, y)),
                release_command=None if is_stop else self.stop_ptz_move,
            )
            btn.grid(row=row, column=col, padx=S(3), pady=S(3))

        speed = tk.Frame(left, bg=CARD)
        speed.pack(side="bottom", fill="x", padx=S(16), pady=(S(4), S(14)))
        tk.Label(speed, text="速度", bg=CARD, fg=MUTED, font=(FONT, 8)).pack(side="left")
        self.ptz_speed_var = tk.DoubleVar(value=self.ptz_speed)
        tk.Scale(
            speed, from_=0.1, to=1.0, resolution=0.1, orient="horizontal",
            variable=self.ptz_speed_var, showvalue=True, bg=CARD, fg=TEXT,
            troughcolor="#e6e9ed", highlightthickness=0, bd=0,
            font=(FONT, 8), length=S(210), command=self._set_ptz_speed,
        ).pack(side="left", padx=(S(8), S(0)))

        right = tk.Frame(body, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        right.grid(row=0, column=1, sticky="nsew")
        tk.Label(right, text="变倍", bg=CARD, fg=MUTED, font=(FONT, 8),
                 anchor="w").pack(fill="x", padx=S(16), pady=(S(14), S(4)))
        zoom = tk.Frame(right, bg=CARD)
        zoom.pack(fill="x", padx=S(16))
        for label, dz in (("放大", 1.0), ("缩小", -1.0)):
            btn = FlatButton(
                zoom, label, kind="secondary", pady=5,
                press_command=lambda z=dz: self.ptz_zoom(z),
                release_command=self.stop_ptz_move,
            )
            btn.pack(side="left", fill="x", expand=True, padx=(0, S(6)))

        tk.Frame(right, bg=LINE, height=1).pack(fill="x", padx=S(16), pady=S(12))
        tk.Label(right, text="预置位", bg=CARD, fg=MUTED, font=(FONT, 8),
                 anchor="w").pack(fill="x", padx=S(16))
        prow = tk.Frame(right, bg=CARD)
        prow.pack(fill="x", padx=S(16), pady=(S(6), S(0)))
        tk.Label(prow, text="编号", bg=CARD, fg=MUTED, font=(FONT, 8)).pack(side="left")
        tk.Spinbox(
            prow, from_=1, to=255, width=5, textvariable=self.ptz_preset,
            relief="flat", bg="#f7f8fa", fg=TEXT, font=(MONO, 9),
            highlightthickness=1, highlightbackground=LINE, buttonbackground="#eef1f4",
        ).pack(side="left", padx=(S(8), S(0)), ipady=S(3))

        acts = tk.Frame(right, bg=CARD)
        acts.pack(fill="x", padx=S(16), pady=(S(8), S(4)))
        for label, action in (("设置", "set"), ("调用", "goto"), ("删除", "remove")):
            self._button(
                acts, label, lambda a=action: self.ptz_preset_action(a)
            ).pack(side="left", padx=(S(0), S(6)))

        self.ptz_presets_lbl = tk.Label(
            right, text="已保存：-", bg=CARD, fg=MUTED, font=(FONT, 8),
            anchor="w", wraplength=S(240), justify="left")
        self.ptz_presets_lbl.pack(fill="x", padx=S(16), pady=(S(6), S(0)))

        tk.Frame(right, bg=LINE, height=1).pack(fill="x", padx=S(16), pady=S(12))
        self.ptz_detail = tk.Label(
            right, text="", bg=CARD, fg=MUTED,
            font=(MONO, 8), anchor="w", justify="left")
        self.ptz_detail.pack(fill="x", padx=S(16), pady=(S(0), S(10)))

        self.ptz_hint = tk.Label(p, text="ONVIF 直接调用 8000 端口的 PTZ 服务；"
                                        "GB28181 通过设备端本地控制口转发。",
                                 bg=BG, fg=MUTED, font=(FONT, 8), anchor="w")
        self.ptz_hint.pack(fill="x", pady=(S(8), S(0)))
        self.set_ptz_proto("onvif", stop=False)
        return page

    def set_ptz_proto(self, key, stop=True):
        self.ptz_proto = key
        for name, btn in self.ptz_tabs.items():
            btn.set_selected(name == key)
        if stop:
            self.stop_ptz_move()
        self._render_ptz_state()

    def _set_ptz_speed(self, _value):
        try:
            self.ptz_speed = float(self.ptz_speed_var.get())
        except (tk.TclError, ValueError):
            self.ptz_speed = 0.6

    def _ptz_soap(self, action, inner):
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<env:Envelope xmlns:env="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:tt="http://www.onvif.org/ver10/schema" '
            'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
            f"<env:Body><tptz:{action}>{inner}</tptz:{action}></env:Body>"
            "</env:Envelope>"
        )
        req = urllib.request.Request(
            ONVIF_PTZ_URL, data=body.encode("utf-8"),
            headers={
                "Content-Type": "application/soap+xml; charset=utf-8",
                "SOAPAction": f"http://www.onvif.org/ver20/ptz/wsdl/{action}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            return resp.read().decode("utf-8", "ignore")

    def _gb_control(self, payload):
        with socket.create_connection(GB_CONTROL, timeout=4) as s:
            s.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
            s.settimeout(4)
            return s.recv(8192).decode("utf-8", "ignore")

    def _ptz_async(self, fn, ok_text):
        self.ptz_hint.config(text="发送中…")

        def work():
            try:
                result = fn()
                self.root.after(0, lambda: self.ptz_hint.config(
                    text=f"{ok_text}  {result}".strip()))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=exc: self.ptz_hint.config(
                    text=f"云台指令失败：{e}"))
            self.root.after(0, self._render_ptz_state)

        threading.Thread(target=work, daemon=True).start()

    def ptz_move(self, dx, dy):
        speed = self.ptz_speed
        if self.ptz_proto == "onvif":
            x = dx * speed
            y = dy * speed
            inner = (
                "<tptz:ProfileToken>Profile_Main</tptz:ProfileToken>"
                "<tptz:Velocity>"
                f'<tt:PanTilt x="{x:.3f}" y="{y:.3f}" '
                'space="http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace"/>'
                f'<tt:Zoom x="0" '
                'space="http://www.onvif.org/ver10/tptz/ZoomSpaces/VelocityGenericSpace"/>'
                "</tptz:Velocity>"
            )
            self._ptz_async(lambda: "ONVIF 已接受"
                            if "Fault" not in self._ptz_soap("ContinuousMove", inner)
                            else "ONVIF 返回错误",
                            f"ONVIF 移动 x={x:.2f} y={y:.2f}")
        else:
            name = self._dir_name(dx, dy)
            self._ptz_async(
                lambda: self._gb_control({"cmd": "ptz", "direction": name,
                                          "speed": int(round(speed * 255))}),
                f"GB28181 {name}")

    def _dir_name(self, dx, dy):
        if dx == 0 and dy == 0:
            return "stop"
        if dx < 0 and dy > 0:
            return "up-left"
        if dx > 0 and dy > 0:
            return "up-right"
        if dx < 0 and dy < 0:
            return "down-left"
        if dx > 0 and dy < 0:
            return "down-right"
        if dy > 0:
            return "up"
        if dy < 0:
            return "down"
        return "left" if dx < 0 else "right"

    def ptz_zoom(self, dz):
        speed = self.ptz_speed
        if self.ptz_proto == "onvif":
            z = dz * speed
            inner = (
                "<tptz:ProfileToken>Profile_Main</tptz:ProfileToken>"
                "<tptz:Velocity>"
                '<tt:PanTilt x="0" y="0" '
                'space="http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace"/>'
                f'<tt:Zoom x="{z:.3f}" '
                'space="http://www.onvif.org/ver10/tptz/ZoomSpaces/VelocityGenericSpace"/>'
                "</tptz:Velocity>"
            )
            self._ptz_async(lambda: self._ptz_soap("ContinuousMove", inner),
                            "ONVIF 变倍")
        else:
            name = "zoom-in" if dz > 0 else "zoom-out"
            self._ptz_async(
                lambda: self._gb_control({"cmd": "ptz", "direction": name,
                                          "speed": int(round(speed * 255))}),
                f"GB28181 {name}")

    def stop_ptz_move(self):
        if not hasattr(self, "ptz_hint"):
            return
        proto = getattr(self, "ptz_proto", "onvif")
        if proto == "onvif":
            inner = ("<tptz:ProfileToken>Profile_Main</tptz:ProfileToken>"
                     "<tptz:PanTilt>true</tptz:PanTilt>"
                     "<tptz:Zoom>true</tptz:Zoom>")
            self._ptz_async(lambda: self._ptz_soap("Stop", inner), "ONVIF 停止")
        else:
            self._ptz_async(
                lambda: self._gb_control({"cmd": "ptz", "direction": "stop"}),
                "GB28181 停止")

    def ptz_preset_action(self, action):
        try:
            index = int(self.ptz_preset.get())
        except (tk.TclError, ValueError):
            self.ptz_hint.config(text="预置位编号需要整数")
            return
        if not 1 <= index <= 255:
            self.ptz_hint.config(text="预置位编号范围 1–255")
            return
        perspective = {
            "set": ("SetPreset", "设置"),
            "goto": ("GotoPreset", "调用"),
            "remove": ("RemovePreset", "删除"),
        }[action]

        if self.ptz_proto == "onvif":
            action_name, label = perspective
            inner = "<tptz:ProfileToken>Profile_Main</tptz:ProfileToken>"
            if action == "set":
                inner += (f"<tptz:PresetName>预置位 {index}</tptz:PresetName>"
                          f"<tptz:PresetToken>{index}</tptz:PresetToken>")
            else:
                inner += f"<tptz:PresetToken>{index}</tptz:PresetToken>"
            self._ptz_async(lambda: self._ptz_soap(action_name, inner),
                            f"ONVIF {label}预置位 {index}")
        else:
            self._ptz_async(
                lambda: self._gb_control({"cmd": "preset", "action": action,
                                          "index": index}),
                f"GB28181 {perspective[1]}预置位 {index}")

    def _render_ptz_state(self):
        if not hasattr(self, "ptz_detail"):
            return
        s = self.status or {}
        ptz = s.get("ptz") or {}
        onvif = ptz.get("onvif") or {}
        gb = ptz.get("gb28181") or {}
        services = s.get("services") or {}

        if onvif:
            line1 = (
                f"ONVIF  pan {onvif.get('pan', 0):+.2f}  "
                f"tilt {onvif.get('tilt', 0):+.2f}  "
                f"zoom {onvif.get('zoom', 0):.2f}"
            )
        else:
            line1 = "ONVIF  未运行或还没有云台指令"

        if gb:
            line3 = (f"国标   {gb.get('action', '-')}  "
                     f"水平 {gb.get('pan', 0):+.2f}  "
                     f"垂直 {gb.get('tilt', 0):+.2f}  "
                     f"变倍 {gb.get('zoom', 0):.2f}")
        else:
            line3 = "国标   未运行或还没有云台指令"

        self.ptz_detail.config(text="\n".join((line1, "", line3)))

        if self.ptz_proto == "onvif":
            presets = onvif.get("presets") or {}
            names = sorted(presets, key=lambda x: int(x)) if presets else []
            label = "ONVIF"
        else:
            presets = gb.get("presets") or {}
            names = sorted(presets, key=int) if presets else []
            label = "国标"
        self.ptz_presets_lbl.config(
            text=f"{label} 已保存：" + (", ".join(names) if names else "无"))

        on = (services.get(self.ptz_proto) or {}).get("running")
        self.ptz_state.config(
            text=f"{self.ptz_proto.upper()} {'在线' if on else '未运行'}",
            fg=OK if on else BAD)

    # ---------------- 预览 ----------------

    def _page_preview(self):
        page = self._page()
        p = page.inner
        self._heading(p, "实时预览", "来自本机 RTSP，切换页面会自动停止拉流。")

        frame = tk.Frame(p, bg=BLACK, highlightbackground=LINE, highlightthickness=1)
        frame.pack(fill="both", expand=True, pady=(S(14), S(0)))

        self.preview_icon = load_ui_icon("camera-off", "empty", S(48))
        self.preview_lbl = tk.Label(
            frame, text="", bg=BLACK, fg="#8b939c", font=(FONT, 10),
            image=self.preview_icon, compound="top", justify="center")
        self.preview_lbl.pack(fill="both", expand=True)
        self.preview_spin_frames = []
        self.preview_spin_index = 0
        self.preview_spin_job = None
        self._preview_empty()

        bar = tk.Frame(p, bg=BG)
        bar.pack(fill="x", pady=(S(10), S(0)))
        self.btn_preview = self._button(bar, "停止预览", self.toggle_preview)
        self.btn_preview.pack(side="left")
        self.preview_info = tk.Label(bar, text="", bg=BG, fg=MUTED, font=(MONO, 8))
        self.preview_info.pack(side="left", padx=S(12))
        return page

    def _preview_empty(self, text="无信号"):
        self._preview_stop_spin()
        self.preview_lbl.config(
            image=self.preview_icon, text=f"\n{text}", compound="top")

    def _preview_loading(self):
        if not self.preview_spin_frames:
            self.preview_spin_frames = load_spinner_frames("muted", S(32))
        self.preview_spin_index = 0
        self.preview_lbl.config(text="\n正在连接 RTSP", compound="top")
        self._preview_spin()

    def _preview_spin(self):
        if not self.preview_spin_frames:
            return
        self.preview_lbl.config(
            image=self.preview_spin_frames[self.preview_spin_index])
        self.preview_spin_index = ((self.preview_spin_index + 1)
                                   % len(self.preview_spin_frames))
        self.preview_spin_job = self.preview_lbl.after(80, self._preview_spin)

    def _preview_stop_spin(self):
        if self.preview_spin_job is not None:
            try:
                self.preview_lbl.after_cancel(self.preview_spin_job)
            except tk.TclError:
                pass
            self.preview_spin_job = None

    def start_preview(self):
        if self.preview_on:
            return
        if not core.tcp_open(8554):
            self._preview_empty("RTSP 未运行\n先启动 RTSP 服务")
            if hasattr(self, "btn_preview"):
                self.btn_preview.config(text="开始预览")
            return
        self.preview_on = True
        self.btn_preview.config(text="停止预览")
        self._preview_loading()
        cmd = [
            paths.ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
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
            self._preview_empty(f"无法启动 ffmpeg\n{exc}")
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
            self._preview_empty()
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
                self._preview_stop_spin()
                self.preview_lbl.config(image=img, text="", compound="top")
                self.preview_info.config(
                    text=f"{img.width()}×{img.height()} · {time.strftime('%H:%M:%S')}"
                )
            except tk.TclError:
                pass
        if self.preview_on:
            self.root.after(60, self._preview_tick)

    # ---------------- 链路流量 ----------------

    def _metric(self, parent, title, value, color):
        box = tk.Frame(parent, bg=CARD)
        box.pack(side="left", padx=(S(0), S(48)))
        tk.Label(box, text=title, bg=CARD, fg=MUTED, font=(FONT, 8),
                 anchor="w").pack(anchor="w")
        lbl = tk.Label(box, text=value, bg=CARD, fg=color,
                       font=(MONO, 14, "bold"), anchor="w")
        lbl.pack(anchor="w", pady=(S(2), S(0)))
        return lbl

    def _page_traffic(self):
        page = self._page()
        p = page.inner
        self._heading(p, "链路流量",
                      "按设备视角统计：上行是设备发出，下行是设备接收，每秒采样。")

        summary = self._card(p, pady=(14, 0))
        row = tk.Frame(summary, bg=CARD)
        row.pack(fill="x", padx=S(16), pady=S(12))
        self.t_up = self._metric(row, "总上行", "0 B/s", ACCENT)
        self.t_down = self._metric(row, "总下行", "0 B/s", "#c77c1f")
        self.t_active = self._metric(row, "活跃通路", "0 / 4", TEXT)

        chart_card = self._card(p, pady=(12, 0))
        head = tk.Frame(chart_card, bg=CARD)
        head.pack(fill="x", padx=S(16), pady=(S(10), S(2)))
        tk.Label(head, text="最近 60 秒", bg=CARD, fg=TEXT,
                 font=(FONT, 9, "bold")).pack(side="left")
        legend = tk.Frame(head, bg=CARD)
        legend.pack(side="right")
        for text, color in (("上行", ACCENT), ("下行", "#c77c1f")):
            tk.Label(legend, text="■", bg=CARD, fg=color,
                     font=("Segoe UI", 8)).pack(side="left", padx=(S(8), S(2)))
            tk.Label(legend, text=text, bg=CARD, fg=MUTED,
                     font=(FONT, 8)).pack(side="left")
        self.traffic_canvas = tk.Canvas(
            chart_card, bg=CARD, height=S(112), highlightthickness=0, bd=0)
        self.traffic_canvas.pack(fill="x", padx=S(14), pady=(S(2), S(10)))
        self.traffic_canvas.bind("<Configure>",
                                 lambda e: self._draw_traffic_chart())

        table = self._card(p, pady=(12, 0))
        grid = tk.Frame(table, bg=CARD)
        grid.pack(fill="x", padx=S(16), pady=(S(8), S(10)))
        widths = [150, 52, 40, 72, 72, 118]
        for idx, width in enumerate(widths):
            grid.columnconfigure(idx, minsize=S(width),
                                 weight=1 if idx in (0, 5) else 0)

        heads = ("通路", "状态", "连接", "上行", "下行", "累计")
        for col, text in enumerate(heads):
            tk.Label(grid, text=text, bg=CARD, fg=MUTED, font=(FONT, 8),
                     anchor="w" if col == 0 else "e").grid(
                row=0, column=col, sticky="we", pady=(S(0), S(4)))

        self.traffic_rows = {}
        for idx, key in enumerate(("capture", "rtsp", "onvif", "gb28181"), start=1):
            name = tk.Frame(grid, bg=CARD)
            name.grid(row=idx, column=0, sticky="w", pady=S(5))
            title = tk.Label(name, text="", bg=CARD, fg=TEXT,
                             font=(FONT, 9, "bold"), anchor="w")
            title.pack(anchor="w")
            detail = tk.Label(name, text="", bg=CARD, fg=MUTED,
                              font=(FONT, 7), anchor="w")
            detail.pack(anchor="w")

            dot = tk.Label(grid, text="●", bg=CARD, fg=IDLE,
                           font=("Segoe UI", 9))
            dot.grid(row=idx, column=1, sticky="w")
            state = tk.Label(grid, text="未运行", bg=CARD, fg=MUTED,
                             font=(FONT, 8), anchor="w")
            state.grid(row=idx, column=1, sticky="w", padx=(S(14), S(0)))
            conns = tk.Label(grid, text="0", bg=CARD, fg=TEXT,
                             font=(MONO, 8), anchor="e")
            conns.grid(row=idx, column=2, sticky="e")
            up = tk.Label(grid, text="0 B/s", bg=CARD, fg=ACCENT,
                          font=(MONO, 8), anchor="e")
            up.grid(row=idx, column=3, sticky="e", padx=(S(0), S(6)))
            down = tk.Label(grid, text="0 B/s", bg=CARD, fg="#c77c1f",
                            font=(MONO, 8), anchor="e")
            down.grid(row=idx, column=4, sticky="e", padx=(S(0), S(6)))
            total = tk.Label(grid, text="↑ 0 B  ↓ 0 B", bg=CARD, fg=MUTED,
                             font=(MONO, 7), anchor="e")
            total.grid(row=idx, column=5, sticky="e")

            self.traffic_rows[key] = {
                "title": title, "detail": detail, "dot": dot,
                "state": state, "conns": conns, "up": up, "down": down,
                "total": total,
            }

        tk.Label(p, text="RTSP 数据来自 MediaMTX 管理口；ONVIF / GB28181 "
                         "由各自服务写入 runtime 目录。",
                 bg=BG, fg=MUTED, font=(FONT, 8), anchor="w").pack(
            fill="x", pady=(S(8), S(0)))
        return page

    def _render_traffic(self):
        t = self.traffic
        if not t or not hasattr(self, "traffic_rows"):
            return
        self.t_up.config(text=fmt_bps(sum(l["up_bps"] for l in t["links"])))
        self.t_down.config(text=fmt_bps(sum(l["down_bps"] for l in t["links"])))
        self.t_active.config(text=f'{t["active"]} / {len(t["links"])}')

        for key, row in self.traffic_rows.items():
            link = next((l for l in t["links"] if l["key"] == key), None)
            if not link:
                continue
            if not link["running"]:
                state, color = "未运行", MUTED
            elif link["active"]:
                state, color = "传输中", OK
            else:
                state, color = "空闲", MUTED

            row["title"].config(text=link["name"])
            row["detail"].config(text=link.get("detail", ""))
            row["dot"].config(fg=color)
            row["state"].config(text=state, fg=color)
            row["conns"].config(text=str(link["conns"]))
            row["up"].config(text=fmt_bps(link["up_bps"]))
            row["down"].config(text=fmt_bps(link["down_bps"]))
            row["total"].config(
                text=f'{fmt_bytes(link["up_total"])} ↑  '
                     f'{fmt_bytes(link["down_total"])} ↓')

        if t.get("at") != getattr(self, "traffic_at", ""):
            self.traffic_at = t.get("at", "")
            self.traffic_hist.append((t["up_bps"], t["down_bps"]))
            if len(self.traffic_hist) > 60:
                del self.traffic_hist[:-60]
        self._draw_traffic_chart()

    def _draw_traffic_chart(self):
        canvas = getattr(self, "traffic_canvas", None)
        if not canvas:
            return
        canvas.delete("all")
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width < 40 or height < 30:
            return

        left, right, top, bottom = 6, 6, 6, 8
        plot_w = width - left - right
        plot_h = height - top - bottom
        for i in range(5):
            y = top + plot_h * i / 4
            canvas.create_line(left, y, width - right, y,
                               fill=LINE if i in (0, 4) else "#eef0f3")

        hist = self.traffic_hist
        if len(hist) < 2:
            if not hasattr(self, "_chart_empty_icon"):
                self._chart_empty_icon = load_ui_icon("empty", "empty", S(28))
            canvas.create_image(width / 2, height / 2 - S(10),
                                image=self._chart_empty_icon)
            canvas.create_text(width / 2, height / 2 + S(16),
                               text="等待数据", fill=MUTED, font=(FONT, 8))
            return

        peak = max(max(up, down) for up, down in hist)
        peak = max(peak, 1024.0)

        def points(index):
            out = []
            for i, pair in enumerate(hist):
                x = left + plot_w * i / (len(hist) - 1)
                y = top + plot_h * (1 - pair[index] / peak)
                out.extend((x, y))
            return out

        canvas.create_line(*points(0), fill=ACCENT, width=2)
        canvas.create_line(*points(1), fill="#c77c1f", width=2)
        canvas.create_text(left + 2, top + 1, text=f"峰值 {fmt_bps(peak)}",
                           fill=MUTED, font=(MONO, 7), anchor="nw")

    # ---------------- 接入信息 ----------------

    def _page_access(self):
        page = self._page()
        p = page.inner
        self._heading(p, "接入信息", "把地址填到上级平台，或直接复制给联调同事。")

        card = self._card(p)
        self.access_vars = {}
        rows = [
            ("rtsp", "RTSP", "rtsp://{ip}:8554/live"),
            ("sub", "副码流", "rtsp://{ip}:8554/live_sub"),
            ("onvif", "ONVIF", "http://{ip}:8000/onvif/device_service"),
            ("events", "事件", "http://{ip}:8000/onvif/events_service"),
            ("snapshot", "快照", "http://{ip}:8000/snapshot.jpg"),
            ("user", "ONVIF 账号", ""),
            ("pass", "ONVIF 密码", ""),
        ]
        for idx, (key, label, tmpl) in enumerate(rows):
            if idx:
                tk.Frame(card, bg=LINE, height=1).pack(fill="x", padx=S(16))
            row = tk.Frame(card, bg=CARD)
            row.pack(fill="x", padx=S(16), pady=S(9))
            tk.Label(row, text=label, bg=CARD, fg=MUTED, width=12, anchor="w",
                     font=(FONT, 9)).pack(side="left", padx=(0, S(6)))
            var = tk.StringVar()
            entry = tk.Entry(row, textvariable=var, relief="flat", bd=0,
                             bg="#f7f8fa", fg=TEXT, font=(MONO, 9),
                             highlightthickness=1, highlightbackground=LINE,
                             readonlybackground="#f7f8fa")
            entry.insert(0, self._access_value(key, "-"))
            entry.config(state="readonly")
            entry.pack(side="left", fill="x", expand=True, ipady=S(4))
            self._button(row, "复制", lambda v=var: self.copy(v.get()),
                         padx=10, pady=3, icon="copy").pack(
                side="left", padx=(S(8), S(0)))
            self.access_vars[key] = (var, entry)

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

        self._button(p, "复制国标接入参数", self.copy_gb, primary=True,
                     icon="copy").pack(anchor="w", pady=(S(12), S(0)))

        tip = tk.Label(
            p,
            text="提示：ONVIF 默认账号见上，错误凭据会被拒绝；"
                 "RTSP 认证与国标密码在配置页开启。",
            bg=BG, fg=MUTED, font=(FONT, 8), anchor="w")
        tip.pack(fill="x", pady=(S(10), S(0)))
        return page

    def _access_value(self, key, ip):
        """接入页各项的展示值，随配置变化。"""
        cfg = getattr(self, "_onvif_cfg_cache", None)
        if cfg is None:
            try:
                cfg = core.onvif_config()
            except Exception:  # noqa: BLE001
                cfg = {}
        ra = cfg.get("rtsp_auth") or {}
        prefix = ""
        if ra.get("enabled") and ra.get("username"):
            prefix = (f"{urllib.parse.quote(str(ra['username']), safe='')}:"
                      f"{urllib.parse.quote(str(ra.get('password', '')), safe='')}@")
        if key == "rtsp":
            return f"rtsp://{prefix}{ip}:8554/live"
        if key == "sub":
            return f"rtsp://{prefix}{ip}:8554/live_sub"
        if key == "onvif":
            return f"http://{ip}:8000/onvif/device_service"
        if key == "events":
            return f"http://{ip}:8000/onvif/events_service"
        if key == "snapshot":
            return f"http://{ip}:8000/snapshot.jpg"
        if key == "user":
            return str((cfg.get("auth") or {}).get("username", ""))
        if key == "pass":
            return str((cfg.get("auth") or {}).get("password", ""))
        return ""

    def copy(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._set_hint(f"已复制：{text}", "ok")

    def open_logs(self):
        os.makedirs(LOG_DIR, exist_ok=True)
        os.startfile(LOG_DIR)

    def copy_gb(self):
        s = self.status or {}
        svc = (s.get("services") or {}).get("gb28181") or {}
        text = (
            f"平台 {svc.get('server', '')}，"
            f"设备ID {svc.get('device_id', '')}，"
            f"通道ID {svc.get('channel_id', '')}"
        )
        self.copy(text)

    # ---------------- 配置 ----------------

    def _page_config(self):
        page = self._page()
        p = page.inner
        self._heading(p, "配置", "修改后保存，部分参数需要重启对应服务才会生效。")

        seg = tk.Frame(p, bg=BG)
        seg.pack(fill="x", pady=(S(14), S(0)))
        self.cfg_tabs = {}
        for key, label in (("gb28181", "GB28181"), ("onvif", "ONVIF")):
            btn = FlatButton(
                seg, label, kind="segment", padx=16, pady=5,
                command=lambda k=key: self._load_config(k))
            btn.pack(side="left", padx=(S(0), S(6)))
            self.cfg_tabs[key] = btn

        # 参数区两列铺满，字段数量按默认窗口高度设计，不放滚动条
        holder = tk.Frame(p, bg=BG)
        holder.pack(fill="both", expand=True, pady=(S(12), S(0)))
        holder.grid_columnconfigure(0, weight=1, uniform="cfg")
        holder.grid_columnconfigure(1, weight=1, uniform="cfg")
        self.config_holder = holder

        bottom = tk.Frame(p, bg=BG)
        bottom.pack(fill="x", pady=(S(10), S(0)))
        self.btn_save = self._button(bottom, "保存配置", self.save_config,
                                     primary=True, icon="save")
        self.btn_save.pack(side="left")
        self.cfg_hint = tk.Label(bottom, text="", bg=BG, fg=MUTED, font=(FONT, 8))
        self.cfg_hint.pack(side="left", padx=S(12))
        return page

    def _load_config(self, which):
        for key, btn in self.cfg_tabs.items():
            btn.set_selected(key == which)
        self.current_cfg = which
        for child in self.config_holder.winfo_children():
            child.destroy()
        self.cfg_hint.config(text="加载中…")

        def work():
            try:
                data = core.load_json(f"{which}.json", {}) or {}
                self.root.after(0, lambda: self._render_form(which, data))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=exc: self.cfg_hint.config(
                    text=f"加载失败：{e}"))

        threading.Thread(target=work, daemon=True).start()

    def _choice_options(self, path, values):
        if path == "codec":
            return [("H.264", "h264"), ("H.265", "h265")]
        return [(str(item), str(item)) for item in values]

    def _render_form(self, which, data):
        if which != getattr(self, "current_cfg", None):
            return
        self.form_data[which] = data
        fields = GB_FIELDS if which == "gb28181" else ONVIF_FIELDS
        holder = self.config_holder
        for col in (0, 1):
            holder.grid_columnconfigure(col, weight=1, uniform="cfg")
        vars_ = {}
        for idx, spec in enumerate(fields):
            label, path, kind = spec[0], spec[1], spec[2]
            col = idx % 2
            row = tk.Frame(holder, bg=BG)
            row.grid(row=idx // 2, column=col, sticky="ew",
                     padx=(S(0), S(8)) if col == 0 else (S(8), S(0)),
                     pady=S(2))
            tk.Label(row, text=label, bg=BG, fg=MUTED, width=10, anchor="w",
                     font=(FONT, 9)).pack(side="left")
            val = get_path(data, path)

            if kind == "bool":
                val = "true" if bool(val) else "false"
                widget = SelectBox(
                    row, val, [("开启", "true"), ("关闭", "false")])
                widget.pack(side="left", fill="x", expand=True)
            elif kind == "choice":
                widget = SelectBox(
                    row, val, self._choice_options(path, spec[3]))
                widget.pack(side="left", fill="x", expand=True)
            else:
                widget = tk.StringVar(value=str(val))
                entry = tk.Entry(row, textvariable=widget, relief="flat", bd=0,
                                 bg="#ffffff", fg=TEXT, font=(MONO, 9),
                                 highlightthickness=1,
                                 highlightbackground="#d9dde2",
                                 highlightcolor=ACCENT, insertbackground=TEXT)
                entry.pack(side="left", fill="x", expand=True, ipady=S(3))

            vars_[path] = (widget, kind)
        self.forms[which] = vars_
        self.cfg_hint.config(text=f"已加载 {which}.json")

    def _affected_services(self, which, old, new):
        """判断保存后哪些服务需要重启。"""
        if (old or {}) == (new or {}):
            return []
        if which == "gb28181":
            return ["gb28181"]
        services = ["onvif"]
        if any((old or {}).get(key) != (new or {}).get(key)
               for key in RTSP_KEYS):
            services.append("rtsp")
        # RTSP 账号同时被国标拉流使用，变了要一起重启
        if (old or {}).get("rtsp_auth") != (new or {}).get("rtsp_auth"):
            services.append("gb28181")
        return services

    def _after_save(self, which, old, new):
        self.btn_save.stop_loading()
        services = self._affected_services(which, old, new)
        if not services:
            self.cfg_hint.config(text="已保存，配置没有变化。", fg=OK)
            return
        status = self.status or {}
        running = {key for key, item in (status.get("services") or {}).items()
                   if item.get("running")}
        targets = [item for item in services if item in running]
        if not targets:
            self.cfg_hint.config(text="已保存，服务启动后生效。", fg=OK)
            return
        names = "、".join(SERVICE_META[item][0] for item in targets)
        self.cfg_hint.config(text=f"已保存，{names} 需要重启后生效。", fg=OK)
        if messagebox.askyesno(
                "CamSimGBS",
                f"配置已保存。\n\n是否立即重启 {names} 让配置生效？\n"
                "重启期间对应服务会短暂中断。",
                parent=self.root):
            self._restart_services(targets)

    def _restart_services(self, services):
        names = "、".join(SERVICE_META[item][0] for item in services)
        self.btn_save.set_loading("重启中", "white")
        self.cfg_hint.config(text=f"正在重启 {names}…", fg=MUTED)

        def work():
            errors = []
            for name in services:
                try:
                    core.restart_service(name)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{name}: {exc}")
            time.sleep(1)
            core.invalidate_status()
            try:
                self.status = core.status(force=True)
            except Exception:  # noqa: BLE001
                pass

            def done():
                self.btn_save.stop_loading()
                if errors:
                    self.cfg_hint.config(
                        text="部分服务重启失败：" + "；".join(errors), fg=BAD)
                else:
                    self.cfg_hint.config(
                        text=f"{names} 已重启，配置已生效。", fg=OK)

            self.root.after(0, done)

        threading.Thread(target=work, daemon=True).start()

    def save_config(self):
        which = getattr(self, "current_cfg", None)
        if not which or which not in self.forms:
            return
        old = self.form_data.get(which) or {}
        data = json.loads(json.dumps(old))
        for path, (var, kind) in self.forms[which].items():
            raw = var.get().strip()
            if kind == "int":
                try:
                    value = int(raw) if raw else 0
                except ValueError:
                    self.cfg_hint.config(text=f"{path} 需要整数")
                    return
            elif kind == "bool":
                value = raw == "true"
            else:
                value = raw
            set_path(data, path, value)

        self.btn_save.set_loading("保存中")
        self.cfg_hint.config(text="保存中…", fg=MUTED)

        def work():
            try:
                core.save_json(f"{which}.json", data)
                core.invalidate_status()
                self._cfg_cache_at = 0.0
                self.root.after(0, lambda: self._after_save(which, old, data))
            except Exception as exc:  # noqa: BLE001
                def failed(err=exc):
                    self.btn_save.stop_loading()
                    self.cfg_hint.config(text=f"保存失败：{err}", fg=BAD)
                self.root.after(0, failed)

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
            btn = FlatButton(
                bar, label, kind="segment", padx=12, pady=5,
                command=lambda k=key: self.set_log(k))
            btn.pack(side="left", padx=(S(0), S(6)))
            self.log_tabs[key] = btn

        self.auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text="自动刷新", variable=self.auto_var,
                       bg=BG, fg=TEXT, activebackground=BG, selectcolor="#ffffff",
                       font=(FONT, 9)).pack(side="left", padx=(S(8), S(0)))
        self._button(bar, "清空显示", self.clear_log, icon="trash").pack(side="right")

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
            btn.set_selected(key == name)

    def clear_log(self):
        self.log_cache = ""
        self.log_text.delete("1.0", "end")

    def _fetch_log(self):
        name = self.log_name
        try:
            text = core.tail_log(name)
            if name == self.log_name:
                self.log_cache = text
                self.log_seq += 1
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 轮询 ----------------

    def _start_poll(self):
        def loop():
            while not self.stopping:
                try:
                    self.status = core.status()
                except Exception as exc:  # noqa: BLE001
                    log(f"status failed: {exc}")
                    self.status = None
                try:
                    self.traffic = core.traffic()
                except Exception as exc:  # noqa: BLE001
                    log(f"traffic failed: {exc}")
                    self.traffic = None
                time.sleep(1)

        threading.Thread(target=loop, daemon=True).start()

    def _tick(self):
        if self.minimized:
            self.root.after(600, self._tick)
            return
        self._render_status()
        if self.page == "traffic":
            self._render_traffic()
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
            self.side_state.config(text="状态读取失败", fg=BAD)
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
        self.root.title(f"CamSimGBS — {running}/3 运行中")
        if self.tray:
            tip = f"CamSimGBS — {running}/3 运行中"
            if tip != self._last_tip:
                self.tray.set_tip(tip)
                self._last_tip = tip
        self.info_ip.config(text=ip)
        self.info_run.config(text=s.get("time", "-"))
        self.info_ver.config(text="本地直连")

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
                                  state="disabled" if self.busy else "normal")
                row["btn"].set_kind("danger" if on else "secondary")

        if time.time() - getattr(self, "_cfg_cache_at", 0.0) > 3:
            self._cfg_cache_at = time.time()
            try:
                self._onvif_cfg_cache = core.onvif_config()
            except Exception:  # noqa: BLE001
                self._onvif_cfg_cache = {}
        for key, (var, entry) in self.access_vars.items():
            text = self._access_value(key, ip)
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
        self._render_ptz_state()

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
        if not busy:
            for btn in (self.btn_start_all, self.btn_stop_all):
                btn.stop_loading()
            for key, row in self.svc_rows.items():
                if key not in self.row_busy:
                    row["btn"].stop_loading()
        self.btn_start_all.config(state=state)
        self.btn_stop_all.config(state=state)
        for row in self.svc_rows.values():
            row["btn"].config(state=state)
        self._set_hint(hint)

    def _row_busy(self, key, busy, text="启动中"):
        btn = self.svc_rows[key]["btn"]
        if busy:
            self.row_busy.add(key)
            btn.set_loading(text)
        else:
            self.row_busy.discard(key)
            btn.stop_loading()
            btn.config(state="normal")

    def on_toggle(self, key):
        if self.busy or key in self.row_busy:
            return
        svc = ((self.status or {}).get("services") or {}).get(key) or {}
        running = bool(svc.get("running"))
        action = "停止" if running else "启动"
        self._row_busy(key, True, "停止中" if running else "启动中")

        def work():
            try:
                if running:
                    core.stop_service(key)
                else:
                    core.start_service(key)
                time.sleep(1)
                core.invalidate_status()
                self.status = core.status(force=True)
            except Exception as exc:  # noqa: BLE001
                log(f"toggle {key} failed: {exc}")
                self.root.after(0, lambda e=exc: self._set_hint(
                    f"操作失败：{e}", "error"))
            finally:
                self.root.after(0, lambda: self._row_busy(key, False))

        self._set_hint(f"正在{action} {SERVICE_META[key][0]}…")
        threading.Thread(target=work, daemon=True).start()

    def _run_all(self, action):
        if self.busy:
            return
        self._set_busy(True, f"正在{action}全部服务…")
        button = self.btn_start_all if action == "启动" else self.btn_stop_all
        button.set_loading(f"{action}中",
                           color="white" if action == "启动" else "muted")

        def work():
            order = ("rtsp", "onvif", "gb28181") if action == "启动" else ("gb28181", "onvif", "rtsp")
            for key in order:
                try:
                    if action == "启动":
                        core.start_service(key)
                    else:
                        core.stop_service(key)
                except Exception as exc:  # noqa: BLE001
                    log(f"{action} {key} failed: {exc}")
                time.sleep(0.8)
            time.sleep(2)
            core.invalidate_status()
            try:
                self.status = core.status(force=True)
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
            icon = make_icon(os.path.join(ASSETS_DIR, "icon.ico"))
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
            self.stop_ptz_move()
            time.sleep(0.3)
            for key in ("gb28181", "onvif", "rtsp"):
                try:
                    core.stop_service(key)
                except Exception as exc:  # noqa: BLE001
                    log(f"stop {key} failed: {exc}")
            if self.tray:
                try:
                    self.tray.remove()
                except Exception:  # noqa: BLE001
                    pass
            log("app exit, services stopped")
            self.root.after(0, self.root.destroy)

        threading.Thread(target=work, daemon=True).start()


def single_instance():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", LOCK_PORT))
        sock.listen(1)
        return sock
    except OSError:
        return None


def selftest():
    try:
        print(json.dumps(core.status(force=True), ensure_ascii=False, indent=2))
    except Exception as exc:  # noqa: BLE001
        print("status failed:", exc)


def run_service(name):
    """打包后由 exe 自调，在独立进程里运行单个协议服务。"""
    if name == "onvif":
        from onvif import onvif_server
        onvif_server.main()
        return True
    if name == "gb28181":
        from gb28181 import device
        device.main()
        return True
    return False


def start_all():
    for name in ("rtsp", "onvif", "gb28181"):
        try:
            core.start_service(name)
            core.log(f"[cli] start {name} ok")
        except Exception as exc:  # noqa: BLE001
            core.log(f"[cli] start {name} failed: {exc}")


def stop_all():
    for name in ("rtsp", "onvif", "gb28181"):
        try:
            core.stop_service(name)
            core.log(f"[cli] stop {name} ok")
        except Exception as exc:  # noqa: BLE001
            core.log(f"[cli] stop {name} failed: {exc}")


def main():
    # 命令行兜底：供脚本和打包自检使用，不占界面入口
    if "--start-all" in sys.argv:
        start_all()
        return
    if "--stop-all" in sys.argv:
        stop_all()
        return

    if "--service" in sys.argv:
        idx = sys.argv.index("--service")
        name = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else ""
        if not name:
            print("--service 需要 onvif 或 gb28181", file=sys.stderr)
            sys.exit(2)
        try:
            if run_service(name):
                return
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            print(f"服务 {name} 启动失败: {exc}", file=sys.stderr)
            sys.exit(1)
        print(f"未知服务: {name}", file=sys.stderr)
        sys.exit(2)

    if "--selftest" in sys.argv:
        selftest()
        return

    lock = single_instance()
    if lock is None:
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo("CamSimGBS", "已有一个模拟器窗口在运行。")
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
