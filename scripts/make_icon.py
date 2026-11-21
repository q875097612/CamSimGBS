#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渲染 CamSimGBS 图标。

图形依据设计提供的 1024×1024 SVG：
  浅青圆形 + 圆角三角形，重叠区深绿，中间白色圆环。

输出：
  assets/icon.ico        多尺寸，用于 exe、窗口标题栏、托盘
  assets/logo-*.png      侧栏品牌图标，按 DPI 取用

运行：python scripts\\make_icon.py
"""
import os

from PIL import Image, ImageChops, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "assets")

BASE = 1024.0
SS = 4                          # 超采样倍数
N = int(BASE * SS)

CYAN = (75, 226, 172, 255)      # #4BE2AC
GREEN = (6, 204, 118, 255)      # #06CC76
WHITE = (255, 255, 255, 255)


def bezier(p0, p1, p2, p3, steps=64):
    pts = []
    for i in range(steps + 1):
        t = i / steps
        mt = 1.0 - t
        a = mt ** 3
        b = 3 * mt * mt * t
        c = 3 * mt * t * t
        d = t ** 3
        pts.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
                    a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return pts


def triangle_outline():
    """圆角三角形，控制点取自 SVG 路径。"""
    a = (431.9744, 379.648)
    b = (151.1424, 816.4352)
    c = (225.8432, 953.2928)
    d = (787.456, 953.2928)
    e = (862.1568, 816.4352)
    f = (581.3248, 379.648)

    pts = [a, b]
    pts += bezier(b, (113.152, 875.5712), (155.5968, 953.2928), c)
    pts.append(d)
    pts += bezier(d, (857.7536, 953.2928), (900.1984, 875.52), e)
    pts.append(f)
    pts += bezier(f, (546.4576, 325.2736), (466.944, 325.2736), a)
    return [(x * SS, y * SS) for x, y in pts]


def render():
    img = Image.new("RGBA", (N, N), (0, 0, 0, 0))

    tri = Image.new("L", (N, N), 0)
    ImageDraw.Draw(tri).polygon(triangle_outline(), fill=255)

    cx, cy, r = 512.0, 446.5152, 379.648
    circ = Image.new("L", (N, N), 0)
    ImageDraw.Draw(circ).ellipse(
        [(cx - r) * SS, (cy - r) * SS, (cx + r) * SS, (cy + r) * SS], fill=255)

    img.paste(CYAN, (0, 0), tri)
    img.paste(CYAN, (0, 0), circ)
    img.paste(GREEN, (0, 0), ImageChops.darker(tri, circ))

    ro, ri = 201.0112, 119.04
    ring = Image.new("L", (N, N), 0)
    rd = ImageDraw.Draw(ring)
    rd.ellipse([(cx - ro) * SS, (cy - ro) * SS,
                (cx + ro) * SS, (cy + ro) * SS], fill=255)
    rd.ellipse([(cx - ri) * SS, (cy - ri) * SS,
                (cx + ri) * SS, (cy + ri) * SS], fill=0)
    img.paste(WHITE, (0, 0), ring)
    return img


def main():
    os.makedirs(ASSETS, exist_ok=True)
    icon = render().resize((256, 256), Image.LANCZOS)

    ico = os.path.join(ASSETS, "icon.ico")
    icon.save(ico, sizes=[(16, 16), (20, 20), (24, 24), (32, 32),
                          (40, 40), (48, 48), (64, 64), (128, 128),
                          (256, 256)])
    print("icon ->", ico)

    for size in (20, 24, 28, 32, 40, 64):
        path = os.path.join(ASSETS, f"logo-{size}.png")
        icon.resize((size, size), Image.LANCZOS).save(path)
        print("logo ->", path)


if __name__ == "__main__":
    main()
