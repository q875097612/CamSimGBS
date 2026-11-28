#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行期路径解析。

源码运行与 PyInstaller 打包后共用一套规则：

  APP_DIR   可写根目录：config / logs / runtime
  RES_DIR   只读资源根目录：assets / bin
            源码运行时与 APP_DIR 相同；onefile 打包时为 _MEIPASS。

打包后 APP_DIR 是 exe 所在目录，配置、日志、运行状态都写在那里，
不会落到临时解包目录里丢失。
"""
import os
import sys


def _app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = _app_dir()
RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
ROOT = APP_DIR

CONFIG_DIR = os.path.join(APP_DIR, "config")
LOG_DIR = os.path.join(APP_DIR, "logs")
RUNTIME_DIR = os.path.join(APP_DIR, "runtime")
ASSETS_DIR = os.path.join(RES_DIR, "assets")


def _bin_dir():
    """随包二进制目录。

    优先用 exe 旁边的 bin（分发时整体拷贝，便于替换），
    没有则回退到打包内部资源目录。
    """
    local = os.path.join(APP_DIR, "bin")
    if os.path.isdir(local):
        return local
    return os.path.join(RES_DIR, "bin")


BIN_DIR = _bin_dir()


def ffmpeg_exe():
    """优先用随包的 bin/ffmpeg/ffmpeg.exe，没有则回退到系统 PATH。"""
    bundled = os.path.join(BIN_DIR, "ffmpeg", "ffmpeg.exe")
    if os.path.exists(bundled):
        return bundled
    return "ffmpeg"


def ensure_config():
    """首次运行把默认配置复制到 exe 旁边，之后用户改的就是这份。

    默认配置放在 config/defaults/（随仓库分发、不含本机测试数据），
    复制出来的 config/*.json 属于运行时数据，不提交到版本库。
    """
    # config/ 下只有 defaults 子目录不算已初始化
    if os.path.isdir(CONFIG_DIR):
        if any(os.path.isfile(os.path.join(CONFIG_DIR, name))
               for name in os.listdir(CONFIG_DIR)):
            return CONFIG_DIR
    source = os.path.join(RES_DIR, "config", "defaults")
    if os.path.abspath(source) == os.path.abspath(CONFIG_DIR):
        return CONFIG_DIR
    if not os.path.isdir(source):
        return CONFIG_DIR
    os.makedirs(CONFIG_DIR, exist_ok=True)
    for name in os.listdir(source):
        src = os.path.join(source, name)
        if os.path.isfile(src):
            with open(src, "rb") as f:
                blob = f.read()
            with open(os.path.join(CONFIG_DIR, name), "wb") as f:
                f.write(blob)
    return CONFIG_DIR


def resource(*parts):
    """只读资源：图标、随包二进制。"""
    return os.path.join(RES_DIR, *parts)


def data(*parts):
    """可写数据：配置、日志、运行状态。"""
    return os.path.join(APP_DIR, *parts)
