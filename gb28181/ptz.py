#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GB/T 28181 云台指令解析与状态机。

PTZCmd 是 8 字节十六进制 ASCII，例如 A50F010102022B00：
  A5 0F 01 <指令> <水平速度> <垂直速度> <变倍/聚焦速度> <地址>

指令位：
  0x00 停止
  0x01 上   0x02 下   0x04 左   0x08 右
  0x10 变倍+  0x20 变倍-
  0x40 聚焦+  0x80 聚焦-
  0x1F 预置位扩展：第 5、7 字节为预置位号，第 8 字节 1/2/3 = 调用/设置/删除

状态机只保存位置与预置位，不做真实机械运动；视觉上由 GetStatus
和客户端云台页反映。
"""
import json
import os
import threading
import time

MAX_PRESETS = 16
POSITION_LIMIT = 1.0
# 速度 255 对应每秒 1.0 的位置变化
SPEED_SCALE = 1.0 / 255.0


def _clamp(value, low=-POSITION_LIMIT, high=POSITION_LIMIT):
    return max(low, min(high, value))


def parse_ptz_cmd(text):
    """解析 8 字节 PTZCmd。

    返回 {"ok": bool, "action": ..., "direction": ..., "speed": int}
    无法识别时 ok=False，调用方只记录日志。
    """
    raw = (text or "").strip().replace(" ", "")
    try:
        data = bytes.fromhex(raw)
    except ValueError:
        return {"ok": False, "reason": "不是十六进制"}

    if len(data) < 8:
        return {"ok": False, "reason": f"长度 {len(data)} 不足 8 字节"}
    if data[0] != 0xA5:
        return {"ok": False, "reason": f"起始字节 0x{data[0]:02X} 不是 0xA5"}

    command = data[3]
    pan_speed = data[4]
    tilt_speed = data[5]
    zoom_byte = data[6]
    address = data[7]

    result = {
        "ok": True,
        "raw": raw,
        "command": command,
        "pan_speed": pan_speed,
        "tilt_speed": tilt_speed,
        "zoom_speed": (zoom_byte >> 4) & 0x0F,
        "focus_speed": zoom_byte & 0x0F,
        "address": address,
        "action": "move",
        "direction": "",
        "preset": None,
    }

    # 预置位扩展
    if command == 0x1F:
        preset = data[4] or data[6]
        op = data[7]
        result["preset"] = preset
        result["action"] = {1: "goto", 2: "set", 3: "remove"}.get(op, "goto")
        return result

    # 变倍 / 聚焦 / 光圈
    if command & 0x30:
        if command & 0x10:
            result["direction"] = "zoom-in"
        else:
            result["direction"] = "zoom-out"
        return result
    if command & 0xC0:
        result["direction"] = "focus-in" if command & 0x40 else "focus-out"
        return result
    if command in (0x81, 0x82):
        result["direction"] = "iris-in" if command == 0x81 else "iris-out"
        return result

    horizontal = 0
    vertical = 0
    if command & 0x04:
        horizontal = -1
    elif command & 0x08:
        horizontal = 1
    if command & 0x01:
        vertical = 1
    elif command & 0x02:
        vertical = -1

    if not horizontal and not vertical:
        result["action"] = "stop"
        result["direction"] = "stop"
        return result

    names = {
        (0, 1): "up", (0, -1): "down",
        (-1, 0): "left", (1, 0): "right",
        (-1, 1): "up-left", (1, 1): "up-right",
        (-1, -1): "down-left", (1, -1): "down-right",
    }
    result["direction"] = names[(horizontal, vertical)]
    return result


class PtzController:
    """云台位置、预置位和连续运动状态。"""

    def __init__(self, state_path=None):
        self.path = state_path
        self.lock = threading.Lock()
        self.velocity = {"pan": 0.0, "tilt": 0.0, "zoom": 0.0}
        self.thread = None
        self.state = {
            "pan": 0.0,
            "tilt": 0.0,
            "zoom": 0.0,
            "presets": {},
            "action": "idle",
            "last_cmd": "",
        }
        self._load()

    # ---------------- 持久化 ----------------

    def _load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        presets = {}
        for index, item in (data.get("presets") or {}).items():
            if not isinstance(item, dict):
                continue
            presets[str(index)] = {
                "pan": _clamp(float(item.get("pan", 0))),
                "tilt": _clamp(float(item.get("tilt", 0))),
                "zoom": _clamp(float(item.get("zoom", 0)), 0.0, 1.0),
            }
        with self.lock:
            self.state["pan"] = _clamp(float(data.get("pan", 0)))
            self.state["tilt"] = _clamp(float(data.get("tilt", 0)))
            self.state["zoom"] = _clamp(float(data.get("zoom", 0)), 0.0, 1.0)
            self.state["presets"] = presets

    def _save(self):
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with self.lock:
                data = {
                    "pan": round(self.state["pan"], 3),
                    "tilt": round(self.state["tilt"], 3),
                    "zoom": round(self.state["zoom"], 3),
                    "presets": self.state["presets"],
                    "action": self.state["action"],
                    "last_cmd": self.state["last_cmd"],
                    "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            pass

    # ---------------- 运动 ----------------

    def _start_ticker(self):
        with self.lock:
            thread = self.thread
            if thread is None or not thread.is_alive():
                thread = threading.Thread(target=self._ticker, daemon=True)
                self.thread = thread
                thread.start()

    def _ticker(self):
        last = time.time()
        started = last
        while True:
            time.sleep(0.05)
            now = time.time()
            dt = min(0.2, now - last)
            last = now
            with self.lock:
                vx = self.velocity["pan"]
                vy = self.velocity["tilt"]
                vz = self.velocity["zoom"]
                if not (vx or vy or vz):
                    self.state["action"] = "idle"
                    self.thread = None
                    break
                self.state["pan"] = _clamp(self.state["pan"] + vx * dt)
                self.state["tilt"] = _clamp(self.state["tilt"] + vy * dt)
                self.state["zoom"] = _clamp(
                    self.state["zoom"] + vz * dt, 0.0, 1.0)
                self.state["action"] = "moving"
                if now - started > 15:
                    self.velocity.update(pan=0.0, tilt=0.0, zoom=0.0)
                    self.state["action"] = "idle"
                    self.thread = None
                    break
        self._save()

    def move(self, direction, speed=128):
        speed = max(1, min(255, int(speed)))
        velocity = speed * SPEED_SCALE
        vx = vy = vz = 0.0
        if direction in ("left", "up-left", "down-left"):
            vx = -velocity
        elif direction in ("right", "up-right", "down-right"):
            vx = velocity
        if direction in ("up", "up-left", "up-right"):
            vy = velocity
        elif direction in ("down", "down-left", "down-right"):
            vy = -velocity
        if direction == "zoom-in":
            vz = velocity * 0.5
        elif direction == "zoom-out":
            vz = -velocity * 0.5

        with self.lock:
            self.velocity.update(pan=vx, tilt=vy, zoom=vz)
            self.state["action"] = "moving"
            self.state["last_cmd"] = direction
        if vx or vy or vz:
            self._start_ticker()
        else:
            self.stop()
        self._save()

    def stop(self):
        with self.lock:
            self.velocity.update(pan=0.0, tilt=0.0, zoom=0.0)
            self.state["action"] = "idle"
            self.state["last_cmd"] = "stop"
        self._save()

    def set_preset(self, index):
        index = int(index)
        with self.lock:
            self.state["presets"][str(index)] = {
                "pan": round(self.state["pan"], 4),
                "tilt": round(self.state["tilt"], 4),
                "zoom": round(self.state["zoom"], 4),
            }
            self.state["last_cmd"] = f"set-preset-{index}"
        self._save()

    def goto_preset(self, index):
        index = int(index)
        with self.lock:
            item = self.state["presets"].get(str(index))
            if not item:
                return False
            self.velocity.update(pan=0.0, tilt=0.0, zoom=0.0)
            self.state["pan"] = item["pan"]
            self.state["tilt"] = item["tilt"]
            self.state["zoom"] = item["zoom"]
            self.state["action"] = "idle"
            self.state["last_cmd"] = f"goto-preset-{index}"
        self._save()
        return True

    def remove_preset(self, index):
        with self.lock:
            self.state["presets"].pop(str(int(index)), None)
            self.state["last_cmd"] = f"remove-preset-{int(index)}"
        self._save()

    # ---------------- 指令入口 ----------------

    def handle_command(self, cmd):
        """处理 parse_ptz_cmd 的结果，返回可读描述。"""
        if not cmd.get("ok"):
            return f"无法解析：{cmd.get('reason', '')}"
        action = cmd["action"]
        if action == "stop":
            self.stop()
            return "停止"
        if action in ("set", "goto", "remove"):
            index = int(cmd.get("preset") or 0)
            if not 1 <= index <= MAX_PRESETS:
                return f"预置位编号越界：{index}"
            if action == "set":
                self.set_preset(index)
                return f"设置预置位 {index}"
            if action == "goto":
                ok = self.goto_preset(index)
                return f"调用预置位 {index}" if ok else f"预置位 {index} 不存在"
            self.remove_preset(index)
            return f"删除预置位 {index}"
        direction = cmd.get("direction") or "stop"
        speed = max(cmd.get("pan_speed", 0), cmd.get("tilt_speed", 0),
                    cmd.get("zoom_speed", 0) * 8)
        self.move(direction, speed or 128)
        return f"{direction} speed={speed or 128}"

    def snapshot(self):
        with self.lock:
            return {
                "pan": round(self.state["pan"], 3),
                "tilt": round(self.state["tilt"], 3),
                "zoom": round(self.state["zoom"], 3),
                "presets": dict(self.state["presets"]),
                "action": self.state["action"],
                "last_cmd": self.state["last_cmd"],
            }
