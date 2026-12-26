"""ACP v1 宿主（AGY `agy acp`）。

`session/prompt` 是贯穿整个提示轮次的长请求，没有原生轮次 ID。prompt 写出后，
该会话的第一条进展更新或 prompt 响应本身即视为投递确认。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .. import __version__
from ..errors import XBError
from ..rpc import ConnectionLost, RpcError
from ..util import dumps, new_id, truncate
from .base import AttemptRuntime, Host, NativeTerminal, PendingRequest

if TYPE_CHECKING:  # pragma: no cover
    from ..service import SessionRuntime

PROGRESS = {
    "agent_message_chunk",
    "agent_thought_chunk",
    "tool_call",
    "tool_call_update",
    "plan",
    "user_message_chunk",
}
STOP_STATUS = {"end_turn": "completed", "cancelled": "cancelled"}
AUTH_REQUIRED = -32000
QUESTION_TOOL_PREFIX = "interaction_"
SESSION_NOT_FOUND = -32002
AGY_NO_MODEL = "⚠ failed to construct executor: plan model not specified; you must specify a valid model"


def _content_text(content: Any) -> str | None:
    if isinstance(content, dict) and content.get("type") == "text":
        text = content.get("text")
        return text if isinstance(text, str) else None
    return None


def _tool_content_text(items: Any, limit: int) -> str | None:
    if not isinstance(items, list):
        return None
    parts = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == "content":
            text = _content_text(item.get("content"))
            if text:
                parts.append(text)
    if not parts:
        return None
    return truncate("".join(parts), limit)


def _form_fields(schema: Any) -> list[dict]:
    """只转发 AGY ask_question 的固定单选题，不接受任意表单或自由填写的“其他”项。"""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return []
    props = schema.get("properties")
    required = schema.get("required", [])
    if (not isinstance(props, dict) or not isinstance(required, list)
            or not all(isinstance(key, str) and key in props for key in required)):
        return []
    fields = []
    for key, prop in props.items():
        if not isinstance(key, str) or not key or not isinstance(prop, dict) or prop.get("type") != "string":
            return []
        if key.endswith("_other") and key[:-6] in props and key not in required and "oneOf" not in prop:
            continue
        choices = prop.get("oneOf")
        title = prop.get("title")
        if (not isinstance(title, str) or not title.strip() or not isinstance(choices, list) or not choices
                or set(prop) - {"type", "title", "description", "oneOf"}):
            return []
        options = []
        seen = set()
        for choice in choices:
            if not isinstance(choice, dict):
                return []
            value, label = choice.get("const"), choice.get("title")
            if (not isinstance(value, str) or not value.strip() or value in seen
                    or not isinstance(label, str) or not label.strip()):
                return []
            seen.add(value)
            options.append({"id": value, "label": label})
        fields.append({"id": key, "question": title, "options": options, "allow_text": False})
    return fields


class AcpHost(Host):
    protocol = "acp"
    jsonrpc_field = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.caps: dict[str, Any] = {}

    # -- 握手 -----------------------------------------------------------
    async def start(self) -> dict[str, Any]:
        await self.spawn()
        assert self.conn is not None
        timeout = float(self.svc.cfg["timeouts"]["initialize_s"])
        params = {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False,
                "elicitation": {"form": {}},
            },
            "clientInfo": {"name": "xbridge", "title": "XBridge", "version": __version__},
        }
        try:
            res = await self.conn.request("initialize", params, timeout=timeout)
        except RpcError as exc:
            raise XBError(
                "engine_protocol_error",
                "ACP 初始化失败。请检查 AGY 版本和登录状态。",
                stage="open",
                details={"rpc_code": exc.code, "stderr_bytes": self.conn.stderr_bytes},
            ) from exc
        except ConnectionLost as exc:
            raise XBError(
                "engine_unavailable",
                f"engine exited during initialize ({exc})",
                stage="open",
                details={"stderr_bytes": self.conn.stderr_bytes},
            ) from exc
        res = res or {}
        if res.get("protocolVersion") != 1:
            raise XBError(
                "engine_protocol_error",
                f"engine answered ACP protocolVersion {res.get('protocolVersion')!r}; XBridge speaks 1",
                stage="open",
            )
        self.caps = res.get("agentCapabilities") or {}
        sc = self.caps.get("sessionCapabilities") if isinstance(self.caps.get("sessionCapabilities"), dict) else {}
        self.handshake = {
            "protocol": "acp",
            "protocolVersion": 1,
            "agentInfo": res.get("agentInfo"),
            "loadSession": bool(self.caps.get("loadSession")),
            "sessionCapabilities": sorted(sc.keys()),
            "promptCapabilities": self.caps.get("promptCapabilities"),
            "mcpCapabilities": self.caps.get("mcpCapabilities"),
            "authMethods": [m.get("id") for m in res.get("authMethods") or [] if isinstance(m, dict)],
        }
        return self.handshake

    async def _req(self, method: str, params: dict[str, Any], *, resume: bool = False) -> Any:
        assert self.conn is not None
        timeout = float(self.svc.cfg["timeouts"]["open_session_s"])
        try:
            return await self.conn.request(method, params, timeout=timeout)
        except RpcError as exc:
            if exc.code == AUTH_REQUIRED or "auth" in exc.message.lower():
                raise XBError(
                    "auth_required",
                    f"{method} needs authentication: {exc.message}",
                    stage="open",
                    next_step="sign in with the engine's own CLI in a terminal; XBridge does not log in for you",
                    details={"rpc_error": exc.to_dict()},
                ) from exc
            code = "resume_failed" if resume else "engine_protocol_error"
            raise XBError(code, f"{method} failed: {exc.message}", stage="open", details={"rpc_error": exc.to_dict()}) from exc
        except ConnectionLost as exc:
            raise XBError("engine_unavailable", f"engine exited during {method} ({exc})", stage="open") from exc

    @staticmethod
    def _session_info(res: dict[str, Any]) -> dict[str, Any]:
        info: dict[str, Any] = {}
        modes = res.get("modes")
        if isinstance(modes, dict):
            info["agent_mode"] = modes.get("currentModeId")
            info["agent_modes"] = [m.get("id") for m in modes.get("availableModes") or [] if isinstance(m, dict)]
        models = res.get("models")
        if isinstance(models, dict):
            info["model"] = models.get("currentModelId")
            info["models"] = [m.get("modelId") for m in models.get("availableModels", []) if isinstance(m, dict)]
        return info

    async def _select_model(self, sid: str, info: dict, model: str | None, *, resume: bool = False) -> None:
        if not model or info.get("model") == model:
            return
        # 部分服务恢复时省略模型列表。重用已绑定的模型 ID，必须等 set_model 成功才可派送。
        if (not resume or "models" in info) and model not in info.get("models", []):
            raise XBError("invalid_argument", f"the ACP session did not offer model {model!r}",
                          details={"models": info.get("models", [])})
        await self._req("session/set_model", {"sessionId": sid, "modelId": model}, resume=resume)
        info["model"] = model

    # -- 会话 -----------------------------------------------------------
    async def new_session(self, srt: "SessionRuntime", job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        params = {"cwd": job["workspace"], "mcpServers": []}
        method = "session/new"
        if job.get("branch") == "fork":
            if (self.caps.get("sessionCapabilities") or {}).get("fork") is None:
                raise XBError("engine_protocol_error", "this ACP server does not advertise session/fork")
            parent = self.svc.store.get_job(job["parent_job"])
            params["sessionId"] = self.svc.store.get_session(parent["session_id"])["native_session_id"]
            method = "session/fork"
        res = await self._req(method, params) or {}
        sid = res.get("sessionId")
        if not isinstance(sid, str) or not sid or sid == params.get("sessionId"):
            raise XBError("engine_protocol_error", f"{method} returned no new sessionId", stage="open")
        info = self._session_info(res)
        await self._apply_mode(sid, info)
        await self._select_model(sid, info, job.get("model"))
        return sid, info

    async def _apply_mode(self, sid: str, info: dict[str, Any], *, resume: bool = False) -> None:
        """把会话切换到档案指定的模式。新建和恢复都要执行：恢复后的会话可能回到引擎默认模式。"""
        mode = (self.pcfg.get("session") or {}).get("mode")
        if not mode:
            return
        if info.get("agent_modes") and mode not in info["agent_modes"]:
            raise XBError(
                "invalid_argument",
                f"mode {mode!r} is not offered by the engine",
                stage="open",
                details={"modes": info.get("agent_modes")},
            )
        await self._req("session/set_mode", {"sessionId": sid, "modeId": mode}, resume=resume)
        info["agent_mode"] = mode

    async def resume_session(
        self, srt: "SessionRuntime", job: dict[str, Any], native_id: str
    ) -> tuple[str, dict[str, Any]]:
        sc = self.caps.get("sessionCapabilities")
        sc = sc if isinstance(sc, dict) else {}
        if sc.get("resume") is not None:
            method, mode = "session/resume", "resume"
        elif self.caps.get("loadSession"):
            method, mode = "session/load", "load"
        else:
            raise XBError(
                "resume_failed",
                "engine advertises neither session/resume nor session/load",
                stage="open",
                next_step="start a new job without --resume",
            )
        params = {"sessionId": native_id, "cwd": job["workspace"], "mcpServers": []}
        fallback: str | None = None
        srt.loading = mode == "load"
        self.register(native_id, srt)
        try:
            try:
                res = await self._req(method, params, resume=True)
            except XBError as exc:
                # AGY 的 session/resume 读不到会话时返回 -32603，并建议改用 session/load。
                # 只降级到 load（会回放历史，事件标记为 replay），绝不改为新建会话。
                if mode != "resume" or exc.code != "resume_failed" or not self.caps.get("loadSession"):
                    raise
                fallback = exc.message
                method, mode = "session/load", "load"
                srt.loading = True
                res = await self._req(method, params, resume=True)
        except XBError:
            self.unregister(native_id)
            raise
        finally:
            srt.loading = False
        info = self._session_info(res or {})
        if fallback is not None:
            info["resume_fallback"] = fallback
        try:
            await self._apply_mode(native_id, info, resume=True)
            await self._select_model(native_id, info, job.get("model"), resume=True)
        except XBError:
            self.unregister(native_id)
            raise
        return mode, info

    async def release_session(self, native_id: str) -> str:
        sc = self.caps.get("sessionCapabilities")
        sc = sc if isinstance(sc, dict) else {}
        outcome = "detached"
        if sc.get("close") is not None and self.alive and self.conn is not None:
            try:
                await self.conn.request(
                    "session/close", {"sessionId": native_id}, timeout=float(self.svc.cfg["timeouts"]["close_s"])
                )
                outcome = "closed"
            except RpcError as exc:
                outcome = "closed" if exc.code == SESSION_NOT_FOUND else "close_error"
            except ConnectionLost:
                outcome = "connection_lost"
        self.unregister(native_id)
        return outcome

    # -- 提示轮次 ---------------------------------------------------------
    async def send_prompt(self, art: AttemptRuntime, text: str, before_write) -> None:
        assert self.conn is not None
        params = {"sessionId": art.native_session_id, "prompt": [{"type": "text", "text": text}]}
        def reserve(rpc_id):
            before_write(rpc_id)
            # 第二条 prompt 可能使第一条提前返回 end_turn。写入前先把它纳入同一轮。
            art.prompt_count += 1

        rid, fut = await self.conn.send_request("session/prompt", params, before_write=reserve)
        self.svc._spawn(self._await_prompt(art, rid, fut))

    async def _await_prompt(self, art: AttemptRuntime, rid: int, fut) -> None:
        try:
            res = await fut
        except ConnectionLost:
            return
        except RpcError as exc:
            term = NativeTerminal(status="error", error=exc.to_dict())
        else:
            stop = res.get("stopReason") if isinstance(res, dict) else None
            term = NativeTerminal(status=STOP_STATUS.get(stop, "stopped"), stop_reason=stop)
            # AGY 1.6.4 无法取得模型时仍回 end_turn。只识别无用量、无工具的完整原生诊断，
            # 避免把正常回答中引用的错误信息当成执行失败。原始片段仍保留在 message.delta。
            if (self.engine == "agy" and stop == "end_turn" and art.prompt_count == 1
                    and "usage" not in res and not art.tools and "".join(art.text_parts).strip() == AGY_NO_MODEL):
                art.text_parts.clear()
                term = NativeTerminal(
                    status="failed", stop_reason=stop,
                    error=XBError(
                        "engine_unavailable", "AGY 未能选定可用模型，任务未执行。",
                        stage="execution", next_step="在相同启动环境下运行 agy models，检查登录、网络和可用模型。",
                    ).to_dict(),
                )
        art.prompt_results[rid] = term
        if rid != art.rpc_id:
            self.svc.attempt_event(art, "steer.response", {"rpc_id": rid, "status": term.status})
        if len(art.prompt_results) == art.prompt_count:
            # 保留任意一笔的异常，最后一次输入的正常响应不能掩盖拒绝或取消。
            terminal = next((t for t in art.prompt_results.values() if t.status != "completed"), term)
            self.svc.attempt_terminal(art, terminal)

    async def cancel(self, art: AttemptRuntime, before_write) -> bool:
        await self.cancel_pending(art, before_write)
        assert self.conn is not None
        await self.conn.notify("session/cancel", {"sessionId": art.native_session_id}, before_write=before_write)
        return True

    # -- 入站消息 ---------------------------------------------------------
    def on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        srt = self.route(params.get("sessionId"), method, params)
        if srt is not None:
            self.handle_session_message(srt, method, params)

    def handle_session_message(self, srt: "SessionRuntime", method: str, params: dict[str, Any]) -> None:
        upd = params.get("update")
        if not isinstance(upd, dict):
            return
        kind = upd.get("sessionUpdate")
        if srt.loading:
            ev_kind, data = self._map(upd, replay=True)
            self.svc.replay_event(srt, ev_kind, data)
            return
        art = srt.active
        if art is None or art.finalized or art.host is not self:
            if kind in PROGRESS:
                self.svc.late_activity(srt, kind, self._map(upd)[1])
            return
        ev_kind, data = self._map(upd)
        if kind == "agent_message_chunk" and isinstance(data.get("text"), str):
            art.text_parts.append(data["text"])
        elif kind == "tool_call":
            art.tools[str(data.get("id"))] = {
                "id": data.get("id"),
                "title": data.get("title"),
                "kind": data.get("kind"),
                "status": data.get("status") or "pending",
            }
        elif kind == "tool_call_update":
            tool = art.tools.setdefault(str(data.get("id")), {"id": data.get("id"), "status": "pending"})
            if data.get("status"):
                tool["status"] = data["status"]
            if data.get("title"):
                tool["title"] = data["title"]
            if data.get("content") is not None:
                tool["content"] = data["content"]
        if kind in ("tool_call", "tool_call_update"):
            tool = art.tools[str(data.get("id"))]
            if isinstance(upd.get("name"), str):
                tool["name"] = upd["name"]
            if tool["status"] not in ("pending", "in_progress"):
                for request in list(art.pending.values()):
                    if request.method == "elicitation/create" and request.summary["tool_id"] == tool["id"]:
                        self.svc.resolve_pending(art, request, "resolved_by_engine", by="engine")
        self.svc.attempt_event(art, ev_kind, data, progress=kind in PROGRESS)
        if kind in ("tool_call", "tool_call_update"):
            self.svc.tools_changed(art)

    def _map(self, upd: dict[str, Any], *, replay: bool = False) -> tuple[str, dict[str, Any]]:
        kind = upd.get("sessionUpdate")
        limit = int(self.svc.cfg["limits"]["tool_content_chars"])
        if kind in ("agent_message_chunk", "user_message_chunk"):
            content = upd.get("content")
            text = _content_text(content)
            ctype = content.get("type") if isinstance(content, dict) else None
            if replay:
                name = "history.agent" if kind == "agent_message_chunk" else "history.user"
                return name, {"text": text, "content_type": ctype}
            if kind == "agent_message_chunk":
                return "message.delta", ({"text": text} if text is not None else {"content_type": ctype})
            return "native.user_echo", {"chars": len(text or "")}
        if kind == "agent_thought_chunk":
            text = _content_text(upd.get("content"))
            return ("history.thought" if replay else "thought"), {"chars": len(text or "")}
        if kind == "tool_call":
            data = {
                "id": upd.get("toolCallId"),
                "title": upd.get("title"),
                "kind": upd.get("kind"),
                "status": upd.get("status") or "pending",
            }
            return ("history.tool_call" if replay else "tool.call"), data
        if kind == "tool_call_update":
            data = {"id": upd.get("toolCallId"), "status": upd.get("status")}
            if upd.get("title"):
                data["title"] = upd.get("title")
            content = _tool_content_text(upd.get("content"), limit)
            if content is not None:
                data["content"] = content
            return ("history.tool_update" if replay else "tool.update"), data
        if kind == "plan":
            return ("history.plan" if replay else "plan"), {"entries": len(upd.get("entries") or [])}
        return ("history.notice" if replay else "native.notice"), {"update": kind}

    def on_request(self, rpc_id: Any, method: str, params: dict[str, Any]) -> None:
        if method == "elicitation/create":
            self._form_request(rpc_id, params)
            return
        if method == "session/request_permission":
            self._permission_request(rpc_id, params)
            return
        self.respond_soon(
            rpc_id, error={"code": -32601, "message": f"XBridge does not provide {method}"}
        )
        sid = params.get("sessionId")
        srt = self.sessions.get(sid) if isinstance(sid, str) else None
        self.svc.unsupported_request(srt, method)

    def _form_request(self, rpc_id: Any, params: dict[str, Any]) -> None:
        if params.get("mode") != "form":
            self.respond_soon(rpc_id, error={"code": -32602, "message": "Only form elicitation is supported"})
            return
        sid, tid = params.get("sessionId"), params.get("toolCallId")
        srt = self.sessions.get(sid) if isinstance(sid, str) else None
        art = srt.active if srt else None
        if art is None or art.finalized or art.done.done() or art.host is not self:
            self.respond_soon(rpc_id, result={"action": "cancel"})
            return
        tool = art.tools.get(tid) if isinstance(tid, str) and tid else None
        question = bool(tool and tool.get("name") == "ask_question" and tool["status"] in ("pending", "in_progress"))
        fields = _form_fields(params.get("requestedSchema")) if question else []

        def build(decision: str) -> tuple[str, Any] | None:
            if decision == "cancel":
                return "result", {"action": "cancel"}
            if decision == "reject" and not question:
                return "result", {"action": "decline"}
            return None

        self.svc.native_request(art, PendingRequest(
            key=new_id("ask"), rpc_id=rpc_id, method="elicitation/create",
            kind="question" if question else "elicitation",
            summary={"tool_id": tid, "answerable": bool(fields), "fields": fields}, build=build,
        ))

    def _permission_request(self, rpc_id: Any, params: dict[str, Any]) -> None:
        sid = params.get("sessionId")
        srt = self.sessions.get(sid) if isinstance(sid, str) else None
        art = srt.active if srt is not None else None
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        tool = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        tool_id = tool.get("toolCallId")
        # AGY 把固定选项的用户问题也走 session/request_permission，toolCallId 以 interaction_ 开头；
        # 这时的选项是答案而非审批，任何策略下都不能代选。
        kind = "question" if isinstance(tool_id, str) and tool_id.startswith(QUESTION_TOOL_PREFIX) else "permission"
        summary = {
            "tool": {"id": tool.get("toolCallId"), "title": tool.get("title"), "kind": tool.get("kind")},
            "options": [{"id": o.get("optionId"), "name": o.get("name"), "kind": o.get("kind")} for o in options],
        }
        if kind == "question":
            choices = [
                {"id": o["optionId"], "label": o.get("name") or o["optionId"]}
                for o in options if isinstance(o.get("optionId"), str) and o["optionId"]
            ]
            summary["answerable"] = bool(choices) and len({o["id"] for o in choices}) == len(options)
            summary["fields"] = [
                {"id": tool_id, "question": tool.get("title"), "options": choices, "allow_text": False}
            ]

        def build(decision: str) -> tuple[str, Any] | None:
            if decision == "cancel":
                return "result", {"outcome": {"outcome": "cancelled"}}
            if decision == "allow" and kind == "permission":
                # 只选“允许一次”：allow_always 会把规则写进用户的 AGY 设置。
                for opt in options:
                    if opt.get("kind") == "allow_once":
                        return "result", {"outcome": {"outcome": "selected", "optionId": opt.get("optionId")}}
                return None
            if decision == "reject" and kind == "permission":
                for wanted in ("reject_once", "reject_always"):
                    for opt in options:
                        if opt.get("kind") == wanted:
                            return "result", {"outcome": {"outcome": "selected", "optionId": opt.get("optionId")}}
            return None

        pending = PendingRequest(
            key=new_id("ask") if kind == "question" else f"{self.connection_id}:{dumps(rpc_id)}",
            rpc_id=rpc_id,
            method="session/request_permission",
            kind=kind,
            summary=summary,
            build=build,
        )
        if art is None or art.finalized or art.done.done() or art.host is not self:
            self.respond_soon(rpc_id, result={"outcome": {"outcome": "cancelled"}})
            if srt is not None:
                self.svc.late_activity(srt, "request_permission", summary)
            return
        self.svc.native_request(art, pending)
