"""验收矩阵第 1 节 / B03 的离线严格版。

A 提交一次，在引擎等待夹具闸门时断开。闸门值只在服务记录到观察者为 0 之后才
生成；引擎随后在无人观察时用该值产生新输出。B 从 A 最后确认的游标接回，必须看到
完整序列，且没有第二次派送。
"""

from __future__ import annotations

import json
import uuid

from tests.harness import ENGINES, LineReader, XBTestCase, alive


def tool_started(engine: str, ev: dict) -> bool:
    if engine == "agy":
        return ev["kind"] == "tool.call" and ev["data"].get("id") == "gate"
    return ev["kind"] == "item.started" and ev["data"].get("type") == "mcpToolCall" and ev["data"].get("id") == "gate"


def tool_done_with(engine: str, ev: dict, value: str) -> bool:
    if engine == "agy":
        return ev["kind"] == "tool.update" and ev["data"].get("status") == "completed" and ev["data"].get("content") == value
    return ev["kind"] == "item.completed" and ev["data"].get("type") == "mcpToolCall" and ev["data"].get("content") == value


class B03OfflineStrict(XBTestCase):
    def _gate_script(self, gate) -> str:
        return self.x.script(
            {"say": "phase1 "},
            {"tool": {"id": "gate", "title": "read fixture gate", "wait_file": str(gate), "timeout": 60}},
            {"say_var": "RESULT={tool_value}"},
        )

    def test_disconnect_continue_reconnect_after_finish(self) -> None:
        for engine in ENGINES:
            with self.subTest(engine=engine):
                self._run(engine, reconnect_while_running=False)

    def test_disconnect_continue_reconnect_while_running(self) -> None:
        for engine in ENGINES:
            with self.subTest(engine=engine):
                self._run(engine, reconnect_while_running=True)

    def _run(self, engine: str, *, reconnect_while_running: bool) -> None:
        x = self.x
        gate = x.gate(f"b03-{engine}-{uuid.uuid4().hex[:6]}")
        before_inputs = len(x.business(engine))

        # T1：A 只提交一次。
        receipt = x.submit(engine, self._gate_script(gate), client="A").data
        job = receipt["job_id"]
        self.assertEqual(receipt["state"], "queued")
        self.assertEqual(receipt["delivery"], "not_sent")

        # T2：A 观察到引擎已进入本轮、正在等待闸门。
        watch_a = x.popen_cli("watch", job, "--after", "0", "--jsonl", client="A")
        reader = LineReader(watch_a)
        seen = reader.until(lambda it: it.get("type") == "event" and tool_started(engine, it["event"]))
        a_last = seen[-1]["event"]["seq"]
        status = x.status(job)
        self.assertEqual(status["state"], "running")
        self.assertEqual(status["observers"], 1)
        self.assertEqual(len(x.business(engine)) - before_inputs, 1)
        if engine == "codex":
            self.assertIsNotNone(status["native_turn_id"])
        conn_before = x.rows("SELECT connection_id, pid FROM connections WHERE engine=?", (engine,))

        # T3：A 退出；服务必须记录观察者为 0 的断开边界。
        x.finish(watch_a)
        detached = x.wait_event(job, "observer.detached", lambda ev: ev["data"]["observers"] == 0)
        status = x.status(job)
        self.assertEqual(status["observers"], 0)
        self.assertEqual(status["connection"], "live")
        self.assertEqual(status["state"], "running")
        sim_pid = conn_before[-1]["pid"]
        self.assertTrue(alive(sim_pid))

        # T4：一次性测试值只在断开边界之后生成。
        value = f"V-{uuid.uuid4().hex}"

        if reconnect_while_running:
            # B 在闸门打开前接入；新工作以实时事件到达。
            watch_b = x.popen_cli("watch", job, "--after", str(a_last), "--jsonl", client="B")
            reader_b = LineReader(watch_b)
            lines = reader_b.until(lambda it: it.get("type") == "event" and it["event"]["kind"] == "observer.attached")
            x.release(gate, value)
            lines += reader_b.until(lambda it: it.get("type") == "end", timeout=20)
            watch_b.wait(5)
            self.assertEqual(watch_b.returncode, 0)
            x.finish(watch_b)
            events = [dict(it["event"], delivery=it["delivery"]) for it in lines if it.get("type") == "event"]
            value_events = [ev for ev in events if tool_done_with(engine, ev, value)]
            self.assertEqual(len(value_events), 1)
            self.assertEqual(value_events[0]["delivery"], "live")
        else:
            # T5：引擎使用该值时无人观察。
            x.release(gate, value)
            final = x.wait_state(job, {"completed"}, timeout=20)
            self.assertEqual(final["observers"], 0)
            # T6：任务结束后，B 从 A 最后确认的游标接回。
            res = x.cli("watch", job, "--after", str(a_last), "--jsonl", client="B")
            self.assertEqual(res.rc, 0, res.stderr)
            events = []
            for line in res.stdout.splitlines():
                item = json.loads(line)
                if item.get("type") == "event":
                    events.append(dict(item["event"], delivery=item["delivery"]))
            self.assertTrue(all(ev["delivery"] == "backlog" for ev in events))

        seqs = [ev["seq"] for ev in events]
        self.assertEqual(seqs, list(range(a_last + 1, a_last + 1 + len(seqs))), "replay must be gap-free")
        by_kind = {}
        for ev in events:
            by_kind.setdefault(ev["kind"], []).append(ev)
        self.assertIn(detached["seq"], seqs)
        value_seq = next(ev["seq"] for ev in events if tool_done_with(engine, ev, value))
        msg_seq = next(ev["seq"] for ev in events if ev["kind"] == "message.delta" and value in (ev["data"].get("text") or ""))
        self.assertLess(detached["seq"], value_seq)
        self.assertLess(value_seq, msg_seq)
        self.assertEqual(by_kind["job.completed"][-1]["seq"], seqs[-1])
        self.assertNotIn("delivery.intent", by_kind, "no second dispatch after reconnect")

        # T7：结果与夹具一致；一个请求、一次尝试、一条连接、一次原生输入。
        result = x.result(job)
        self.assertTrue(result["final"])
        self.assertEqual(result["completeness"], "complete")
        self.assertTrue(result["text"].endswith(f"RESULT={value}"), result["text"])
        self.assertEqual(result["business_inputs"], 1)
        self.assertEqual(len(x.business(engine)) - before_inputs, 1)
        attempts = x.rows("SELECT * FROM attempts WHERE job_id=?", (job,))
        self.assertEqual(len(attempts), 1)
        intents = [ev for ev in x.events(job) if ev["kind"] == "delivery.intent"]
        self.assertEqual(len(intents), 1)
        conn_after = x.rows("SELECT connection_id FROM connections WHERE engine=?", (engine,))
        self.assertEqual(len(conn_after), len(conn_before), "no new native process")
        final = x.status(job)
        self.assertEqual(final["controller"], {"id": "A", "epoch": 1}, "watching never takes control")
        if engine == "codex":
            turn_ids = {ev["data"].get("turn_id") for ev in x.events(job) if ev["kind"] in ("native.turn_started", "delivery.acknowledged") and ev["data"].get("turn_id")}
            self.assertEqual(len(turn_ids), 1)
