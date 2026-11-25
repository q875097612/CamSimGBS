#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把协议 SVG 渲染出的透明 PNG 着色、缩放成界面图标。

前置：用 sharp 渲染 SVG（本机开发用，不随项目分发）：
    node scripts/render_protocol.js assets/protocol
生成 assets/protocol/_rtsp.png 等，然后运行本脚本：
    python scripts\\make_protocol_icons.py
"""
import os

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT, "assets", "protocol")

KEYS = ("rtsp", "onvif", "gb28181")
COLORS = {
    "on": (47, 111, 179),      # 运行：主题蓝
    "off": (195, 200, 206),    # 停止：灰
}
HEIGHTS = (24, 48)
MAX_WIDTH = 80                 # 24 高度画布的宽度


def fit(img, height, max_width):
    ratio = min(height / float(img.height), max_width / float(img.width))
    size = (max(1, round(img.width * ratio)),
            max(1, round(img.height * ratio)))
    return img.resize(size, Image.LANCZOS)


def tint(img, color):
    out = Image.new("RGBA", img.size, color + (0,))
    out.putalpha(img.getchannel("A"))
    return out


def main():
    for key in KEYS:
        src = os.path.join(SRC_DIR, f"_{key}.png")
        alpha = Image.open(src).convert("RGBA")
        for state, color in COLORS.items():
            colored = tint(alpha, color)
            for height in HEIGHTS:
                width = round(MAX_WIDTH * height / 24)
                canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
                art = fit(colored, height - 4, width - 4)
                canvas.alpha_composite(
                    art, ((width - art.width) // 2,
                          (height - art.height) // 2))
                out = os.path.join(SRC_DIR, f"{key}-{state}-{height}.png")
                canvas.save(out)
                print("wrote", out)


if __name__ == "__main__":
    main()
