#!/usr/bin/env python3
"""XBridge 测试用的离线引擎模拟器。

经 stdio 以按行分隔的 JSON-RPC 实现 ACP v1（`--protocol acp`，对应 `agy acp`）或
Codex App Server 稳定 API（`--protocol codex`，对应 `codex app-server`）。prompt 可以
是普通文本（原样回显），也可以是 JSON 脚本：

    {"sim": [{"say": "hello "}, {"tool": {"id": "t1", "wait_file": "/tmp/gate"}}, {"say_var": "V={tool_value}"}]}

每条业务输入（session/prompt、turn/start、turn/steer）和每条控制消息（取消、中断、
对反向请求的应答）都会在处理前追加到 <state-dir>/inputs.jsonl，测试据此统计引擎
实际收到的内容，不依赖 XBridge 自己的记录。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

SANDBOX = {"read-only": "readOnly", "workspace-write": "workspaceWrite", "danger-full-access": "dangerFullAccess"}


class SimError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Turn:
    def __init__(self, session: str, turn_id: str | None, steps: list[dict[str, Any]], prompt: str) -> None:
        self.session = session
        self.turn_id = turn_id
        self.steps = steps
        self.prompt = prompt
        self.cancel = asyncio.Event()
        self.flags: dict[str, Any] = {}
        for step in steps:
            for flag in ("ignore_cancel", "complete_on_cancel", "drop_ack", "empty_items", "hidden"):
                if step.get(flag):
                    self.flags[flag] = True
        self.responded = False
        self.vars: dict[str, Any] = {}
        self.agent_text: list[str] = []
        self.items: list[dict[str, Any]] = []
        self.msg_id: str | None = None
        self.msg_text = ""
        self.phase: str | None = None
        self.counter = 0

    @property
    def cancelled(self) -> bool:
        return self.cancel.is_set() and not self.flags.get("ignore_cancel")

    def next_id(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}_{self.counter}"


def parse_steps(prompt: str) -> list[dict[str, Any]]:
    try:
        obj = json.loads(prompt)
    except ValueError:
        obj = None
    if isinstance(obj, dict) and isinstance(obj.get("sim"), list):
        return obj["sim"]
    return [{"say": f"echo: {prompt}"}]


class Sim:
    def __init__(self, args: argparse.Namespace) -> None:
        self.protocol = args.protocol
        self.state_dir = args.state_dir
        os.makedirs(os.path.join(self.state_dir, "sessions"), exist_ok=True)
        self.log_path = os.path.join(self.state_dir, "inputs.jsonl")
        self.jsonrpc = self.protocol == "acp"
        self.no_resume = args.no_resume
        self.resume_fails = args.resume_fails
        self.resume_held = os.path.exists(os.path.join(args.state_dir, "resume_held"))
        self.linger = args.linger_after_eof
        self.sandbox_override = args.sandbox_override
        self.next_req = 0
        self.pending: dict[Any, asyncio.Future] = {}
        self.active: dict[str, Turn] = {}
        self.reused: dict[str, Turn] = {}
        self.split = False
        self.last_msg: dict[str, Any] | None = None
        self.turn_seq = 0
        self.log("lifecycle", "start", None, argv=sys.argv[1:])

    # -- 输入输出 -----------------------------------------------------------
    def log(self, kind: str, method: str, session: str | None, text: str | None = None, **extra: Any) -> None:
        rec = {"ts": time.time(), "pid": os.getpid(), "protocol": self.protocol, "kind": kind, "method": method, "session": session}
        if text is not None:
            rec["sha256"] = hashlib.sha256(text.encode()).hexdigest()
            rec["text"] = text[:200]
        rec.update(extra)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def write(self, msg: dict[str, Any]) -> None:
        if self.jsonrpc:
            msg = {"jsonrpc": "2.0", **msg}
        self.last_msg = msg
        data = (json.dumps(msg) + "\n").encode()
        out = sys.stdout.buffer
        if self.split:
            for i in range(0, len(data), 7):
                out.write(data[i : i + 7])
                out.flush()
                time.sleep(0.0002)
        else:
            out.write(data)
            out.flush()

    def respond(self, rid: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        if error is not None:
            self.write({"id": rid, "error": error})
        else:
            self.write({"id": rid, "result": result if result is not None else {}})

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.write({"method": method, "params": params})

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        rid = self.next_req
        self.next_req += 1
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        self.write({"id": rid, "method": method, "params": params})
        return await fut

    # -- 持久化 ------------------------------------------------------------
    def _path(self, sid: str) -> str:
        return os.path.join(self.state_dir, "sessions", f"{sid}.json")

    def load(self, sid: str) -> dict[str, Any] | None:
        try:
            with open(self._path(sid), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def save(self, sid: str, data: dict[str, Any]) -> None:
        tmp = self._path(sid) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, self._path(sid))

    # -- 主循环 --------------------------------------------------------------
    async def main(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=2**26)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        while True:
            line = await reader.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "method" in msg:
                params = msg.get("params") or {}
                if msg.get("id") is not None:
                    loop.create_task(self.handle_request(msg["id"], msg["method"], params))
                else:
                    self.handle_notification(msg["method"], params)
            elif "id" in msg:
                fut = self.pending.pop(msg["id"], None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        self.log("lifecycle", "eof", None)
        if self.linger:
            await asyncio.sleep(self.linger)
        os._exit(0)

    async def handle_request(self, rid: Any, method: str, params: dict[str, Any]) -> None:
        try:
            handler = self.acp_request if self.protocol == "acp" else self.codex_request
            await handler(rid, method, params)
        except SimError as exc:
            self.respond(rid, error={"code": exc.code, "message": exc.message})

    def handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "session/cancel":
            sid = params.get("sessionId")
            self.log("control", method, sid)
            turn = self.active.get(sid)
            if turn is not None:
                turn.cancel.set()

    # -- 脚本步骤 -------------------------------------------------------------
    async def wait_file(self, turn: Turn, path: str, timeout: float) -> str | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    return f.read().strip()
            if turn.cancelled:
                return None
            await asyncio.sleep(0.02)
        return None

    async def sleep(self, turn: Turn, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._until_cancel(turn), seconds)
        except asyncio.TimeoutError:
            pass

    async def _until_cancel(self, turn: Turn) -> None:
        while not turn.cancelled:
            await asyncio.sleep(0.02)

    async def run_steps(self, turn: Turn, emit: "Emitter", rid: Any) -> None:
        for step in turn.steps:
            if turn.cancelled:
                break
            if "say" in step:
                if isinstance(emit, CodexEmitter) and step.get("phase") != turn.phase:
                    emit._flush_message()
                    turn.phase = step.get("phase")
                emit.say(str(step["say"]))
            elif "say_var" in step:
                emit.say(str(step["say_var"]).format(**turn.vars))
            elif "think" in step:
                emit.think(str(step["think"]))
            elif "native_item" in step and isinstance(emit, CodexEmitter):
                emit._flush_message()
                item = {"id": turn.next_id("item"), **step["native_item"]}
                turn.items.append(item)
                if not turn.flags.get("hidden") and not step.get("terminal_only"):
                    self.notify("item/completed", {**emit._base(), "item": item})
            elif "burst" in step:
                spec = step["burst"]
                for i in range(int(spec.get("count", 100))):
                    emit.say(("x" * int(spec.get("size", 100)))[:-1] + "\n")
            elif "tool" in step:
                spec = step["tool"]
                tid = spec.get("id") or turn.next_id("tool")
                emit.tool_start(tid, spec.get("title", "fixture tool"))
                value = spec.get("value")
                if spec.get("wait_file"):
                    value = await self.wait_file(turn, spec["wait_file"], float(spec.get("timeout", 60)))
                if value is None and turn.cancelled:
                    emit.tool_end(tid, None, "failed")
                    break
                turn.vars["tool_value"] = value
                emit.tool_end(tid, value, "completed")
            elif "tool_open" in step:
                spec = step["tool_open"]
                emit.tool_start(spec["id"], spec.get("title", "open tool"))
            elif "tool_finish" in step:
                spec = step["tool_finish"]
                emit.tool_end(spec["id"], spec.get("value"), "completed")
            elif "sleep" in step:
                await self.sleep(turn, float(step["sleep"]))
            elif "wait_gate" in step:
                await self.wait_file(turn, step["wait_gate"], 10)
            elif "wait_cancel" in step:
                await self._until_cancel(turn)
            elif "permission" in step:
                await emit.permission(step["permission"] or {})
            elif "question" in step:
                await emit.question(step["question"] or {})
            elif "exit" in step:
                sys.stdout.flush()
                os._exit(int(step["exit"]))
            elif "stderr" in step:
                chunk = b"E" * 8191 + b"\n"
                remaining = int(step["stderr"])
                while remaining > 0:
                    sys.stderr.buffer.write(chunk[: min(remaining, len(chunk))])
                    remaining -= len(chunk)
                sys.stderr.buffer.flush()
            elif "split" in step:
                self.split = bool(step["split"])
            elif "duplicate" in step and self.last_msg is not None:
                self.write(dict(self.last_msg))
            elif "usage" in step:
                emit.usage()
            elif "stop_early" in step:
                emit.respond_early(str(step["stop_early"]), rid)
            elif "reuse_turn" in step:
                emit.fake_complete()

    # -- ACP ----------------------------------------------------------------
    async def acp_request(self, rid: Any, method: str, p: dict[str, Any]) -> None:
        if method == "initialize":
            self.form_enabled = p.get("clientCapabilities", {}).get("elicitation") == {"form": {}}
            caps = {"close": {}} if self.no_resume else {"resume": {}, "close": {}, "fork": {}}
            self.respond(
                rid,
                {
                    "protocolVersion": 1,
                    "agentCapabilities": {
                        "loadSession": True,
                        "promptCapabilities": {"image": False, "audio": False, "embeddedContext": False},
                        "mcpCapabilities": {"http": False, "sse": False},
                        "sessionCapabilities": caps,
                    },
                    "authMethods": [],
                    "agentInfo": {"name": "xbridge-sim", "version": "0.0.0"},
                },
            )
            return
        if method in ("session/new", "session/fork"):
            cwd = p.get("cwd")
            if not isinstance(cwd, str) or not os.path.isabs(cwd):
                raise SimError(-32602, "cwd must be an absolute path")
            sid = "sess_" + uuid.uuid4().hex[:12]
            parent = self.load(p["sessionId"]) if method == "session/fork" else None
            self.save(sid, {"cwd": cwd, "history": parent["history"] if parent else []})
            self.log("lifecycle", method, sid)
            self.respond(
                rid,
                {
                    "sessionId": sid,
                    "models": {"currentModelId": "default", "availableModels": [{"modelId": "sim-agy"}]},
                    "modes": {
                        "currentModeId": "default",
                        "availableModes": [{"id": "default", "name": "Default"}, {"id": "plan", "name": "Plan"}],
                    },
                },
            )
            self.notify("session/update", {"sessionId": sid, "update": {"sessionUpdate": "available_commands_update", "availableCommands": []}})
            return
        if method == "session/set_model":
            self.log("lifecycle", method, p.get("sessionId"), model=p["modelId"])
            self.respond(rid, {})
            return
        if method == "session/set_mode":
            self.log("lifecycle", method, p.get("sessionId"), mode=p.get("modeId"))
            self.respond(rid, {})
            return
        if method in ("session/load", "session/resume"):
            sid = p.get("sessionId")
            if method == "session/resume" and self.no_resume:
                raise SimError(-32601, "method not found")
            if method == "session/resume" and self.resume_fails:
                self.log("lifecycle", "session/resume:failed", p.get("sessionId"))
                raise SimError(-32603, f"Failed to read session {p.get('sessionId')}; retry, or load it with session/load")
            data = self.load(sid) if isinstance(sid, str) else None
            if data is None:
                raise SimError(-32002, "session not found")
            self.log("lifecycle", method, sid)
            if method == "session/load":
                for h in data["history"]:
                    kind = "user_message_chunk" if h["role"] == "user" else "agent_message_chunk"
                    self.notify("session/update", {"sessionId": sid, "update": {"sessionUpdate": kind, "content": {"type": "text", "text": h["text"]}}})
            self.respond(rid, {})
            return
        if method == "session/close":
            sid = p.get("sessionId")
            self.log("lifecycle", method, sid)
            turn = self.active.get(sid)
            if turn is not None:
                turn.cancel.set()
            self.respond(rid, {})
            return
        if method == "session/prompt":
            sid = p.get("sessionId")
            data = self.load(sid) if isinstance(sid, str) else None
            if data is None:
                raise SimError(-32002, "session not found")
            text = "".join(b.get("text", "") for b in p.get("prompt") or [] if isinstance(b, dict) and b.get("type") == "text")
            self.log("business", method, sid, text, concurrent=sid in self.active)
            turn = Turn(sid, None, parse_steps(text), text)
            self.active[sid] = turn
            emit = AcpEmitter(self, turn)
            await self.run_steps(turn, emit, rid)
            if self.active.get(sid) is turn:
                del self.active[sid]
            data = self.load(sid) or data
            data["history"].append({"role": "user", "text": text})
            data["history"].append({"role": "agent", "text": "".join(turn.agent_text)})
            self.save(sid, data)
            if not turn.responded:
                stop = "cancelled" if (turn.cancelled and not turn.flags.get("complete_on_cancel")) else "end_turn"
                turn.responded = True
                result = {"stopReason": stop}
                if any(step.get("usage") for step in turn.steps):
                    result["usage"] = {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10}
                self.respond(rid, result)
            return
        raise SimError(-32601, f"method not found: {method}")

    # -- Codex -------------------------------------------------------------
    def thread_obj(self, tid: str, data: dict[str, Any], turns: bool = False) -> dict[str, Any]:
        return {
            "id": tid,
            "cwd": data["cwd"],
            "cliVersion": "0.0.0-sim",
            "createdAt": 0,
            "updatedAt": 0,
            "ephemeral": False,
            "canAcceptDirectInput": data.get("canAcceptDirectInput"),
            "modelProvider": "sim",
            "preview": "",
            "projectId": None,
            "sessionId": tid,
            "source": "appServer",
            "status": {"type": "idle"},
            "turns": data.get("turns", []) if turns else [],
        }

    def thread_response(self, tid: str, data: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
        sandbox = self.sandbox_override or SANDBOX.get(p.get("sandbox") or "", "workspaceWrite")
        override = os.path.join(self.state_dir, "effort_override")
        effort = (p.get("config") or {}).get("model_reasoning_effort")
        if os.path.exists(override):
            with open(override) as f:
                effort = f.read() or None
        return {
            "thread": self.thread_obj(tid, data),
            "model": p.get("model", "sim-model"),
            "reasoningEffort": effort,
            "modelProvider": "sim",
            "cwd": data["cwd"],
            "approvalPolicy": p.get("approvalPolicy") or "on-request",
            "approvalsReviewer": "user",
            "sandbox": {"type": sandbox},
        }

    async def codex_request(self, rid: Any, method: str, p: dict[str, Any]) -> None:
        if method == "initialize":
            self.experimental = (p.get("capabilities") or {}).get("experimentalApi")
            self.respond(rid, {"userAgent": "xbridge-sim/0.0.0", "codexHome": self.state_dir, "platformFamily": "unix", "platformOs": "macos"})
            return
        if method == "thread/fork":
            parent = self.load(p["threadId"])
            tid = "thr_" + uuid.uuid4().hex[:12]
            last = next(i for i,t in enumerate(parent["turns"]) if t["id"] == p["lastTurnId"])
            data = {"cwd": parent["cwd"], "turns": parent["turns"][:last+1]}
            self.save(tid, data)
            self.log("lifecycle", method, tid, source=p["threadId"], last=p["lastTurnId"])
            self.respond(rid, self.thread_response(tid, data, p))
            return
        if method == "model/list":
            if p.get("cursor"):
                self.respond(rid, {"data": [{"model":"sim-codex"}], "nextCursor": None})
            else:
                self.respond(rid, {"data": [{"model":"sim-model"}], "nextCursor": "2"})
            return
        if method.startswith("thread/queue/") or method == "thread/turns/list":
            tid = p["threadId"]
            data = self.load(tid)
            if method.startswith("thread/queue/") and not self.experimental:
                raise SimError(-32600, "experimentalApi required")
            if not data:
                raise SimError(-32600, "thread not found")
            if method in data.get("missing_methods", []):
                raise SimError(-32601, f"method not found: {method}")
            q = data.setdefault("queue", [])
            if method.endswith("/list"):
                rows = q if method == "thread/queue/list" else list(reversed(data["turns"]))
                i = int(p.get("cursor", 0))
                size = min(2, p.get("limit", 2))
                self.respond(rid, {"data": rows[i:i+size], "nextCursor": str(i+size) if len(rows) > i+size else None})
                return
            target = next((e for e in q if e["id"] == p.get("queuedSubmissionId")), None)
            if method.endswith("/add"):
                target = {"id": "q_" + uuid.uuid4().hex, "clientUserMessageId": p["clientUserMessageId"], "input": p["input"]}
                q.append(target)
                result = {"queuedSubmission": target}
                self.log("business", method, tid, p["input"][0]["text"], client_id=p["clientUserMessageId"])
            elif method.endswith("/delete"):
                if target:
                    q.remove(target)
                result = {"deleted": bool(target)}
            elif method.endswith("/update") and target:
                target["input"] = p["input"]
                result = {"queuedSubmission": target}
            elif method.endswith("/reorder") and sorted(p["queuedSubmissionIds"]) == sorted(e["id"] for e in q):
                q.sort(key=lambda e: p["queuedSubmissionIds"].index(e["id"]))
                result = {}
            else:
                raise SimError(-32600, "queue changed")
            self.save(tid, data)
            if method.endswith("/add") and data.get("lose_receipt"):
                return
            self.respond(rid, result)
            self.notify("thread/queue/changed", {"threadId": tid})
            return
        if method == "turn/steer":
            tid = p["threadId"]
            turn = self.active.get(tid)
            if not turn or p["expectedTurnId"] != turn.turn_id:
                raise SimError(-32600, "turn changed")
            self.log("business", method, tid, p["input"][0]["text"], turn_id=turn.turn_id)
            item = {"type": "userMessage", "id": turn.next_id("user"), "clientId": p["clientUserMessageId"], "content": p["input"]}
            turn.items.append(item)
            self.notify("item/completed", {"threadId": tid, "turnId": turn.turn_id, "item": item})
            self.respond(rid, {"turnId": turn.turn_id})
            return
        if method == "thread/start":
            cwd = p.get("cwd") or os.getcwd()
            tid = "thr_" + uuid.uuid4().hex[:12]
            data = {"cwd": cwd, "turns": []}
            self.save(tid, data)
            self.log("lifecycle", method, tid, config=p.get("config"))
            self.respond(rid, self.thread_response(tid, data, p))
            self.notify("thread/started", {"thread": self.thread_obj(tid, data)})
            return
        if method == "thread/resume":
            tid = p.get("threadId")
            data = self.load(tid) if isinstance(tid, str) else None
            if data is None:
                raise SimError(-32600, f"thread not found: {tid}")
            if self.resume_held:
                self.log("lifecycle", "thread/resume:held", tid)
                raise SimError(-32600, f"thread {tid} already has an active writer")
            self.log("lifecycle", method, tid, config=p.get("config"))
            self.respond(rid, self.thread_response(tid, data, p))
            return
        if method == "thread/read":
            tid = p.get("threadId")
            data = self.load(tid) if isinstance(tid, str) else None
            if data is None:
                raise SimError(-32600, "thread not found")
            # 只影响下一次带轮次的回读，不改已保存的原生记录。
            thread = self.thread_obj(tid, data, turns=bool(p.get("includeTurns")))
            marker = Path(self.state_dir, "next_thread_read")
            if p.get("includeTurns") and marker.exists():
                mode = marker.read_text()
                marker.unlink()
                self.log("control", method, tid, variant=mode)
                if mode == "rpc":
                    raise SimError(-32603, "history unavailable")
                if mode == "lag":
                    thread["turns"] = []
                elif mode == "empty":
                    thread["turns"][-1]["items"] = []
                elif mode == "before_answer":
                    thread["turns"][-1]["items"].pop()
                elif mode == "tool_only":
                    thread["turns"][-1]["items"] = thread["turns"][-1]["items"][1:-1]
                elif mode == "answer":
                    thread["turns"][-1]["items"][-1]["text"] = "history only"
            else:
                self.log("control", method, tid)
            self.respond(rid, {"thread": thread})
            return
        if method == "thread/unsubscribe":
            self.log("lifecycle", method, p.get("threadId"))
            self.respond(rid, {"status": "unsubscribed"})
            return
        if method == "turn/interrupt":
            tid, turn_id = p.get("threadId"), p.get("turnId")
            self.log("control", method, tid, turn_id=turn_id)
            turn = self.active.get(tid)
            if turn is not None and turn.turn_id == turn_id:
                turn.cancel.set()
            self.respond(rid, {})
            return
        if method == "turn/start":
            tid = p.get("threadId")
            data = self.load(tid) if isinstance(tid, str) else None
            if data is None:
                raise SimError(-32600, "thread not found")
            text = "".join(i.get("text", "") for i in p.get("input") or [] if isinstance(i, dict) and i.get("type") == "text")
            # 交接正文由服务封装，单独指定下一次请求的回执，不改动业务输入。
            marker = Path(self.state_dir, "next_turn_start")
            fault = None
            if marker.exists():
                fault = marker.read_text()
                marker.unlink()
                if fault not in ("history_only", "at_limit"):
                    self.log("business", method, tid, text, accepted=False)
                    if fault == "reject":
                        raise SimError(-32602, "input rejected")
                    if fault in ("overflow", "overflow_late"):
                        for _ in range(257):
                            self.notify("turn/plan/updated", {"threadId": tid, "turnId": "foreign", "plan": []})
                        if fault == "overflow_late":
                            self.respond(rid, {"turn": {"id": "late"}})
                        return
                    if fault == "no_turn_id":
                        self.notify("turn/started", {"threadId": tid, "turn": {}})
                    self.respond(rid, {})
                    return
            reused = self.reused.pop(tid, None)
            if reused is not None:
                # 并入仍在活动的轮次：同一 ID，不新建轮次。
                self.log("business", method, tid, text, turn_id=reused.turn_id, steered=True)
                self.respond(rid, {"turn": {"id": reused.turn_id, "status": "inProgress", "items": [], "error": None}})
                steps = parse_steps(text)
                turn = Turn(tid, reused.turn_id, steps, text)
                self.active[tid] = turn
                await self.run_steps(turn, CodexEmitter(self, turn), rid)
                CodexEmitter(self, turn).complete(data)
                return
            self.turn_seq += 1
            turn_id = f"turn_{os.getpid()}_{self.turn_seq}"
            steps = parse_steps(text)
            turn = Turn(tid, turn_id, steps, text)
            self.log("business", method, tid, text, turn_id=turn_id, concurrent=tid in self.active)
            self.active[tid] = turn
            if steps and steps[0].get("ack_gate"):
                await self.wait_file(turn, steps[0]["ack_gate"], 10)
            early_question = None
            if steps and steps[0].get("ask_before_ack"):
                request_id = self.next_req
                early_question = asyncio.create_task(CodexEmitter(self, turn).question({}))
                await asyncio.sleep(0)
                if steps[0].get("resolve_before_ack"):
                    # 原生端已自行处理问题，通知里只有线程 ID 和请求 ID。
                    self.pending.pop(request_id).cancel()
                    self.notify("serverRequest/resolved", {"threadId": tid, "requestId": request_id})
                    early_question = None
            if fault == "history_only":
                self.respond(rid, {})
                turn.flags["drop_ack"] = True
            if fault == "at_limit":
                for _ in range(256):
                    self.notify("turn/plan/updated", {"threadId": tid, "turnId": turn_id, "plan": []})
            if not turn.flags.get("drop_ack"):
                self.respond(rid, {"turn": {"id": turn_id, "status": "inProgress", "items": [], "error": None}})
            turn.items.append({"type": "userMessage", "id": turn.next_id("user"), "clientId": p.get("clientUserMessageId"), "content": [{"type": "text", "text": text}]})
            if not turn.flags.get("drop_ack"):
                self.notify("turn/started", {"threadId": tid, "turn": {"id": turn_id, "status": "inProgress", "items": [], "error": None}})
            emit = CodexEmitter(self, turn)
            if early_question:
                await early_question
            await self.run_steps(turn, emit, rid)
            if turn.flags.get("fake_completed"):
                return
            emit.complete(data)
            return
        raise SimError(-32601, f"method not found: {method}")


class Emitter:
    def __init__(self, sim: Sim, turn: Turn) -> None:
        self.sim = sim
        self.turn = turn


class AcpEmitter(Emitter):
    def update(self, update: dict[str, Any]) -> None:
        self.sim.notify("session/update", {"sessionId": self.turn.session, "update": update})

    def say(self, text: str) -> None:
        self.turn.agent_text.append(text)
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})

    def think(self, text: str) -> None:
        self.update({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": text}})

    def usage(self) -> None:
        self.update({"sessionUpdate": "usage_update", "used": 10, "size": 1000})

    def tool_start(self, tid: str, title: str) -> None:
        self.update({"sessionUpdate": "tool_call", "toolCallId": tid, "title": title, "kind": "read", "status": "pending"})
        self.update({"sessionUpdate": "tool_call_update", "toolCallId": tid, "status": "in_progress"})

    def tool_end(self, tid: str, value: str | None, status: str) -> None:
        upd: dict[str, Any] = {"sessionUpdate": "tool_call_update", "toolCallId": tid, "status": status}
        if value is not None:
            upd["content"] = [{"type": "content", "content": {"type": "text", "text": value}}]
        self.update(upd)

    async def _ask(self, options: list[dict[str, Any]], title: str, prefix: str = "perm") -> None:
        tid = self.turn.next_id(prefix)
        resp = await self.sim.request(
            "session/request_permission",
            {
                "sessionId": self.turn.session,
                "toolCall": {"toolCallId": tid, "title": title, "kind": "edit", "status": "pending"},
                "options": options,
            },
        )
        outcome = (resp.get("result") or {}).get("outcome") if "result" in resp else {"error": resp.get("error")}
        self.sim.log("control", "session/request_permission:answer", self.turn.session, outcome=outcome)
        self.turn.vars["permission_outcome"] = outcome
        if outcome == {"outcome": "cancelled"} or "error" in (outcome or {}):
            self.turn.cancel.set()

    async def permission(self, spec: dict[str, Any]) -> None:
        kinds = spec.get("kinds") or ["allow_once", "allow_always", "reject_once"]
        options = [{"optionId": f"opt-{k}", "name": k.replace("_", " "), "kind": k} for k in kinds]
        await self._ask(options, spec.get("title", "write a file"))

    async def question(self, spec: dict[str, Any]) -> None:
        if "form" in spec:
            if not self.sim.form_enabled:
                raise SimError(-32602, "client did not advertise form elicitation")
            tid = self.turn.next_id("call")
            self.update({
                "sessionUpdate": "tool_call", "toolCallId": tid, "name": spec.get("tool", "ask_question"),
                "kind": "other", "status": "pending", "title": "Run ask_question",
            })
            resp = await self.sim.request("elicitation/create", {
                "sessionId": self.turn.session, "toolCallId": tid, "mode": "form",
                "message": "The agent has a question.", "requestedSchema": spec["form"],
            })
            answer = resp.get("result") or {}
            self.sim.log("control", "elicitation/create:answer", self.turn.session, answer=answer)
            self.turn.vars["permission_outcome"] = answer
            self.tool_end(tid, None, "completed")
            if answer.get("action") == "cancel":
                self.turn.cancel.set()
            return
        # AGY 在客户端未声明 elicitation 时，用 session/request_permission 发固定选项问题：
        # toolCallId 以 interaction_ 开头，选项是答案，其中可能带 reject 类选项。
        options = [
            {"optionId": "a", "name": "Option A", "kind": "allow_once"},
            {"optionId": "b", "name": "Option B", "kind": "reject_once"},
        ]
        await self._ask(options, spec.get("text", "Which option?"), prefix="interaction")

    def respond_early(self, stop: str, rid: Any) -> None:
        if not self.turn.responded:
            self.turn.responded = True
            self.sim.respond(rid, {"stopReason": stop})

    def fake_complete(self) -> None:
        pass


class CodexEmitter(Emitter):
    def _base(self) -> dict[str, Any]:
        return {"threadId": self.turn.session, "turnId": self.turn.turn_id}

    def _flush_message(self) -> None:
        t = self.turn
        if t.msg_id is None:
            return
        item = {"type": "agentMessage", "id": t.msg_id, "text": t.msg_text}
        if t.phase is not None:
            item["phase"] = t.phase
        t.items.append(item)
        if not t.flags.get("hidden"):
            self.sim.notify("item/completed", {**self._base(), "item": item, "completedAtMs": int(time.time() * 1000)})
        t.msg_id = None
        t.msg_text = ""

    def say(self, text: str) -> None:
        t = self.turn
        t.agent_text.append(text)
        if t.msg_id is None:
            t.msg_id = t.next_id("msg")
            if not t.flags.get("hidden"):
                self.sim.notify(
                    "item/started",
                    {**self._base(), "item": {"type": "agentMessage", "id": t.msg_id, "text": ""}, "startedAtMs": int(time.time() * 1000)},
                )
        t.msg_text += text
        if not t.flags.get("hidden"):
            self.sim.notify("item/agentMessage/delta", {**self._base(), "itemId": t.msg_id, "delta": text})

    def think(self, text: str) -> None:
        self._flush_message()
        rid = self.turn.next_id("rs")
        item = {"type": "reasoning", "id": rid, "summary": [], "content": [text]}
        self.sim.notify("item/started", {**self._base(), "item": {"type": "reasoning", "id": rid}, "startedAtMs": 0})
        self.sim.notify("item/completed", {**self._base(), "item": item, "completedAtMs": 0})

    def usage(self) -> None:
        self.sim.notify("thread/tokenUsage/updated", {"threadId": self.turn.session, "turnId": self.turn.turn_id, "tokenUsage": {}})

    def tool_start(self, tid: str, title: str) -> None:
        self._flush_message()
        item = {"type": "mcpToolCall", "id": tid, "server": "fixture", "tool": title, "status": "inProgress", "arguments": {}}
        self.sim.notify("item/started", {**self._base(), "item": item, "startedAtMs": int(time.time() * 1000)})

    def tool_end(self, tid: str, value: str | None, status: str) -> None:
        item = {
            "type": "mcpToolCall",
            "id": tid,
            "server": "fixture",
            "tool": "fixture",
            "status": status,
            "arguments": {},
            "result": {"content": [{"type": "text", "text": value}]} if value is not None else None,
        }
        self.turn.items.append(item)
        self.sim.notify("item/completed", {**self._base(), "item": item, "completedAtMs": int(time.time() * 1000)})

    async def _server_request(self, method: str, params: dict[str, Any]) -> None:
        resp = await self.sim.request(method, {**self._base(), **params})
        answer = resp.get("result") if "result" in resp else {"error": resp.get("error")}
        self.sim.log("control", f"{method}:answer", self.turn.session, answer=answer)
        self.turn.vars["permission_outcome"] = answer
        if "error" in (answer or {}) or (answer or {}).get("decision") in ("cancel", "abort") or (answer or {}).get("action") == "cancel":
            self.turn.cancel.set()

    async def permission(self, spec: dict[str, Any]) -> None:
        self._flush_message()
        await self._server_request(
            "item/commandExecution/requestApproval",
            {"itemId": self.turn.next_id("cmd"), "startedAtMs": 0, "command": spec.get("title", "touch file"), "reason": "needs write"},
        )

    async def question(self, spec: dict[str, Any]) -> None:
        self._flush_message()
        await self._server_request(
            "item/tool/requestUserInput",
            {
                "itemId": self.turn.next_id("ask"),
                "isBlocking": True,
                "questions": spec.get("questions", [
                    {"id": "q1", "header": "Pick", "question": spec.get("text", "Which option?"), "options": []}
                ]),
            },
        )

    def respond_early(self, stop: str, rid: Any) -> None:
        pass

    def fake_complete(self) -> None:
        """报告本轮已完成但保持其活动，使下一次 turn/start 被并入该轮。"""
        self._flush_message()
        t = self.turn
        self.sim.notify(
            "turn/completed",
            {"threadId": t.session, "turn": {"id": t.turn_id, "status": "completed", "items": list(t.items), "error": None}},
        )
        t.flags["fake_completed"] = True
        self.sim.reused[t.session] = t
        if self.sim.active.get(t.session) is t:
            del self.sim.active[t.session]

    def complete(self, data: dict[str, Any]) -> None:
        t = self.turn
        self._flush_message()
        status = "interrupted" if (t.cancelled and not t.flags.get("complete_on_cancel")) else "completed"
        record = {"id": t.turn_id, "status": status, "completedAt": int(time.time()), "items": list(t.items), "error": None}
        fresh = self.sim.load(t.session) or data
        fresh.setdefault("turns", []).append(record)
        self.sim.save(t.session, fresh)
        if self.sim.active.get(t.session) is t:
            del self.sim.active[t.session]
        items = [] if (t.flags.get("empty_items") or t.flags.get("hidden")) else list(t.items)
        self.sim.notify("turn/completed", {"threadId": t.session, "turn": {"id": t.turn_id, "status": status, "items": items, "error": None}})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol", choices=["acp", "codex"], required=False)
    parser.add_argument("--sandbox", action="store_true", help="accepted like agy acp --sandbox; recorded in the start log")
    parser.add_argument("--dangerously-skip-permissions", action="store_true", help="record only, never execute a tool")
    parser.add_argument("--state-dir")
    parser.add_argument("--no-resume", action="store_true", help="ACP: advertise load but not resume")
    parser.add_argument("--resume-fails", action="store_true", help="ACP: advertise resume but fail it like AGY's -32603")
    parser.add_argument("--linger-after-eof", type=float, default=0.0)
    parser.add_argument("--sandbox-override")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args()
    if args.version:
        print("xbridge-sim 0.0.0")
        return
    if not args.protocol or not args.state_dir:
        parser.error("--protocol and --state-dir are required")
    sim = Sim(args)
    asyncio.run(sim.main())


if __name__ == "__main__":
    main()
