"""Unix Socket 协议的 CLI 端，包括按需启动服务。"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from .config import Paths, service_env
from .errors import XBError
from .util import dumps


class ServiceClient:
    def __init__(self, paths: Paths, client_id: str, cfg: dict[str, Any]) -> None:
        self.paths = paths
        self.client_id = client_id
        self.cfg = cfg

    def _try_connect(self) -> socket.socket | None:
        if not self.paths.socket.exists():
            return None
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(str(self.paths.socket))
        except OSError as exc:
            sock.close()
            if exc.errno in (errno.EPERM, errno.EACCES):
                # 调用端处在沙箱里时，连接 Unix Socket 会被拒绝；这不代表服务没在运行，不能再拉起一个。
                raise XBError(
                    "service_unavailable",
                    f"connecting to {self.paths.socket} was denied ({exc.strerror})",
                    retryable=False,
                    next_step=(
                        f"allow AF_UNIX connections under {self.paths.home} in the caller's sandbox "
                        f"(for Codex: `codex sandbox --allow-unix-socket {self.paths.home}`), or run xbridge outside the sandbox"
                    ),
                ) from exc
            return None
        return sock

    def lock_free(self) -> bool:
        """单实例锁当前没有服务持有（服务未运行，或已退出完毕）。"""
        try:
            fd = os.open(self.paths.lock, os.O_RDWR)
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return True
        except OSError:
            return False
        finally:
            os.close(fd)

    def wait_stopped(self, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.lock_free():
                return True
            time.sleep(0.1)
        return False

    def running(self) -> bool:
        sock = self._try_connect()
        if sock is None:
            return False
        sock.close()
        return True

    def connect(self, *, autostart: bool, wait_s: float = 15.0) -> socket.socket:
        sock = self._try_connect()
        if sock is not None:
            return sock
        if not autostart:
            raise XBError(
                "service_unavailable",
                "the XBridge service is not running",
                retryable=True,
                next_step="run a submit/cancel or `xbridge service start`",
            )
        # 旧服务可能还在退出（仍持有单实例锁）：等锁释放后再拉起，拉起的服务没占到锁就再试。
        deadline = time.monotonic() + wait_s
        spawned_at: float | None = None
        while time.monotonic() < deadline:
            now = time.monotonic()
            if (spawned_at is None or now - spawned_at >= 2.0) and self.lock_free():
                spawn_service(self.paths, self.cfg)
                spawned_at = now
            time.sleep(0.05)
            sock = self._try_connect()
            if sock is not None:
                return sock
        raise XBError(
            "service_unavailable",
            "the XBridge service did not start",
            retryable=True,
            next_step=f"see {self.paths.logs / 'service.log'}",
        )

    def _send(self, sock: socket.socket, op: str, args: dict[str, Any]) -> None:
        payload = {"v": 1, "op": op, "client_id": self.client_id, "args": args}
        sock.sendall((dumps(payload) + "\n").encode("utf-8"))

    def call(self, op: str, args: dict[str, Any], *, autostart: bool = False) -> dict[str, Any]:
        sock = self.connect(autostart=autostart)
        try:
            self._send(sock, op, args)
            with sock.makefile("rb") as f:
                line = f.readline()
        except OSError as exc:
            raise XBError(
                "service_unavailable",
                f"lost the connection to the service: {exc}",
                retryable=True,
                next_step="look the request up with `xbridge status --request-id`; resend with the same id if absent",
            ) from exc
        finally:
            sock.close()
        if not line:
            raise XBError(
                "service_unavailable",
                "the service closed the connection before answering",
                retryable=True,
                next_step="look the request up with `xbridge status --request-id`; resend with the same id if absent",
            )
        resp = json.loads(line)
        if resp.get("ok"):
            return resp["data"]
        raise XBError.from_dict(resp.get("error") or {})

    def stream(self, op: str, args: dict[str, Any], *, timeout: float | None = None) -> Iterator[dict[str, Any]]:
        sock = self.connect(autostart=False)
        sock.settimeout(timeout)
        try:
            self._send(sock, op, args)
            with sock.makefile("rb") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        yield json.loads(line)
        finally:
            sock.close()


def spawn_service(paths: Paths, cfg: dict[str, Any]) -> None:
    try:
        paths.ensure()
        package_root = str(Path(__file__).resolve().parent.parent)
        env = service_env(cfg, package_root)
        env["XBRIDGE_HOME"] = str(paths.home)
        log_path = paths.logs / "service.log"
        logf = open(log_path, "ab")
    except OSError as exc:
        # 常见原因：调用端在沙箱里，不能写状态目录。由沙箱拉起的服务也会继承沙箱，所以不在这里重试。
        raise XBError(
            "service_unavailable",
            f"cannot prepare {paths.home} to start the service: {exc.strerror or exc}",
            retryable=False,
            next_step="start the service outside any sandbox with `xbridge service start`, then retry with the same request id",
        ) from exc
    with logf:
        subprocess.Popen(
            # 从指定的包目录加载服务，跳过状态目录里的同名模块，避免在插件缓存内写字节码。
            [sys.executable, "-P", "-B", "-m", "xbridge", "--home", str(paths.home), "service", "run"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=logf,
            cwd=str(paths.home),
            env=env,
            start_new_session=True,
            close_fds=True,
        )
