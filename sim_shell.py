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

import base64
import ctypes
import json
import math
import os
import queue
import random
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
from tkinter import filedialog, messagebox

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

# Windows 上 Python 会先尝试不可达的 IPv6 地址，地图瓦片/地名搜索容易超时。
# 客户端只访问本地服务和 IPv4 站点，这里统一优先 IPv4。
_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_first(*args, **kwargs):
    infos = _ORIG_GETADDRINFO(*args, **kwargs)
    v4 = [item for item in infos if item[0] == socket.AF_INET]
    return v4 or infos


socket.getaddrinfo = _ipv4_first

# 地图瓦片和地名搜索走系统代理（如果有），否则直连
_MAP_OPENER = {"opener": None}


def _system_proxies():
    proxies = {}
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion"
                    r"\Internet Settings") as key:
                enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
                server = winreg.QueryValueEx(key, "ProxyServer")[0]
        except OSError:
            enabled, server = 0, ""
        if enabled and server:
            if "=" in server:
                for part in server.split(";"):
                    name, _, addr = part.partition("=")
                    if name and addr:
                        proxies[name.strip()] = "http://" + addr.strip()
            else:
                proxies["http"] = "http://" + server
                proxies["https"] = "http://" + server
    env = urllib.request.getproxies()
    for name in ("http", "https"):
        if not proxies.get(name) and env.get(name):
            proxies[name] = env[name]
    return proxies


def _map_urlopen(req, timeout=12):
    if _MAP_OPENER["opener"] is None:
        proxies = _system_proxies()
        if proxies.get("http") or proxies.get("https"):
            _MAP_OPENER["opener"] = urllib.request.build_opener(
                urllib.request.ProxyHandler(proxies))
        else:
            _MAP_OPENER["opener"] = urllib.request.build_opener()
    return _MAP_OPENER["opener"].open(req, timeout=timeout)
ONVIF_PTZ_URL = "http://127.0.0.1:8000/onvif/ptz_service"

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

APP_VERSION = "0.2.9"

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

    def __init__(self, parent, value, options, font_size=9, command=None,
                 width=None):
        super().__init__(parent, bg=LINE, bd=0, highlightthickness=0)
        self._items = [(str(label), str(val)) for label, val in options]
        self._labels = {val: label for label, val in self._items}
        self._var = tk.StringVar(value=str(value))
        self._command = command
        self._body = tk.Frame(self, bg="#ffffff")
        self._body.pack(fill="both", expand=True, padx=1, pady=1)
        self._label = tk.Label(
            self._body, text=self._labels.get(str(value), str(value)),
            bg="#ffffff", fg=TEXT, font=(FONT, font_size), anchor="w",
            padx=S(8), pady=S(2), cursor="hand2",
            width=width or 0)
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
        if self._command:
            self._command(value)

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


MAP_CACHE = os.path.join(paths.RUNTIME_DIR, "mapcache")


def _deg2num(lat, lon, zoom):
    """经纬度转 Web Mercator 瓦片坐标（浮点，单位：瓦片）。"""
    lat = max(-85.05112878, min(85.05112878, float(lat)))
    n = 2 ** zoom
    x = (lon + 180.0) / 360.0 * n
    lat_r = math.radians(lat)
    y = (1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r))
         / math.pi) / 2.0 * n
    return x, y


def _num2deg(x, y, zoom):
    """Web Mercator 瓦片坐标转经纬度。"""
    n = 2 ** zoom
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n))))
    return lat, lon


# 高德/腾讯底图使用 GCJ-02，GB28181 上报用 WGS-84，两者需要互转
_GCJ_A = 6378245.0
_GCJ_EE = 0.00669342162296594323


def _out_of_china(lat, lon):
    return not (73.66 < lon < 135.05 and 3.86 < lat < 53.55)


