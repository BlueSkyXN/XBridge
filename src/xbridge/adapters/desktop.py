"""Codex 跨进程协作。该连接只操作原生队列、读取已保存的会话，不恢复线程。"""

from __future__ import annotations

import asyncio
import os
import time

from .. import faults
from ..errors import XBError
from ..rpc import ConnectionLost, RpcError
from .base import TOOL_DONE, AttemptRuntime, NativeTerminal
from .codex import TOOL_TYPES, TURN_STATUS, CodexHost
from .queue_protocol import desktop_check, require_queue


def text_input(text: str) -> list[dict]:
    return [{"type": "text", "text": text, "text_elements": []}]


def _message_text(item: dict) -> str | None:
    parts = item.get("content", item.get("input", []))
    if not isinstance(parts, list) or len(parts) != 1 or parts[0].get("type") != "text":
        return None
    return parts[0].get("text")


def confirmed_terminal(turn: dict) -> bool:
    # 另一个进程会把正在执行的轮次投影为 interrupted。缺少结束记录时继续观察。
    return turn.get("status") in TURN_STATUS and type(turn.get("completedAt")) in (int, float)


class DesktopHost(CodexHost):
    queue_only = True

    async def start(self) -> dict:
        handshake = await super().start()
        # 每条观察连接只检查一次。旧任务仍可走历史核对，不依赖新版是否支持入队。
        handshake["desktop"] = await asyncio.to_thread(desktop_check, self.pcfg, self.engine_path)
        return handshake

    async def resume_session(self, srt, job: dict, native_id: str) -> tuple[str, dict]:
        dispatch = job["state"] != "reconciling"
        if dispatch:
            require_queue(self.handshake["desktop"], "thread/queue/add")
        response = await self._req("thread/read", {"threadId": native_id, "includeTurns": False})
        if not isinstance(response, dict) or not isinstance(response.get("thread"), dict):
            raise XBError("engine_protocol_error", "thread/read did not return a thread")
        thread = response["thread"]
        cwd = thread.get("cwd")
        if (
            thread.get("id") != native_id
            or thread.get("ephemeral") is not False
            or not isinstance(cwd, str)
            or os.path.realpath(cwd) != job["workspace"]
        ):
            raise XBError("binding_mismatch", "verify the native thread ID, workspace and persistence")
        if dispatch:
            if thread.get("canAcceptDirectInput") is False:
                raise XBError("wrong_target", "Codex 不允许向此线程发送输入，请核对目标线程。")
            try:
                await self.queue(native_id)
                # 只取最近一轮核对格式，防止能入队却不能查回结果。
                await anext(
                    self._pages("thread/turns/list", native_id, limit=1, sortDirection="desc", itemsView="full")
                )
            except XBError as exc:
                if exc.code == "engine_protocol_error":
                    exc.next_step = (
                        "check the original thread and run xbridge doctor codex --plan desktop before submitting"
                    )
                raise
        self.register(native_id, srt)
        return "observe", {"cwd": cwd, "policy": "native", "model": thread.get("model")}

    async def new_session(self, srt, job):
        raise XBError("wrong_target", "native queue requires an existing thread")

    def configure_check(self, info, access):
        if access != "full":
            raise XBError("isolation_unverified", "the native client controls this thread's permissions")

    async def release_session(self, native_id: str) -> str:
        self.unregister(native_id)
        return "observer_closed"

    def on_notification(self, method: str, params: dict) -> None:
        if method == "thread/queue/changed":
            srt = self.sessions.get(params.get("threadId"))
            if srt and srt.active:
                srt.active.wake.set()

    def on_request(self, rpc_id, method, params):
        # 观察连接不能代持有者回答任何权限或业务问题。
        self.respond_soon(rpc_id, error={"code": -32601, "message": "queue observer only"})

    async def _pages(self, method: str, tid: str, **options):
        cursor = None
        seen = set()
        while True:
            params = {"threadId": tid, "limit": 50, **options}
            if cursor is not None:
                params["cursor"] = cursor
            response = await self._req(method, params)
            if not isinstance(response, dict) or not isinstance(response.get("data"), list):
                raise XBError("engine_protocol_error", f"{method} did not return a page")
            cursor = response.get("nextCursor")
            if cursor is not None and (not isinstance(cursor, str) or not cursor or cursor in seen):
                raise XBError("engine_protocol_error", f"{method} returned an invalid cursor")
            for row in response["data"]:
                if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
                    raise XBError("engine_protocol_error", f"{method} returned a record without an ID")
                if method == "thread/queue/list":
                    if (
                        not isinstance(row.get("clientUserMessageId"), str)
                        or not row["clientUserMessageId"]
                        or not isinstance(row.get("input"), list)
                    ):
                        raise XBError(
                            "engine_protocol_error", "queue entry is missing its client message ID or input"
                        )
                elif (
                    row.get("itemsView", "full") != "full"
                    or not isinstance(row.get("items"), list)
                    or not all(isinstance(item, dict) for item in row["items"])
                    or row.get("status") not in (*TURN_STATUS, "inProgress")
                ):
                    raise XBError("engine_protocol_error", "thread/turns/list did not return full turns")
            yield response["data"]
            if cursor is None:
                return
            seen.add(cursor)

    async def queue(self, tid: str) -> list[dict]:
        entries = []
        async for page in self._pages("thread/queue/list", tid):
            entries.extend(page)
        ids = [e["id"] for e in entries]
        if len(ids) != len(set(ids)):
            raise XBError("engine_protocol_error", "queue changed during pagination; check again")
        return entries

    @staticmethod
    def own_entry(art: AttemptRuntime, entries: list[dict]) -> dict | None:
        matches = [e for e in entries if e.get("clientUserMessageId") == art.client_message_id]
        if len(matches) > 1 or (
            matches and art.queued_submission_id and matches[0]["id"] != art.queued_submission_id
        ):
            raise XBError("binding_mismatch", "ambiguous native queue identity")
        return matches[0] if matches else None

    async def send_prompt(self, art, text, before_write):
        assert self.conn and art.client_message_id
        _, fut = await self.conn.send_request(
            "thread/queue/add",
            {
                "threadId": art.native_session_id,
                "clientUserMessageId": art.client_message_id,
                "input": text_input(text),
            },
            before_write=before_write,
        )
        self.svc._spawn(self.observe(art, fut))

    def _admitted(self, art: AttemptRuntime, item: dict) -> None:
        if (
            not isinstance(item.get("id"), str)
            or not item["id"]
            or item.get("clientUserMessageId") != art.client_message_id
        ):
            raise XBError("binding_mismatch", "native queue receipt does not match this input")
        known = art.queued_submission_id == item["id"] and art.acked
        if known and self.svc.store.get_job(art.job_id)["state"] == "native_queued":
            return
        art.queued_submission_id = item["id"]
        with self.svc._tx():
            self.svc.store.update_job(art.job_id, state="native_queued", queued_submission_id=item["id"])
            self.svc.attempt_acked(art)
            self.svc.emit(
                art.job_id,
                "queue.observed" if known else "queue.admitted",
                {
                    "queued_submission_id": item["id"],
                    "client_message_id": art.client_message_id,
                },
                attempt_id=art.attempt_id,
            )
        faults.crash("after_queue_admission")
        if art.cancel_deferred:
            art.cancel_deferred = False
            self.svc.deferred_cancel(art)

    async def _find_turn(self, art: AttemptRuntime) -> tuple[dict, dict] | None:
        found = None
        async for page in self._pages(
            "thread/turns/list", art.native_session_id, sortDirection="desc", itemsView="full"
        ):
            matches = [
                (t, m)
                for t in page
                for m in t.get("items", [])
                if m.get("type") == "userMessage" and m.get("clientId") == art.client_message_id
            ]
            if len(matches) > 1 or (found and matches):
                raise XBError("binding_mismatch", "more than one native message matched")
            if matches:
                turn, message = matches[0]
                if not turn.get("id") or (art.native_turn_id and art.native_turn_id != turn["id"]):
                    raise XBError("binding_mismatch", "the native turn changed during reconciliation")
                # 首次绑定和最终取回时核对跨页冲突。中间轮询已有轮次时避免反复读取整个长对话。
                if art.native_turn_id and not confirmed_terminal(turn):
                    return turn, message
                found = (turn, message)
        return found

    def _unfinished_tools(self, art: AttemptRuntime, items: list[dict]) -> bool:
        # 直连服务中断时，工具可能只留下开始事件。原生端也可能在服务停止后完成同一工具。
        pending = set()
        for kind, item in self.svc.store.item_events_for_attempt(art.job_id, art.attempt_id):
            if item.get("type") not in TOOL_TYPES:
                continue
            key = (item["type"], item.get("id"))
            status = item.get("status") or ("completed" if kind == "item.completed" else "inProgress")
            if status in TOOL_DONE:
                pending.discard(key)
            else:
                pending.add(key)
        if not pending:
            return False
        for item in items:
            if item.get("id") and item.get("type") in TOOL_TYPES and item.get("status") in TOOL_DONE:
                pending.discard((item.get("type"), item["id"]))
        return bool(pending)

    def _record_turn(self, art: AttemptRuntime, turn: dict, message: dict) -> None:
        if not art.native_turn_id or not art.acked or self.svc.store.get_job(art.job_id)["state"] == "reconciling":
            art.native_turn_id = turn["id"]
            with self.svc._tx():
                self.svc.attempt_acked(art, turn_id=turn["id"])
                self.svc.store.update_job(art.job_id, state="running")
                self.svc.emit(
                    art.job_id,
                    "queue.consumed",
                    {"turn_id": turn["id"], "item_id": message.get("id")},
                    source="reconcile",
                    attempt_id=art.attempt_id,
                )
        if not confirmed_terminal(turn):
            return
        job = self.svc.store.get_job(art.job_id)
        if _message_text(message) != job["prompt"]:
            art.gaps.append("native_input_changed")
        items = turn["items"]
        art.messages = {
            str(index): item for index, item in enumerate(items[items.index(message) + 1 :])
            if item.get("type") == "agentMessage"
        }
        self._record_inputs(art, items)
        if job["route"] == "direct" and self._unfinished_tools(art, items):
            art.gaps.append("tool_calls_unfinished")
        art.from_history = True
        self.svc.attempt_terminal(
            art,
            NativeTerminal(
                TURN_STATUS[turn["status"]],
                turn["status"],
                error=turn.get("error"),
                items=items,
            ),
        )

    async def observe(self, art: AttemptRuntime, admission=None) -> None:
        """丢失回执后也只查队列和历史，不再执行 add / start / resume。"""
        timing = self.svc.cfg["timeouts"]
        try:
            if admission is not None:
                try:
                    result = await asyncio.wait_for(admission, float(timing["control_s"]))
                except RpcError as exc:
                    if exc.code in (-32600, -32601, -32602):
                        self.svc.attempt_rejected(art, exc.to_dict())
                        return
                    result = None
                except TimeoutError:
                    result = None
                if art.done.done():
                    return
                if isinstance(result, dict) and isinstance(result.get("queuedSubmission"), dict):
                    self._admitted(art, result["queuedSubmission"])
            missing_since = None
            while not art.done.done() and not self.svc.stopping:
                art.wake.clear()
                item = None
                queue_error = None
                if not art.native_turn_id and self.svc.store.get_job(art.job_id)["route"] == "desktop":
                    try:
                        item = self.own_entry(art, await self.queue(art.native_session_id))
                    except XBError as exc:
                        if exc.code != "engine_protocol_error":
                            raise
                        # 版本升级可能使队列不可读。仍可用稳定历史精确找回已经执行的轮次。
                        queue_error = exc
                if art.done.done():
                    return
                if item:
                    self._admitted(art, item)
                    missing_since = None
                else:
                    match = await self._find_turn(art)
                    if art.done.done():
                        return
                    if match:
                        self._record_turn(art, *match)
                        missing_since = None
                    elif queue_error:
                        raise queue_error
                    else:
                        missing_since = missing_since or time.monotonic()
                        if time.monotonic() - missing_since >= float(timing["queue_missing_s"]):
                            art.done.set_result(("lost", {"reason": "native_message_unconfirmed"}))
                            return
                if not art.done.done():
                    try:
                        await asyncio.wait_for(art.wake.wait(), max(0.05, float(timing["queue_poll_s"])))
                    except TimeoutError:
                        pass
        except (ConnectionLost, XBError, ValueError, TypeError, KeyError, AttributeError) as exc:
            if not art.done.done():
                art.done.set_result(("lost", {"reason": "native_lookup_failed", "detail": str(exc)}))

    async def mutate(self, art, action, params, guard):
        assert self.conn
        require_queue(self.handshake["desktop"], "thread/queue/" + action)
        _, fut = await self.conn.send_request(
            "thread/queue/" + action, {"threadId": art.native_session_id, **params}, before_write=guard
        )
        return await asyncio.wait_for(fut, float(self.svc.cfg["timeouts"]["control_s"]))

    async def cancel(self, art: AttemptRuntime, before_write) -> bool:
        if not art.queued_submission_id and not art.native_turn_id:
            art.cancel_deferred = True
            return False
        item = None if art.native_turn_id else self.own_entry(art, await self.queue(art.native_session_id))
        if not item:
            if art.done.done():
                return False
            art.wake.set()
            raise XBError("wrong_target", "消息已离开队列，请在原客户端核对执行情况。")
        if item.get("input") != text_input(self.svc.store.get_job(art.job_id)["prompt"]):
            raise XBError("binding_mismatch", "原生客户端已编辑消息，请在原客户端核对并撤回。")

        try:
            result = await self.mutate(art, "delete", {"queuedSubmissionId": item["id"]}, before_write)
        except TimeoutError:
            result = {}
        if isinstance(result, dict) and result.get("deleted") is True and not art.done.done():
            self.svc.emit(art.job_id, "queue.deleted", {"queued_submission_id": item["id"]})
            # 其他进程可能先取走输入再从队列删除。若已出现执行记录，以该轮为准。
            match = await self._find_turn(art)
            if art.done.done():
                return False
            if match:
                self._record_turn(art, *match)
                return False
            self.svc.attempt_terminal(art, NativeTerminal("cancelled", "queue_deleted"))
            return True
        art.wake.set()
        return False
