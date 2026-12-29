"""原生引擎宿主的共享运行时对象。

一个 Host 持有一个原生进程（一条 NativeConnection），把原生消息经由服务转成
XBridge 事件，服务先落盘再广播。尚未登记的原生会话收到的通知先缓存，登记时按
原顺序补投：响应及其后续通知可能在等待方协程恢复之前就已被读取。
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from .. import config as xconfig
from ..errors import XBError
from ..rpc import NativeConnection
from ..util import process_start_time

if TYPE_CHECKING:  # pragma: no cover
    from ..service import Service, SessionRuntime

log = logging.getLogger("xbridge.host")

UNROUTED_LIMIT = 2000


@dataclass
class NativeTerminal:
    status: str  # completed | cancelled | failed | stopped | error
    stop_reason: str | None = None
    error: dict[str, Any] | None = None
    items: list[dict[str, Any]] | None = None


@dataclass
class PendingRequest:
    key: str
    rpc_id: Any
    method: str
    kind: str  # permission | question | elicitation
    summary: dict[str, Any]
    build: Callable[[str], tuple[str, Any] | None]  # 决定 -> ("result"|"error", 载荷)

    def answer(self, text: str) -> dict:
        """单题直接传文字或选项 ID，多题按原生问题 ID 一次性回答。"""
        if self.kind != "question" or not self.summary.get("answerable"):
            raise XBError("wrong_target", "只能回答当前支持的业务问题。")
        fields = self.summary["fields"]
        if len(fields) == 1:
            values = {fields[0]["id"]: text.rstrip("\r\n")}
        else:
            def unique_answers(pairs):
                answers = dict(pairs)
                if len(answers) != len(pairs):
                    raise XBError("invalid_argument", "每个问题 ID 只能提供一个答案。")
                return answers

            try:
                values = json.loads(text, object_pairs_hook=unique_answers)
            except ValueError:
                raise XBError("invalid_argument", "多题回答需要提供问题 ID 到答案的 JSON 对象。") from None
        if not isinstance(values, dict) or set(values) != {field["id"] for field in fields}:
            raise XBError("invalid_argument", "请按当前问题 ID 回答全部问题。")
        for field in fields:
            value = values[field["id"]]
            if not isinstance(value, str) or not value.strip() or (
                not field["allow_text"] and value not in {option["id"] for option in field["options"]}
            ):
                raise XBError("invalid_argument", "请按问题要求提供非空文字或当前有效的选项 ID。")
        if self.method == "session/request_permission":
            return {"outcome": {"outcome": "selected", "optionId": values[fields[0]["id"]]}}
        if self.method == "elicitation/create":
            return {"action": "accept", "content": values}
        if self.method == "item/tool/requestUserInput":
            return {"answers": {key: {"answers": [value]} for key, value in values.items()}}
        raise XBError("wrong_target", "此原生请求不支持回答。")


@dataclass
class AttemptRuntime:
    job_id: str
    attempt_id: str
    session_id: str
    native_session_id: str
    host: "Host"
    done: asyncio.Future
    rpc_id: Any = None
    native_turn_id: str | None = None
    observed_turn_id: str | None = None
    client_message_id: str | None = None
    user_input_key: tuple[str | None, str | None] | None = None
    queued_submission_id: str | None = None
    prompt_count: int = 0
    prompt_results: dict[int, NativeTerminal] = field(default_factory=dict)
    from_history: bool = False
    pending_turn_events: list[tuple[str, dict[str, Any], Any]] = field(default_factory=list)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    intent: bool = False
    written: bool = False
    acked: bool = False
    finalized: bool = False
    text_parts: list[str] = field(default_factory=list)
    messages: dict[str, dict[str, Any]] = field(default_factory=dict)
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    permissions: list[dict[str, Any]] = field(default_factory=list)
    pending: dict[str, PendingRequest] = field(default_factory=dict)
    cancel_deferred: bool = False
    first_progress_seq: int | None = None
    last_native_mono: float = 0.0
    tools_settled: asyncio.Event = field(default_factory=asyncio.Event)
    gaps: list[str] = field(default_factory=list)

    def open_tools(self) -> list[str]:
        return [tid for tid, t in self.tools.items() if t.get("status") not in TOOL_DONE]


TOOL_DONE = {"completed", "failed", "cancelled", "declined", "interrupted"}


class Host:
    protocol = ""
    jsonrpc_field = True

    def __init__(
        self,
        svc: "Service",
        *,
        host_key: str,
        pcfg: dict[str, Any],
        connection_id: str,
        cwd: str,
    ) -> None:
        self.svc = svc
        self.host_key = host_key
        self.pcfg = pcfg
        self.engine = pcfg["engine"]
        self.profile = pcfg["profile"]
        self.connection_id = connection_id
        self.cwd = cwd
        self.conn: NativeConnection | None = None
        self.alive = False
        self.closing = False
        self.close_reason: str | None = None
        self.sessions: dict[str, "SessionRuntime"] = {}
        self._unrouted: dict[str, deque] = defaultdict(deque)
        self.handshake: dict[str, Any] = {}
        self.engine_path: str | None = None

    # -- 生命周期 ---------------------------------------------------------
    def _resolve_argv(self, env: dict[str, str]) -> list[str]:
        argv = list(self.pcfg["command"])
        exe = argv[0]
        resolved = exe if "/" in exe else shutil.which(exe, path=env.get("PATH"))
        if not resolved:
            raise XBError(
                "engine_unavailable",
                f"{exe!r} was not found on the service PATH",
                stage="open",
                next_step="install the engine or set an absolute command path in config.json",
                details={"engine": self.engine},
            )
        self.engine_path = resolved
        argv[0] = resolved
        return argv

    async def spawn(self) -> None:
        env = xconfig.native_env(self.pcfg)
        argv = self._resolve_argv(env)
        limits = self.svc.cfg["limits"]
        self.conn = NativeConnection(
            connection_id=self.connection_id,
            argv=argv,
            env=env,
            cwd=self.cwd,
            jsonrpc_field=self.jsonrpc_field,
            handler=self,
            line_limit=int(limits["line_bytes"]),
        )
        try:
            await self.conn.start()
        except OSError as exc:
            raise XBError(
                "engine_unavailable", f"failed to start {argv[0]}: {exc}", stage="open"
            ) from exc
        self.alive = True
        self.svc.record_connection_open(self, argv, process_start_time(self.conn.pid))

    async def start(self) -> dict[str, Any]:  # pragma: no cover - overridden
        raise NotImplementedError

    async def close(self, reason: str) -> None:
        self.closing = True
        self.close_reason = self.close_reason or reason
        if self.conn is not None:
            await self.conn.close(float(self.svc.cfg["timeouts"]["close_s"]))
        self.alive = False
        self.svc.record_connection_closed(self, reason)

    # -- 消息路由 ---------------------------------------------------------
    def register(self, native_id: str, srt: "SessionRuntime") -> None:
        self.sessions[native_id] = srt
        buffered = self._unrouted.pop(native_id, None)
        if buffered:
            for method, params in buffered:
                self.handle_session_message(srt, method, params)

    def unregister(self, native_id: str) -> None:
        self.sessions.pop(native_id, None)
        self._unrouted.pop(native_id, None)

    def route(self, native_id: Any, method: str, params: dict[str, Any]) -> "SessionRuntime | None":
        if not isinstance(native_id, str):
            return None
        srt = self.sessions.get(native_id)
        if srt is None:
            buf = self._unrouted[native_id]
            if len(buf) < UNROUTED_LIMIT:
                buf.append((method, params))
            return None
        return srt

    def handle_session_message(self, srt: "SessionRuntime", method: str, params: dict[str, Any]) -> None:
        raise NotImplementedError

    # -- NativeConnection 回调 ------------------------------------------
    def on_exit(self, info: dict[str, Any]) -> None:
        was_alive = self.alive
        self.alive = False
        if self.conn is not None:
            info = {**info, "stderr_bytes": self.conn.stderr_bytes, "noise": self.conn.noise}
        self.svc.host_lost(self, info, intentional=self.closing or not was_alive)

    def on_noise(self, kind: str, detail: str) -> None:
        log.warning("native noise on %s: %s", self.connection_id, kind)
        self.svc.native_noise(self, kind)

    def respond_soon(self, rpc_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> None:
        if self.conn is None:
            return
        conn = self.conn

        async def _send() -> None:
            try:
                await conn.respond(rpc_id, result=result, error=error)
            except Exception as exc:  # 连接已断开
                log.info("could not answer native request %r: %s", rpc_id, exc)

        asyncio.get_running_loop().create_task(_send())

    async def cancel_pending(self, art: AttemptRuntime, before_write) -> None:
        assert self.conn is not None
        for pending in list(art.pending.values()):
            built = pending.build("cancel")
            if built is None or art.pending.get(pending.key) is not pending:
                continue
            kind, payload = built
            await self.conn.respond(
                pending.rpc_id, **{kind: payload}, before_write=before_write,
                on_written=lambda p=pending: self.svc.resolve_pending(art, p, "cancel", by="cancel"),
            )

    # -- 协议操作（由子类实现） ----------------------------------------------------
    async def new_session(self, srt: "SessionRuntime", job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        raise NotImplementedError

    async def resume_session(
        self, srt: "SessionRuntime", job: dict[str, Any], native_id: str
    ) -> tuple[str, dict[str, Any]]:
        raise NotImplementedError

    def configure_check(self, info: dict[str, Any], access: str) -> None:
        """打开的会话与请求的边界不一致时抛出 XBError。"""
        return None

    async def send_prompt(self, art: AttemptRuntime, text: str, before_write) -> None:
        raise NotImplementedError

    async def cancel(self, art: AttemptRuntime, before_write) -> bool:
        """发送原生取消。尚无原生轮次 ID、只能延后发送时返回 False。"""
        raise NotImplementedError

    async def release_session(self, native_id: str) -> str:
        raise NotImplementedError

    async def reconcile(self, art: AttemptRuntime) -> dict[str, Any] | None:
        return None
