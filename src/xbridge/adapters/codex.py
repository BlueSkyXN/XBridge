"""Codex App Server 宿主（`codex app-server`，stdio，仅用稳定 API）。

`turn/start` 会提前返回 Turn ID，轮次随后一直运行到 `turn/completed`。对已有
活动轮次的线程调用 `turn/start`，可能被并入该轮并返回同一个 ID；因此返回已知
ID 视为需要对账的异常，不当作新的独立轮次。
"""

from __future__ import annotations

import asyncio
import os
from collections import defaultdict
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from .. import __version__
from ..errors import XBError
from ..rpc import ConnectionLost, RpcError
from ..util import dumps, new_id, truncate
from .base import TOOL_DONE, AttemptRuntime, Host, NativeTerminal, PendingRequest

if TYPE_CHECKING:  # pragma: no cover
    from ..service import SessionRuntime

OPT_OUT = [
    "item/reasoning/summaryTextDelta",
    "item/reasoning/summaryPartAdded",
    "item/reasoning/textDelta",
]
TURN_STATUS = {"completed": "completed", "interrupted": "cancelled", "failed": "failed"}
SANDBOX_TYPES = {"read-only": "readOnly", "workspace-write": "workspaceWrite", "danger-full-access": "dangerFullAccess"}
TOOL_TYPES = {
    "commandExecution",
    "fileChange",
    "mcpToolCall",
    "dynamicToolCall",
    "webSearch",
    "collabAgentToolCall",
    "imageGeneration",
}
PROGRESS_METHODS = {
    "turn/started",
    "item/started",
    "item/completed",
    "item/agentMessage/delta",
    "turn/plan/updated",
    "turn/diff/updated",
    "turn/completed",
}

# method -> (类别, "reject" 时的应答, "cancel" 时的应答)；None 表示改回错误。
SERVER_REQUESTS: dict[str, tuple[str, Any, Any]] = {
    "item/commandExecution/requestApproval": ("permission", {"decision": "decline"}, {"decision": "cancel"}),
    "item/fileChange/requestApproval": ("permission", {"decision": "decline"}, {"decision": "cancel"}),
    "item/permissions/requestApproval": (
        "permission",
        {"permissions": {}, "scope": "turn"},
        {"permissions": {}, "scope": "turn"},
    ),
    "execCommandApproval": ("permission", {"decision": "denied"}, {"decision": "abort"}),
    "applyPatchApproval": ("permission", {"decision": "denied"}, {"decision": "abort"}),
    "mcpServer/elicitation/request": ("elicitation", {"action": "decline"}, {"action": "cancel"}),
    "item/tool/requestUserInput": ("question", None, None),
}
NO_ANSWER_ERROR = {"code": -32000, "message": "The input request was cancelled or is no longer active"}
# 访问级别为 full 时对审批请求的放行应答；权限申请按请求原样授予（仅本轮）。表单与问答不在此列。
ALLOW_ANSWERS: dict[str, Any] = {
    "item/commandExecution/requestApproval": {"decision": "accept"},
    "item/fileChange/requestApproval": {"decision": "accept"},
    "execCommandApproval": {"decision": "approved"},
    "applyPatchApproval": {"decision": "approved"},
}


def _delivered_prompt(item: dict) -> bool:
    """XBridge 只发 userMessage。原生委派和定时输入也会以工具输出的形式进入同一轮。"""
    if item.get("type") != "functionCallOutput":
        return False
    kind = item.get("kind")
    if kind is not None:
        # isSteer 只描述投递时机，显式 toolResult 即使同名也仍是普通回执。
        return kind in ("delegation", "automation")
    output = item.get("output")
    text = output.strip() if isinstance(output, str) else ""
    if not text:
        return False

    def envelope(name: str, *fields: str) -> bool:
        return text.startswith(f"<{name}>") and text.endswith(f"</{name}>") and all(
            f"</{field}>" in text.partition(f"<{field}>")[2] for field in fields
        )

    # 旧版没有 kind，需同时识别来源和输入格式，不能只凭工具名或正文中的关键词。
    namespace, name = item.get("namespace"), item.get("name")
    if (namespace, name) == ("agent", "automation_run"):
        return True
    if (namespace, name) == ("codex_app", "automation_update"):
        return (text.startswith("Automation: ") and "\nAutomation ID: " in text) or envelope(
            "heartbeat", "current_time_iso", "instructions"
        )
    return (
        (namespace in ("codex_app", "codex_tui") and name in ("create_thread", "send_message_to_thread"))
        or (namespace, name) in (("codex_app", "handoff_thread"), ("cloud_threads", "send_message"))
    ) and envelope("codex_delegation", "source_thread_id", "input")


