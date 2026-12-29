"""原生引擎 stdio 上按行分隔的 JSON-RPC。

一个 NativeConnection 持有一个子进程：单一串行写入路径，持续读取 stdout 与
stderr，并区分响应、通知和服务端发往客户端的请求。请求 ID 只在本连接内有效；
引擎发来的 ID 保留原始 JSON 类型（字符串或整数）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from typing import Any, Protocol

from .util import dumps

log = logging.getLogger("xbridge.rpc")


class RpcError(Exception):
    def __init__(self, code: Any, message: str, data: Any = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data

    def to_dict(self) -> dict[str, Any]:
        out = {"code": self.code, "message": self.message}
        if self.data is not None:
            out["data"] = self.data
        return out


class ConnectionLost(Exception):
    pass


class Handler(Protocol):
    def on_notification(self, method: str, params: dict[str, Any]) -> None: ...

    def on_request(self, rpc_id: Any, method: str, params: dict[str, Any]) -> None: ...

    def on_exit(self, info: dict[str, Any]) -> None: ...

    def on_noise(self, kind: str, detail: str) -> None: ...


class NativeConnection:
    def __init__(
        self,
        *,
        connection_id: str,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        jsonrpc_field: bool,
        handler: Handler,
        line_limit: int,
    ) -> None:
        self.connection_id = connection_id
        self.argv = argv
        self.env = env
        self.cwd = cwd
        self.jsonrpc_field = jsonrpc_field
        self.handler = handler
        self.line_limit = line_limit
        self.stderr_bytes = 0
        self.noise = 0
        self.proc: asyncio.subprocess.Process | None = None
        self.pid: int | None = None
        self._next_id = 1
        self._pending: dict[Any, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self._lost = False
        self._lost_reason: str | None = None
        self.returncode: int | None = None
        self._stopping_since: float | None = None
        self._signals_sent: list[str] = []

    @property
    def alive(self) -> bool:
        return self.proc is not None and not self._lost

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.env,
            cwd=self.cwd,
            start_new_session=True,
            limit=self.line_limit,
        )
        self.pid = self.proc.pid
        loop = asyncio.get_running_loop()
        self._stdout_task = loop.create_task(self._read_stdout())
        self._stderr_task = loop.create_task(self._read_stderr())
        self._exit_task = loop.create_task(self._watch_exit())
        self._tasks = [self._stdout_task, self._stderr_task, self._exit_task]

    # -- 读取 -----------------------------------------------------------
    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        reader = self.proc.stdout
        while True:
            try:
                line = await reader.readline()
            except ValueError:
                self.noise += 1
                self.handler.on_noise("line_too_long", f"line exceeded {self.line_limit} bytes")
                continue
            except (ConnectionError, OSError):
                break
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.noise += 1
                self.handler.on_noise("invalid_json", line[:200].decode("utf-8", "replace"))
                continue
            if not isinstance(msg, dict):
                self.noise += 1
                self.handler.on_noise("not_an_object", line[:200].decode("utf-8", "replace"))
                continue
            try:
                self._dispatch(msg)
            except Exception:  # 处理函数出错也不能中断读取循环
                log.exception("handler failed on native message")
            await asyncio.sleep(0)  # 突发消息之间让观察者和计时器有机会运行

    def _dispatch(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if isinstance(method, str):
            params = msg.get("params")
            if not isinstance(params, dict):
                params = {}
            if "id" in msg and msg["id"] is not None:
                self.handler.on_request(msg["id"], method, params)
            else:
                self.handler.on_notification(method, params)
            return
        if "id" in msg:
            fut = self._pending.pop(msg["id"], None)
            if fut is None:
                self.noise += 1
                self.handler.on_noise("unmatched_response", dumps(msg.get("id")))
                return
            if fut.done():
                return
            if "error" in msg and msg["error"] is not None:
                err = msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
                fut.set_exception(RpcError(err.get("code"), str(err.get("message", "")), err.get("data")))
            else:
                fut.set_result(msg.get("result"))
            return
        self.noise += 1
        self.handler.on_noise("unknown_message", dumps(msg)[:200])

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            try:
                chunk = await self.proc.stderr.read(65536)
            except (ConnectionError, OSError):
                break
            if not chunk:
                break
            self.stderr_bytes += len(chunk)

    async def _watch_exit(self) -> None:
        assert self.proc
        rc = await self.proc.wait()
        self.returncode = rc
        # 先读完 stdout 中已缓冲的消息再报告连接丢失，避免丢掉迟到消息。
        try:
            await asyncio.wait_for(asyncio.shield(self._stdout_task), timeout=2.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        self._mark_lost(f"process exited with code {rc}")

    def _mark_lost(self, reason: str) -> None:
        if self._lost:
            return
        self._lost = True
        self._lost_reason = reason
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionLost(reason))
        self._pending.clear()
        rc = self.returncode if self.returncode is not None else (self.proc.returncode if self.proc else None)
        try:
            self.handler.on_exit({"reason": reason, "returncode": rc, "pid": self.pid, "stop_mode": self.stop_mode()})
        except Exception:
            log.exception("on_exit handler failed")

    # -- 写入 -----------------------------------------------------------
    async def _write(self, msg: dict[str, Any], *, on_written=None) -> None:
        if self._lost or self.proc is None or self.proc.stdin is None:
            raise ConnectionLost(self._lost_reason or "connection not open")
        if self.jsonrpc_field:
            msg = {"jsonrpc": "2.0", **msg}
        data = (dumps(msg) + "\n").encode("utf-8")
        try:
            self.proc.stdin.write(data)
            if on_written is not None:
                on_written()
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, RuntimeError, OSError) as exc:
            raise ConnectionLost(f"write failed: {exc}") from exc

    async def send_request(
        self, method: str, params: dict[str, Any], *, before_write=None
    ) -> tuple[int, asyncio.Future]:
        """写出请求并返回 (id, future)。before_write(id) 在写锁内执行。"""
        async with self._write_lock:
            if self._lost:
                raise ConnectionLost(self._lost_reason or "connection lost")
            rpc_id = self._next_id
            self._next_id += 1
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            self._pending[rpc_id] = fut
            try:
                if before_write is not None:
                    before_write(rpc_id)
                await self._write({"id": rpc_id, "method": method, "params": params})
            except BaseException:
                self._pending.pop(rpc_id, None)
                raise
        return rpc_id, fut

    async def request(self, method: str, params: dict[str, Any], *, timeout: float | None = None, before_write=None) -> Any:
        _, fut = await self.send_request(method, params, before_write=before_write)
        if timeout is None:
            return await fut
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise RpcError("timeout", f"{method} did not answer within {timeout}s") from None

    async def notify(self, method: str, params: dict[str, Any] | None = None, *, before_write=None) -> None:
        async with self._write_lock:
            msg: dict[str, Any] = {"method": method}
            if params is not None:
                msg["params"] = params
            if before_write is not None:
                before_write(None)
            await self._write(msg)

    async def respond(
        self, rpc_id: Any, *, result: Any = None, error: dict[str, Any] | None = None,
        before_write=None, on_written=None,
    ) -> None:
        async with self._write_lock:
            msg: dict[str, Any] = {"id": rpc_id}
            if error is not None:
                msg["error"] = error
            else:
                msg["result"] = result if result is not None else {}
            if before_write is not None:
                before_write(rpc_id)
            await self._write(msg, on_written=on_written)

    # -- 关闭 -----------------------------------------------------------
    def stop_mode(self) -> str | None:
        """主动关闭时进程如何结束：eof_exit（关闭 stdin 后自行退出）、sigterm、sigkill、still_running。

        进程在 close() 之前就已退出时返回 None。
        """
        if self._stopping_since is None:
            return None
        if self.proc is None or self.proc.returncode is None:
            return "still_running"
        return self._signals_sent[-1].lower() if self._signals_sent else "eof_exit"

    async def close(self, grace: float = 5.0) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.returncode is None and self._stopping_since is None:
            self._stopping_since = time.monotonic()
        if proc.stdin and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except (OSError, RuntimeError):
                pass
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), grace)
            except asyncio.TimeoutError:
                self._signals_sent.append("SIGTERM")
                _signal_group(proc.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), 2.0)
                except asyncio.TimeoutError:
                    self._signals_sent.append("SIGKILL")
                    _signal_group(proc.pid, signal.SIGKILL)
                    try:
                        await asyncio.wait_for(proc.wait(), 2.0)
                    except asyncio.TimeoutError:
                        pass
        if self._stopping_since is not None:
            log.info(
                "engine pid %s stop: %s, %.2fs after stdin EOF",
                proc.pid,
                self.stop_mode(),
                time.monotonic() - self._stopping_since,
            )
        self._mark_lost("closed by xbridge")
        for task in self._tasks:
            if not task.done():
                task.cancel()


def _signal_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