def _gcj_delta(lat, lon):
    def transform_lat(x, y):
        ret = (-100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y
               + 0.1 * x * y + 0.2 * math.sqrt(abs(x)))
        ret += (20.0 * math.sin(6.0 * x * math.pi)
                + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(y * math.pi)
                + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
        ret += (160.0 * math.sin(y / 12.0 * math.pi)
                + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
        return ret

    def transform_lon(x, y):
        ret = (300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y
               + 0.1 * math.sqrt(abs(x)))
        ret += (20.0 * math.sin(6.0 * x * math.pi)
                + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(x * math.pi)
                + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
        ret += (150.0 * math.sin(x / 12.0 * math.pi)
                + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
        return ret

    dlat = transform_lat(lon - 105.0, lat - 35.0)
    dlon = transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = math.sin(radlat)
    magic = 1 - _GCJ_EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_GCJ_A * (1 - _GCJ_EE))
                             / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (_GCJ_A / sqrtmagic
                             * math.cos(radlat) * math.pi)
    return dlat, dlon


def _wgs84_to_gcj02(lat, lon):
    if _out_of_china(lat, lon):
        return lat, lon
    dlat, dlon = _gcj_delta(lat, lon)
    return lat + dlat, lon + dlon


def _gcj02_to_wgs84(lat, lon):
    if _out_of_china(lat, lon):
        return lat, lon
    wlat, wlon = lat, lon
    for _ in range(8):
        glat, glon = _wgs84_to_gcj02(wlat, wlon)
        wlat += lat - glat
        wlon += lon - glon
    return wlat, wlon


class LocationPicker(tk.Toplevel):
    """地图选点窗口。

    拖动平移、滚轮缩放、点击选点，也可以搜索地名直接定位。
    瓦片来自 OpenStreetMap，缓存在 runtime/mapcache，离线时仍可盲选。
    """

    TILE_SIZE = 256
    # 高德底图国内可用性好、中文标注；坐标为 GCJ-02，对外仍用 WGS-84
    TILE_URL = ("https://webrd0{sub}.is.autonavi.com/appmaptile"
                "?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}")
    USER_AGENT = "CamSimGBS/0.1 (location picker)"

    def __init__(self, parent, lat, lon, on_confirm):
        super().__init__(parent)
        self.on_confirm = on_confirm
        self._tiles = {}
        self._tile_order = []
        self._loading = set()
        self._failed = set()
        self._tile_queue = queue.Queue()
        self._search_queue = queue.Queue()
        self._press = None
        self._drag_distance = 0
        self._pending = None
        self._poll_job = None

        try:
            self.selected = (float(lat), float(lon))
        except (TypeError, ValueError):
            self.selected = (39.916527, 116.397128)
        if (not -90 < self.selected[0] < 90
                or not -180 < self.selected[1] < 180
                or (abs(self.selected[0]) < 0.01
                    and abs(self.selected[1]) < 0.01)):
            self.selected = (39.916527, 116.397128)
        self.center_lat, self.center_lon = _wgs84_to_gcj02(*self.selected)
        self.zoom = 13

        self.title("选择位置")
        self.configure(bg=BG)
        self.transient(parent)
        self.resizable(True, True)
        w, h = S(880), S(620)
        px = parent.winfo_rootx() + max(0, (parent.winfo_width() - w) // 2)
        py = parent.winfo_rooty() + max(0, (parent.winfo_height() - h) // 2)
        self.geometry(f"{w}x{h}+{px}+{py}")
        self.minsize(S(640), S(460))
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self.close())
        self._poll_job = self.after(80, self._poll)
        self.after(60, self.redraw)
        try:
            self.grab_set()
        except tk.TclError:
            pass

    # ---------------- 界面 ----------------

    def _build(self):
        head = tk.Frame(self, bg=BG)
        head.pack(fill="x", padx=S(14), pady=(S(12), S(0)))
        tk.Label(head, text="搜索", bg=BG, fg=MUTED,
                 font=(FONT, 9)).pack(side="left")
        self.search_var = tk.StringVar()
        entry = tk.Entry(
            head, textvariable=self.search_var, relief="flat", bd=0,
            bg="#ffffff", fg=TEXT, font=(FONT, 9), highlightthickness=1,
            highlightbackground="#d9dde2", highlightcolor=ACCENT,
            insertbackground=TEXT)
        entry.pack(side="left", fill="x", expand=True,
                  padx=(S(8), S(8)), ipady=S(4))
        entry.bind("<Return>", self.search)
        entry.focus_set()
        FlatButton(head, "搜索", kind="secondary", padx=14, pady=4,
                   command=self.search).pack(side="left")

        self.status = tk.Label(
            self, text="拖动地图 · 滚轮缩放 · 点击选点",
            bg=BG, fg=MUTED, font=(FONT, 8), anchor="w")
        self.status.pack(fill="x", padx=S(14), pady=(S(4), S(6)))

        box = tk.Frame(self, bg=LINE)
        box.pack(fill="both", expand=True, padx=S(14))
        self.canvas = tk.Canvas(
            box, bg="#e8eaed", highlightthickness=0, bd=0,
            cursor="crosshair")
        self.canvas.pack(fill="both", expand=True, padx=1, pady=1)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Configure>", lambda e: self._schedule_redraw())

        foot = tk.Frame(self, bg=BG)
        foot.pack(fill="x", padx=S(14), pady=S(12))
        self.coord_label = tk.Label(
            foot, text="", bg=BG, fg=TEXT, font=(MONO, 9))
        self.coord_label.pack(side="left")
        FlatButton(foot, "确定", kind="primary", padx=18, pady=5,
                   command=self.confirm).pack(side="right")
        FlatButton(foot, "取消", kind="secondary", padx=18, pady=5,
                   command=self.close).pack(side="right", padx=(0, S(8)))
        self._update_coord()

    def _update_coord(self):
        lat, lon = self.selected
        self.coord_label.config(text=f"纬度 {lat:.6f}    经度 {lon:.6f}")

    # ---------------- 交互 ----------------

    def _on_press(self, event):
        self._press = (event.x, event.y)
        self._drag_distance = 0
        self.canvas.config(cursor="fleur")

    def _on_drag(self, event):
        if not self._press:
            return
        x0, y0 = self._press
        dx, dy = event.x - x0, event.y - y0
        self._drag_distance += abs(dx) + abs(dy)
        self._press = (event.x, event.y)
        cx, cy = _deg2num(self.center_lat, self.center_lon, self.zoom)
        cx -= dx / self.TILE_SIZE
        cy -= dy / self.TILE_SIZE
        self.center_lat, self.center_lon = _num2deg(cx, cy, self.zoom)
        self._schedule_redraw()

    def _on_release(self, event):
        self.canvas.config(cursor="crosshair")
        if self._press and self._drag_distance < 6:
            self._select_at(event.x, event.y)
        self._press = None

    def _on_wheel(self, event):
        step = 1 if event.delta > 0 else -1
        self.zoom = max(3, min(18, self.zoom + step))
        self._schedule_redraw()

    def _select_at(self, x, y):
        w = self.canvas.winfo_width() or 1
        h = self.canvas.winfo_height() or 1
        cx, cy = _deg2num(self.center_lat, self.center_lon, self.zoom)
        wx = cx + (x - w / 2) / self.TILE_SIZE
        wy = cy + (y - h / 2) / self.TILE_SIZE
        glat, glon = _num2deg(wx, wy, self.zoom)
        # 底图是 GCJ-02，存回 WGS-84 供 GB28181 上报
        self.selected = _gcj02_to_wgs84(glat, glon)
        self._update_coord()
        self.redraw()

    # ---------------- 瓦片 ----------------

    def _schedule_redraw(self):
        if self._pending is None:
            self._pending = self.after(30, self._redraw_now)

    def _redraw_now(self):
        self._pending = None
        self.redraw()

    def redraw(self):
        if not self.winfo_exists():
            return
        c = self.canvas
        w = c.winfo_width() or 1
        h = c.winfo_height() or 1
        c.delete("tile", "marker")
        cx, cy = _deg2num(self.center_lat, self.center_lon, self.zoom)
        half_x = w / 2.0 / self.TILE_SIZE
        half_y = h / 2.0 / self.TILE_SIZE
        first_x = int(math.floor(cx - half_x))
        last_x = int(math.floor(cx + half_x))
        first_y = int(math.floor(cy - half_y))
        last_y = int(math.floor(cy + half_y))
        n = 2 ** self.zoom
        for tx in range(first_x, last_x + 1):
            for ty in range(first_y, last_y + 1):
                if ty < 0 or ty >= n:
                    continue
                px = (tx - cx) * self.TILE_SIZE + w / 2.0
                py = (ty - cy) * self.TILE_SIZE + h / 2.0
                img = self._get_tile(self.zoom, tx % n, ty)
                if img is not None:
                    c.create_image(px, py, image=img, anchor="nw",
                                   tags="tile")
                else:
                    c.create_rectangle(
                        px, py, px + self.TILE_SIZE, py + self.TILE_SIZE,
                        fill="#e3e6ea", outline="#d6dade", tags="tile")
        mx, my = self._selected_screen(cx, cy, w, h)
        c.create_line(mx, my - 22, mx, my - 6, fill=BAD, width=2,
                      tags="marker")
        c.create_oval(mx - 7, my - 7, mx + 7, my + 7, fill=BAD,
                      outline="#ffffff", width=2, tags="marker")

    def _selected_screen(self, cx, cy, w, h):
        glat, glon = _wgs84_to_gcj02(*self.selected)
        sx, sy = _deg2num(glat, glon, self.zoom)
        return ((sx - cx) * self.TILE_SIZE + w / 2.0,
                (sy - cy) * self.TILE_SIZE + h / 2.0)

    def _get_tile(self, z, x, y):
        key = (z, x, y)
        if key in self._failed:
            return None
        img = self._tiles.get(key)
        if img is not None:
            return img
        if key not in self._loading:
            self._loading.add(key)
            threading.Thread(
                target=self._fetch_tile, args=(z, x, y), daemon=True).start()
        return None

    def _fetch_tile(self, z, x, y):
        key = (z, x, y)
        path = os.path.join(MAP_CACHE, str(z), str(x), f"{y}.png")
        try:
            if os.path.exists(path) and os.path.getsize(path) > 0:
                with open(path, "rb") as f:
                    data = f.read()
            else:
                url = self.TILE_URL.format(
                    sub=(x + y) % 4 + 1, z=z, x=x, y=y)
                req = urllib.request.Request(
                    url, headers={"User-Agent": self.USER_AGENT})
                with _map_urlopen(req, timeout=10) as r:
                    data = r.read()
                if len(data) < 100:
                    raise OSError("empty tile")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(data)
            self._tile_queue.put((key, data))
        except Exception:  # noqa: BLE001
            self._tile_queue.put((key, None))

    def _poll(self):
        if not self.winfo_exists():
            return
        try:
            while True:
                key, data = self._tile_queue.get_nowait()
                self._loading.discard(key)
                if data is None:
                    self._failed.add(key)
                    continue
                try:
                    img = tk.PhotoImage(data=base64.b64encode(data))
                except tk.TclError:
                    self._failed.add(key)
                    continue
                self._tiles[key] = img
                self._tile_order.append(key)
                while len(self._tile_order) > 400:
                    old = self._tile_order.pop(0)
                    self._tiles.pop(old, None)
                if key[0] == self.zoom:
                    self.redraw()
        except queue.Empty:
            pass

        try:
            while True:
                result = self._search_queue.get_nowait()
                self._search_done(result)
        except queue.Empty:
            pass

        self._poll_job = self.after(100, self._poll)

    # ---------------- 搜索 ----------------

    def search(self, _event=None):
        q = self.search_var.get().strip()
        if not q:
            return
        self.status.config(text=f"正在搜索“{q}”…", fg=MUTED)

        def work():
            try:
                url = ("https://nominatim.openstreetmap.org/search?"
                       + urllib.parse.urlencode({
                           "q": q, "format": "json", "limit": 1,
                           "accept-language": "zh-CN"}))
                req = urllib.request.Request(
                    url, headers={"User-Agent": self.USER_AGENT})
                with _map_urlopen(req, timeout=12) as r:
                    data = json.load(r)
                if data:
                    item = data[0]
                    self._search_queue.put((
                        float(item["lat"]), float(item["lon"]),
                        item.get("display_name") or q))
                else:
                    self._search_queue.put(("none", q))
            except Exception as exc:  # noqa: BLE001
                self._search_queue.put(("error", str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def _search_done(self, result):
        if result[0] == "none":
            self.status.config(text=f"没有找到“{result[1]}”", fg=BAD)
            return
        if result[0] == "error":
            self.status.config(text=f"搜索失败：{result[1]}", fg=BAD)
            return
        lat, lon, name = result
        self.selected = (lat, lon)
        self.center_lat, self.center_lon = _wgs84_to_gcj02(lat, lon)
        self.zoom = max(self.zoom, 14)
        self._update_coord()
        self.status.config(text=f"已定位：{str(name)[:70]}", fg=OK)
        self.redraw()

    # ---------------- 关闭 ----------------

    def confirm(self):
        lat, lon = self.selected
        self.close()
        self.on_confirm(lat, lon)

    def close(self):
        if self._poll_job is not None:
            try:
                self.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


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

# 码率/帧率这类参数用预设档位，避免用户输入不合理的值
BITRATE_PRESETS = [512, 1000, 2000, 3000, 4000, 6000, 8000]
FPS_PRESETS = [10, 15, 20, 25, 30]
SUB_BITRATE_PRESETS = [256, 512, 800, 1024, 1536, 2048]
SUB_FPS_PRESETS = [5, 10, 15, 20, 25]


def _kbps_options(values):
    return [(f"{v} kbps", str(v)) for v in values]


def _fps_options(values):
    return [(f"{v} fps", str(v)) for v in values]


def _field(label, path, kind, options=None, depends=None):
    """配置字段：(标签, 配置路径, 控件类型, 选项, 依赖条件)。

    depends 形如 ("auth.enabled", ("true",))：依赖字段当前值满足时才显示。
    """
    return (label, path, kind, options, depends)


_ON = ("true",)
AUTH_ON = ("auth.enabled", _ON)
SUB_ON = ("sub_stream.enabled", _ON)
RTSP_AUTH_ON = ("rtsp_auth.enabled", _ON)

GB_GROUPS = [
    ("平台接入", [
        _field("平台 IP", "server.ip", "text"),
        _field("平台端口", "server.port", "int"),
        _field("平台 ID", "server.id", "text"),
        _field("平台域", "server.domain", "text"),
        _field("接入形态", "device_mode", "choice",
               [("NVR 多通道", "nvr"), ("IPC 独立设备", "ipc")]),
        _field("信令传输", "device.sip_transport", "choice",
               [("UDP", "udp"), ("TCP", "tcp")]),
    ]),
    ("设备参数", [
        _field("设备 ID", "device.id", "text"),
        _field("设备名称", "device.name", "text"),
        _field("接入密码", "device.password", "text"),
        _field("UDP 本地端口", "device.local_port", "int"),
        _field("注册有效期", "device.register_expire", "int"),
        _field("心跳周期", "device.heartbeat", "int"),
    ]),
    ("通道", [
        _field("通道 ID", "channel.id", "text"),
        _field("默认通道名", "channel.name", "text"),
    ]),
    ("媒体与位置", [
        _field("协议版本", "media.protocol_version", "choice",
               [("2016", "2016"), ("2022", "2022")]),
        _field("RTP 负载", "media.payload_type", "int"),
        _field("共享推流源", "media.shared_source", "bool"),
        _field("RTSP 源", "media.rtsp_url", "text"),
        _field("位置能力", "device.position_capability", "bool"),
        _field("位置", "device.position", "geo"),
    ]),
]

# 摄像头 / 麦克风 / 音频是全局采集设置，不放在 ONVIF 分组里
ONVIF_GROUPS = [
    ("设备信息", [
        _field("设备名称", "device.name", "text"),
        _field("厂商", "device.manufacturer", "text"),
        _field("型号", "device.model", "text"),
        _field("固件", "device.firmware", "text"),
        _field("序列号", "device.serial", "text"),
        _field("HTTP 端口", "http_port", "int"),
        _field("对外地址", "public_host", "text"),
        _field("RTSP 源", "rtsp_url", "text"),
    ]),
    ("视频编码", [
        _field("宽度", "width", "int"),
        _field("高度", "height", "int"),
        _field("帧率", "fps", "choice", _fps_options(FPS_PRESETS)),
        _field("码率", "bitrate", "choice", _kbps_options(BITRATE_PRESETS)),
        _field("编码", "codec", "choice",
               [("H.264", "h264"), ("H.265", "h265")]),
        _field("编码器", "encoder", "choice", core.ENCODER_CHOICES),
    ]),
    ("认证", [
        _field("认证开关", "auth.enabled", "bool"),
        _field("认证账号", "auth.username", "text", None, AUTH_ON),
        _field("认证密码", "auth.password", "text", None, AUTH_ON),
        _field("强制认证", "auth.require", "bool", None, AUTH_ON),
    ]),
    ("子码流", [
        _field("子码流", "sub_stream.enabled", "bool"),
        _field("子码流宽", "sub_stream.width", "int", None, SUB_ON),
        _field("子码流高", "sub_stream.height", "int", None, SUB_ON),
        _field("子码流帧率", "sub_stream.fps", "choice",
               _fps_options(SUB_FPS_PRESETS), SUB_ON),
        _field("子码流码率", "sub_stream.bitrate", "choice",
               _kbps_options(SUB_BITRATE_PRESETS), SUB_ON),
    ]),
    ("RTSP 认证", [
        _field("RTSP 认证", "rtsp_auth.enabled", "bool"),
        _field("RTSP 账号", "rtsp_auth.username", "text", None, RTSP_AUTH_ON),
        _field("RTSP 密码", "rtsp_auth.password", "text", None, RTSP_AUTH_ON),
    ]),
]

RECORDING_GROUPS = [
    ("录像计划", [
        _field("录像模式", "mode", "choice",
               [("手动", "manual"), ("全天录像", "always")]),
        _field("码流", "stream", "choice",
               [("主码流", "main"), ("子码流", "sub")]),
        _field("分片时长", "segment_minutes", "choice",
               [("1 分钟", "1"), ("5 分钟", "5"), ("10 分钟", "10"),
                ("15 分钟", "15"), ("30 分钟", "30")]),
    ]),
    ("存储管理", [
        _field("存储目录", "dir", "dir"),
        _field("容量上限", "max_gb", "choice",
               [("5 GB", "5"), ("10 GB", "10"), ("20 GB", "20"),
                ("50 GB", "50"), ("100 GB", "100"), ("不限", "0")]),
        _field("保留天数", "retention_days", "choice",
               [("不清理", "0"), ("7 天", "7"), ("15 天", "15"),
                ("30 天", "30"), ("60 天", "60")]),
        _field("磁盘满时", "overwrite", "choice",
               [("覆盖最旧", "true"), ("停止录像", "false")]),
        _field("录像码率", "bitrate_kbps", "choice",
               [("跟随码流", "0"), ("1 Mbps", "1024"), ("2 Mbps", "2048"),
                ("3 Mbps", "3072"), ("4 Mbps", "4096"), ("8 Mbps", "8192")]),
        _field("最低剩余", "min_free_gb", "choice",
               [("1 GB", "1"), ("2 GB", "2"), ("5 GB", "5"), ("10 GB", "10")]),
    ]),
]

NETWORK_GROUPS = [
    ("网络接口", [
        _field("网卡", "ip", "choice", [("自动（默认路由）", "auto")]),
    ]),
]

# 报警：配置项，触发操作在表单下方的报警面板里
ALARM_GROUPS = [
    ("上报", [
        _field("报警上报", "enabled", "bool"),
        _field("循环间隔", "loop_interval", "choice",
               [("10 秒", "10"), ("30 秒", "30"), ("60 秒", "60")]),
    ]),
    ("品牌画像", [
        _field("设备画像", "profile", "choice",
               [("通用 IPC", "generic_ipc"),
                ("海康 IPC", "hikvision_ipc"),
                ("海康 NVR", "hikvision_nvr"),
                ("大华 IPC", "dahua_ipc"),
                ("大华 NVR", "dahua_nvr"),
                ("宇视 IPC", "uniview_ipc"),
                ("华为 IPC", "huawei_ipc")]),
        _field("通道数量", "channels", "choice",
               [("跟随画像", "0"), ("1 通道", "1"), ("4 通道", "4"),
                ("8 通道", "8"), ("16 通道", "16")]),
    ]),
]

GB_FIELDS = [spec for _, specs in GB_GROUPS for spec in specs]
ONVIF_FIELDS = [spec for _, specs in ONVIF_GROUPS for spec in specs]
RECORDING_FIELDS = [spec for _, specs in RECORDING_GROUPS for spec in specs]
NETWORK_FIELDS = [spec for _, specs in NETWORK_GROUPS for spec in specs]
ALARM_FIELDS = [spec for _, specs in ALARM_GROUPS for spec in specs]

ALARM_TYPE_OPTIONS = [
    ("移动侦测", "motion"),
    ("视频丢失", "video_loss"),
    ("视频遮挡", "cover"),
    ("区域入侵", "intrusion"),
    ("越界侦测", "tripwire"),
    ("进入区域", "enter_area"),
    ("离开区域", "leave_area"),
    ("徘徊检测", "loiter"),
    ("人员聚集", "crowd"),
    ("物品遗留", "left_object"),
    ("物品拿取", "taken_object"),
    ("快速移动", "fast_move"),
    ("硬盘满", "disk_full"),
    ("硬盘故障", "disk_error"),
    ("风扇故障", "fan_error"),
    ("设备防拆", "tamper"),
    ("高温", "over_temp"),
    ("低温", "low_temp"),
]
ALARM_PRIORITY_OPTIONS = [("一级", "1"), ("二级", "2"),
                          ("三级", "3"), ("四级", "4")]


# 修改这些键需要重启 RTSP（采集设备/音频变化会即时重启，不在这里）
RTSP_KEYS = (
    "rtsp_url", "width", "height", "fps", "bitrate", "codec", "encoder",
    "sub_stream", "rtsp_auth",
)


def log(msg):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "shell.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


_CRASH_STATE = {"installed": False, "stream": None}


def install_crash_handlers():
    """把界面、线程和原生崩溃都写进 logs，无控制台打包后才有据可查。"""
    if _CRASH_STATE["installed"]:
        return
    _CRASH_STATE["installed"] = True
    import faulthandler
    import traceback

    os.makedirs(LOG_DIR, exist_ok=True)
    try:
        # faulthandler 要持有文件对象，进程存续期间不能关
        stream = open(os.path.join(LOG_DIR, "crash.log"), "a",
                      buffering=1, encoding="utf-8")
        _CRASH_STATE["stream"] = stream
        faulthandler.enable(file=stream, all_threads=True)
    except OSError:
        pass

    def hook(exc_type, exc, tb):
        log("[crash] 未捕获异常\n"
            + "".join(traceback.format_exception(
                exc_type, exc, tb)).rstrip())
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = hook

    def thread_hook(args):
        log(f"[crash] 线程 {getattr(args.thread, 'name', '?')} 异常\n"
            + "".join(traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback)).rstrip())

    threading.excepthook = thread_hook
    log(f"[app] 启动 pid={os.getpid()} "
        f"frozen={bool(getattr(sys, 'frozen', False))} "
        f"python={sys.version.split()[0]}")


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


def fmt_duration(seconds):
    seconds = int(seconds or 0)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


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


def load_protocol_icon(key, on, target=24):
    """协议图标：运行态蓝色、停止态灰色，按目标高度挑尺寸。"""
    state = "on" if on else "off"
    best = None
    for size in (24, 48):
        path = os.path.join(ASSETS_DIR, "protocol",
                            f"{key}-{state}-{size}.png")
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


# --------------------------------------------------------------------------
# 实时预览：监控墙
# --------------------------------------------------------------------------

PV_LAYOUTS = {1: (1, 1), 2: (2, 1), 4: (2, 2), 6: (3, 2), 9: (3, 3)}
PV_CELL_SIZE = {1: (880, 494), 2: (440, 330), 4: (440, 248),
                6: (292, 234), 9: (292, 160)}
PV_FPS = {1: 6, 2: 6, 4: 5, 6: 3, 9: 3}


def _ui_config_path():
    return os.path.join(paths.CONFIG_DIR, "ui.json")


def load_preview_layout():
    """上次使用的分屏与每格通道。"""
    try:
        with open(_ui_config_path(), "r", encoding="utf-8-sig") as f:
            data = json.load(f) or {}
    except (OSError, ValueError):
        return 1, []
    preview = data.get("preview") or {}
    try:
        layout = int(preview.get("layout") or 1)
    except (TypeError, ValueError):
        layout = 1
    if layout not in PV_LAYOUTS:
        layout = 1
    cells = []
    for value in preview.get("cells") or []:
        try:
            cells.append(max(0, int(value)))
        except (TypeError, ValueError):
            cells.append(0)
    return layout, cells


def save_preview_layout(layout, cells):
    path = _ui_config_path()
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f) or {}
    except (OSError, ValueError):
        data = {}
    data["preview"] = {"layout": int(layout),
                       "cells": [int(c) for c in cells]}
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _take_ppm(buf):
    """从字节流中切出一个完整 PPM 帧，交给 Tk 直接解析。

    Tk 解码 PNG 在主线程，880x494 一帧要 28ms；PPM 是原始像素，
    省掉解压，同样一帧约 8ms。
    """
    if not buf:
        return None, buf
    if not buf.startswith(b"P6"):
        start = buf.find(b"P6")
        if start < 0:
            return None, b""
        buf = buf[start:]
    first = buf.find(b"\n")
    if first < 0:
        return None, buf
    second = buf.find(b"\n", first + 1)
    if second < 0:
        return None, buf
    third = buf.find(b"\n", second + 1)
    if third < 0:
        return None, buf
    try:
        width, height = (int(v) for v in buf[first + 1:second].split())
    except ValueError:
        return None, b""
    size = third + 1 + width * height * 3
    if len(buf) < size:
        return None, buf
    return buf[:size], buf[size:]


def _reap_ffmpeg(proc):
    """后台等 ffmpeg 退出，避免在 UI 线程里 wait 卡住界面。"""
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass


class PreviewStream:
    """一个通道的一次解码，同通道同尺寸的多个格子共享。

    九宫格常把同一通道放进多个格子，每格单独拉流解码会成倍浪费 CPU；
    共享后一个通道只解码一次，帧广播给所有格子。
    """

    def __init__(self, key, channel, width, height, fps, path):
        self.key = key
        self.channel = channel
        self.width = width
        self.height = height
        self.fps = fps
        self.path = path
        self.proc = None
        self.thread = None
        self.subs = set()
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.last_frame = None
        self.last_photo = None

    def add(self):
        q = queue.Queue(maxsize=2)
        with self.lock:
            self.subs.add(q)
            need_start = self.thread is None and self.proc is None
        if need_start:
            self._start()
        return q

    def remove(self, q):
        with self.lock:
            self.subs.discard(q)
            return not self.subs

    def _start(self):
        cmd = [
            paths.ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
            "-rtsp_transport", "tcp", "-i",
            f"rtsp://127.0.0.1:8554/{self.path}",
            "-an", "-vf",
            # fps 必须在 scale 前：否则 25fps 的每帧都要缩放，最后才丢帧
            f"fps={self.fps},"
            f"scale={self.width}:{self.height}:"
            "force_original_aspect_ratio=decrease,"
            f"pad={self.width}:{self.height}:(ow-iw)/2:(oh-ih)/2",
            "-f", "image2pipe", "-vcodec", "ppm", "-",
        ]
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW)
        except OSError:
            self.proc = None
            return
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()

    def _reader(self):
        proc = self.proc
        buf = b""
        while not self.stopping.is_set() and proc.poll() is None:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 4 * 1024 * 1024:
                buf = buf[-1024 * 1024:]
            while True:
                frame, buf = _take_ppm(buf)
                if frame is None:
                    break
                self._broadcast(frame)
        try:
            proc.stdout.close()
        except OSError:
            pass
        self.proc = None
        self.thread = None
        if not self.stopping.is_set():
            self._broadcast(None)

    def _broadcast(self, frame):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(frame)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(frame)
                except queue.Full:
                    pass

    def close(self):
        self.stopping.set()
        proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                return
            threading.Thread(target=_reap_ffmpeg, args=(proc,),
                             daemon=True).start()


class PreviewStreams:
    """按（通道、尺寸、帧率、码流）复用解码进程。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}

    def acquire(self, key, channel, width, height, fps, path):
        with self.lock:
            stream = self.items.get(key)
            if stream is None:
                stream = PreviewStream(key, channel, width, height, fps, path)
                self.items[key] = stream
            q = stream.add()
        return stream, q

    def release(self, stream, q):
        if stream is None:
            return
        if not stream.remove(q):
            return
        with self.lock:
            if self.items.get(stream.key) is stream:
                del self.items[stream.key]
        stream.close()


class WallCell:
    """监控墙的一格：从共享解码流取帧，PPM 直接转 PhotoImage。"""

    def __init__(self, app, parent, index):
        self.app = app
        self.index = index
        self.channel = 0
        self.stream = None
        self.q = None
        self.photo = None
        self._menu_widget = None

        self.frame = tk.Frame(parent, bg=BLACK, highlightbackground="#2b323a",
                              highlightthickness=1)
        self.view = tk.Label(self.frame, bg=BLACK, text="", fg="#767e88",
                             font=(FONT, 9), bd=0)
        self.view.place(x=0, y=0, relwidth=1, relheight=1)

        bar = tk.Frame(self.frame, bg=CARD)
        bar.place(x=0, y=0, relwidth=1, height=S(26))
        self.btn = FlatButton(bar, "关闭", kind="secondary", padx=8, pady=1,
                              font_size=8, command=self._menu)
        self.btn.pack(side="left", padx=(S(3), S(0)), pady=S(2))
        self.title = tk.Label(bar, text="", bg=CARD, fg=MUTED,
                              font=(FONT, 8))
        self.title.pack(side="left", padx=(S(8), S(0)))
        close = tk.Label(bar, text="✕", bg=CARD, fg=MUTED, font=(FONT, 9),
                         cursor="hand2")
        close.pack(side="right", padx=S(8))
        close.bind("<Button-1>", lambda _e: self.set_channel(0))

    def _menu(self):
        total = self.app._channel_total()
        used = {c.channel for c in self.app.pv_cells if c is not self}
        if self._menu_widget is not None:
            try:
                self._menu_widget.destroy()
            except tk.TclError:
                pass
        menu = tk.Menu(self.frame, tearoff=0, bd=0, relief="flat",
                       bg="#ffffff", fg=TEXT, activebackground=SELECTED_BG,
                       activeforeground=TEXT, font=(FONT, 9))
        for n in range(1, total + 1):
            label = f"通道 {n}" + ("  · 已用" if n in used else "")
            menu.add_command(label=label,
                             command=lambda k=n: self.set_channel(k))
        menu.add_separator()
        menu.add_command(label="关闭", command=lambda: self.set_channel(0))
        self._menu_widget = menu
        menu.tk_popup(
            self.btn.winfo_rootx(),
            self.btn.winfo_rooty() + self.btn.winfo_height())

    def set_channel(self, channel, save=True):
        self.channel = max(0, int(channel or 0))
        self.btn.config(text=f"通道 {self.channel}" if self.channel else "关闭")
        if self.app.preview_on:
            self.stop()
            self.start()
        else:
            self.show_idle()
        if save:
            self.app._save_preview()

    def start(self):
        self.stop()
        if not self.channel:
            self.show_idle()
            return
        w, h = PV_CELL_SIZE.get(self.app.pv_layout, (440, 248))
        fps = PV_FPS.get(self.app.pv_layout, 5)
        main_path, sub_path = core.capture_paths(self.channel - 1)
        # 子码流开启时预览优先用它；关闭时只有主码流可拉
        path = sub_path if core.sub_stream_enabled() else main_path
        key = (self.channel, w, h, fps, path)
        self.stream, self.q = self.app.pv_streams.acquire(
            key, self.channel, w, h, fps, path)
        self.view.config(image="", text="正在连接", fg="#767e88")

    def pump(self):
        q = self.q
        if q is None:
            return
        try:
            frame = q.get_nowait()
        except queue.Empty:
            return
        if frame is None:
            self.photo = None
            self.view.config(image="", text="无信号", fg="#767e88")
            return
        stream = self.stream
        # 同一帧被多个格子订阅时只解码一次，其余复用同一个 PhotoImage
        if stream is not None and stream.last_frame is frame \
                and stream.last_photo is not None:
            photo = stream.last_photo
        else:
            try:
                photo = tk.PhotoImage(data=frame)
            except tk.TclError:
                return
            if stream is not None:
                stream.last_frame = frame
                stream.last_photo = photo
        self.photo = photo
        self.view.config(image=photo, text="")

    def stop(self):
        stream, q = self.stream, self.q
        self.stream = None
        self.q = None
        if stream is not None:
            self.app.pv_streams.release(stream, q)

    def show_idle(self):
        self.photo = None
        self.view.config(image="", text="无信号" if self.channel else "")

    def show_text(self, text):
        self.photo = None
        self.view.config(image="", text=text, fg="#767e88")

    def destroy(self):
        self.stop()
        if self._menu_widget is not None:
            try:
                self._menu_widget.destroy()
            except tk.TclError:
                pass
        self.frame.destroy()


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
        self._cfg_key = None
        self.device_lists = {"video": [], "audio": []}
        self.capture_info = {}
        # 采集页草稿：下拉/输入先改内存，点「保存并应用」才写盘并重启，
        # 避免调一个参数就整页服务重启、采集和平台点播一起断。
        self.capture_draft = None
        self.gb_draft = None
        self.capture_dirty = False
        self.gb_dirty = False
        self.proto_icons = {}
        for key in ("rtsp", "onvif", "gb28181"):
            for on in (True, False):
                self.proto_icons[(key, on)] = load_protocol_icon(
                    key, on, S(24))

        self.log_name = "gb28181"
        self.log_auto = True
        self.log_cache = ""
        self.log_seq = 0
        self.log_last_fetch = 0

        self.preview_on = False
        self.pv_layout = 0
        self.pv_cells = []
        self.pv_streams = PreviewStreams()
        self._pv_saved_cells = []
        self.minimized = False

        self.ptz_speed = 0.6
        self.ptz_preset = tk.StringVar(value="1")

        self.traffic = None
        self.traffic_hist = []

        root.title(f"CamSimGBS v{APP_VERSION}")
        icon_path = os.path.join(ASSETS_DIR, "icon.ico")
        if os.path.exists(icon_path):
            try:
                root.iconbitmap(default=icon_path)
            except tk.TclError:
                pass
        root.configure(bg=BG)
        root.geometry(f"{S(920)}x{S(700)}")
        root.minsize(S(820), S(600))
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.report_callback_exception = self._on_ui_error
        root.bind("<Unmap>", self._on_unmap)
        root.bind("<Map>", self._on_map)

        self._build()
        self._center()
        self._start_poll()
        self.root.after(200, self._tick)
        core.start_capture_supervisor()
        self.root.after(1500, self._adopt_running_capture)
        self.root.after(2600, self._take_over_services)

        self.tray = None
        self._last_tip = ""
        self._tray_hint = False
        self._quitting = False
        self.root.after(300, self._init_tray)

    # ---------------- 布局 ----------------

    def _adopt_running_capture(self):
        """上次残留的采集由本次进程接管，之后才有故障自动恢复。"""
        def work():
            try:
                core.adopt_capture()
            except Exception as exc:  # noqa: BLE001
                log(f"[capture] 接管异常：{exc}")
            self.root.after(0, self._render_capture_state)

        threading.Thread(target=work, daemon=True).start()

    def _take_over_services(self):
        """把上次残留的 ONVIF / GB 进程换成本进程启动的实例。"""
        def work():
            try:
                status = core.status(force=True)
                services = status.get("services") or {}
                for name in ("onvif", "gb28181"):
                    if (services.get(name) or {}).get("running") \
                            and not core._service_owned(name):
                        core.start_service(name)
                core.invalidate_status()
                self.status = core.status(force=True)
            except Exception as exc:  # noqa: BLE001
                log(f"[takeover] 服务接管失败：{exc}")
            self.root.after(0, self._render_status)

        threading.Thread(target=work, daemon=True).start()

    def _on_ui_error(self, exc_type, exc, tb):
        """Tk 回调异常：打包后没有 stderr，必须自己落盘。"""
        import traceback
        log("[ui] 界面回调异常\n"
            + "".join(traceback.format_exception(exc_type, exc, tb)).rstrip())
        if time.time() - getattr(self, "_ui_error_at", 0.0) < 30:
            return
        self._ui_error_at = time.time()
        if hasattr(self, "cfg_hint"):
            try:
                self.cfg_hint.config(
                    text="界面出现异常，已记录到 logs/shell.log", fg=BAD)
            except tk.TclError:
                pass

    def _center(self):
        self.root.update_idletasks()
        w, h = S(920), S(700)
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        # 小屏（如 1366x768）上给任务栏留出空间
        w = min(w, sw - S(40))
        h = min(h, sh - S(80))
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
        # 所有页面固定叠在内容区：切换只抬到最上层，不再 pack_forget/pack，
        # 避免 Tk 每切换一次就重排并重画整页（表现为瞬间黑块）。
        for page in self.pages.values():
            page.place(x=0, y=0, relwidth=1, relheight=1)

    def show_page(self, name):
        if name not in self.pages:
            return
        if self.page == "preview" and name != "preview":
            self.stop_preview()
        if self.page == "ptz" and name != "ptz":
            self.stop_ptz_move()
        self.pages[name].tkraise()
        self.page = name
        self._nav_active(name)
        if name == "preview":
            self.start_preview()
        if name == "traffic":
            self._render_traffic()
        if name == "access":
            self._render_access()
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
            icon = tk.Label(grid, bg=CARD, bd=0)
            icon.config(image=self.proto_icons.get((key, False), ""))
            icon.grid(row=idx, column=0, sticky="w", pady=S(6))

            box = tk.Frame(grid, bg=CARD)
            box.grid(row=idx, column=1, sticky="w", padx=(S(12), S(18)))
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
            self.svc_rows[key] = {"icon": icon, "state": state,
                                  "detail": detail, "btn": btn}

        actions = tk.Frame(p, bg=BG)
        actions.pack(fill="x", pady=(S(14), S(0)))
        self.btn_start_all = self._button(actions, "启动全部", self.on_start_all, primary=True)
        self.btn_start_all.pack(side="left")
        self.btn_stop_all = self._button(actions, "停止全部", self.on_stop_all,
                                         kind="danger")
        self.btn_stop_all.pack(side="left", padx=S(8))

        # 采集运行情况：只在多路或中断时出现，单路正常不占位
        self.cap_row = tk.Frame(p, bg=BG)
        self.cap_dot = tk.Label(self.cap_row, text="●", bg=BG, fg=IDLE,
                                font=("Segoe UI", 10))
        self.cap_dot.pack(side="left")
        tk.Label(self.cap_row, text="采集", bg=BG, fg=TEXT,
                 font=(FONT, 9, "bold")).pack(side="left", padx=(S(6), S(10)))
        self.cap_state = tk.Label(self.cap_row, text="", bg=BG, fg=MUTED,
                                  font=(FONT, 9))
        self.cap_state.pack(side="left")
        self.cap_detail = tk.Label(self.cap_row, text="", bg=BG, fg=MUTED,
                                   font=(MONO, 8))
        self.cap_detail.pack(side="left", padx=(S(10), S(0)))
        self.btn_cap_retry = FlatButton(
            self.cap_row, "重试", kind="secondary", padx=10, pady=3,
            font_size=8, command=self.on_retry_capture)
        self.btn_cap_retry.pack(side="right")

        self.rec_row = tk.Frame(p, bg=BG)
        rec = self.rec_row
        rec.pack(fill="x", pady=(S(10), S(0)))
        self.rec_dot = tk.Label(rec, text="●", bg=BG, fg=IDLE,
                                font=("Segoe UI", 10))
        self.rec_dot.pack(side="left")
        tk.Label(rec, text="本地录像", bg=BG, fg=TEXT,
                 font=(FONT, 9, "bold")).pack(side="left", padx=(S(6), S(10)))
        self.rec_state = tk.Label(rec, text="未录像", bg=BG, fg=MUTED,
                                  font=(FONT, 9))
        self.rec_state.pack(side="left")
        self.rec_detail = tk.Label(rec, text="", bg=BG, fg=MUTED,
                                   font=(MONO, 8))
        self.rec_detail.pack(side="left", padx=(S(10), S(0)))
        self.btn_rec_dir = FlatButton(
            rec, "打开目录", kind="secondary", padx=10, pady=3,
            font_size=8, command=self.open_record_dir)
        self.btn_rec_dir.pack(side="right")
        self.btn_record = FlatButton(
            rec, "开始录像", kind="secondary", padx=12, pady=3,
            font_size=8, command=self.on_toggle_record)
        self.btn_record.pack(side="right", padx=(0, S(8)))

        info = self._card(p, pady=(16, 0))
        row = tk.Frame(info, bg=CARD)
        row.pack(fill="x", padx=S(16), pady=S(12))
        self.info_ip = self._info_item(row, "局域网地址", "-")
        self.info_run = self._info_item(row, "设备时间", "-")
        self.info_ver = self._info_item(row, "运行模式", "本地直连")

        self.hint = self._hint_bar(p, pady=(10, 0))
        tk.Label(p, text="关闭窗口会收进托盘，右键托盘图标可显示窗口或退出。",
                 bg=BG, fg=MUTED, font=(FONT, 8), anchor="w").pack(
            fill="x", pady=(S(4), S(0)))
        return page

    def _render_capture_state(self):
        """采集运行情况：单路正常时不占位，多路或中断时才出现。"""
        if not hasattr(self, "cap_row"):
            return
        health = core.capture_health()
        total = int(health.get("total") or 0)
        running = int(health.get("running") or 0)
        down = health.get("down") or []
        if not total or (total <= 1 and not down):
            if self.cap_row.winfo_manager():
                self.cap_row.pack_forget()
            return
        if not self.cap_row.winfo_manager():
            self.cap_row.pack(fill="x", pady=(S(10), S(0)),
                              before=self.rec_row)

        if running == total:
            self.cap_dot.config(fg=OK)
            self.cap_state.config(text=f"{total} 路运行", fg=TEXT)
        else:
            self.cap_dot.config(fg=BAD)
            self.cap_state.config(text=f"{running} / {total} 路运行", fg=BAD)

        stopped = [c for c in down if c.get("stopped")]
        if stopped:
            names = "、".join(f"通道 {c['index'] + 1}" for c in stopped)
            self.cap_detail.config(text=f"{names} 已停止", fg=BAD)
            self.btn_cap_retry.pack(side="right")
        elif down:
            names = "、".join(f"通道 {c['index'] + 1}" for c in down)
            self.cap_detail.config(text=f"{names} 恢复中", fg=MUTED)
            self.btn_cap_retry.pack_forget()
        else:
            restored = int(health.get("restarts") or 0)
            self.cap_detail.config(
                text=f"已自动恢复 {restored} 次" if restored else "", fg=MUTED)
            self.btn_cap_retry.pack_forget()

    def on_retry_capture(self):
        """手动重新拉起采集，并清零自动恢复计数。"""
        if getattr(self, "busy", False):
            return
        self.btn_cap_retry.set_loading("重试中")

        def work():
            error = None
            try:
                core.kill_ffmpeg_capture()
                core.reset_capture_guard()
                core.mark_capture_stopping(False)
                core.start_capture()
                core.invalidate_status()
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
            self.root.after(0, lambda: self._retry_capture_done(error))

        threading.Thread(target=work, daemon=True).start()

    def _retry_capture_done(self, error):
        self.btn_cap_retry.stop_loading()
        if error:
            self.cfg_hint.config(text=f"采集重启失败：{error}", fg=BAD)
        else:
            self.cfg_hint.config(text="采集已重新启动。", fg=OK)
        self._render_capture_state()

    def _info_item(self, parent, title, value):
        box = tk.Frame(parent, bg=CARD)
        box.pack(side="left", padx=(S(0), S(40)))
        tk.Label(box, text=title, bg=CARD, fg=MUTED, font=(FONT, 8),
                 anchor="w").pack(anchor="w")
        val = tk.Label(box, text=value, bg=CARD, fg=TEXT, font=(MONO, 9),
                       anchor="w")
        val.pack(anchor="w", pady=(S(2), S(0)))
        return val

    # ---------------- 本地录像 ----------------

    def on_toggle_record(self):
        active = getattr(self, "recording_active", False)
        self.btn_record.set_loading("停止中" if active else "启动中")

        def work():
            error = None
            try:
                if active:
                    core.stop_recording()
                else:
                    core.start_recording()
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
            status = core.recording_status()
            self.root.after(0, lambda: self._record_done(error, status))

        threading.Thread(target=work, daemon=True).start()

    def _record_done(self, error, status):
        self.btn_record.stop_loading()
        if error:
            self.cfg_hint.config(text=f"录像操作失败：{error}", fg=BAD)
            messagebox.showerror("CamSimGBS", error, parent=self.root)
        else:
            self.cfg_hint.config(text="录像配置已生效。", fg=OK)
        self._apply_recording(status)

    def _apply_recording_config(self):
        self.cfg_hint.config(text="正在应用录像配置…", fg=MUTED)

        def work():
            active = core.recording_active()
            error = None
            try:
                if active:
                    core.stop_recording()
                    core.start_recording()
                else:
                    core.cleanup_records()
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
            status = core.recording_status()
            self._rec_at = 0
            self.root.after(0, lambda: self._record_done(error, status))

        threading.Thread(target=work, daemon=True).start()

    def _recording_plan(self):
        """全天模式自动开录，并定期清理过期/超量录像。"""
        try:
            if core.ensure_recording():
                self.root.after(0, self._fetch_recording)
        except Exception:  # noqa: BLE001
            pass
        now = time.time()
        if now - getattr(self, "_rec_clean_at", 0) > 300:
            self._rec_clean_at = now
            try:
                core.cleanup_records()
            except Exception:  # noqa: BLE001
                pass

    def open_record_dir(self):
        target = core.record_dir()
        os.makedirs(target, exist_ok=True)
        os.startfile(target)

    def _fetch_recording(self):
        try:
            status = core.recording_status()
        except Exception:  # noqa: BLE001
            return
        self.root.after(0, lambda: self._apply_recording(status))

    def _apply_recording(self, status):
        if not hasattr(self, "rec_state"):
            return
        self.recording_active = bool(status.get("active"))
        segments = int(status.get("segments", 0))
        limit = float(status.get("max_gb") or 0)
        detail = f"{segments} 段 · {fmt_bytes(status.get('bytes', 0))}"
        if limit:
            detail += f" / {limit:g} GB"
        if self.recording_active:
            self.rec_dot.config(fg=BAD)
            self.rec_state.config(text="录像中", fg=TEXT)
            detail += f" · {fmt_duration(status.get('seconds', 0))}"
            self.btn_record.config(text="停止录像")
        else:
            self.rec_dot.config(fg=IDLE)
            self.rec_state.config(text="未录像", fg=MUTED)
            free = float(status.get("disk_free_gb") or 0)
            if free:
                detail += f" · 剩余 {free:.0f} GB"
            self.btn_record.config(text="开始录像")
        self.rec_detail.config(text=detail)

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
        resp = core.gb_control(payload)
        return "已发送" if resp.get("ok", True) else "失败"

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

    # ---------------- 实时预览（监控墙） ----------------

    def _page_preview(self):
        page = self._page()
        p = page.inner
        self._heading(p, "实时预览", "来自本机 RTSP，切换页面会自动停止拉流。")

        bar = tk.Frame(p, bg=BG)
        bar.pack(fill="x", pady=(S(10), S(0)))
        self.pv_buttons = {}
        for count in PV_LAYOUTS:
            btn = FlatButton(
                bar, str(count), kind="segment", padx=13, pady=3, font_size=8,
                command=lambda n=count: self.set_preview_layout(n))
            btn.pack(side="left", padx=(S(0), S(6)))
            self.pv_buttons[count] = btn

        self.btn_preview = self._button(bar, "开始预览", self.toggle_preview,
                                        primary=True)
        self.btn_preview.pack(side="right")
        self.preview_info = tk.Label(bar, text="", bg=BG, fg=MUTED,
                                     font=(MONO, 8))
        self.preview_info.pack(side="right", padx=S(12))

        self.pv_wall = tk.Frame(p, bg=BG)
        self.pv_wall.pack(fill="both", expand=True, pady=(S(10), S(0)))
        self.pv_cells = []
        self.pv_layout = 0
        layout, cells = load_preview_layout()
        self._pv_saved_cells = cells
        self.set_preview_layout(layout)
        self._pv_saved_cells = []
        return page

    def set_preview_layout(self, count):
        """切换分屏：已选通道保留，新增格子按顺序补通道。"""
        count = count if count in PV_LAYOUTS else 1
        if count == self.pv_layout:
            return
        was_on = self.preview_on
        self.stop_preview()
        self.pv_layout = count
        for key, btn in self.pv_buttons.items():
            btn.set_selected(key == count)
        for cell in self.pv_cells:
            cell.destroy()
        self.pv_cells = []

        cols, rows = PV_LAYOUTS[count]
        for i in range(cols):
            self.pv_wall.columnconfigure(i, weight=1, uniform="pv")
        for i in range(rows):
            self.pv_wall.rowconfigure(i, weight=1, uniform="pv")
        for i in range(cols * rows):
            cell = WallCell(self, self.pv_wall, i)
            cell.frame.grid(row=i // cols, column=i % cols,
                            sticky="nsew", padx=S(2), pady=S(2))
            self.pv_cells.append(cell)
        self._fill_preview_channels()
        self._save_preview()
        if was_on:
            self.start_preview()

    def _fill_preview_channels(self):
        """默认按通道顺序填满，多余的格子留空。"""
        total = self._channel_total()
        saved = list(getattr(self, "_pv_saved_cells", []))
        for i, cell in enumerate(self.pv_cells):
            want = saved[i] if i < len(saved) else 0
            if not want:
                want = i + 1 if i + 1 <= total else 0
            cell.set_channel(want if 0 <= want <= total else 0, save=False)

    def _channel_total(self):
        try:
            return max(1, len(core.source_channels()))
        except Exception:  # noqa: BLE001
            return 1

    def _save_preview(self):
        save_preview_layout(self.pv_layout,
                            [c.channel for c in self.pv_cells])

    def toggle_preview(self):
        if self.preview_on:
            self.stop_preview()
        else:
            self.start_preview()

    def start_preview(self):
        if self.preview_on:
            return
        if not core.tcp_open(8554):
            for cell in self.pv_cells:
                cell.show_text("RTSP 未运行\n先启动 RTSP 服务")
            return
        self.preview_on = True
        self.btn_preview.config(text="停止预览")
        for cell in self.pv_cells:
            cell.start()
        self.root.after(60, self._preview_tick)

    def stop_preview(self):
        self.preview_on = False
        for cell in self.pv_cells:
            cell.stop()
        if hasattr(self, "btn_preview"):
            self.btn_preview.config(text="开始预览")
        if hasattr(self, "preview_info"):
            self.preview_info.config(text="")

    def _preview_tick(self):
        if not self.preview_on:
            return
        if not self.minimized:
            for cell in self.pv_cells:
                cell.pump()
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

        self.access_holder = tk.Frame(p, bg=BG)
        self.access_holder.pack(fill="x")
        self._render_access()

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

    def _access_ip(self):
        ip = (self.status or {}).get("ip") if self.status else ""
        return ip or core.detect_ip()

    def _rtsp_prefix(self):
        cfg = core.onvif_config()
        auth = cfg.get("rtsp_auth") or {}
        if auth.get("enabled") and auth.get("username"):
            return (f"{urllib.parse.quote(str(auth['username']), safe='')}:"
                    f"{urllib.parse.quote(str(auth.get('password', '')), safe='')}@")
        return ""

    @staticmethod
    def _profile_token(index, sub=False):
        if index == 0:
            return "Profile_Sub" if sub else "Profile_Main"
        n = index + 1
        return f"Profile_Ch{n}_Sub" if sub else f"Profile_Ch{n}"

    def _render_access(self):
        """接入页随通道数重建：单路沿用两行，多路按通道展开。"""
        holder = getattr(self, "access_holder", None)
        if holder is None:
            return
        for child in holder.winfo_children():
            child.destroy()
        self.access_vars = {}

        ip = self._access_ip()
        prefix = self._rtsp_prefix()
        cfg = core.onvif_config()
        sub_on = bool((cfg.get("sub_stream") or {}).get("enabled", True))
        channels = core.source_channels()
        count = len(channels)

        stream_card = self._card(holder, pady=(14, 0))
        rows = []
        if count == 1:
            rows.append(("rtsp", "RTSP", "rtsp://{prefix}{ip}:8554/live"))
            if sub_on:
                rows.append(("sub", "副码流", "rtsp://{prefix}{ip}:8554/live_sub"))
        else:
            for index in range(count):
                main, sub = core.capture_paths(index)
                rows.append((f"ch{index}m", f"通道 {index + 1} 主",
                             f"rtsp://{{prefix}}{{ip}}:8554/{main}",
                             self._profile_token(index)))
                if sub_on:
                    rows.append((f"ch{index}s", "副",
                                 f"rtsp://{{prefix}}{{ip}}:8554/{sub}",
                                 self._profile_token(index, sub=True)))
        self._access_card_rows(stream_card, rows, ip, prefix)

        device_card = self._card(holder, pady=(12, 0))
        device_rows = [
            ("onvif", "ONVIF", "http://{ip}:8000/onvif/device_service"),
            ("events", "事件", "http://{ip}:8000/onvif/events_service"),
            ("snapshot", "快照", "http://{ip}:8000/snapshot.jpg"),
            ("user", "ONVIF 账号", ""),
            ("pass", "ONVIF 密码", ""),
        ]
        self._access_card_rows(device_card, device_rows, ip, prefix)

    def _access_card_rows(self, card, rows, ip, prefix):
        for idx, row_data in enumerate(rows):
            key, label, tmpl = row_data[0], row_data[1], row_data[2]
            profile = row_data[3] if len(row_data) > 3 else ""
            if idx:
                tk.Frame(card, bg=LINE, height=1).pack(fill="x", padx=S(16))
            row = tk.Frame(card, bg=CARD)
            row.pack(fill="x", padx=S(16), pady=S(8))
            tk.Label(row, text=label, bg=CARD, fg=MUTED, width=12, anchor="w",
                     font=(FONT, 9)).pack(side="left", padx=(0, S(6)))
            if tmpl:
                value = tmpl.format(ip=ip, prefix=prefix)
            elif key == "user":
                value = str((core.onvif_config().get("auth") or {})
                            .get("username", ""))
            else:
                value = str((core.onvif_config().get("auth") or {})
                            .get("password", ""))
            var = tk.StringVar(value=value)
            entry = tk.Entry(row, textvariable=var, relief="flat", bd=0,
                             bg="#f7f8fa", fg=TEXT, font=(MONO, 9),
                             highlightthickness=1, highlightbackground=LINE,
                             readonlybackground="#f7f8fa")
            entry.config(state="readonly")
            entry.pack(side="left", fill="x", expand=True, ipady=S(4))
            self._button(row, "复制", lambda v=var: self.copy(v.get()),
                         padx=10, pady=3, icon="copy").pack(
                side="left", padx=(S(8), S(0)))
            if profile:
                tk.Label(row, text=profile, bg=CARD, fg=MUTED,
                         font=(MONO, 8)).pack(side="right", padx=(S(8), S(0)))
            self.access_vars[key] = (var, entry)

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
        channels = svc.get("channels") or []
        server = svc.get("server", "")
        if len(channels) > 1:
            lines = [f"平台 {server}（IPC 独立设备 {len(channels)} 台）"]
            for i, c in enumerate(channels, 1):
                lines.append(f"设备{i} {c.get('device_id', '')}"
                             f"  通道ID {c.get('device_id', '')}")
            text = "\n".join(lines)
        else:
            text = (f"平台 {server}，设备ID {svc.get('device_id', '')}，"
                    f"通道ID {svc.get('channel_id', '')}")
        self.copy(text)

    # ---------------- 配置 ----------------

    def _page_config(self):
        page = self._page()
        p = page.inner
        self._heading(p, "配置", "修改后保存，部分参数需要重启对应服务才会生效。")

        seg = tk.Frame(p, bg=BG)
        seg.pack(fill="x", pady=(S(14), S(0)))
        self.cfg_tabs = {}
        for key, label in (("capture", "采集"), ("gb28181", "GB28181"),
                           ("onvif", "ONVIF"), ("recording", "录像"),
                           ("network", "网络"), ("alarm", "报警")):
            btn = FlatButton(
                seg, label, kind="segment", padx=16, pady=5,
                command=lambda k=key: self._load_config(k))
            btn.pack(side="left", padx=(S(0), S(6)))
            self.cfg_tabs[key] = btn

        # 采集设备独立标签：参数多、修改即时生效，单独给足高度和滚动，
        # 不再固定在每个表单上方占位。
        self.capture_area = tk.Frame(p, bg=BG)
        cap_canvas = tk.Canvas(self.capture_area, bg=BG,
                               highlightthickness=0, bd=0)
        cap_scroll = tk.Scrollbar(
            self.capture_area, orient="vertical", command=cap_canvas.yview,
            width=S(10), relief="flat", bd=0, highlightthickness=0)
        cap_canvas.configure(yscrollcommand=cap_scroll.set)
        cap_scroll.pack(side="right", fill="y")
        cap_canvas.pack(side="left", fill="both", expand=True)
        self.capture_canvas = cap_canvas
        capture_holder = tk.Frame(cap_canvas, bg=BG)
        self._cap_window = cap_canvas.create_window(
            (0, 0), window=capture_holder, anchor="nw")
        capture_holder.bind(
            "<Configure>",
            lambda _e: cap_canvas.configure(scrollregion=cap_canvas.bbox("all")))
        cap_canvas.bind(
            "<Configure>",
            lambda e: cap_canvas.itemconfigure(self._cap_window, width=e.width))
        cap_canvas.bind("<Enter>", self._capture_wheel_on)
        cap_canvas.bind("<Leave>", self._capture_wheel_off)

        # 采集设备（全局）：RTSP / ONVIF / GB28181 共用同一路采集。
        self.device_card = tk.Frame(capture_holder, bg=CARD,
                                    highlightbackground=LINE,
                                    highlightthickness=1, bd=0)
        self.device_card.pack(fill="x", pady=(S(2), S(0)))
        dev_inner = tk.Frame(self.device_card, bg=CARD)
        dev_inner.pack(fill="x", padx=S(12), pady=S(7))
        dev_top = tk.Frame(dev_inner, bg=CARD)
        dev_top.pack(fill="x")
        tk.Label(dev_top, text="采集设备", bg=CARD, fg=TEXT,
                 font=(FONT, 9, "bold")).pack(side="left")
        tk.Label(dev_top, text="三种协议共用，修改后点保存生效",
                 bg=CARD, fg=MUTED, font=(FONT, 8)).pack(
            side="left", padx=(S(8), S(0)))
        self.btn_devices = FlatButton(
            dev_top, "刷新设备", kind="secondary", padx=10, pady=2,
            command=self.refresh_devices)
        self.btn_devices.pack(side="right")

        self.chan_list = tk.Frame(dev_inner, bg=CARD)
        self.chan_list.pack(fill="x", pady=(S(6), S(0)))

        self.chan_footer = tk.Frame(dev_inner, bg=CARD)
        self.chan_footer.pack(fill="x", pady=(S(6), S(0)))

        self.audio_row = tk.Frame(dev_inner, bg=CARD)
        self.audio_row.pack(fill="x", pady=(S(4), S(0)))

        self.device_info = tk.Label(
            dev_inner, text="正在读取设备…", bg=CARD, fg=MUTED,
            font=(FONT, 8), anchor="w", justify="left")
        self.device_info.pack(fill="x", pady=(S(5), S(0)))

        # GB28181 / ONVIF 标签顶部只保留一行采集摘要，点击进入采集标签
        self.capture_summary = tk.Frame(p, bg=BG)
        self.capture_summary_label = tk.Label(
            self.capture_summary, text="", bg=BG, fg=MUTED,
            font=(FONT, 8), anchor="w", justify="left")
        self.capture_summary_label.pack(side="left", fill="x", expand=True)
        FlatButton(self.capture_summary, "采集设置", kind="secondary",
                   padx=10, pady=2, font_size=8,
                   command=lambda: self._load_config("capture")).pack(
            side="right")

        # 底部按钮先占住空间：窗口高度不够时，避免被上方滚动区挤成一条线
        bottom = tk.Frame(p, bg=BG)
        bottom.pack(side="bottom", fill="x", pady=(S(6), S(0)))
        self.bottom = bottom
        self.btn_save = self._button(bottom, "保存配置", self.save_config,
                                     primary=True, icon="save")
        self.btn_save.pack(side="left")
        self.cfg_hint = tk.Label(bottom, text="", bg=BG, fg=MUTED, font=(FONT, 8))
        self.cfg_hint.pack(side="left", padx=S(12))

        # 参数区：按分类分组，内容超出时滚动
        wrap = tk.Frame(p, bg=BG)
        wrap.pack(fill="both", expand=True, pady=(S(8), S(0)))
        self.config_wrap = wrap
        self.config_canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0, bd=0)
        self.config_scroll = tk.Scrollbar(
            wrap, orient="vertical", command=self.config_canvas.yview,
            width=S(10), relief="flat", bd=0, highlightthickness=0)
        self.config_canvas.configure(yscrollcommand=self.config_scroll.set)
        self.config_scroll.pack(side="right", fill="y")
        self.config_canvas.pack(side="left", fill="both", expand=True)
        holder = tk.Frame(self.config_canvas, bg=BG)
        self._cfg_window = self.config_canvas.create_window(
            (0, 0), window=holder, anchor="nw")
        holder.bind("<Configure>", self._on_cfg_frame)
        self.config_canvas.bind("<Configure>", self._on_cfg_canvas)
        self.config_canvas.bind("<Enter>", self._cfg_wheel_on)
        self.config_canvas.bind("<Leave>", self._cfg_wheel_off)
        holder.grid_columnconfigure(0, weight=1, uniform="cfg")
        holder.grid_columnconfigure(1, weight=1, uniform="cfg")
        self.config_holder = holder
        return page

    def _capture_wheel_on(self, _event=None):
        self.capture_canvas.bind_all("<MouseWheel>", self._capture_wheel)

    def _capture_wheel_off(self, _event=None):
        self.capture_canvas.unbind_all("<MouseWheel>")

    def _capture_wheel(self, event):
        self.capture_canvas.yview_scroll(int(-event.delta / 120), "units")

    def _sync_capture_card(self, which):
        """切换采集标签与表单标签：采集设置独立一页，表单标签只留一行摘要。"""
        capture = which == "capture"
        if capture:
            self.config_wrap.pack_forget()
            self.capture_summary.pack_forget()
            self.capture_area.pack(fill="both", expand=True,
                                   pady=(S(8), S(0)))
            self.btn_save.pack_forget()
            if self.capture_dirty or self.gb_dirty:
                self.cfg_hint.config(
                    text="有未保存的修改，点「保存并应用」后生效。",
                    fg=ACCENT)
            else:
                self.cfg_hint.config(
                    text="修改后点「保存并应用」，保存后再重启对应服务。",
                    fg=MUTED)
            return
        self.capture_area.pack_forget()
        if not self.config_wrap.winfo_manager():
            self.config_wrap.pack(fill="both", expand=True, pady=(S(8), S(0)))
        if which in ("gb28181", "onvif"):
            if not self.capture_summary.winfo_manager():
                self.capture_summary.pack(fill="x", pady=(S(8), S(0)),
                                          before=self.config_wrap)
        else:
            self.capture_summary.pack_forget()
        if not self.btn_save.winfo_manager():
            self.btn_save.pack(side="left")
        self.cfg_hint.config(text="")

    def _cfg_stamp(self, which):
        """配置页是否需要重建：配置文件没变就复用现有控件。

        采集状态单独刷新（_render_capture_panel），不参与这里的时间戳，
        否则 capture.json 每次更新都会让整页表单重建。
        """
        try:
            mtime = os.path.getmtime(
                os.path.join(paths.CONFIG_DIR, f"{which}.json"))
        except OSError:
            mtime = 0
        return (which, mtime)

    def _load_config(self, which, force=False):
        for key, btn in self.cfg_tabs.items():
            btn.set_selected(key == which)
        self.current_cfg = which
        self._sync_capture_card(which)
        if which == "capture":
            self.capture_info = core.read_runtime("capture.json") or {}
            self._render_capture_panel()
            self._update_device_info()
            return
        if (not force and self._cfg_key == self._cfg_stamp(which)
                and self.config_holder.winfo_children()):
            # 同一标签重复进入：只刷新采集状态，不销毁重建整页表单
            self.capture_info = core.read_runtime("capture.json") or {}
            self._render_capture_panel()
            self._update_device_info()
            self.cfg_hint.config(text="")
            return
        self._cfg_key = self._cfg_stamp(which)
        # 旧面板控件随子控件一起销毁，清掉引用避免刷新时访问已销毁控件
        self.alarm_panel = None
        self.alarm_state_label = None
        self.channel_panel = None
        for child in self.config_holder.winfo_children():
            child.destroy()
        self.cfg_hint.config(text="加载中…")

        def work():
            try:
                data = core.load_json(f"{which}.json", {}) or {}
                video, audio, capture, ips = [], [], {}, []
                if which == "onvif":
                    video, audio, _err = core.list_dshow_devices()
                    capture = core.read_runtime("capture.json") or {}
                elif which == "network":
                    ips = core.list_ipv4()
                self.root.after(0, lambda: self._render_form(
                    which, data, video, audio, capture, ips))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda e=exc: self.cfg_hint.config(
                    text=f"加载失败：{e}"))

        threading.Thread(target=work, daemon=True).start()

    def _on_cfg_frame(self, _event=None):
        if hasattr(self, "config_canvas"):
            self.config_canvas.configure(
                scrollregion=self.config_canvas.bbox("all"))

    def _on_cfg_canvas(self, event):
        self.config_canvas.itemconfigure(self._cfg_window, width=event.width)

    def _cfg_wheel_on(self, _event=None):
        self.config_canvas.bind_all("<MouseWheel>", self._cfg_wheel)

    def _cfg_wheel_off(self, _event=None):
        self.config_canvas.unbind_all("<MouseWheel>")

    def _cfg_wheel(self, event):
        self.config_canvas.yview_scroll(int(-event.delta / 120), "units")

    def refresh_devices(self):
        """插拔摄像头后重新枚举（ffmpeg 枚举结果有 30 秒缓存）。"""
        self.cfg_hint.config(text="正在刷新设备列表…", fg=MUTED)

        def work():
            video, audio, err = core.list_dshow_devices(refresh=True)
            capture = core.read_runtime("capture.json") or {}
            self.root.after(0, lambda: self._device_refreshed(
                video, audio, capture, err))

        threading.Thread(target=work, daemon=True).start()

    def _device_refreshed(self, video, audio, capture, err):
        self.device_lists = {"video": video or [], "audio": audio or []}
        self.capture_info = capture or {}
        self._render_capture_panel()
        self._update_device_info()
        if err:
            self.cfg_hint.config(text=f"设备枚举失败：{err}", fg=BAD)
        else:
            self.cfg_hint.config(text="设备列表已刷新", fg=OK)

    def _device_kind(self, name):
        if not name:
            return "未发现"
        low = str(name).lower()
        if core._is_virtual(name):
            return "虚拟"
        if "usb" in low:
            return "USB"
        if "integrated" in low or "内置" in name:
            return "内置"
        return "采集设备"

    @staticmethod
    def _short_name(name, limit=30):
        text = str(name or "")
        return text if len(text) <= limit else text[:limit - 1] + "…"

    def _device_options(self, path):
        """下拉选项：自动 + 本机设备；配置里的设备当前不在线时也保留。"""
        if path == "camera":
            names = self.device_lists.get("video") or []
            items = [("自动选择（推荐）", "auto")]
        else:
            names = self.device_lists.get("audio") or []
            items = [("自动选择（推荐）", "auto"), ("不使用音频", "none")]

        cfg = core.load_json("onvif.json", {}) or {}
        current = str(cfg.get(path) or "").strip()
        if current and current not in ("auto", "none") and current not in names:
            items.append((f"{self._short_name(current, 20)}（当前未连接）",
                          current))
        for name in names:
            label = self._short_name(name, 22)
            if path == "camera":
                label += f" · {self._device_kind(name)}"
            items.append((label, name))
        return items

    # ---------------- 采集通道列表 ----------------

    RES_PRESETS = ((1920, 1080), (1280, 720), (960, 540), (640, 360))
    FPS_PRESETS = (30, 25, 20, 15, 10)
    BITRATE_PRESETS = (8000, 4000, 3000, 2000, 1500, 1000, 800)

    def _capture_cfg(self):
        """采集页草稿：修改先放内存，点保存才写盘并重启。

        通道统一转成列表格式，后续增删和参数修改都在草稿上做，
        避免旧配置（channels 为数字）在草稿里反复展开。
        """
        if getattr(self, "capture_draft", None) is None:
            cfg = core.load_json("onvif.json", {}) or {}
            raw = (cfg.get("source") or {}).get("channels")
            if not isinstance(raw, list):
                cfg["source"] = {
                    "channels": [dict(c) for c in core.source_channels()]}
            self.capture_draft = cfg
            self.gb_draft = core.load_json("gb28181.json", {}) or {}
        return self.capture_draft

    def _draft_channels(self):
        cfg = self._capture_cfg()
        raw = (cfg.get("source") or {}).get("channels") or []
        items = [core._norm_channel(item, i)
                 for i, item in enumerate(raw[:core.MAX_CHANNELS])]
        return items or [core._norm_channel({}, 0)]

    def _draft_gb(self):
        self._capture_cfg()
        return self.gb_draft

    def _mark_capture_dirty(self, message=None):
        self.capture_dirty = True
        text = (f"{message}，" if message else "") + \
            "尚未保存，点「保存并应用」后生效。"
        self.cfg_hint.config(text=text, fg=ACCENT)

    def _render_capture_panel(self):
        """通道列表：每路独立来源、文件与编码参数（从草稿渲染）。"""
        if not hasattr(self, "chan_list"):
            return
        if not self.capture_info:
            self.capture_info = core.read_runtime("capture.json") or {}
        for holder in (self.chan_list, self.chan_footer, self.audio_row):
            for child in holder.winfo_children():
                child.destroy()

        cfg = self._capture_cfg()
        channels = self._draft_channels()
        has_camera = any(ch["type"] == "camera" for ch in channels)
        if has_camera:
            if not self.btn_devices.winfo_ismapped():
                self.btn_devices.pack(side="right")
        else:
            self.btn_devices.pack_forget()

        for index, ch in enumerate(channels):
            self._render_channel_row(index, ch, cfg, len(channels))
        self._render_channel_footer(len(channels), cfg)
        self._render_audio_row(cfg, has_camera)

    def _render_channel_row(self, index, ch, cfg, total):
        row = tk.Frame(self.chan_list, bg=CARD)
        row.pack(fill="x", pady=(S(4), S(0)))
        tk.Label(row, text=str(index + 1), bg=CARD, fg=MUTED, width=2,
                 font=(FONT, 8, "bold"), anchor="w").pack(side="left")
        reuse = ch.get("reuse")
        if reuse is not None:
            # 复用通道只共享画面，不再渲染来源与编码控件
            tk.Label(row, text=f"画面复用通道 {reuse + 1}", bg=CARD, fg=TEXT,
                     font=(FONT, 8), anchor="w").pack(side="left")
            tk.Label(row, text="不单独编码", bg=CARD, fg=MUTED,
                     font=(FONT, 7)).pack(side="left", padx=(S(6), S(0)))
        else:
            SelectBox(
                row, ch["type"],
                [("摄像头", "camera"), ("图片", "image"), ("视频", "video")],
                width=5, font_size=8,
                command=lambda v, i=index: self._apply_channel_type(i, v)
            ).pack(side="left")

            if ch["type"] == "camera":
                SelectBox(
                    row, str(cfg.get("camera") or "auto"),
                    self._device_options("camera"), width=22, font_size=8,
                    command=lambda v, i=index: self._apply_channel_device(i, v)
                ).pack(side="left", padx=(S(6), S(0)))
            else:
                name = os.path.basename(ch["path"]) or "内置默认画面"
                tk.Label(row, text=self._short_name(name, 24), bg="#f7f8fa",
                         fg=TEXT, font=(MONO, 8), anchor="w", padx=S(6),
                         highlightthickness=1, highlightbackground=LINE).pack(
                    side="left", fill="x", expand=True, padx=(S(6), S(6)))
                FlatButton(
                    row, "更换", kind="secondary", padx=8, pady=1, font_size=8,
                    command=lambda i=index, k=ch["type"]:
                        self._pick_source_file(i, k)).pack(side="left")

        if total > 1:
            FlatButton(
                row, "✕", kind="secondary", padx=7, pady=1, font_size=8,
                command=lambda i=index: self._remove_channel(i)).pack(
                side="right", padx=(S(4), S(0)))

        # 画面复用：只能复用排在前面的通道，避免互相引用
        if total > 1 and index > 0:
            options = [("独立画面", "")]
            for src in range(index):
                options.append((f"复用通道 {src + 1}", str(src)))
            SelectBox(
                row, "" if reuse is None else str(reuse), options,
                width=10, font_size=8,
                command=lambda v, i=index:
                    self._apply_channel_reuse(i, v)).pack(
                side="right", padx=(S(4), S(0)))

        meta = tk.Frame(self.chan_list, bg=CARD)
        meta.pack(fill="x", padx=(S(26), S(0)), pady=(S(2), S(0)))
        if reuse is not None:
            tk.Label(meta, text=f"分辨率 / 帧率 / 码率跟随通道 {reuse + 1}",
                     bg=CARD, fg=MUTED, font=(FONT, 7)).pack(side="left")
        else:
            current_res = ""
            if ch.get("width") and ch.get("height"):
                current_res = f"{ch['width']}x{ch['height']}"
            tk.Label(meta, text="分辨率", bg=CARD, fg=MUTED,
                     font=(FONT, 7)).pack(side="left", padx=(S(0), S(3)))
            self._param_select(
                meta, self._res_options(current_res), current_res,
                lambda v, i=index: self._apply_channel_res(i, v))
            tk.Label(meta, text="帧率", bg=CARD, fg=MUTED,
                     font=(FONT, 7)).pack(side="left", padx=(S(4), S(3)))
            self._param_select(
                meta, self._num_options(self.FPS_PRESETS, ch.get("fps"), "fps"),
                str(ch.get("fps") or ""),
                lambda v, i=index: self._apply_channel(
                    i, {"fps": self._num(v)}, "通道参数已更新"))
            tk.Label(meta, text="码率", bg=CARD, fg=MUTED,
                     font=(FONT, 7)).pack(side="left", padx=(S(4), S(3)))
            self._param_select(
                meta, self._num_options(self.BITRATE_PRESETS, ch.get("bitrate"), "k"),
                str(ch.get("bitrate") or ""),
                lambda v, i=index: self._apply_channel(
                    i, {"bitrate": self._num(v)}, "通道参数已更新"))
            if ch["type"] == "video":
                self._param_select(
                    meta, [("循环", "true"), ("单次", "false")],
                    "true" if ch.get("loop", True) else "false",
                    lambda v, i=index: self._apply_channel(
                        i, {"loop": v == "true"}, "通道参数已更新"))
                self._param_select(
                    meta, [("保留声音", "true"), ("静音", "false")],
                    "true" if ch.get("audio") else "false",
                    lambda v, i=index: self._apply_channel(
                        i, {"audio": v == "true"}, "通道参数已更新"))
        self._render_channel_id_row(index)
        if index + 1 < total:
            tk.Frame(self.chan_list, bg=LINE, height=S(1)).pack(
                fill="x", pady=(S(7), S(0)))

    def _render_channel_id_row(self, index):
        """每路单独填国标通道 ID：输入即进草稿，保存时统一校验。"""
        row = tk.Frame(self.chan_list, bg=CARD)
        row.pack(fill="x", padx=(S(26), S(0)), pady=(S(2), S(0)))
        tk.Label(row, text="国标通道 ID", bg=CARD, fg=MUTED,
                 font=(FONT, 7)).pack(side="left", padx=(S(0), S(3)))
        var = tk.StringVar(value=self._gb_channel_id(index))
        var.trace_add(
            "write",
            lambda *_a, i=index, v=var: self._draft_channel_id(i, v.get()))
        entry = tk.Entry(
            row, textvariable=var, width=22, relief="flat", bd=0,
            bg="#ffffff", fg=TEXT, font=(MONO, 8), highlightthickness=1,
            highlightbackground="#d9dde2", highlightcolor=ACCENT,
            insertbackground=TEXT)
        entry.pack(side="left", ipady=S(1), padx=(S(0), S(6)))
        tk.Label(row, text="留空则按基础 ID 递增", bg=CARD, fg=MUTED,
                 font=(FONT, 7)).pack(side="left")

    def _draft_channel_id(self, index, value):
        """输入过程中只更新草稿，不校验、不重建控件，避免打断输入。"""
        gb = self._draft_gb()
        channel = gb.setdefault("channel", {})
        count = max(1, len(self._draft_channels()))
        items = [dict(item or {}) for item in (channel.get("items") or [])]
        while len(items) < count:
            items.append(self._gb_new_item(gb, len(items)))
        value = str(value or "").strip()
        default = self._gb_default_channel_id(index)
        if not value or value == default:
            items[index].pop("id", None)
        else:
            items[index]["id"] = value
        channel["items"] = items
        self.gb_dirty = True
        self.cfg_hint.config(
            text="国标通道 ID 已修改，尚未保存，"
                 "点「保存并应用」后生效。", fg=ACCENT)

    def _gb_default_channel_id(self, index):
        """没单独设置时，按基础通道号末四位递增算出的 ID。"""
        gb = getattr(self, "gb_draft", None) or \
            core.load_json("gb28181.json", {}) or {}
        base = str((gb.get("channel") or {}).get("id") or "").strip()
        if base and len(base) >= 4:
            prefix, tail = base[:-4], base[-4:]
            try:
                return f"{prefix}{int(tail) + index:04d}"
            except ValueError:
                return base
        return base

    def _gb_channel_id(self, index):
        """当前生效的国标通道 ID：通道表里的值优先，否则用递增默认值。"""
        gb = getattr(self, "gb_draft", None) or \
            core.load_json("gb28181.json", {}) or {}
        items = (gb.get("channel") or {}).get("items") or []
        if 0 <= index < len(items):
            cid = str((items[index] or {}).get("id") or "").strip()
            if cid:
                return cid
        return self._gb_default_channel_id(index)

    def _mark_gb_dirty(self, message=None):
        self.gb_dirty = True
        text = (f"{message}，" if message else "") + \
            "尚未保存，点「保存并应用」后生效。"
        self.cfg_hint.config(text=text, fg=ACCENT)

    def _restart_gb(self, message):
        """改通道表只影响国标服务，不动采集和其他服务。"""
        status = self.status or core.status()
        running = ((status.get("services") or {}).get("gb28181")
                   or {}).get("running")
        if not running:
            self.cfg_hint.config(text=f"{message}，国标服务启动后生效。", fg=OK)
            return
        self.cfg_hint.config(text=f"{message}，正在重启国标服务…", fg=MUTED)

        def work():
            try:
                core.restart_service("gb28181")
                core.invalidate_status()
                self.status = core.status(force=True)
                self.root.after(0, lambda: self.cfg_hint.config(
                    text=f"{message}，平台需重新查询目录。", fg=OK))
            except Exception as exc:  # noqa: BLE001
                self.root.after(0, lambda: self.cfg_hint.config(
                    text=f"{message}，但国标服务重启失败：{exc}", fg=BAD))

        threading.Thread(target=work, daemon=True).start()

    def _param_select(self, parent, options, value, command):
        SelectBox(parent, str(value or ""), options, width=9, font_size=8,
                  command=command).pack(side="left", padx=(S(0), S(8)))

    @staticmethod
    def _num(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _res_options(self, current):
        opts = [("跟随全局", "")]
        for w, h in self.RES_PRESETS:
            opts.append((f"{w}×{h}", f"{w}x{h}"))
        if current and current not in [v for _, v in opts]:
            w, _, h = current.partition("x")
            opts.insert(1, (f"{w}×{h}", current))
        return opts

    def _num_options(self, presets, current, suffix):
        opts = [("跟随全局", "")]
        for n in presets:
            opts.append((f"{n}{suffix}", str(n)))
        if current and str(current) not in [v for _, v in opts]:
            opts.insert(1, (f"{current}{suffix}", str(current)))
        return opts

    def _render_channel_footer(self, count, cfg):
        box = self.chan_footer
        add = FlatButton(
            box, "＋ 添加通道", kind="secondary", padx=10, pady=2, font_size=8,
            command=self._add_channel)
        add.pack(side="left")
        if count >= core.MAX_CHANNELS:
            add.config(state="disabled")

        dirty = bool(self.capture_dirty or self.gb_dirty)
        FlatButton(
            box, "保存并应用",
            kind="primary" if dirty else "secondary",
            padx=12, pady=2, font_size=8,
            command=self._save_capture_all).pack(
            side="right", padx=(S(6), S(0)))

        SelectBox(
            box, str(cfg.get("encoder") or "auto").lower(),
            core.ENCODER_CHOICES, width=6, font_size=8,
            command=self._apply_encoder).pack(side="right", padx=(S(4), S(0)))
        tk.Label(box, text="编码器", bg=CARD, fg=MUTED,
                 font=(FONT, 8)).pack(side="right")

    def _render_audio_row(self, cfg, has_camera):
        if not has_camera:
            return
        row = self.audio_row
        tk.Label(row, text="麦克风", bg=CARD, fg=MUTED,
                 font=(FONT, 8)).pack(side="left")
        SelectBox(
            row, str(cfg.get("microphone") or "auto"),
            self._device_options("microphone"), width=18, font_size=8,
            command=lambda v: self._apply_capture("microphone", v)
        ).pack(side="left", padx=(S(4), S(12)))
        tk.Label(row, text="音频", bg=CARD, fg=MUTED,
                 font=(FONT, 8)).pack(side="left")
        SelectBox(
            row, "true" if (cfg.get("audio") or {}).get("enabled", True)
            else "false", [("开", "true"), ("关", "false")], width=4,
            font_size=8, command=self._apply_audio).pack(
            side="left", padx=(S(4), S(0)))

    def _apply_channel(self, index, patch, message):
        cfg = self._capture_cfg()
        channels = [dict(c) for c in self._draft_channels()]
        if not 0 <= index < len(channels):
            return
        current = channels[index]
        # 0 表示「跟随全局」，None 表示删除该字段（如取消画面复用）
        drop = [key for key, value in patch.items()
                if value is None or (value == 0 and key in
                                     ("width", "height", "fps", "bitrate"))]
        apply = {key: value for key, value in patch.items()
                 if key not in drop}
        changed = {key: value for key, value in apply.items()
                   if str(current.get(key, "")) != str(value)}
        need_drop = [key for key in drop if key in current]
        if not changed and not need_drop:
            return
        for key in need_drop:
            current.pop(key, None)
        current.update(changed)
        cfg["source"] = {"channels": channels}
        self._mark_capture_dirty(message)
        self._render_capture_panel()

    def _apply_channel_reuse(self, index, value):
        """设置或取消画面复用：只共享采集流，目录信息不受影响。"""
        try:
            reuse = int(value)
        except (TypeError, ValueError):
            reuse = None
        if reuse is not None and not 0 <= reuse < index:
            reuse = None
        channels = self._draft_channels()
        if not 0 <= index < len(channels):
            return
        if channels[index].get("reuse") == reuse:
            return
        if reuse is None:
            self._apply_channel(index, {"reuse": None}, "通道已改为独立画面")
        else:
            self._apply_channel(
                index, {"reuse": reuse},
                f"通道 {index + 1} 复用通道 {reuse + 1} 的画面")

    def _apply_channel_type(self, index, kind):
        channels = self._draft_channels()
        if 0 <= index < len(channels) and channels[index]["type"] == kind:
            return
        label = {"camera": "摄像头", "image": "图片", "video": "视频"}[kind]
        patch = {"type": kind}
        if kind != "camera":
            patch["path"] = ""
        self._apply_channel(index, patch, f"通道 {index + 1} 切换为{label}")

    def _apply_channel_device(self, index, value):
        cfg = self._capture_cfg()
        if str(cfg.get("camera") or "") == str(value):
            return
        cfg["camera"] = value
        self._mark_capture_dirty("摄像头已切换")
        self._render_capture_panel()

    def _apply_channel_res(self, index, value):
        if value:
            width, _, height = value.partition("x")
            patch = {"width": self._num(width), "height": self._num(height)}
        else:
            patch = {"width": 0, "height": 0}
        self._apply_channel(index, patch, "分辨率已更新")

    def _apply_encoder(self, value):
        cfg = self._capture_cfg()
        if str(cfg.get("encoder") or "auto") == value:
            return
        cfg["encoder"] = value
        self._mark_capture_dirty("编码器已切换")
        self._render_capture_panel()

    def _gb_new_item(self, gb, index):
        """构造一条国标目录通道，ID 按基础通道号递增。"""
        channel = gb.get("channel") or {}
        items = channel.get("items") or []
        device = gb.get("device") or {}
        # 新通道继承通道 1 的厂商/型号/位置，名称按序号追加
        base = dict(items[0]) if items else {}
        base_id = str(channel.get("id") or "")
        if base_id and len(base_id) >= 4:
            prefix, tail = base_id[:-4], base_id[-4:]
            try:
                start = int(tail)
            except ValueError:
                start = 1
            cid = f"{prefix}{start + index:04d}"
        else:
            cid = base_id
        name = str(base.get("name") or device.get("name") or "USB Camera")
        head, sep, tail = name.rpartition(" ")
        if sep and tail.isdigit():
            name = head
        # 新通道的虚拟坐标在通道 1 附近错开，地图上不会叠成一个点。
        # 方向按黄金角分散，半径随序号递增，再叠一点随机抖动。
        base_lon = float(base.get("longitude", device.get("longitude", 0)))
        base_lat = float(base.get("latitude", device.get("latitude", 0)))
        angle = index * 2.399963 + random.uniform(-0.4, 0.4)
        radius = 0.0004 + 0.0002 * index + random.uniform(0, 0.00015)
        return {
            "id": cid,
            "name": f"{name} {index + 1}",
            "manufacturer": (base.get("manufacturer")
                             or device.get("manufacturer") or "USB"),
            "model": base.get("model") or device.get("model") or "",
            "address": base.get("address") or "",
            "longitude": round(base_lon + radius * math.cos(angle), 6),
            "latitude": round(base_lat + radius * math.sin(angle), 6),
        }

    def _sync_gb_channel_items(self, index=None):
        """采集通道增删后同步国标目录草稿，保存时一起写盘。"""
        count = max(1, len(self._draft_channels()))
        gb = self._draft_gb()
        channel = gb.setdefault("channel", {})
        items = list(channel.get("items") or [])
        if index is not None and 0 <= index < len(items):
            items.pop(index)
        while len(items) < count:
            items.append(self._gb_new_item(gb, len(items)))
        channel["items"] = items[:count]
        self.gb_dirty = True

    def _add_channel(self):
        """新增通道继承通道 1 的通道级参数，摄像头被占用时默认图片。"""
        cfg = self._capture_cfg()
        channels = [dict(c) for c in self._draft_channels()]
        if len(channels) >= core.MAX_CHANNELS:
            return
        base = dict(channels[0])
        base["type"] = "image"
        base["path"] = ""
        base["audio"] = False
        channels.append(base)
        cfg["source"] = {"channels": channels}
        self._sync_gb_channel_items()
        self._mark_capture_dirty(f"已添加通道 {len(channels)}")
        self._render_capture_panel()

    def _remove_channel(self, index):
        cfg = self._capture_cfg()
        channels = [dict(c) for c in self._draft_channels()]
        if len(channels) <= 1 or not 0 <= index < len(channels):
            return
        channels.pop(index)
        # 删除后重排复用关系：指向被删通道的回到独立画面，
        # 指向后面通道的前移一位
        for i, ch in enumerate(channels):
            reuse = ch.get("reuse")
            if reuse is None:
                continue
            if reuse == index:
                ch.pop("reuse", None)
            elif reuse > index:
                ch["reuse"] = reuse - 1
            if ch.get("reuse") is not None and not 0 <= ch["reuse"] < i:
                ch.pop("reuse", None)
        cfg["source"] = {"channels": channels}
        self._sync_gb_channel_items(index)
        self._mark_capture_dirty("通道已删除")
        self._render_capture_panel()

    def _pick_source_file(self, index, kind):
        if kind == "image":
            types = [("图片", "*.jpg;*.jpeg;*.png;*.bmp"),
                     ("所有文件", "*.*")]
            title = "选择模拟画面图片"
        else:
            types = [("视频", "*.mp4;*.mkv;*.mov;*.avi;*.ts;*.m4v"),
                     ("所有文件", "*.*")]
            title = "选择模拟画面视频"
        path = filedialog.askopenfilename(
            parent=self.root, filetypes=types, title=title)
        if not path:
            return
        self._apply_channel(index, {"type": kind,
                                    "path": os.path.normpath(path)},
                            "模拟源文件已更新")

    def _apply_capture(self, key, value):
        cfg = self._capture_cfg()
        if str(cfg.get(key) or "") == str(value):
            return
        cfg[key] = value
        self._mark_capture_dirty("设备已切换")
        self._render_capture_panel()

    def _apply_audio(self, value):
        cfg = self._capture_cfg()
        audio = dict(cfg.get("audio") or {})
        enabled = value == "true"
        if bool(audio.get("enabled", True)) == enabled:
            return
        audio["enabled"] = enabled
        cfg["audio"] = audio
        self._mark_capture_dirty("音频已" + ("开启" if enabled else "关闭"))
        self._render_capture_panel()

    def _save_capture_all(self):
        """保存采集页草稿：先写盘，再提示并重启受影响的服务。"""
        cfg = self._capture_cfg()
        gb = self.gb_draft
        capture_dirty = bool(self.capture_dirty)
        gb_dirty = bool(self.gb_dirty)
        if not capture_dirty and not gb_dirty:
            self.cfg_hint.config(text="没有需要保存的修改。", fg=OK)
            return
        if gb_dirty:
            for item in (gb.get("channel") or {}).get("items") or []:
                cid = str((item or {}).get("id") or "").strip()
                if cid and not (len(cid) == 20 and cid.isdigit()):
                    self.cfg_hint.config(
                        text=f"国标通道 ID 应为 20 位数字：{cid}", fg=BAD)
                    return
        try:
            if capture_dirty:
                core.save_json("onvif.json", cfg)
            if gb_dirty and gb is not None:
                core.save_json("gb28181.json", gb)
        except OSError as exc:
            self.cfg_hint.config(text=f"保存失败：{exc}", fg=BAD)
            return
        self.capture_draft = None
        self.gb_draft = None
        self.capture_dirty = False
        self.gb_dirty = False
        core.invalidate_status()
        self._cfg_cache_at = 0.0
        self._render_capture_panel()
        if capture_dirty:
            self.cfg_hint.config(text="配置已保存，正在重启采集…", fg=MUTED)
            self._restart_capture()
        if gb_dirty:
            self._restart_gb("国标目录已保存")
        if not capture_dirty and not gb_dirty:
            self.cfg_hint.config(
                text="配置已保存，启动服务后生效。", fg=OK)

    def _save_capture_config(self, cfg, message):
        try:
            core.save_json("onvif.json", cfg)
        except OSError as exc:
            self.cfg_hint.config(text=f"保存失败：{exc}", fg=BAD)
            self._render_capture_panel()
            return False
        core.invalidate_status()
        self._cfg_cache_at = 0.0
        self.cfg_hint.config(text=f"{message}，正在重启采集…", fg=MUTED)
        return True

    def _restart_capture(self):
        status = self.status or core.status()
        services = status.get("services") or {}
        names = [n for n in ("rtsp", "onvif")
                 if (services.get(n) or {}).get("running")]
        # 只跑 GB 时采集由 GB 自动带起，这里直接重启 RTSP 让新源生效
        if not names and (services.get("gb28181") or {}).get("running"):
            names = ["rtsp"]
        self.device_info.config(text="正在应用新的采集设置…", fg=MUTED)

        if not names:
            self._capture_applied([], core.read_runtime("capture.json") or {})
            return

        core.log(f"[app] 采集配置变更，主动重启 {'、'.join(names)}")

        def work():
            errors = []
            for name in names:
                try:
                    core.restart_service(name)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{name}: {exc}")
            time.sleep(0.8)
            core.invalidate_status()
            cap = core.read_runtime("capture.json") or {}
            self.root.after(0, lambda: self._capture_applied(errors, cap))

        threading.Thread(target=work, daemon=True).start()

    def _capture_applied(self, errors, cap):
        self.capture_info = cap or {}
        self._render_capture_panel()
        self._update_device_info()
        try:
            self.status = core.status(force=True)
        except Exception:  # noqa: BLE001
            pass
        if errors:
            self.cfg_hint.config(
                text="配置已保存，但重启失败：" + "；".join(errors), fg=BAD)
        else:
            self.cfg_hint.config(text="采集设置已生效。", fg=OK)

    def _update_device_info(self):
        if not hasattr(self, "device_info"):
            return
        cap = self.capture_info or {}
        channels = cap.get("channels")
        if not isinstance(channels, list) or not channels:
            self.device_info.config(text="尚未启动采集")
            if hasattr(self, "capture_summary_label"):
                self.capture_summary_label.config(text="采集：尚未启动")
            return

        total = len(channels)
        reused = [c for c in channels if c.get("reuse")]
        own = [c for c in channels if not c.get("reuse")]
        cam = [c for c in own if c.get("type") == "camera"]
        img = sum(1 for c in own if c.get("type") == "image")
        vid = sum(1 for c in own if c.get("type") == "video")
        parts = [f"{total} 路"]
        if reused:
            parts.append(f"其中 {len(reused)} 路复用画面")
        if cam:
            name = cam[0].get("camera") or ""
            parts.append(f"摄像头 {self._short_name(name, 20)}" if name
                         else "摄像头")
        if img:
            parts.append(f"图片 {img}")
        if vid:
            parts.append(f"视频 {vid}")
        first = channels[0]
        if first.get("width"):
            parts.append(f"{first.get('width')}×{first.get('height')}"
                         f"@{first.get('fps', '')}")
        if first.get("encoder"):
            parts.append(self._encoder_label(first["encoder"]))
        text = " · ".join(parts)
        self.device_info.config(text=text)
        if hasattr(self, "capture_summary_label"):
            self.capture_summary_label.config(text="采集：" + text)

    @staticmethod
    def _encoder_label(name):
        return {
            "h264_amf": "AMD", "hevc_amf": "AMD",
            "h264_nvenc": "NVIDIA", "hevc_nvenc": "NVIDIA",
            "h264_qsv": "Intel", "hevc_qsv": "Intel",
            "h264_mf": "系统", "hevc_mf": "系统",
        }.get(name, "CPU")

    @staticmethod
    def _fmt_geo(lat, lon):
        try:
            return f"纬度 {float(lat):.6f}, 经度 {float(lon):.6f}"
        except (TypeError, ValueError):
            return "纬度 0.000000, 经度 0.000000"

    def _pick_location(self, var):
        nums = re.findall(r"-?\d+(?:\.\d+)?", var.get())
        lat, lon = 39.916527, 116.397128
        if len(nums) >= 2:
            try:
                lat, lon = float(nums[0]), float(nums[1])
            except ValueError:
                pass
        LocationPicker(
            self.root, lat, lon,
            lambda la, lo: var.set(self._fmt_geo(la, lo)))

    def _pick_record_dir(self, var):
        current = var.get().strip()
        initial = current if os.path.isdir(current) else core.record_dir()
        path = filedialog.askdirectory(
            parent=self.root, initialdir=initial,
            title="选择录像存储目录")
        if path:
            var.set(os.path.normpath(path))

    @staticmethod
    def _ensure_option(options, value):
        """当前值不在预设档位里时补一项，避免下拉显示和实际值不一致。"""
        text = str(value if value is not None else "")
        if any(str(v) == text for _, v in options):
            return list(options)
        return list(options) + [(f"{text}（当前）", text)]

    def _network_options(self):
        items = [("自动（默认路由）", "auto")]
        for item in getattr(self, "network_ips", []):
            label = (f"{item['name']} · {item['ip']}"
                     if item.get("name") else item["ip"])
            items.append((label, item["ip"]))
        return items

    def _field_visible(self, path):
        dep = self.cfg_depends.get(path)
        if not dep:
            return True
        other, values = dep
        item = (self.forms.get(self.current_cfg) or {}).get(other)
        if not item:
            return True
        return str(item[0].get()) in values

    def _reflow_form(self):
        """按分组和显示条件重新排布字段（隐藏项不占位置）。"""
        if not getattr(self, "cfg_group_rows", None):
            return
        row = 0
        for gi, paths in enumerate(self.cfg_group_paths):
            cap = self.cfg_group_rows[gi]
            visible = [p for p in paths if self._field_visible(p)]
            if not visible:
                cap.grid_remove()
                for path in paths:
                    self.cfg_rows[path].grid_remove()
                continue
            cap.grid(row=row, column=0, columnspan=2, sticky="ew",
                     pady=(S(10) if row else S(0), S(2)))
            row += 1
            r = row
            col = 0
            for path in visible:
                if path in ("device.position", "dir"):
                    # 地图坐标、存储目录一行放得下完整文本和按钮
                    if col:
                        r += 1
                        col = 0
                    self.cfg_rows[path].grid(
                        row=r, column=0, columnspan=2, sticky="ew",
                        padx=0, pady=S(2))
                    r += 1
                    continue
                self.cfg_rows[path].grid(
                    row=r, column=col, sticky="ew",
                    padx=(S(0), S(8)) if col == 0 else (S(8), S(0)),
                    pady=S(2))
                col += 1
                if col == 2:
                    col = 0
                    r += 1
            if col:
                r += 1
            for path in paths:
                if path not in visible:
                    self.cfg_rows[path].grid_remove()
            row = r
        panel = getattr(self, "alarm_panel", None)
        if panel is not None and panel.winfo_exists():
            panel.grid(row=row, column=0, columnspan=2, sticky="ew",
                       pady=(S(14), S(0)))
        channel_panel = getattr(self, "channel_panel", None)
        if channel_panel is not None and channel_panel.winfo_exists():
            channel_panel.grid(row=row, column=0, columnspan=2, sticky="ew",
                               pady=(S(14), S(0)))
        self.config_holder.update_idletasks()
        self._on_cfg_frame()

    def _render_form(self, which, data, video=None, audio=None,
                     capture=None, ips=None):
        if which != getattr(self, "current_cfg", None):
            return
        self._sync_capture_card(which)
        self.form_data[which] = data
        self.device_lists = {"video": video or [], "audio": audio or []}
        self.capture_info = capture or core.read_runtime("capture.json") or {}
        self.network_ips = ips or []
        self._render_capture_panel()
        self._update_device_info()

        groups = {"gb28181": GB_GROUPS, "onvif": ONVIF_GROUPS,
                  "recording": RECORDING_GROUPS,
                  "network": NETWORK_GROUPS,
                  "alarm": ALARM_GROUPS}[which]
        holder = self.config_holder
        vars_ = {}
        self.cfg_rows = {}
        self.cfg_depends = {}
        self.cfg_group_rows = []
        self.cfg_group_paths = []
        for title, fields in groups:
            cap = tk.Frame(holder, bg=BG)
            tk.Label(cap, text=title, bg=BG, fg=MUTED,
                     font=(FONT, 8, "bold")).pack(side="left")
            paths = []
            for spec in fields:
                label, path, kind = spec[0], spec[1], spec[2]
                options = spec[3] if len(spec) > 3 else None
                depends = spec[4] if len(spec) > 4 else None
                row = tk.Frame(holder, bg=BG)
                tk.Label(row, text=label, bg=BG, fg=MUTED, width=10,
                         anchor="w", font=(FONT, 9)).pack(side="left")
                val = get_path(data, path)

                if kind == "bool":
                    val = "true" if bool(val) else "false"
                    widget = SelectBox(
                        row, val, [("开启", "true"), ("关闭", "false")],
                        command=lambda _v: self._reflow_form())
                    widget.pack(side="left", fill="x", expand=True)
                elif kind == "choice":
                    if isinstance(val, bool):
                        val = "true" if val else "false"
                    else:
                        val = str(val)
                    if path == "ip" and not val:
                        val = "auto"
                    elif path == "bitrate_kbps" and not val:
                        val = "0"
                    elif path == "min_free_gb" and not val:
                        val = "2"
                    elif path == "channels" and not val:
                        val = "0"
                    elif path == "loop_interval" and not val:
                        val = "30"
                    elif path == "sip_transport" and not val:
                        val = "udp"
                    elif path == "device_mode" and not val:
                        val = "nvr"
                    opts = (self._network_options() if path == "ip"
                            else options or [])
                    widget = SelectBox(
                        row, val, self._ensure_option(opts, val),
                        command=lambda _v: self._reflow_form())
                    widget.pack(side="left", fill="x", expand=True)
                elif kind == "dir":
                    widget = tk.StringVar(
                        value=str(val or core.record_dir()))
                    entry = tk.Entry(
                        row, textvariable=widget, state="readonly",
                        readonlybackground="#ffffff", relief="flat", bd=0,
                        fg=TEXT, font=(MONO, 9), highlightthickness=1,
                        highlightbackground="#d9dde2")
                    entry.pack(side="left", fill="x", expand=True,
                               ipady=S(3))
                    FlatButton(
                        row, "选择目录", kind="secondary", padx=10, pady=2,
                        command=lambda v=widget: self._pick_record_dir(v)
                    ).pack(side="left", padx=(S(6), S(0)))
                elif kind == "geo":
                    lat = get_path(data, "device.latitude")
                    lon = get_path(data, "device.longitude")
                    widget = tk.StringVar(value=self._fmt_geo(lat, lon))
                    entry = tk.Entry(
                        row, textvariable=widget, state="readonly",
                        readonlybackground="#ffffff", relief="flat", bd=0,
                        fg=TEXT, font=(MONO, 9), highlightthickness=1,
                        highlightbackground="#d9dde2")
                    entry.pack(side="left", fill="x", expand=True,
                               ipady=S(3))
                    FlatButton(
                        row, "地图选择", kind="secondary", padx=10, pady=2,
                        command=lambda v=widget: self._pick_location(v)
                    ).pack(side="left", padx=(S(6), S(0)))
                else:
                    widget = tk.StringVar(value=str(val))
                    entry = tk.Entry(
                        row, textvariable=widget, relief="flat", bd=0,
                        bg="#ffffff", fg=TEXT, font=(MONO, 9),
                        highlightthickness=1,
                        highlightbackground="#d9dde2",
                        highlightcolor=ACCENT, insertbackground=TEXT)
                    entry.pack(side="left", fill="x", expand=True, ipady=S(3))

                vars_[path] = (widget, kind)
                self.cfg_rows[path] = row
                self.cfg_depends[path] = depends
                paths.append(path)
            self.cfg_group_rows.append(cap)
            self.cfg_group_paths.append(paths)

        self.forms[which] = vars_
        if which == "alarm":
            self._render_alarm_panel(holder, data)
        if which == "gb28181":
            self._render_channel_table(holder, data)
        self._reflow_form()
        self.config_canvas.yview_moveto(0)
        self.cfg_hint.config(text=f"已加载 {which}.json")

    # ---------------- GB 目录通道 ----------------

    def _gb_channel_ids(self, data, count):
        """按基础通道 ID 生成目录通道号，与 device.py 规则一致。"""
        base = str(get_path(data, "channel.id") or "")
        if count <= 1 or len(base) < 4:
            return [base] * max(1, count)
        prefix, tail = base[:-4], base[-4:]
        try:
            start = int(tail)
        except ValueError:
            start = 1
        return [f"{prefix}{start + i:04d}" for i in range(count)]

    def _render_channel_table(self, holder, data):
        """GB28181 目录：每通道的 ID、名称、厂商、型号、安装地址。"""
        count = max(1, len(core.source_channels()))
        items = (data.get("channel") or {}).get("items") or []
        ids = self._gb_channel_ids(data, count)
        self.channel_ids_cache = ids
        self.channel_vars = []

        panel = tk.Frame(holder, bg=BG)
        self.channel_panel = panel
        ipc = str(data.get("device_mode") or "nvr").lower() == "ipc"
        tk.Label(panel, text="独立设备" if ipc else "目录通道", bg=BG, fg=MUTED,
                 font=(FONT, 8, "bold")).pack(anchor="w", pady=(S(0), S(2)))
        tk.Label(panel,
                 text=("每个通道注册为一台独立设备，设备 ID 等于通道 ID"
                       if ipc else "跟随采集路数，新增通道自动继承通道 1"),
                 bg=BG, fg=MUTED, font=(FONT, 8)).pack(anchor="w")

        default_maker = str(get_path(data, "device.manufacturer") or "")
        default_model = str(get_path(data, "device.model") or "")
        default_name = str(get_path(data, "channel.name") or "")
        try:
            default_lat = float(get_path(data, "device.latitude"))
            default_lon = float(get_path(data, "device.longitude"))
        except (TypeError, ValueError):
            default_lat, default_lon = 0.0, 0.0

        for index, cid in enumerate(ids):
            over = {}
            if index < len(items) and isinstance(items[index], dict):
                over = items[index]
            block = tk.Frame(panel, bg=BG)
            block.pack(fill="x", pady=(S(6), S(0)))
            head = tk.Frame(block, bg=BG)
            head.pack(fill="x")
            tk.Label(head, text=str(index + 1), bg=BG, fg=MUTED, width=2,
                     font=(FONT, 8, "bold"), anchor="w").pack(side="left")
            tk.Label(head, text=cid, bg=BG, fg=TEXT,
                     font=(MONO, 8)).pack(side="left")

            fields = tk.Frame(block, bg=BG)
            fields.pack(fill="x", padx=(S(24), S(0)), pady=(S(2), S(0)))
            fields.columnconfigure(1, weight=1)
            fields.columnconfigure(3, weight=1)
            values = {
                "name": over.get("name")
                or (default_name if count == 1
                    else f"{default_name} {index + 1}"),
                "manufacturer": over.get("manufacturer") or default_maker,
                "model": over.get("model") or default_model,
                "address": over.get("address") or "",
            }
            entry_vars = {}
            for pos, (key, label) in enumerate((
                    ("name", "名称"), ("manufacturer", "厂商"),
                    ("model", "型号"), ("address", "地址"))):
                row, col = divmod(pos, 2)
                tk.Label(fields, text=label, bg=BG, fg=MUTED, width=4,
                         font=(FONT, 8), anchor="w").grid(
                    row=row, column=col * 2, sticky="w", pady=S(1))
                var = tk.StringVar(value=str(values[key]))
                tk.Entry(fields, textvariable=var, relief="flat", bd=0,
                         bg="#ffffff", fg=TEXT, font=(FONT, 9),
                         highlightthickness=1,
                         highlightbackground="#d9dde2").grid(
                    row=row, column=col * 2 + 1, sticky="we",
                    padx=(S(2), S(10)), ipady=S(2))
                entry_vars[key] = var
            try:
                geo_lat = float(over.get("latitude", default_lat))
                geo_lon = float(over.get("longitude", default_lon))
            except (TypeError, ValueError):
                geo_lat, geo_lon = default_lat, default_lon
            entry_vars.update(lat=geo_lat, lon=geo_lon,
                              geo=tk.StringVar(
                                  value=self._fmt_geo(geo_lat, geo_lon)))

            geo_row = tk.Frame(fields, bg=BG)
            geo_row.grid(row=2, column=0, columnspan=4, sticky="we",
                         pady=S(1))
            tk.Label(geo_row, text="位置", bg=BG, fg=MUTED, width=4,
                     font=(FONT, 8), anchor="w").pack(side="left")
            tk.Entry(geo_row, textvariable=entry_vars["geo"],
                     state="readonly", readonlybackground="#ffffff",
                     relief="flat", bd=0, fg=TEXT, font=(MONO, 8),
                     highlightthickness=1,
                     highlightbackground="#d9dde2").pack(
                side="left", fill="x", expand=True, ipady=S(2))

            def pick_geo(ev=entry_vars, lat=geo_lat, lon=geo_lon):
                def apply(la, lo):
                    ev["lat"], ev["lon"] = la, lo
                    ev["geo"].set(self._fmt_geo(la, lo))
                LocationPicker(self.root, lat, lon, apply)

            FlatButton(geo_row, "地图选择", kind="secondary", padx=10, pady=2,
                       font_size=8, command=pick_geo).pack(
                side="left", padx=(S(6), S(0)))
            self.channel_vars.append(entry_vars)

    def _render_alarm_panel(self, holder, data):
        """报警触发面板：手动、循环、布防状态。配置项仍走上面的表单。"""
        panel = tk.Frame(holder, bg=BG)
        self.alarm_panel = panel
        self.alarm_armed = True
        self.alarm_loop_on = False

        head = tk.Frame(panel, bg=BG)
        head.pack(fill="x")
        tk.Label(head, text="报警触发", bg=BG, fg=MUTED,
                 font=(FONT, 8, "bold")).pack(side="left")
        self.alarm_state_label = tk.Label(
            head, text="读取中…", bg=BG, fg=MUTED, font=(FONT, 9, "bold"))
        self.alarm_state_label.pack(side="left", padx=(S(10), S(8)))
        self.btn_alarm_arm = FlatButton(
            head, "撤防", kind="secondary", padx=10, pady=2, font_size=8,
            command=self.on_toggle_arm)
        self.btn_alarm_arm.pack(side="left")

        row = tk.Frame(panel, bg=BG)
        row.pack(fill="x", pady=(S(8), S(0)))
        self.alarm_type_box = SelectBox(row, "motion", ALARM_TYPE_OPTIONS,
                                        font_size=8)
        self.alarm_type_box.pack(side="left")
        self.alarm_priority_box = SelectBox(
            row, "1", ALARM_PRIORITY_OPTIONS, font_size=8, width=4)
        self.alarm_priority_box.pack(side="left", padx=(S(8), S(0)))
        self.alarm_desc = tk.StringVar()
        entry = tk.Entry(
            row, textvariable=self.alarm_desc, relief="flat", bd=0,
            bg="#ffffff", fg=TEXT, font=(MONO, 9), highlightthickness=1,
            highlightbackground="#d9dde2", highlightcolor=ACCENT,
            insertbackground=TEXT)
        entry.pack(side="left", fill="x", expand=True, ipady=S(3),
                   padx=(S(8), S(0)))
        FlatButton(row, "发送一条", kind="secondary", padx=10, pady=2,
                   font_size=8, command=self.on_send_alarm).pack(
            side="left", padx=(S(8), S(0)))

        loop_row = tk.Frame(panel, bg=BG)
        loop_row.pack(fill="x", pady=(S(6), S(0)))
        self.btn_alarm_loop = FlatButton(
            loop_row, "开始循环", kind="secondary", padx=10, pady=2,
            font_size=8, command=self.on_toggle_alarm_loop)
        self.btn_alarm_loop.pack(side="left")
        self.alarm_last = tk.Label(
            loop_row, text="还没有发送记录", bg=BG, fg=MUTED,
            font=(MONO, 8), anchor="w")
        self.alarm_last.pack(side="left", padx=(S(10), S(0)))
        self.root.after(200, self._refresh_alarm_state)

    def _alarm_interval(self):
        box = (self.forms.get("alarm") or {}).get("loop_interval")
        if not box:
            return 30
        try:
            return max(5, int(box[0].get()))
        except (TypeError, ValueError):
            return 30

    def _alarm_request(self, payload):
        try:
            return core.gb_control(payload)
        except Exception as exc:  # noqa: BLE001
            self.cfg_hint.config(text=f"GB28181 未运行或控制口不可用：{exc}",
                                 fg=BAD)
            return None

    def on_send_alarm(self):
        resp = self._alarm_request({
            "cmd": "alarm",
            "type": self.alarm_type_box.get(),
            "priority": int(self.alarm_priority_box.get()),
            "description": self.alarm_desc.get().strip(),
        })
        if not resp:
            return
        ok = bool(resp.get("ok"))
        text = resp.get("result") or resp.get("error") or ""
        self.cfg_hint.config(text=text, fg=OK if ok else BAD)
        self._refresh_alarm_state()

    def on_toggle_arm(self):
        resp = self._alarm_request({
            "cmd": "alarm_config",
            "armed": not getattr(self, "alarm_armed", True),
        })
        if not resp:
            return
        armed = bool((resp.get("alarm") or {}).get("armed", True))
        self.cfg_hint.config(text="已布防" if armed else "已撤防",
                             fg=OK if armed else MUTED)
        self._refresh_alarm_state()

    def on_toggle_alarm_loop(self):
        running = not getattr(self, "alarm_loop_on", False)
        resp = self._alarm_request({
            "cmd": "alarm_loop",
            "enabled": running,
            "type": self.alarm_type_box.get(),
            "priority": int(self.alarm_priority_box.get()),
            "interval": self._alarm_interval(),
        })
        if not resp:
            return
        self.cfg_hint.config(
            text=f"循环上报已{'开始' if running else '停止'}", fg=OK)
        self._refresh_alarm_state()

    def _refresh_alarm_state(self):
        label = getattr(self, "alarm_state_label", None)
        if label is None:
            return
        try:
            if not label.winfo_exists():
                return
        except tk.TclError:
            return
        st = core.alarm_state() or {}
        armed = bool(st.get("armed", True))
        loop = st.get("loop") or {}
        loop_on = bool(loop.get("enabled"))
        self.alarm_armed = armed
        self.alarm_loop_on = loop_on
        label.config(text="布防中" if armed else "已撤防",
                     fg=OK if armed else BAD)
        self.btn_alarm_arm.config(text="撤防" if armed else "布防")
        self.btn_alarm_loop.config(
            text="停止循环" if loop_on else "开始循环")
        self.btn_alarm_loop.set_kind(
            "danger" if loop_on else "secondary")
        last = st.get("last") or {}
        channels = st.get("channels") or []
        if last:
            stamp = str(last.get("time", "")).replace("T", " ")
            self.alarm_last.config(
                text=f"最近 {stamp}  {last.get('name', '')}  "
                     f"{last.get('device_id', '')}  ·  "
                     f"共 {st.get('sent', 0)} 条 / {len(channels)} 通道")
        else:
            self.alarm_last.config(
                text=f"还没有发送记录  ·  {len(channels)} 通道")

    def _affected_services(self, which, old, new):
        """判断保存后哪些服务需要重启（只比较表单里的字段）。"""
        if which == "network":
            return ["onvif", "gb28181"]
        changed = []
        for path in (self.forms.get(which) or {}):
            if path == "device.position":
                old_pos = (get_path(old or {}, "device.latitude"),
                           get_path(old or {}, "device.longitude"))
                new_pos = (get_path(new or {}, "device.latitude"),
                           get_path(new or {}, "device.longitude"))
                if old_pos != new_pos:
                    changed.append(path)
            elif get_path(old or {}, path) != get_path(new or {}, path):
                changed.append(path)
        if which == "gb28181":
            old_items = ((old or {}).get("channel") or {}).get("items")
            new_items = ((new or {}).get("channel") or {}).get("items")
            if not changed and old_items == new_items:
                return []
            return ["gb28181"]
        if not changed:
            return []
        services = ["onvif"]
        if any(path.split(".")[0] in RTSP_KEYS for path in changed):
            services.append("rtsp")
        # RTSP 账号同时被国标拉流使用，变了要一起重启
        if any(path.startswith("rtsp_auth.") for path in changed):
            services.append("gb28181")
        return services

    def _after_save(self, which, old, new):
        self.btn_save.stop_loading()
        if which == "network":
            core.IP = core.detect_ip()
            core.invalidate_status()
        if which == "recording":
            self._apply_recording_config()
            return
        if which == "alarm":
            resp = self._alarm_request({
                "cmd": "alarm_config",
                "enabled": bool(new.get("enabled", True)),
                "profile": new.get("profile", "generic_ipc"),
                "channels": int(new.get("channels") or 0),
                "loop_interval": int(new.get("loop_interval") or 30),
            })
            if resp:
                self.cfg_hint.config(
                    text="报警配置已生效，目录变化需平台重新查询 Catalog。",
                    fg=OK)
                self._refresh_alarm_state()
            return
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
        core.log(f"[app] 配置保存确认重启 {'、'.join(services)}")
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
        # 以磁盘最新内容为底，避免覆盖采集卡片刚写入的 camera/microphone/audio
        disk = core.load_json(f"{which}.json", {}) or {}
        data = json.loads(json.dumps(disk))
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
            elif kind == "geo":
                nums = re.findall(r"-?\d+(?:\.\d+)?", raw)
                if len(nums) < 2:
                    self.cfg_hint.config(text="位置格式不正确，请用地图重新选择")
                    return
                try:
                    lat, lon = float(nums[0]), float(nums[1])
                except ValueError:
                    self.cfg_hint.config(text="位置格式不正确，请用地图重新选择")
                    return
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    self.cfg_hint.config(text="经纬度超出范围")
                    return
                set_path(data, "device.latitude", lat)
                set_path(data, "device.longitude", lon)
                continue
            else:
                value = raw
            set_path(data, path, value)

        # 国标配置里位置能力用 1/0，保持配置文件原样
        if which == "gb28181":
            device = data.get("device")
            if isinstance(device, dict) and isinstance(
                    device.get("position_capability"), bool):
                device["position_capability"] = (
                    1 if device["position_capability"] else 0)

        if which == "gb28181" and getattr(self, "channel_vars", None):
            ids = getattr(self, "channel_ids_cache", [])
            channel = data.setdefault("channel", {})
            channel["items"] = [
                {
                    "id": cid,
                    "name": var["name"].get().strip(),
                    "manufacturer": var["manufacturer"].get().strip(),
                    "model": var["model"].get().strip(),
                    "address": var["address"].get().strip(),
                    "longitude": round(float(var["lon"]), 6),
                    "latitude": round(float(var["lat"]), 6),
                }
                for cid, var in zip(ids, self.channel_vars)
            ]

        if which == "recording":
            for key in ("segment_minutes", "max_gb", "retention_days",
                        "bitrate_kbps", "min_free_gb"):
                try:
                    data[key] = int(float(data.get(key, 0) or 0))
                except (TypeError, ValueError):
                    data[key] = 0
            data["overwrite"] = str(
                data.get("overwrite", "true")).lower() != "false"

        if which == "alarm":
            for key in ("channels", "loop_interval"):
                try:
                    data[key] = int(float(data.get(key, 0) or 0))
                except (TypeError, ValueError):
                    data[key] = 0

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
        if (self.page == "overview"
                and now - getattr(self, "_rec_at", 0) > 3):
            self._rec_at = now
            threading.Thread(target=self._fetch_recording, daemon=True).start()
        if now - getattr(self, "_rec_plan_at", 0) > 10:
            self._rec_plan_at = now
            threading.Thread(target=self._recording_plan, daemon=True).start()
        if now - getattr(self, "_cap_at", 0) > 2:
            self._cap_at = now
            self._render_capture_state()
        if self.page == "logs" and self.auto_var.get() and now - self.log_last_fetch > 1.5:
            self.log_last_fetch = now
            threading.Thread(target=self._fetch_log, daemon=True).start()
        if self.page == "logs" and self.log_cache:
            self._render_log()
        self.root.after(400, self._tick)

    @staticmethod
    def _set_label(widget, text=None, fg=None):
        """只有值变化时才 config，避免每 400ms 触发一次无谓重绘。"""
        if text is not None and widget.cget("text") != text:
            widget.config(text=text)
        if fg is not None and widget.cget("fg") != fg:
            widget.config(fg=fg)

    def _render_status(self):
        s = self.status
        if not s:
            self._set_label(self.side_state, "状态读取失败", BAD)
            self._set_label(self.side_ip, "")
            for key, row in self.svc_rows.items():
                row["icon"].config(
                    image=self.proto_icons.get((key, False), ""))
                self._set_label(row["state"], "未知", MUTED)
                self._set_label(row["detail"], "")
                row["btn"].config(state="disabled", text="—")
            return

        ip = s.get("ip", "127.0.0.1")
        services = s.get("services", {})
        active_keys = [key for key in ("rtsp", "onvif", "gb28181")
                       if (services.get(key) or {}).get("running")]
        running = len(active_keys)

        if not active_keys:
            state_text = "全部已停止"
        elif running == 3:
            state_text = "三协议运行中"
        else:
            state_text = " · ".join(
                SERVICE_META[key][0] for key in active_keys) + " 运行中"
        self._set_label(self.side_state, state_text,
                        OK if running == 3 else MUTED)
        self._set_label(self.side_ip, ip)
        if running == 3 or not active_keys:
            title_text = f"CamSimGBS v{APP_VERSION}"
        else:
            title_text = (f"CamSimGBS v{APP_VERSION} — "
                          + " · ".join(SERVICE_META[key][0]
                                       for key in active_keys))
        if self.root.title() != title_text:
            self.root.title(title_text)
        if self.tray:
            tip = f"CamSimGBS v{APP_VERSION} — {state_text}"
            if tip != self._last_tip:
                self.tray.set_tip(tip)
                self._last_tip = tip
        self._set_label(self.info_ip, ip)
        self._set_label(self.info_run, s.get("time", "-"))
        self._set_label(self.info_ver, "本地直连")
        if getattr(self, "current_cfg", None) == "alarm":
            self._refresh_alarm_state()

        for key, row in self.svc_rows.items():
            svc = services.get(key) or {}
            on = bool(svc.get("running"))
            if key == "rtsp":
                detail = f"rtsp://{ip}:8554/live"
            elif key == "onvif":
                detail = f"http://{ip}:8000/onvif/device_service"
            else:
                local_ip = svc.get("local_ip") or ""
                port = svc.get("local_port", 15090)
                local = f"{local_ip}:{port}" if local_ip else f"本地端口 {port}"
                if str(svc.get("transport") or "udp").lower() == "tcp":
                    local = f"TCP {local}"
                detail = local
                total = int(svc.get("device_count") or 1)
                if total > 1:
                    ok_count = int(svc.get("registered_count") or 0)
                    detail = f"{local} · {ok_count}/{total} 台设备"
                elif on and svc.get("registered"):
                    detail = f"{local} → {svc.get('server', '')}"

            if key == "gb28181":
                total = int(svc.get("device_count") or 1)
                ok_count = int(svc.get("registered_count") or 0)
                if not on:
                    text = "已停止"
                elif total > 1:
                    text = f"已注册 {ok_count}/{total}"
                else:
                    text = "已注册" if svc.get("registered") else "未注册"
            else:
                text = "运行中" if on else "已停止"

            row["icon"].config(image=self.proto_icons.get((key, on), ""))
            if key == "gb28181" and on and not svc.get("registered"):
                state_color = BAD
            else:
                state_color = OK if on else MUTED
            self._set_label(row["state"], text, state_color)
            self._set_label(row["detail"], detail)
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
        if (self.page == "access"
                and ip != getattr(self, "_access_ip_cache", None)):
            self._access_ip_cache = ip
            self._render_access()
        gb = services.get("gb28181") or {}
        total = int(gb.get("device_count") or 1)
        channels = gb.get("channels") or []
        self._set_label(self.gb_items["server"], gb.get("server", "-"))
        if total > 1:
            ids = [c.get("device_id") or "" for c in channels]
            self._set_label(self.gb_items["device"],
                            f"{total} 台独立设备")
            self._set_label(self.gb_items["channel"],
                            "、".join(i[-4:] for i in ids))
        else:
            self._set_label(self.gb_items["device"],
                            gb.get("device_id", "-"))
            self._set_label(self.gb_items["channel"],
                            gb.get("channel_id", "-"))
        self._set_label(self.gb_items["version"],
                        f"GB/T 28181-{gb.get('version', '2016')}")
        if total > 1:
            self._set_label(
                self.gb_summary,
                f"已注册 {gb.get('registered_count', 0)}/{total}",
                OK if gb.get("registered") else MUTED)
        else:
            self._set_label(
                self.gb_summary,
                "已注册" if gb.get("registered")
                else ("运行中" if gb.get("running") else "未运行"),
                OK if gb.get("registered") else MUTED)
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
    install_crash_handlers()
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
