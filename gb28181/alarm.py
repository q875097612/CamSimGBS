#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GB28181 报警：类型表、品牌画像、报文构造。

类型取值对齐 GB/T 28181-2016 附录 A，并参考海康 / 大华设备常见实现：
- 视频类报警走 AlarmMethod=5，AlarmType 放在 <Info> 里，部分平台只在这个分支解析类型。
- 设备类报警走 AlarmMethod=2/6，AlarmType 放在根节点。
"""

# key: (AlarmType, 页面名称)
VIDEO_TYPES = {
    "video_loss": (1, "视频丢失"),
    "motion": (2, "移动侦测"),
    "left_object": (3, "物品遗留"),
    "taken_object": (4, "物品拿取"),
    "tripwire": (5, "越界侦测"),
    "intrusion": (6, "区域入侵"),
    "enter_area": (7, "进入区域"),
    "loiter": (8, "徘徊检测"),
    "leave_area": (9, "离开区域"),
    "crowd": (10, "人员聚集"),
    "cover": (11, "视频遮挡"),
    "fast_move": (12, "快速移动"),
}

# 设备类：key -> (AlarmMethod, AlarmType, 名称)
DEVICE_TYPES = {
    "video_loss_dev": (2, 1, "视频丢失"),
    "tamper": (2, 2, "设备防拆"),
    "disk_full": (2, 3, "硬盘满"),
    "over_temp": (2, 4, "高温"),
    "low_temp": (2, 5, "低温"),
    "disk_error": (6, 1, "硬盘故障"),
    "fan_error": (6, 2, "风扇故障"),
}

PRIORITIES = {1: "一级警情", 2: "二级警情", 3: "三级警情", 4: "四级警情"}

# 品牌画像：DeviceInfo / Catalog 的厂商型号、目录通道数
# kind: ipc 单通道，nvr 多通道；channels 为 NVR 默认通道数
PROFILES = {
    "generic_ipc": {
        "name": "通用 IPC", "kind": "ipc", "channels": 1,
        "manufacturer": "USB", "model": "USB-CAM-1080P", "firmware": "1.0.0",
    },
    "hikvision_ipc": {
        "name": "海康 IPC", "kind": "ipc", "channels": 1,
        "manufacturer": "Hikvision", "model": "DS-2CD3T47EWD-L",
        "firmware": "V5.7.3 build 210628",
    },
    "hikvision_nvr": {
        "name": "海康 NVR", "kind": "nvr", "channels": 8,
        "manufacturer": "Hikvision", "model": "DS-7808N-K2",
        "firmware": "V4.30.0 build 200611",
    },
    "dahua_ipc": {
        "name": "大华 IPC", "kind": "ipc", "channels": 1,
        "manufacturer": "Dahua", "model": "DH-IPC-HFW5442E-ZE",
        "firmware": "2.840.00",
    },
    "dahua_nvr": {
        "name": "大华 NVR", "kind": "nvr", "channels": 8,
        "manufacturer": "Dahua", "model": "DH-NVR2108HS-8P-4KS2",
        "firmware": "4.000.0000",
    },
    "uniview_ipc": {
        "name": "宇视 IPC", "kind": "ipc", "channels": 1,
        "manufacturer": "Uniview", "model": "IPC3614SR3-DPF28M",
        "firmware": "IPC3614.1.0",
    },
    "huawei_ipc": {
        "name": "华为 IPC", "kind": "ipc", "channels": 1,
        "manufacturer": "Huawei", "model": "IPC6125-WDL-P",
        "firmware": "V300R001C10",
    },
}

# 海康私有扩展：AlarmTypeParam/EventType，部分平台不解析，按常见值带上
EVENT_TYPES = {
    "video_loss": 1,
    "motion": 1,
    "cover": 1,
    "tripwire": 2,
    "intrusion": 2,
    "enter_area": 2,
    "leave_area": 2,
    "loiter": 2,
    "crowd": 2,
    "fast_move": 2,
    "left_object": 1,
    "taken_object": 1,
}


def video_name(key):
    return VIDEO_TYPES.get(key, VIDEO_TYPES["motion"])[1]


def profile(key):
    return PROFILES.get(key, PROFILES["generic_ipc"])


def video_alarm_xml(header, sn, device_id, alarm_type, priority,
                    alarm_time, description, longitude, latitude):
    """视频类报警：AlarmMethod=5，类型放在 <Info> 里。"""
    event = EVENT_TYPES.get(
        next((k for k, v in VIDEO_TYPES.items() if v[0] == alarm_type), ""), 1)
    return (
        header
        + f"<Notify><CmdType>Alarm</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{device_id}</DeviceID>"
        f"<AlarmPriority>{priority}</AlarmPriority>"
        "<AlarmMethod>5</AlarmMethod>"
        f"<AlarmTime>{alarm_time}</AlarmTime>"
        f"<AlarmDescription>{description}</AlarmDescription>"
        f"<Longitude>{longitude}</Longitude><Latitude>{latitude}</Latitude>"
        f"<Info><AlarmType>{alarm_type}</AlarmType>"
        f"<AlarmTypeParam><EventType>{event}</EventType></AlarmTypeParam>"
        "</Info></Notify>"
    )


def device_alarm_xml(header, sn, device_id, method, alarm_type, priority,
                     alarm_time, description):
    """设备类报警：AlarmType 放在根节点。"""
    return (
        header
        + f"<Notify><CmdType>Alarm</CmdType><SN>{sn}</SN>"
        f"<DeviceID>{device_id}</DeviceID>"
        f"<AlarmPriority>{priority}</AlarmPriority>"
        f"<AlarmMethod>{method}</AlarmMethod>"
        f"<AlarmTime>{alarm_time}</AlarmTime>"
        f"<AlarmDescription>{description}</AlarmDescription>"
        f"<AlarmType>{alarm_type}</AlarmType></Notify>"
    )