def has_item_type(item: Any) -> bool:
    """要求非空类型名，保留对新类型的兼容。"""
    return isinstance(item, dict) and isinstance(item.get("type"), str) and bool(item["type"].strip())


def message_text(item: dict) -> str | None:
    parts = item.get("content", item.get("input", []))
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict) or parts[0].get("type") != "text":
        return None
    return parts[0].get("text")


def select_answer(items: Iterable[dict]) -> tuple[str | None, str | None]:
    """仅未标注阶段的旧消息可按末条回复兼容。显式阶段以最终答复为准。"""
    final = legacy = partial = None
    for item in items:
        text = item.get("text")
        if item.get("type") != "agentMessage" or not isinstance(text, str) or not text.strip():
            continue
        phase = item.get("phase")
        if phase == "commentary":
            continue
        if item.get("streaming"):
            partial = text
        elif phase == "final_answer":
            final = text
        elif phase is None:
            legacy = text
        else:
            partial = text
    if final:
        return final, None
    if partial:
        return partial, "partial_answer"
    return legacy, None


def _question_fields(questions: Any) -> list[dict]:
    # 原生协议要求一次回答整组。保密问题和缺少唯一标识的请求不通过通用问答转发。
    if not isinstance(questions, list):
        return []
    fields = []
    seen = set()
    for q in questions:
        if (not isinstance(q, dict) or q.get("isSecret") or not isinstance(q.get("id"), str)
                or not q["id"] or q["id"] in seen or not isinstance(q.get("question"), str)):
            return []
        seen.add(q["id"])
        raw = q.get("options")
        if raw is not None and not isinstance(raw, list):
            return []
        options = []
        for opt in raw or []:
            if not isinstance(opt, dict) or not isinstance(opt.get("label"), str) or not opt["label"]:
                return []
            options.append({"id": opt["label"], "label": opt["label"], "description": opt.get("description")})
        if len({o["id"] for o in options}) != len(options):
            return []
        fields.append({
            "id": q["id"], "question": q["question"], "header": q.get("header"),
            "options": options, "allow_text": not options or q.get("isOther") is True,
        })
    return fields


def _mcp_result_text(item: dict[str, Any], limit: int) -> str | None:
    result = item.get("result")
    if not isinstance(result, dict):
        return None
    parts = [c.get("text") for c in result.get("content") or [] if isinstance(c, dict) and isinstance(c.get("text"), str)]
    return truncate("".join(parts), limit) if parts else None


def _tool_key(kind: str, ident: Any) -> str:
    # 共享运行时用字符串作键。编码整对标识，保留 ID 的原始类型，不改变公开字段。
    return dumps((kind, ident))


