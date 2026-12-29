"""并发连接限流器（供总线与假服务端共用）。"""
from __future__ import annotations

import socket
import threading
import time
from typing import Dict, Optional


def close_quietly(conn: socket.socket) -> None:
    """尽力关闭 socket，吞掉已断开产生的 OSError。"""
    try:
        conn.close()
    except OSError:
        pass


class ConnLimiter:
    """按全局上限 + 每 IP 上限（可选溢出名额）治理并发连接，并带节流告警判定。"""

    def __init__(
        self,
        max_connections: int,
        max_per_ip: int,
        *,
        overflow_slots: int = 0,
        warn_interval: float = 10.0,
    ) -> None:
        self.max_connections = max(1, int(max_connections))
        self.max_per_ip = max(1, int(max_per_ip))
        self.overflow_slots = max(0, int(overflow_slots))
        self._warn_interval = float(warn_interval)
        self._lock = threading.Lock()
        self._active = 0
        self._by_ip: Dict[str, int] = {}
        self._warn_at = 0.0

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    def acquire(self, ip: str) -> str:
        """占一个连接名额，返回 `'normal'` / `'overflow'` / `''`（超限）。"""
        with self._lock:
            if self._by_ip.get(ip, 0) >= self.max_per_ip:
                return ''
            if self._active < self.max_connections:
                slot = 'normal'
            elif self._active < self.max_connections + self.overflow_slots:
                slot = 'overflow'
            else:
                return ''
            self._active += 1
            self._by_ip[ip] = self._by_ip.get(ip, 0) + 1
            return slot

    def release(self, ip: str) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            rest = self._by_ip.get(ip, 0) - 1
            if rest > 0:
                self._by_ip[ip] = rest
            else:
                self._by_ip.pop(ip, None)

    def should_warn(self) -> Optional[int]:
        """超过告警最短间隔时返回当前活跃连接数，否则返回 None。"""
        now = time.monotonic()
        with self._lock:
            if now - self._warn_at < self._warn_interval:
                return None
            self._warn_at = now
            return self._active
