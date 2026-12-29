"""在原任务上做控制操作。原生写入之前保存独立回执，连接丢失时不重放。"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from . import SCHEMA_VERSION
from .adapters.desktop import DesktopHost, text_input
from .errors import XBError
from .rpc import ConnectionLost, RpcError
from .store import TERMINAL_STATES, UNKNOWN_STATES
from .util import digest, loads_or, sha256_text
from .views import native_turn_hint


class JobControls:
    async def _op_control(self, client_id: str, a: dict[str, Any]) -> dict:
        self._require_writable()
        action = a.get("control")
        jid, rid = a.get("target"), a.get("request_id")
        if action not in ("steer", "respond", "edit", "promote", "release", "reconcile") or not jid or not rid:
            raise XBError("invalid_argument", "specify a control, job ID and request ID")
        prompt = a.get("prompt", "")
        if action in ("steer", "edit", "respond") and (
            not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > self.cfg["limits"]["prompt_bytes"]
        ):
            raise XBError("invalid_argument", "provide a nonempty prompt within limits.prompt_bytes")
        fingerprint = digest(a)
        old = self.store.get_command(client_id, rid)
        if old:
            if old["action"] != action or old["digest"] != fingerprint:
                raise XBError("request_conflict", "control ID already used with other parameters")
            receipt = loads_or(old["receipt"], {})
            if receipt.get("effect") == "rejected":
                raise XBError.from_dict(receipt["error"])
            return {**receipt, "replayed": True}

        job = self.store.get_job(jid)
        if not job or job["engine"] != a.get("engine"):
            raise XBError("wrong_target", "check engine and target job ID")
        if (a.get("access") == "read-only" and job["access"] != "read-only") or a.get("profile") not in (
            "default",
            job["profile"],
        ):
            raise XBError("binding_mismatch", "the requested scope differs from the target job")
        sid = job["session_id"]
        sess = self.store.get_session(sid)
        srt = self.sessions.get(sid)
        art = srt.active if srt else None
        receipt = {
            "ok": True,
            "schema_version": SCHEMA_VERSION,
            "job_id": jid,
            "session_id": sid,
            "request_id": rid,
            "action": action,
            "replayed": False,
            "effect": "unknown",
        }
        live = False
        with self._tx():
            if a.get("take_control") and not isinstance(a.get("expect_epoch"), int):
                raise XBError("invalid_argument", "--take-control needs --expect-epoch")
            epoch = self._check_controller(sess, client_id, bool(a.get("take_control")), a.get("expect_epoch"), rid)
            job = self.store.get_job(jid)
            state = job["state"]
            if action == "reconcile":
                if state not in UNKNOWN_STATES or not job["client_message_id"] or sess["frozen_job_id"] != jid:
                    raise XBError("wrong_target", "select a frozen Codex job with a recorded message ID")
                self._unfreeze(sess, jid, rid)
                self._resume_observation(job)
                receipt["effect"] = "reconciling"
            elif action == "release":
                if (
                    state not in TERMINAL_STATES
                    or sess["frozen_reason"]
                    or self.store.first_queued_job(sid)
                    or (srt and (srt.active or srt.foreign_turns or srt.opening_job or srt.lock.locked()))
                ):
                    raise XBError("session_busy", "wait for all work on this session to finish")
                live = bool(srt and srt.host)
                if not live:
                    receipt["effect"] = "detached"
            elif action in ("edit", "promote") and state == "queued":
                if job.get("branch") == "handoff" and action == "edit":
                    raise XBError("wrong_target", "cancel and recreate a pending handoff to change its instructions")
                if action == "promote" and not sess["native_session_id"]:
                    raise XBError("session_busy", "let the first job create its native session before reordering")
                if action == "edit":
                    self.store.update_job(jid, prompt=prompt, prompt_sha256=sha256_text(prompt))
                else:
                    self.store.promote(job)
                receipt["effect"] = "edited" if action == "edit" else "promoted"
            else:
                if (
                    not art
                    or art.job_id != jid
                    or art.done.done()
                    or job["cancel_state"] not in ("none", "rejected_stale")
                ):
                    raise XBError("wrong_target", "this job is not available for that operation")
                if action == "respond":
                    key = a.get("question_key")
                    pending = art.pending.get(key) if isinstance(key, str) else None
                    if state != "waiting_permission" or pending is None:
                        raise XBError("wrong_target", "问题已失效或不属于当前任务，请重新查看 status。")
                    answer = pending.answer(prompt)
                    receipt["question_key"] = key
                elif action == "steer":
                    if state == "running" and a.get("expect_turn") and art.native_turn_id != a["expect_turn"]:
                        raise XBError("wrong_target", "active turn ID does not match --expect-turn")
                    if isinstance(art.host, DesktopHost):
                        raise XBError(
                            "session_busy",
                            "当前连接只能观察 Codex 线程，未发送插话。",
                            ids={
                                "job_id": jid,
                                "native_session_id": art.native_session_id,
                                "native_turn_id": art.native_turn_id,
                            },
                            next_step=native_turn_hint(art.native_session_id, art.native_turn_id)
                            if art.native_turn_id
                            else "先用 status 核对排队状态。需要修改待发正文时使用 --edit。",
                        )
                    if state != "running" or art.pending:
                        raise XBError(
                            "session_busy", "steer only an active, directly managed job without pending questions"
                        )
                    if art.host.protocol == "codex" and not art.native_turn_id:
                        raise XBError("session_busy", "wait for the native turn ID")
                    if art.host.protocol == "codex":
                        receipt["client_message_id"] = str(uuid.uuid4())
                elif state != "native_queued" or not isinstance(art.host, DesktopHost):
                    raise XBError("session_busy", "only an input still in a queue can be edited or promoted")
                live = True
            receipt["ok"] = not live
            self.store.insert_command(client_id, rid, action, fingerprint, jid, receipt)
            self.store.append_event(jid, "control.intent" if live else "control.applied", dict(receipt))
        if not live:
            return receipt

        def guard(_):
            self._require_writable()
            current = self.store.get_job(jid)
            if self.store.get_session(sid)["controller_epoch"] != epoch:
                raise XBError("stale_controller", "control moved before this operation was sent")
            if (
                srt.active is not art
                or art.done.done()
                or current["state"] != state
                or current["cancel_state"] not in ("none", "rejected_stale")
                or (action == "respond" and art.pending.get(key) is not pending)
            ):
                raise XBError("wrong_target", "job changed before this operation was sent")

        try:
            if action == "release":
                await self._release_session(srt, reason="explicit_release")
                receipt["effect"] = "detached"
            else:
                async with srt.lock:
                    guard(None)
                    if action == "respond":
                        await art.host.conn.respond(
                            pending.rpc_id, result=answer, before_write=guard,
                            on_written=lambda: self.resolve_pending(art, pending, "answered", by=client_id),
                        )
                        receipt["effect"] = "answered"
                    elif action == "steer":
                        await self._steer(art, prompt, guard, receipt)
                    else:
                        await self._modify_queue(art, job, prompt, guard, receipt)
        except (TimeoutError, ConnectionLost, RpcError, XBError) as exc:
            if isinstance(exc, XBError) or (isinstance(exc, RpcError) and exc.code in (-32600, -32601, -32602)):
                err = exc if isinstance(exc, XBError) else XBError("wrong_target", str(exc))
                receipt.update(effect="rejected", error=err.to_dict())
            else:
                receipt.update(effect="unknown", error={"code": "delivery_unknown", "message": str(exc)})
        receipt["ok"] = receipt["effect"] not in ("unknown", "rejected")
        with self._tx():
            if receipt["effect"] == "edited":
                self.store.update_job(jid, prompt=prompt, prompt_sha256=sha256_text(prompt))
            self.store.update_receipt(client_id, rid, receipt)
            self.store.append_event(jid, "control." + receipt["effect"], receipt)
        if receipt["effect"] == "rejected":
            raise XBError.from_dict(receipt["error"])
        return receipt

    async def _steer(self, art, prompt, guard, receipt):
        if art.host.protocol == "acp":
            # ACP 的 prompt 是长请求，立即返回已写入状态，最终响应留在原任务事件中。
            await art.host.send_prompt(art, prompt, guard)
            self.emit(art.job_id, "steer.written", {"request_id": receipt["request_id"]}, attempt_id=art.attempt_id)
            receipt["effect"] = "written"
            return
        _, fut = await art.host.conn.send_request(
            "turn/steer",
            {
                "threadId": art.native_session_id,
                "expectedTurnId": art.native_turn_id,
                "clientUserMessageId": receipt["client_message_id"],
                "input": text_input(prompt),
            },
            before_write=guard,
        )
        self.emit(art.job_id, "steer.written", {"request_id": receipt["request_id"]}, attempt_id=art.attempt_id)
        res = await asyncio.wait_for(fut, float(self.cfg["timeouts"]["control_s"]))
        if isinstance(res, dict) and res.get("turnId") == art.native_turn_id:
            receipt.update(effect="steered", native_turn_id=art.native_turn_id)

    async def _modify_queue(self, art, job, prompt, guard, receipt):
        host = art.host
        queue = await host.queue(art.native_session_id)
        item = host.own_entry(art, queue)
        if not item:
            raise XBError("wrong_target", "input left the native queue")
        if item.get("input") != text_input(job["prompt"]):
            raise XBError("binding_mismatch", "the native client modified this input")
        if receipt["action"] == "edit":
            result = await host.mutate(
                art, "update", {"queuedSubmissionId": item["id"], "input": text_input(prompt)}, guard
            )
            updated = result.get("queuedSubmission") if isinstance(result, dict) else None
            if (
                isinstance(updated, dict)
                and updated.get("id") == item["id"]
                and updated.get("clientUserMessageId") == art.client_message_id
                and updated.get("input") == text_input(prompt)
            ):
                receipt["effect"] = "edited"
        else:
            ids = [item["id"]] + [q["id"] for q in queue if q["id"] != item["id"]]
            if queue[0]["id"] != item["id"]:
                # 原生协议要求完整排列。发现并发变化就让调用方重新决定，不能覆盖桌面新顺序。
                if queue != await host.queue(art.native_session_id):
                    raise XBError("session_busy", "native queue changed; refresh before reordering")
                await host.mutate(art, "reorder", {"queuedSubmissionIds": ids}, guard)
                try:
                    after = await host.queue(art.native_session_id)
                except XBError:
                    # 调序已经写出，读回失败时不能把该操作记为被拒绝。
                    return
                if [q["id"] for q in after] != ids:
                    return
            receipt["effect"] = "promoted"