class CodexHost(Host):
    queue_only = False
    protocol = "codex"
    jsonrpc_field = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.known_turns: dict[str, set[str]] = defaultdict(set)

    # -- 握手 -----------------------------------------------------------
    async def start(self) -> dict[str, Any]:
        await self.spawn()
        assert self.conn is not None
        timeout = float(self.svc.cfg["timeouts"]["initialize_s"])
        params = {
            "clientInfo": {"name": "xbridge", "title": "XBridge", "version": __version__},
            "capabilities": {"experimentalApi": self.queue_only, "optOutNotificationMethods": OPT_OUT},
        }
        try:
            res = await self.conn.request("initialize", params, timeout=timeout)
            await self.conn.notify("initialized", {})
        except RpcError as exc:
            raise XBError(
                "engine_protocol_error",
                "App Server 初始化失败。请检查 Codex 版本和登录状态。",
                stage="open",
                details={"rpc_code": exc.code, "stderr_bytes": self.conn.stderr_bytes},
            ) from exc
        except ConnectionLost as exc:
            raise XBError(
                "engine_unavailable",
                f"app-server exited during initialize ({exc})",
                stage="open",
                details={"stderr_bytes": self.conn.stderr_bytes},
            ) from exc
        res = res or {}
        self.handshake = {
            "protocol": "codex",
            "userAgent": res.get("userAgent"),
            "platformOs": res.get("platformOs"),
            "codexHome": res.get("codexHome"),
            "experimentalApi": self.queue_only,
        }
        return self.handshake

    async def _req(self, method: str, params: dict[str, Any], *, code: str = "engine_protocol_error") -> Any:
        assert self.conn is not None
        timeout = float(self.svc.cfg["timeouts"]["open_session_s"])
        try:
            return await self.conn.request(method, params, timeout=timeout)
        except RpcError as exc:
            raise XBError(code, f"{method} failed: {exc.message}", stage="open", details={"rpc_error": exc.to_dict()}) from exc
        except ConnectionLost as exc:
            raise XBError("engine_unavailable", f"app-server exited during {method} ({exc})", stage="open") from exc

    def _thread_params(self, access: str) -> dict[str, Any]:
        params = dict(self.pcfg.get("thread") or {})
        sandbox = (self.pcfg.get("sandbox_by_access") or {}).get(access)
        if sandbox:
            params["sandbox"] = sandbox
        return params

    @staticmethod
    def _thread_info(res: dict[str, Any]) -> dict[str, Any]:
        sandbox = res.get("sandbox")
        return {
            "model": res.get("model"),
            "reasoningEffort": res.get("reasoningEffort"),
            "cwd": res.get("cwd"),
            "sandbox": sandbox.get("type") if isinstance(sandbox, dict) else sandbox,
            "sandbox_network": sandbox.get("networkAccess") if isinstance(sandbox, dict) else None,
            "approvalPolicy": res.get("approvalPolicy"),
            "instructionSources": res.get("instructionSources"),
        }

    # -- 会话（线程） -------------------------------------------------------
    async def _model_params(self, job: dict) -> tuple[dict, list[str] | None]:
        params = self._thread_params(job["access"])
        model = job.get("model")
        if not model:
            return params, None
        models = []
        seen = set()
        cursor = None
        while True:
            page = await self._req("model/list", {"cursor": cursor, "limit": 100})
            models.extend(m["model"] for m in page.get("data", []) if isinstance(m.get("model"), str))
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if cursor in seen:
                raise XBError("engine_protocol_error", "model/list repeated its cursor")
            seen.add(cursor)
        if model not in models:
            raise XBError("invalid_argument", f"model {model!r} is not available", details={"models": models})
        return {**params, "model": model}, models

    async def new_session(self, srt: "SessionRuntime", job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        settings, models = await self._model_params(job)
        params = {"cwd": job["workspace"], "ephemeral": False, **settings}
        if job.get("branch") == "fork":
            parent = self.svc.store.get_job(job["parent_job"])
            att = self.svc.store.get_attempt(parent["current_attempt"])
            if not att or not att["native_turn_id"]:
                raise XBError("binding_mismatch", "the source turn has no recorded native ID")
            params.update(threadId=att["native_session_id"], lastTurnId=att["native_turn_id"], excludeTurns=True)
            res = await self._req("thread/fork", params) or {}
        else:
            res = await self._req("thread/start", params) or {}
        thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
        tid = thread.get("id")
        if not isinstance(tid, str) or not tid:
            raise XBError("engine_protocol_error", "thread/start returned no thread id", stage="open")
        if "threadId" in params and (tid == params["threadId"] or thread.get("forkedFromId") not in (None, params["threadId"])):
            raise XBError("binding_mismatch", "fork returned an unexpected source or destination")
        if res.get("cwd") and os.path.realpath(res["cwd"]) != job["workspace"]:
            raise XBError("binding_mismatch", "the new thread belongs to a different workspace")
        return tid, {**self._thread_info(res), "models": models}

    async def resume_session(
        self, srt: "SessionRuntime", job: dict[str, Any], native_id: str
    ) -> tuple[str, dict[str, Any]]:
        settings, models = await self._model_params(job)
        self.register(native_id, srt)
        params = {"threadId": native_id, "cwd": job["workspace"], "excludeTurns": True, **settings}
        try:
            res = await self._req("thread/resume", params, code="resume_failed") or {}
        except XBError as exc:
            self.unregister(native_id)
            if "active writer" in exc.message:
                # 同一线程正被另一个 Codex 客户端（常见是桌面应用）以写方式打开；XBridge 不抢写权，也不新建线程。
                exc.details["reason"] = "held_by_other_client"
                exc.next_step = (
                    "the thread is open for writing in another Codex client (for example the ChatGPT/Codex desktop app); "
                    "close it there, then submit again with a new request id"
                )
            raise
        info = {**self._thread_info(res), "models": models}
        if (res.get("thread") or {}).get("id") != native_id:
            self.unregister(native_id)
            raise XBError("binding_mismatch", "Codex resumed a different thread")
        cwd = info.get("cwd")
        if isinstance(cwd, str) and os.path.realpath(cwd) != job["workspace"]:
            self.unregister(native_id)
            raise XBError(
                "binding_mismatch",
                "the resumed thread reports a different workspace",
                stage="open",
                details={"expected": job["workspace"], "native_cwd": cwd},
            )
        return "resume", info

    def configure_check(self, info: dict[str, Any], access: str) -> None:
        """引擎回报的 sandbox 或审批策略与请求不一致时，拒绝派送任务。"""
        wanted = self._thread_params(access)
        problems = {}
        if wanted.get("sandbox"):
            want = SANDBOX_TYPES.get(wanted["sandbox"], wanted["sandbox"])
            if info.get("sandbox") != want:
                problems["sandbox"] = {"requested": want, "reported": info.get("sandbox")}
        if isinstance(wanted.get("approvalPolicy"), str) and info.get("approvalPolicy") != wanted["approvalPolicy"]:
            problems["approvalPolicy"] = {"requested": wanted["approvalPolicy"], "reported": info.get("approvalPolicy")}
        if problems:
            raise XBError(
                "isolation_unverified",
                "the engine reported a configuration different from the requested boundary",
                stage="open",
                details=problems,
            )

    async def release_session(self, native_id: str) -> str:
        outcome = "detached"
        if self.alive and self.conn is not None:
            try:
                res = await self.conn.request(
                    "thread/unsubscribe", {"threadId": native_id}, timeout=float(self.svc.cfg["timeouts"]["close_s"])
                )
                outcome = (res or {}).get("status") or "unsubscribed"
            except RpcError:
                outcome = "unsubscribe_error"
            except ConnectionLost:
                outcome = "connection_lost"
        self.unregister(native_id)
        return outcome

    # -- 轮次 -----------------------------------------------------------
    async def send_prompt(self, art: AttemptRuntime, text: str, before_write) -> None:
        assert self.conn is not None
        params = {
            "threadId": art.native_session_id,
            "clientUserMessageId": art.client_message_id,
            "input": [{"type": "text", "text": text, "text_elements": []}],
        }
        _, fut = await self.conn.send_request("turn/start", params, before_write=before_write)
        asyncio.get_running_loop().create_task(self._await_start(art, fut))

    async def _await_start(self, art: AttemptRuntime, fut) -> None:
        try:
            # 直接等回执，避免 Python 3.11 的 wait_for 多调度一轮，让后续通知抢先入队。
            async with asyncio.timeout(float(self.svc.cfg["timeouts"]["open_session_s"])):
                res = await fut
        except TimeoutError:
            if not art.done.done():
                art.done.set_result(("lost", {"reason": "turn_start_timeout"}))
            return
        except ConnectionLost:
            return
        except RpcError as exc:
            self.svc.attempt_rejected(art, exc.to_dict())
            return
        if art.done.done():
            # 未绑定通知溢出等异常已结束本次观察，迟到回执不能改写结算结果。
            return
        turn = (res or {}).get("turn") if isinstance(res, dict) else None
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str) or not turn_id.strip():
            self.svc.attempt_anomaly(art, "turn_id_missing", {})
            return
        thread = art.native_session_id
        if art.observed_turn_id and art.observed_turn_id != turn_id:
            self.svc.attempt_anomaly(
                art, "turn_id_mismatch", {"turn_id": turn_id, "observed_turn_id": art.observed_turn_id}
            )
            return
        art.native_turn_id = turn_id
        self.svc.attempt_acked(art, turn_id=turn_id)
        if turn_id in self.known_turns[thread]:
            # turn/start 确实返回了轮次，但并入旧轮后无法判定本次输入的独立结果。
            self.svc.attempt_anomaly(art, "native_turn_reused", {"turn_id": turn_id})
            return
        self._record_inputs(art, turn.get("items") or [])
        srt = self.sessions.get(thread)
        if srt and srt.active is art:
            for method, params, request_id in art.pending_turn_events:
                if request_id is None:
                    self.handle_session_message(srt, method, params)
                else:
                    self.on_request(request_id, method, params)
            art.pending_turn_events.clear()
        if art.cancel_deferred and not art.done.done():
            self.svc.deferred_cancel(art)

    async def cancel(self, art: AttemptRuntime, before_write) -> bool:
        turn_id = art.native_turn_id or art.observed_turn_id
        if not turn_id:
            art.cancel_deferred = True
            return False
        await self.cancel_pending(art, before_write)
        assert self.conn is not None
        await self.conn.request(
            "turn/interrupt",
            {"threadId": art.native_session_id, "turnId": turn_id},
            timeout=float(self.svc.cfg["timeouts"]["cancel_confirm_s"]),
            before_write=before_write,
        )
        return True

    def _record_inputs(self, art: AttemptRuntime, items: Iterable[dict]) -> None:
        """只检查已绑定的轮次，保留缺口，不保存其他输入的正文。"""
        if "shared_turn" in art.gaps:
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "userMessage":
                client_id, item_id = item.get("clientId"), item.get("id")
                if client_id and client_id != art.client_message_id:
                    # 本任务的 --steer 有独立的消息 ID，回执前和重启后也可按已记录的意图核对。
                    if any(
                        e["data"].get("action") == "steer" and e["data"].get("client_message_id") == client_id
                        for e in self.svc.store.find_events(art.job_id, "control.intent")
                    ):
                        continue
                else:
                    # 旧消息可缺 clientId。同一输入可能在开始、结束通知和历史中重复出现。
                    if art.user_input_key is None:
                        art.user_input_key = (client_id, item_id)
                        continue
                    first_client, first_item = art.user_input_key
                    if (client_id and client_id == first_client) or (item_id and item_id == first_item):
                        continue
            elif not _delivered_prompt(item):
                continue
            art.gaps.append("shared_turn")
            return

    @staticmethod
    def _record_tool(art: AttemptRuntime, summary: dict, status: str) -> None:
        kind, ident = summary["type"], summary.get("id")
        tool = art.tools.setdefault(_tool_key(kind, ident), {"id": ident, "kind": kind})
        tool["title"] = summary.get("command") or summary.get("tool") or summary.get("query") or kind
        tool["status"] = status
        if summary.get("content") is not None:
            tool["content"] = summary["content"]

    def check_tools(
        self, art: AttemptRuntime, items: Iterable[dict], *, previous: list[dict], retain: bool
    ) -> tuple[bool, bool]:
        """返回是否有未结束工具，以及本次历史是否遗漏先前未结束的工具。"""
        states: dict[str, str] = {}
        for item in items:
            itype, ident, status = item.get("type"), item.get("id"), item.get("status")
            if not isinstance(itype, str) or itype not in TOOL_TYPES or not isinstance(status, str):
                continue
            if not isinstance(ident, (str, int)) or not ident:
                continue
            key = _tool_key(itype, ident)
            # 旧快照不能推翻同一工具已有的结束记录。
            if (status == "inProgress" or status in TOOL_DONE) and states.get(key) not in TOOL_DONE:
                states[key] = status
                # 待核实结果还会重查。仅保留原生工具的身份和状态，不带入参数或输出。
                if retain and key not in art.tools:
                    self._record_tool(art, {"type": itype, "id": ident}, status)
        missing = set()
        for tool in previous:
            key = _tool_key(tool["kind"], tool["id"])
            status = tool["status"]
            # 先看本次是否仍能查到旧工具，再合并状态。先前已确认的结束不能被旧快照撤销。
            if status == "inProgress" and key not in states:
                missing.add(key)
            if status in TOOL_DONE or key not in states:
                states[key] = status
            art.tools.setdefault(key, tool)
        if art.from_history:
            for kind, item in self.svc.store.item_events_for_attempt(art.job_id, art.attempt_id):
                if item.get("type") in TOOL_TYPES:
                    # 旧版协作和图像工具摘要没有状态。优先用同轮原生记录，再按事件名推断。
                    default = "completed" if kind == "item.completed" else "inProgress"
                    status = item.get("status") or states.get(_tool_key(item["type"], item.get("id")), default)
                    self._record_tool(art, item, status)
        for key, tool in art.tools.items():
            if tool["status"] not in TOOL_DONE and states.get(key) in TOOL_DONE:
                tool["status"] = states[key]
            states[key] = tool["status"]
        unfinished = {key for key, status in states.items() if status not in TOOL_DONE}
        return bool(unfinished), bool(unfinished & missing)

    async def reconcile(self, art: AttemptRuntime) -> dict[str, Any] | None:
        """从线程历史读回已结束的轮次（不调用模型）。"""
        if self.conn is None or not self.alive or not art.native_turn_id:
            return None
        try:
            res = await self.conn.request(
                "thread/read",
                {"threadId": art.native_session_id, "includeTurns": True},
                timeout=float(self.svc.cfg["timeouts"]["open_session_s"]),
            )
        except (RpcError, ConnectionLost):
            return None
        thread = res.get("thread") if isinstance(res, dict) else None
        if not isinstance(thread, dict) or thread.get("id") != art.native_session_id:
            return None
        turns = thread.get("turns")
        if not isinstance(turns, list):
            return None
        matches = [t for t in turns if isinstance(t, dict) and t.get("id") == art.native_turn_id]
        if len(matches) != 1:
            return None
        turn = matches[0]
        raw = turn.get("items")
        if turn.get("status") != "completed" or turn.get("itemsView", "full") != "full" or not isinstance(raw, list):
            return None
        # 缺类型时不能用本次回读确认正文，但同轮已识别的其他输入和工具状态仍须保留。
        items = [item for item in raw if has_item_type(item)]
        self._record_inputs(art, items)
        # 轮次存在时条目也可能尚未同步。旧版原消息可缺 clientId，仍需核对原文和其后的答复。
        start = next((
            n for n, i in enumerate(items)
            if i.get("type") == "userMessage" and (not i.get("clientId") or i["clientId"] == art.client_message_id)
        ), None)
        # 线程和轮次已匹配。原输入尚未同步时不能采用历史正文，但仍要保留该轮的工具状态。
        text = gap = None
        if start is not None:
            if message_text(items[start]) != self.svc.store.get_job(art.job_id)["prompt"]:
                art.gaps.append("native_input_changed")
            text, gap = select_answer(items[start + 1 :])
            if text is not None and gap is None and len(items) != len(raw):
                gap = "turn_history_unverified"
        tools = [
            {"type": i["type"], "id": i.get("id"), "status": i.get("status")}
            for i in items if i.get("type") in TOOL_TYPES
        ]
        return {"status": turn["status"], "items": len(items), "text": text, "gap": gap, "tools": tools}

    # -- 入站消息 ---------------------------------------------------------
    def on_notification(self, method: str, params: dict[str, Any]) -> None:
        thread = params.get("threadId")
        if thread is None and isinstance(params.get("thread"), dict):
            thread = params["thread"].get("id")
        if not isinstance(thread, str):
            return
        srt = self.route(thread, method, params)
        if srt is not None:
            self.handle_session_message(srt, method, params)

    def handle_session_message(self, srt: "SessionRuntime", method: str, params: dict[str, Any]) -> None:
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else None
        turn_id = params.get("turnId") or (turn.get("id") if turn else None)
        thread = srt.native_session_id or params.get("threadId")
        art = srt.active
        if isinstance(turn_id, str):
            if method == "turn/started" and (
                not art or not art.intent or art.done.done() or (art.native_turn_id and turn_id != art.native_turn_id)
            ):
                srt.foreign_turns.add(turn_id)
            if method == "turn/completed" and turn_id in srt.foreign_turns:
                srt.foreign_turns.discard(turn_id)
                self.known_turns[thread].add(turn_id)
                srt.wake.set()
                return
        if art is None or art.finalized or art.host is not self or art.done.done():
            if method in PROGRESS_METHODS and turn_id:
                previous = self.svc.store.get_job(srt.last_job_id) if srt.last_job_id else None
                attempt = self.svc.store.get_attempt(previous["current_attempt"]) if previous else None
                # 异常回执后，原生端可能继续输出被复用的旧轮次。只有真正结算过的轮次才有迟到事件。
                if (attempt and attempt["native_turn_id"] == turn_id
                        and attempt["outcome"] in ("completed", "failed", "cancelled", "stopped")):
                    self.svc.late_activity(srt, method, {"turn_id": turn_id})
            return
        if method in PROGRESS_METHODS and not art.native_turn_id and not isinstance(turn_id, str):
            # 未绑定轮次时，只有线程 ID 的进展通知不能证明本次输入已被接收。
            return
        if isinstance(turn_id, str):
            expected = art.native_turn_id or art.observed_turn_id
            if expected is None:
                # 桌面或原生队列也会发事件。先等 turn/start 回执，不能把首个事件认作自己的轮次。
                if art.intent and len(art.pending_turn_events) < 256:
                    art.pending_turn_events.append((method, params, None))
                elif art.intent and not art.done.done():
                    self.svc.attempt_anomaly(art, "unbound_turn_events", {})
                return
            elif expected != turn_id:
                self.svc.attempt_event(art, "native.foreign_turn", {"method": method, "turn_id": turn_id})
                return
        limit = int(self.svc.cfg["limits"]["tool_content_chars"])
        if method == "turn/started":
            if turn_id and turn:
                self._record_inputs(art, turn.get("items") or [])
            self.svc.attempt_event(art, "native.turn_started", {"turn_id": turn_id}, progress=True)
        elif method == "item/agentMessage/delta":
            item_id = str(params.get("itemId"))
            delta = params.get("delta") if isinstance(params.get("delta"), str) else ""
            message = art.messages.setdefault(item_id, {"type": "agentMessage", "text": "", "streaming": True})
            if message.get("streaming"):
                message["text"] += delta
            self.svc.attempt_event(art, "message.delta", {"item_id": item_id, "text": delta}, progress=True)
        elif method in ("item/started", "item/completed"):
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            if turn_id:
                self._record_inputs(art, (item,))
            if item.get("type") == "userMessage" and item.get("clientId") == art.client_message_id:
                art.observed_turn_id = turn_id
            summary = self._item_summary(item, limit, completed=method == "item/completed")
            itype = item.get("type")
            if itype == "agentMessage":
                self._record_message(art, item, completed=method == "item/completed")
            if itype in TOOL_TYPES:
                default = "completed" if method == "item/completed" else "inProgress"
                self._record_tool(art, summary, item.get("status") or default)
            kind = "item.started" if method == "item/started" else "item.completed"
            self.svc.attempt_event(art, kind, summary, progress=True)
            if itype in TOOL_TYPES:
                self.svc.tools_changed(art)
        elif method == "turn/plan/updated":
            self.svc.attempt_event(art, "plan", {"entries": len(params.get("plan") or [])}, progress=True)
        elif method == "error":
            err = params.get("error") if isinstance(params.get("error"), dict) else {}
            self.svc.attempt_event(
                art, "native.error", {"message": err.get("message"), "will_retry": params.get("willRetry")}
            )
        elif method == "serverRequest/resolved":
            # 此通知没有 turnId。原生端可能在 turn/start 回执前就已处理暂存的请求。
            request_id = params.get("requestId")
            if request_id is None:
                return
            if art.pending_turn_events:
                art.pending_turn_events[:] = [event for event in art.pending_turn_events if event[2] != request_id]
            for p in list(art.pending.values()):
                if p.rpc_id == request_id:
                    self.svc.resolve_pending(art, p, "resolved_by_engine", by="engine")
        elif method == "turn/completed" and turn is not None:
            if not turn_id or not thread:
                return
            self.known_turns[thread].add(turn_id)
            status = TURN_STATUS.get(str(turn.get("status")), "stopped")
            items = [i for i in turn.get("items") or [] if isinstance(i, dict)]
            self._record_inputs(art, items)
            for i in items:
                if i.get("type") == "agentMessage":
                    self._record_message(art, i, completed=True)
            err = turn.get("error") if isinstance(turn.get("error"), dict) else None
            self.svc.attempt_terminal(
                art,
                NativeTerminal(
                    status=status,
                    stop_reason=str(turn.get("status")),
                    error={"message": err.get("message")} if err else None,
                    items=items,
                ),
            )
        elif method == "thread/status/changed":
            status = params.get("status") if isinstance(params.get("status"), dict) else {}
            self.svc.attempt_event(art, "native.status", {"status": status.get("type"), "flags": status.get("activeFlags")})

    @staticmethod
    def _record_message(art: AttemptRuntime, item: dict, *, completed: bool) -> None:
        message = art.messages.setdefault(str(item.get("id")), {"type": "agentMessage", "text": "", "streaming": True})
        if item.get("phase") is not None:
            message["phase"] = item["phase"]
        if completed and isinstance(item.get("text"), str):
            message.update(text=item["text"], streaming=False)

    @staticmethod
    def _item_summary(item: dict[str, Any], limit: int, *, completed: bool) -> dict[str, Any]:
        itype = item.get("type")
        out: dict[str, Any] = {"id": item.get("id"), "type": itype}
        if itype in TOOL_TYPES and "status" in item:
            out["status"] = item["status"]
        if itype == "agentMessage" and completed:
            out["text"] = item.get("text")
            out["phase"] = item.get("phase")
        elif itype == "commandExecution":
            out.update(command=truncate(item.get("command"), 300), exit_code=item.get("exitCode"))
        elif itype == "fileChange":
            changes = item.get("changes") or []
            out["paths"] = [c.get("path") for c in changes if isinstance(c, dict)][:50]
        elif itype in ("mcpToolCall", "dynamicToolCall"):
            out.update(server=item.get("server"), tool=item.get("tool"))
            content = _mcp_result_text(item, limit)
            if content is not None:
                out["content"] = content
        elif itype == "webSearch":
            out["query"] = truncate(item.get("query"), 300)
        elif itype == "plan":
            out["text"] = truncate(item.get("text"), limit)
        return out

    def on_request(self, rpc_id: Any, method: str, params: dict[str, Any]) -> None:
        spec = SERVER_REQUESTS.get(method)
        thread = params.get("threadId") or params.get("conversationId")
        srt = self.sessions.get(thread) if isinstance(thread, str) else None
        if spec is None:
            self.respond_soon(rpc_id, error={"code": -32601, "message": f"XBridge does not provide {method}"})
            self.svc.unsupported_request(srt, method)
            return
        art = srt.active if srt is not None else None
        target = params.get("turnId")
        if (target and art and art.host is self and art.intent and not art.native_turn_id
                and not art.done.done() and len(art.pending_turn_events) < 256):
            # 问题也可能早于 turn/start 回执到达。按原顺序暂存，确认所属轮次后才可回答。
            art.pending_turn_events.append((method, params, rpc_id))
            return
        kind, on_reject, on_cancel = spec

        def build(decision: str) -> tuple[str, Any] | None:
            if decision == "cancel":
                return ("result", on_cancel) if on_cancel is not None else ("error", NO_ANSWER_ERROR)
            if decision == "reject" and kind != "question" and on_reject is not None:
                return "result", on_reject
            if decision == "allow" and kind == "permission":
                if method == "item/permissions/requestApproval":
                    return "result", {"permissions": params.get("permissions") or {}, "scope": "turn"}
                if method in ALLOW_ANSWERS:
                    return "result", ALLOW_ANSWERS[method]
            return None

        summary: dict[str, Any] = {"method": method, "item_id": params.get("itemId"), "turn_id": params.get("turnId")}
        if method == "item/commandExecution/requestApproval":
            summary["command"] = truncate(params.get("command"), 300)
            summary["reason"] = truncate(params.get("reason"), 300)
        elif method == "item/fileChange/requestApproval":
            summary["reason"] = truncate(params.get("reason"), 300)
        elif method == "item/tool/requestUserInput":
            questions = params.get("questions")
            summary["questions"] = len(questions) if isinstance(questions, list) else 0
            summary["fields"] = _question_fields(questions)
            summary["answerable"] = bool(summary["fields"])
        pending = PendingRequest(
            key=new_id("ask") if kind == "question" else f"{self.connection_id}:{dumps(rpc_id)}",
            rpc_id=rpc_id,
            method=method,
            kind=kind,
            summary=summary,
            build=build,
        )
        if (art is None or art.finalized or art.done.done() or art.host is not self
                or (target and target != art.native_turn_id)):
            kind_, payload = build("cancel") or ("error", NO_ANSWER_ERROR)
            if kind_ == "error":
                self.respond_soon(rpc_id, error=payload)
            else:
                self.respond_soon(rpc_id, result=payload)
            return
        self.svc.native_request(art, pending)
