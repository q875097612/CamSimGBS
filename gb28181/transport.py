"""GB28181 SIP 信令传输层：UDP 与 TCP。

UDP
    设备在 local_port 上监听，平台按来源地址回包，丢包由事务层重传解决。

TCP
    设备主动连接平台信令端口并保持长连接，平台复用这条连接回送请求。
    这是真实 IPC/NVR 常见的「TCP 信令」形态，隧道/NAT 下只需一条映射。
    TCP 是字节流，必须按 Content-Length 分帧；可靠传输也不再重传，
    但 RFC 3261 的 Timer F 超时语义保留。

两种传输暴露同一组接口，上层不需要关心底层用哪个。
"""

import socket
import threading
import time

DEFAULT_CONNECT_TIMEOUT = 5.0
RECV_TIMEOUT = 1.0
# 断线后最小重连间隔，避免平台端口关闭时刷屏重试
RECONNECT_GAP = 2.0


class SipTransport:
    """传输层基类。send/recv 是上层唯一需要关心的接口。"""

    kind = "udp"

    def send(self, data, addr=None):
        raise NotImplementedError

    def recv(self):
        """返回 (data, addr)；无数据时返回 (None, None)。"""
        raise NotImplementedError

    def local_port(self):
        raise NotImplementedError

    def connected(self):
        return True

    def close(self):
        pass


class UdpTransport(SipTransport):
    kind = "udp"

    def __init__(self, bind_ip, port):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((bind_ip, port))
        self._sock.settimeout(RECV_TIMEOUT)
        self._port = self._sock.getsockname()[1]

    def send(self, data, addr):
        # Windows 收到 ICMP 端口不可达后，下一次 sendto 会返回 WSAECONNRESET；
        # 重发一次即可，Linux 设备不受这个影响
        for attempt in (0, 1):
            try:
                self._sock.sendto(data, addr)
                return True
            except OSError as exc:
                if attempt == 0 and getattr(exc, "winerror", None) in (10054, 10053):
                    continue
                raise
        return False

    def recv(self):
        try:
            return self._sock.recvfrom(65535)
        except socket.timeout:
            return None, None

    def local_port(self):
        return self._port

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass


class TcpTransport(SipTransport):
    kind = "tcp"

    def __init__(self, host, port, log=None):
        self._host = host
        self._port = int(port)
        self._log = log or (lambda *a: None)
        self._lock = threading.Lock()
        self._conn = None
        self._buf = b""
        self._local_port = 0
        self._last_try = 0.0
        self._closed = False

    # -- 连接管理 ---------------------------------------------------------

    def connected(self):
        return self._conn is not None

    def connect(self):
        """建立/重建连接；失败返回 False，并记录原因。"""
        with self._lock:
            if self._conn is not None:
                return True
            if self._closed:
                return False
            now = time.time()
            if now - self._last_try < RECONNECT_GAP:
                return False
            self._last_try = now
        reason = ""
        try:
            conn = socket.create_connection(
                (self._host, self._port), timeout=DEFAULT_CONNECT_TIMEOUT)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(RECV_TIMEOUT)
            local = conn.getsockname()
        except OSError as exc:
            reason = str(exc)
        with self._lock:
            if reason:
                self._log(f"[SIP] TCP 连接 {self._host}:{self._port} 失败：{reason}")
                return False
            self._conn = conn
            self._buf = b""
            self._local_port = int(local[1])
            self._log(f"[SIP] TCP 已连接 {self._host}:{self._port}"
                      f"（本地 {local[0]}:{local[1]}）")
            return True

    def _drop(self, reason):
        conn, self._conn = self._conn, None
        self._buf = b""
        self._local_port = 0
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
            self._log(f"[SIP] TCP 连接断开：{reason}")

    # -- 收发 -------------------------------------------------------------

    def send(self, data, addr=None):
        """TCP 下 addr 无意义：所有请求都走同一条到平台的长连接。"""
        with self._lock:
            conn = self._conn
        if conn is None:
            if not self.connect():
                return False
            with self._lock:
                conn = self._conn
        try:
            conn.sendall(data)
            return True
        except OSError as exc:
            self._drop(f"发送失败 {exc}")
            return False

    def recv(self):
        """返回一个完整的 SIP 消息；缓冲区里有多条时逐条给出。"""
        while True:
            with self._lock:
                frame, self._buf = _split_frame(self._buf)
                conn = self._conn
            if frame is not None:
                return frame, (self._host, self._port)
            if conn is None:
                if not self.connect():
                    time.sleep(RECV_TIMEOUT)
                    return None, None
                with self._lock:
                    conn = self._conn
            try:
                chunk = conn.recv(65535)
            except socket.timeout:
                return None, None
            except OSError as exc:
                self._drop(f"接收失败 {exc}")
                return None, None
            if not chunk:
                # 平台关闭了连接；下一次发送会重新注册
                self._drop("对端关闭")
                return None, None

            with self._lock:
                self._buf += chunk
                # 防止异常报文把缓冲区撑爆
                if len(self._buf) > 8 * 1024 * 1024:
                    self._buf = b""
                    self._log("[SIP] TCP 缓冲超过 8MB，已丢弃")

    def local_port(self):
        with self._lock:
            return self._local_port

    def close(self):
        with self._lock:
            self._closed = True
        self._drop("主动关闭")
        with self._lock:
            self._closed = False


def _split_frame(buf):
    """从字节流里切出一个完整 SIP 消息；不完整返回 (None, buf)。"""
    sep = buf.find(b"\r\n\r\n")
    if sep < 0:
        return None, buf
    length = 0
    for line in buf[:sep].split(b"\r\n")[1:]:
        key, _colon, value = line.partition(b":")
        if key.strip().lower() == b"content-length":
            try:
                length = int(value.strip() or 0)
            except ValueError:
                length = 0
            break
    total = sep + 4 + length
    if len(buf) < total:
        return None, buf
    return buf[:total], buf[total:]


def create(kind, local_ip, local_port, server_ip, server_port, log=None):
    """按配置创建传输层实例。"""
    if str(kind or "udp").lower() == "tcp":
        return TcpTransport(server_ip, server_port, log=log)
    return UdpTransport("0.0.0.0", local_port)
