#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Windows 托盘图标与右键菜单。

只用 ctypes 调 Shell_NotifyIcon，不引入第三方依赖。
非 Windows 平台 HAS_TRAY 为 False，调用方回退到普通关闭行为。
"""

import ctypes
import os
import struct
import time
from ctypes import wintypes

HAS_TRAY = os.name == "nt"


def _log(msg):
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "tray.log")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except OSError:
        pass

WM_TRAY = 0x8000 + 1
WM_NULL = 0
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4
NIF_INFO = 0x10
NIIF_INFO = 0x1
WM_RBUTTONUP = 0x0205
WM_LBUTTONDBLCLK = 0x0203
MF_STRING, MF_SEPARATOR = 0x0, 0x800
TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x0002, 0x0100
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
GWLP_WNDPROC = -4

CMD_SHOW, CMD_START, CMD_STOP, CMD_WEB, CMD_QUIT = 1, 2, 3, 4, 5


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
    wintypes.WPARAM, wintypes.LPARAM,
)


def _bind():
    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32

    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, WNDPROC]
    user32.SetWindowLongPtrW.restype = ctypes.c_void_p
    user32.CallWindowProcW.argtypes = [
        ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
        wintypes.WPARAM, wintypes.LPARAM,
    ]
    user32.CallWindowProcW.restype = ctypes.c_ssize_t
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [
        wintypes.HMENU, wintypes.UINT, wintypes.UINT, wintypes.LPCWSTR,
    ]
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
    ]
    user32.TrackPopupMenu.restype = ctypes.c_int
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.PostMessageW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    ]
    shell32.Shell_NotifyIconW.argtypes = [
        wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW),
    ]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    return user32, shell32


def make_icon(path):
    """生成 32×32 摄像机图标（BGRA ICO），4×4 超采样抗锯齿。"""
    if os.path.exists(path):
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)

    n = 32
    ss = 4
    accent = (47, 111, 179)
    white = (255, 255, 255)

    body = (2.0, 7.0, 19.0, 25.0, 4.0)
    lens = (10.0, 16.0, 5.0)
    inner = (10.0, 16.0, 2.6)
    beak = [(18.5, 13.0), (26.0, 10.0), (26.0, 22.0), (18.5, 19.0)]

    def in_round_rect(x, y):
        x0, y0, x1, y1, r = body
        if x < x0 or x > x1 or y < y0 or y > y1:
            return False
        cx = min(max(x, x0 + r), x1 - r)
        cy = min(max(y, y0 + r), y1 - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r

    def in_disc(x, y, cx, cy, r):
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r

    def in_poly(x, y):
        inside = False
        j = len(beak) - 1
        for i in range(len(beak)):
            xi, yi = beak[i]
            xj, yj = beak[j]
            if (yi > y) != (yj > y):
                if x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                    inside = not inside
            j = i
        return inside

    def cover(fn, px, py):
        hits = 0
        for sy in range(ss):
            for sx in range(ss):
                x = px + (sx + 0.5) / ss
                y = py + (sy + 0.5) / ss
                if fn(x, y):
                    hits += 1
        return hits / (ss * ss)

    def mix(base, top, a):
        return tuple(int(round(base[i] * (1 - a) + top[i] * a)) for i in range(3))

    rows = []
    for py in range(n):
        row = []
        for px in range(n):
            a_body = cover(in_round_rect, px, py)
            a_beak = cover(in_poly, px, py)
            a_lens = cover(lambda x, y: in_disc(x, y, *lens), px, py)
            a_inner = cover(lambda x, y: in_disc(x, y, *inner), px, py)

            alpha = max(a_body, a_beak)
            color = accent
            color = mix(color, white, a_beak)
            ring = a_lens * (1 - a_inner)
            color = mix(color, white, ring)
            color = mix(color, accent, a_inner)
            row.append((color[0], color[1], color[2], int(round(alpha * 255))))
        rows.append(row)

    xor = bytearray()
    for y in range(n - 1, -1, -1):
        for x in range(n):
            r, g, b, a = rows[y][x]
            xor += bytes((b, g, r, a))
    mask = b"\x00" * (n * 4)

    header = struct.pack(
        "<IiiHHIIiiII", 40, n, n * 2, 1, 32, 0, len(xor) + len(mask), 0, 0, 0, 0
    )
    image = header + bytes(xor) + mask
    directory = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", n, n, 0, 0, 1, 32, len(image), 22)
    with open(path, "wb") as f:
        f.write(directory + entry + image)
    return path


class Tray:
    """托盘图标与右键菜单。"""

    def __init__(self, app, root, icon_path):
        self.app = app
        self.root = root
        self.icon_path = icon_path
        self.user32, self.shell32 = _bind()
        self.hwnd = self._top_hwnd()
        self.hicon = self.user32.LoadImageW(
            None, icon_path, IMAGE_ICON, 32, 32, LR_LOADFROMFILE
        )
        if not self.hicon:
            raise OSError("LoadImage failed")
        self._proc = WNDPROC(self._wndproc)
        self._old = self.user32.SetWindowLongPtrW(self.hwnd, GWLP_WNDPROC, self._proc)
        if not self._old:
            raise OSError("SetWindowLongPtr failed")
        self.tip = "USB Camera Simulator"

    def _top_hwnd(self):
        hwnd = self.root.winfo_id()
        parent = self.user32.GetParent(hwnd)
        return parent or hwnd

    def _data(self, flags):
        data = NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        data.hWnd = self.hwnd
        data.uID = 1
        data.uFlags = flags
        data.uCallbackMessage = WM_TRAY
        data.hIcon = self.hicon
        data.szTip = self.tip
        return data

    def add(self):
        data = self._data(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        if not self.shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(data)):
            raise OSError("Shell_NotifyIcon ADD failed")

    def set_tip(self, text):
        if text == self.tip:
            return
        self.tip = text[:127]
        data = self._data(NIF_TIP)
        self.shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data))

    def balloon(self, title, text):
        data = self._data(NIF_INFO)
        data.szInfo = text[:255]
        data.szInfoTitle = title[:63]
        data.dwInfoFlags = NIIF_INFO
        self.shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data))

    def remove(self):
        data = self._data(0)
        self.shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(data))
        if self._old:
            self.user32.SetWindowLongPtrW(self.hwnd, GWLP_WNDPROC, self._old)
            self._old = None

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            event = int(lparam) & 0xFFFF
            _log(f"tray message event=0x{event:04X}")
            if event == WM_RBUTTONUP:
                self._menu()
                return 0
            if event == WM_LBUTTONDBLCLK:
                self.app.restore_window()
                return 0
        return self.user32.CallWindowProcW(self._old, hwnd, msg, wparam, lparam)

    def _menu(self):
        menu = self.user32.CreatePopupMenu()
        if not menu:
            return
        try:
            running = self.app.running_count()
            self.user32.AppendMenuW(menu, MF_STRING, CMD_SHOW, "显示主窗口")
            self.user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            self.user32.AppendMenuW(menu, MF_STRING, CMD_START, "启动全部")
            self.user32.AppendMenuW(menu, MF_STRING, CMD_STOP, "停止全部")
            self.user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            self.user32.AppendMenuW(menu, MF_STRING, CMD_WEB, "打开网页控制台")
            self.user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            self.user32.AppendMenuW(menu, MF_STRING, CMD_QUIT, f"退出（{running}/3 运行中）")

            point = POINT()
            self.user32.GetCursorPos(ctypes.byref(point))
            self.user32.SetForegroundWindow(self.hwnd)
            cmd = self.user32.TrackPopupMenu(
                menu, TPM_RIGHTBUTTON | TPM_RETURNCMD,
                point.x, point.y, 0, self.hwnd, None,
            )
            self.user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        finally:
            self.user32.DestroyMenu(menu)

        if cmd == CMD_SHOW:
            self.app.restore_window()
        elif cmd == CMD_START:
            self.app.on_start_all()
        elif cmd == CMD_STOP:
            self.app.on_stop_all()
        elif cmd == CMD_WEB:
            self.app.open_url(self.app.CONSOLE_URL)
        elif cmd == CMD_QUIT:
            self.app.quit_app()
