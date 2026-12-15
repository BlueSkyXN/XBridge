"""验收矩阵 A 组（离线协议、状态机与故障测试），A04 除外。

每个用例都驱动真实 CLI、真实服务和经管道通信的模拟器进程。
"""

from __future__ import annotations

import json
import socket
import subprocess
import time
import uuid

from tests.harness import ENGINES, LineReader, XBTestCase


def gate_script(x, gate, before: str = "start ", after: str = "done") -> str:
    return x.script({"say": before}, {"tool": {"id": "g", "wait_file": str(gate), "timeout": 60}}, {"say": after})


class A01Dedup(XBTestCase):
    autostart = False

    def test_concurrent_duplicate_submit_and_lost_receipt(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                rid = f"dup-{engine}"
                prompt = x.prompt_file(x.script({"say": "once"}))
                args = ["submit", engine, "--cwd", str(x.ws["ws1"]), "--request-id", rid, "--prompt-file", str(prompt), "--json"]
                # 第一轮同时竞争按需启动服务。
                procs = [x.popen_cli(*args) for _ in range(6)]
                outs = []
                for p in procs:
                    out, err = p.communicate(timeout=30)
                    self.assertEqual(p.returncode, 0, err)
                    outs.append(json.loads(out))
                    x.finish(p)
                self.assertEqual(len({o["job_id"] for o in outs}), 1)
                self.assertEqual(sum(1 for o in outs if not o["replayed"]), 1)
                job = outs[0]["job_id"]
                x.wait_state(job, {"completed"})
                # 回执丢失：按请求 ID 查回，再重发。
                found = x.cli("status", "--request-id", rid, "--json")
                self.assertEqual(found.data["job_id"], job)
                again = x.cli(*args)
                self.assertEqual(again.data["job_id"], job)
                self.assertTrue(again.data["replayed"])
                self.assertEqual(len(x.business(engine)), 1)
        locks = [l for l in (x.home / "service.lock").read_text().split()]
        self.assertTrue(locks, "exactly one service owns the lock")

    def test_unknown_request_id_is_not_found(self) -> None:
        x = self.x
        x.start_service()
        res = x.cli("status", "--request-id", "never-sent", "--json")
        self.assertError(res, "not_found", 5)


class A02Conflict(XBTestCase):
    def test_same_request_id_different_content(self) -> None:
        x = self.x
        prompt = x.script({"say": "original"})
        job = x.job("agy", prompt, request_id="c1")
        x.wait_state(job, {"completed"})
        before = x.status(job)
        variants = [
            dict(engine="agy", prompt=x.script({"say": "changed"})),
            dict(engine="agy", prompt=prompt, cwd=x.ws["ws2"]),
            dict(engine="codex", prompt=prompt),
            dict(engine="agy", prompt=prompt, extra=("--access", "full")),
            dict(engine="agy", prompt=prompt, extra=("--profile", "other")),
        ]
        for v in variants:
            with self.subTest(variant=v.get("extra") or v.get("engine")):
                res = x.submit(v["engine"], v["prompt"], request_id="c1", cwd=v.get("cwd"), extra=v.get("extra", ()), expect_ok=False)
                self.assertError(res, "request_conflict", 4)
        after = x.status(job)
        self.assertEqual(before["last_seq"], after["last_seq"])
        self.assertEqual(after["state"], "completed")
        self.assertEqual(len(x.business("agy")), 1)
        self.assertEqual(len(x.business("codex")), 0)
        same = x.submit("agy", prompt, request_id="c1")
        self.assertEqual(same.data["job_id"], job)


class A03NativeDisconnect(XBTestCase):
    def test_engine_exits_after_receiving_prompt(self) -> None:
        x = self.x
        cases = [
            ("agy", x.script({"exit": 3}), "delivery_unknown"),
            ("codex", x.script({"drop_ack": True}, {"exit": 3}), "delivery_unknown"),
            ("codex", x.script({"say": "partial "}, {"exit": 3}), "outcome_unknown"),
        ]
        for engine, script, expected in cases:
            with self.subTest(engine=engine, expected=expected):
                before = len(x.business(engine))
                conns_before = len(x.rows("SELECT * FROM connections WHERE engine=?", (engine,)))
                job = x.job(engine, script)
                st = x.wait_state(job, {expected})
                self.assertEqual(st["session_frozen"]["reason"], expected)
                self.assertEqual(st["session_frozen"]["job_id"], job)
                self.assertEqual(len(x.business(engine)) - before, 1)
                self.assertEqual(st["result"], "partial" if expected == "outcome_unknown" else "missing")
                res = x.cli("result", job, "--json")
                self.assertEqual(res.rc, 8)
                self.assertFalse(res.data["final"])
                # 冻结会话上的后续任务进入排队，但不会被发送。
                follow = x.job(engine, x.script({"say": "after"}), extra=("--resume", job))
                time.sleep(1.0)
                self.assertEqual(x.status(follow)["state"], "queued")
                self.assertEqual(len(x.business(engine)) - before, 1, "no automatic redo")
                self.assertEqual(len(x.rows("SELECT * FROM connections WHERE engine=?", (engine,))) - conns_before, 1)
                # 操作者确认放弃未知任务；队列继续，原生会话冷恢复。
                cancel = x.cli("cancel", job, "--json")
                self.assertEqual(cancel.data["effect"], "abandoned")
                self.assertEqual(cancel.data["state"], "abandoned")
                done = x.wait_state(follow, {"completed"})
                self.assertEqual(done["native_session_id"], st["native_session_id"])
                opened = [ev for ev in x.events(follow) if ev["kind"] == "session.opened"]
                self.assertEqual(opened[0]["data"]["mode"], "resume")
                self.assertEqual(len(x.business(engine)) - before, 2)


class A05SameSession(XBTestCase):
    def test_second_submit_waits_for_the_first(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                gate = x.gate(f"a05-{engine}")
                before = len(x.business(engine))
                j1 = x.job(engine, gate_script(x, gate, after="one"))
                x.wait_state(j1, {"running"})
                j2 = x.job(engine, x.script({"say": "two"}), extra=("--resume", j1))
                time.sleep(0.8)
                self.assertEqual(x.status(j2)["state"], "queued")
                self.assertEqual(len(x.business(engine)) - before, 1)
                x.release(gate, "v")
                x.wait_state(j2, {"completed"})
                biz = x.business(engine)[before:]
                self.assertEqual(len(biz), 2)
                self.assertFalse(biz[1]["concurrent"], "second prompt arrived while the first was still active")
                self.assertEqual(x.result(j2)["text"], "two")

    def test_codex_reused_turn_is_not_reported_as_new_success(self) -> None:
        x = self.x
        j1 = x.job("codex", x.script({"say": "one"}, {"reuse_turn": True}))
        x.wait_state(j1, {"completed"})
        j2 = x.job("codex", x.script({"say": "two"}), extra=("--resume", j1))
        st = x.wait_state(j2, {"outcome_unknown"})
        self.assertEqual(st["error"]["reason"], "native_turn_reused")
        self.assertEqual(st["session_frozen"]["reason"], "outcome_unknown")
        biz = x.business("codex")
        self.assertEqual(len(biz), 2)
        self.assertTrue(biz[1].get("steered"))
        self.assertFalse(x.result(j2)["final"])


class A06StaleController(XBTestCase):
    def test_take_control_rejects_old_controller(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                gate = x.gate(f"a06-{engine}")
                before = len(x.business(engine))
                j1 = x.job(engine, gate_script(x, gate), client="A")
                x.wait_state(j1, {"running"})
                queued_a = x.job(engine, x.script({"say": "A queued"}), client="A", extra=("--resume", j1))
                # 读取永不取得控制权。
                self.assertEqual(x.cli("status", j1, "--json", client="B").rc, 0)
                self.assertEqual(x.status(j1)["controller"], {"id": "A", "epoch": 1})
                res = x.submit(engine, x.script({"say": "B"}), client="B", extra=("--resume", j1), expect_ok=False)
                self.assertError(res, "not_controller", 4)
                res = x.submit(engine, x.script({"say": "B"}), client="B", extra=("--resume", j1, "--take-control", "--expect-epoch", "7"), expect_ok=False)
                self.assertError(res, "stale_controller", 4)
                j2 = x.job(engine, x.script({"say": "B job"}), client="B", extra=("--resume", j1, "--take-control", "--expect-epoch", "1"))
                self.assertEqual(x.status(j1)["controller"], {"id": "B", "epoch": 2})
                rejected = x.status(queued_a)
                self.assertEqual(rejected["state"], "rejected")
                self.assertEqual(rejected["error"]["code"], "stale_controller")
                late = x.cli("cancel", j1, "--json", client="A")
                self.assertError(late, "stale_controller", 4)
                x.release(gate, "v")
                self.assertEqual(x.wait_state(j1, {"completed"})["cancel"], "none")
                x.wait_state(j2, {"completed"})
                self.assertEqual(len(x.business(engine)) - before, 2)
                self.assertEqual([c for c in x.controls(engine) if c["method"] in ("session/cancel", "turn/interrupt")], [])


class A06StaleQueuedCancel(XBTestCase):
    """旧控制者的取消已受理但尚未写出时，控制权被转交。"""

    autostart = False

    def test_queued_cancel_is_rejected_before_write(self) -> None:
        x = self.x
        x.start_service(faults="delay_cancel_send=1.5")
        for engine in ENGINES:
            with self.subTest(engine=engine):
                gate = x.gate(f"a06b-{engine}")
                j1 = x.job(engine, gate_script(x, gate), client="A")
                x.wait_state(j1, {"running"})
                res = x.cli("cancel", j1, "--json", client="A")
                self.assertEqual(res.data["effect"], "requested")
                j2 = x.job(engine, x.script({"say": "B job"}), client="B", extra=("--resume", j1, "--take-control", "--expect-epoch", "1"))
                time.sleep(2.0)
                st = x.status(j1)
                self.assertEqual(st["cancel"], "rejected_stale")
                self.assertEqual(st["state"], "running")
                self.assertTrue([ev for ev in x.events(j1) if ev["kind"] == "cancel.rejected"])
                self.assertEqual([c for c in x.controls(engine) if c["method"] in ("session/cancel", "turn/interrupt")], [])
                x.release(gate, "v")
                self.assertEqual(x.wait_state(j1, {"completed"})["state"], "completed")
                x.wait_state(j2, {"completed"})


class A06StaleBeforeWrite(XBTestCase):
    """排队任务等待写入路径时控制权转交；写锁内的最终复核拒绝写出。"""

    autostart = False

    def test_job_is_rejected_inside_the_write_path(self) -> None:
        x = self.x
        x.start_service(faults="delay_before_send=1.5")
        for engine in ENGINES:
            with self.subTest(engine=engine):
                j1 = x.job(engine, x.script({"say": "first"}), client="A")
                x.wait_state(j1, {"completed"}, timeout=20)
                before = len(x.business(engine))
                j2 = x.job(engine, x.script({"say": "A second"}), client="A", extra=("--resume", j1))
                x.wait_for(lambda: x.status(j2)["state"] == "opening", 10, interval=0.02, desc="j2 opening")
                jb = x.job(engine, x.script({"say": "B"}), client="B", extra=("--resume", j1, "--take-control", "--expect-epoch", "1"))
                st = x.wait_state(j2, {"rejected"}, timeout=10)
                x.wait_state(jb, {"completed"}, timeout=10)
                self.assertEqual(st["error"]["code"], "stale_controller")
                self.assertEqual(st["delivery"], "not_sent")
                sent = x.business(engine)[before:]
                self.assertFalse(any("A second" in (r.get("text") or "") for r in sent), sent)
                self.assertTrue(any('"B"' in (r.get("text") or "") for r in sent), "B's job still runs")


class A07Cancel(XBTestCase):
    def test_cancel_matrix(self) -> None:
        x = self.x
        cancel_methods = {"agy": "session/cancel", "codex": "turn/interrupt"}
        for engine in ENGINES:
            with self.subTest(engine=engine):
                # (a) 尚未发送：原子撤回。
                gate_a = x.gate(f"a07a-{engine}")
                j1 = x.job(engine, gate_script(x, gate_a))
                x.wait_state(j1, {"running"})
                before = len(x.business(engine))
                j2 = x.job(engine, x.script({"say": "never"}), extra=("--resume", j1))
                res = x.cli("cancel", j2, "--json")
                self.assertEqual(res.data["effect"], "withdrawn")
                self.assertEqual(x.status(j2)["cancel"], "withdrawn")
                x.release(gate_a, "v")
                x.wait_state(j1, {"completed"})
                time.sleep(0.5)
                self.assertEqual(len(x.business(engine)), before)

                # (b) 运行中：发送取消，由原生终态确认。
                j3 = x.job(engine, x.script({"say": "x"}, {"wait_cancel": True}))
                x.wait_state(j3, {"running"})
                self.assertEqual(x.cli("cancel", j3, "--json").data["effect"], "requested")
                st = x.wait_state(j3, {"cancelled"})
                self.assertEqual(st["cancel"], "confirmed")
                self.assertEqual(len(x.controls(engine, cancel_methods[engine])), 1)

                # (c) 正常完成抢先。
                j4 = x.job(engine, x.script({"say": "x"}, {"wait_cancel": True}, {"complete_on_cancel": True}))
                x.wait_state(j4, {"running"})
                x.cli("cancel", j4, "--json")
                st = x.wait_state(j4, {"completed"})
                self.assertEqual(st["cancel"], "too_late")

                # (d) 重复取消、确认超时，队列等到真实终态。
                gate_d = x.gate(f"a07d-{engine}")
                j5 = x.job(engine, x.script({"say": "x"}, {"tool": {"id": "g", "wait_file": str(gate_d)}}, {"ignore_cancel": True}))
                x.wait_state(j5, {"running"})
                j6 = x.job(engine, x.script({"say": "next"}), extra=("--resume", j5))
                cancels_before = len(x.controls(engine, cancel_methods[engine]))
                first = x.cli("cancel", j5, "--json", "--request-id", f"c-{engine}")
                self.assertEqual(first.data["effect"], "requested")
                second = x.cli("cancel", j5, "--json")
                self.assertEqual(second.data["effect"], "already_requested")
                replay = x.cli("cancel", j5, "--json", "--request-id", f"c-{engine}")
                self.assertTrue(replay.data["replayed"])
                x.wait_for(lambda: x.status(j5)["cancel"] == "unconfirmed", 8, desc="cancel unconfirmed")
                self.assertEqual(x.status(j6)["state"], "queued")
                self.assertEqual(len(x.controls(engine, cancel_methods[engine])) - cancels_before, 1)
                x.release(gate_d, "v")
                st = x.wait_state(j5, {"completed"})
                self.assertEqual(st["cancel"], "too_late")
                x.wait_state(j6, {"completed"})

                # (e) 错误的尝试 ID。
                res = x.cli("cancel", j6, "--attempt", "att_bogus", "--json")
                self.assertError(res, "wrong_target", 4)
                # (f) 已终态：无动作。
                self.assertEqual(x.cli("cancel", j6, "--json").data["effect"], "none")


class A08PendingRequests(XBTestCase):
    def test_permission_is_held_not_answered_then_cancelled(self) -> None:
        x = self.x
        expected_answer = {
            "agy": lambda r: r.get("outcome") == {"outcome": "cancelled"},
            "codex": lambda r: r.get("answer") == {"decision": "cancel"},
        }
        for engine in ENGINES:
            with self.subTest(engine=engine):
                job = x.job(engine, x.script({"say": "pre "}, {"permission": {"title": "write a file"}}, {"say": "post"}))
                x.wait_state(job, {"waiting_permission"})
                watcher = x.popen_cli("watch", job, "--jsonl", client="B")
                x.wait_event(job, "observer.attached")
                x.finish(watcher)
                x.wait_event(job, "observer.detached")
                time.sleep(0.3)
                self.assertEqual(x.status(job)["state"], "waiting_permission")
                answers = [r for r in x.controls(engine) if r["method"].endswith(":answer")]
                self.assertEqual(answers, [], "nothing answered while waiting")
                x.cli("cancel", job, "--json")
                st = x.wait_state(job, {"cancelled"})
                self.assertEqual(st["cancel"], "confirmed")
                answers = [r for r in x.controls(engine) if r["method"].endswith(":answer")]
                self.assertEqual(len(answers), 1)
                self.assertTrue(expected_answer[engine](answers[0]), answers[0])
                perms = x.result(job)["permissions"]
                self.assertEqual(perms[0]["outcome"], "cancel")

    def test_question_is_never_answered(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                job = x.job(engine, x.script({"question": {"text": "A or B?"}}, {"say": "after"}))
                x.wait_state(job, {"waiting_permission"})
                time.sleep(0.3)
                self.assertEqual([r for r in x.controls(engine) if r["method"].endswith(":answer")], [])
                x.cli("cancel", job, "--json")
                x.wait_state(job, {"cancelled"})
                answer = [r for r in x.controls(engine) if r["method"].endswith(":answer")][-1]
                if engine == "agy":
                    self.assertEqual(answer["outcome"], {"outcome": "cancelled"})
                else:
                    self.assertIn("error", answer["answer"])


class A08RejectPolicy(XBTestCase):
    config = {"policy": {"permission": "reject", "permission_timeout_s": 1.5}}

    def test_reject_policy_answers_permissions_but_not_questions(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                job = x.job(engine, x.script({"permission": {"title": "write"}}))
                st = x.wait_state(job, {"completed"})
                answer = [r for r in x.controls(engine) if r["method"].endswith(":answer")][-1]
                if engine == "agy":
                    self.assertEqual(answer["outcome"], {"outcome": "selected", "optionId": "opt-reject_once"})
                else:
                    self.assertEqual(answer["answer"], {"decision": "decline"})
                res = x.result(job)
                self.assertIn("permission_refused_during_turn", res["gaps"])
                self.assertNotEqual(res["completeness"], "complete", "an empty reply after a refusal is not a delivery")
                self.assertEqual(st["result"], res["completeness"])

                q = x.job(engine, x.script({"question": {}}, {"say": "after"}))
                st = x.wait_state(q, {"cancelled"}, timeout=10)
                reasons = [ev["data"].get("reason") for ev in x.events(q) if ev["kind"] == "cancel.requested"]
                self.assertEqual(reasons, ["permission_timeout"])
                asked = [ev for ev in x.events(q) if ev["kind"] == "permission.requested"]
                self.assertEqual([ev["data"]["kind"] for ev in asked], ["question"])
                if engine == "agy":
                    # 问题里带 reject_once 类的答案选项，reject 策略也不能选它，只能在取消时回 cancelled。
                    answer = [r for r in x.controls(engine) if r["method"].endswith(":answer")][-1]
                    self.assertEqual(answer["outcome"], {"outcome": "cancelled"})


class A09ObserversAndStreams(XBTestCase):
    config = {"limits": {"observer_queue": 20, "observer_stall_s": 2}}

    def test_slow_observer_stderr_flood_and_split_lines(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                gate = x.gate(f"a09-{engine}")
                job = x.job(
                    engine,
                    x.script(
                        {"say": "a"},
                        {"tool": {"id": "g", "wait_file": str(gate)}},
                        {"burst": {"count": 400, "size": 200}},
                        {"sleep": 3},
                        {"stderr": 3_000_000},
                        {"split": True},
                        {"say": "TAIL"},
                    ),
                )
                x.wait_state(job, {"running"})
                # 一个请求观察后从不读取的原始客户端。
                stuck = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                stuck.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                stuck.connect(str(x.home / "xbridge.sock"))
                stuck.sendall((json.dumps({"op": "watch", "client_id": "stuck", "args": {"job_id": job, "after": 0}}) + "\n").encode())
                x.wait_event(job, "observer.attached", lambda ev: ev["data"]["client_id"] == "stuck")
                good = x.popen_cli("watch", job, "--jsonl", client="good")
                reader = LineReader(good)
                x.wait_event(job, "observer.attached", lambda ev: ev["data"]["client_id"] == "good")
                x.release(gate, "v")
                lines = reader.until(lambda it: it.get("type") == "end", timeout=60)
                x.finish(good)
                stuck.close()
                self.assertEqual(lines[-1]["reason"], "terminal")
                seqs = [it["event"]["seq"] for it in lines if it.get("type") == "event"]
                self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
                slow = [ev for ev in x.events(job) if ev["kind"] == "observer.detached" and ev["data"].get("reason") == "slow_consumer"]
                self.assertEqual(len(slow), 1)
                self.assertEqual(slow[0]["data"]["client_id"], "stuck")
                res = x.result(job)
                self.assertTrue(res["text"].endswith("TAIL"))
                self.assertNotIn("EEEE", res["text"])
                rss_kb = int(subprocess.run(["ps", "-o", "rss=", "-p", str(x.service_pid())], capture_output=True, text=True).stdout.strip())
                self.assertLess(rss_kb, 300_000)


class A10Replay(XBTestCase):
    sim_args = {"agy": ["--no-resume"]}

    def test_history_replay_is_kept_apart_from_the_new_turn(self) -> None:
        x = self.x
        j1 = x.job("agy", "first question")
        x.wait_state(j1, {"completed"})
        x.stop_service(force=False)
        x.start_service()
        j2 = x.job("agy", "second question", extra=("--resume", j1))
        x.wait_state(j2, {"completed"})
        events = x.events(j2)
        opened = next(ev for ev in events if ev["kind"] == "session.opened")
        self.assertEqual(opened["data"]["mode"], "load")
        replay = [ev for ev in events if ev["source"] == "replay"]
        self.assertTrue(replay)
        self.assertTrue(all(ev["kind"].startswith("history.") for ev in replay))
        created = next(ev["seq"] for ev in events if ev["kind"] == "attempt.created")
        self.assertTrue(all(ev["seq"] < created for ev in replay))
        ack = next(ev for ev in events if ev["kind"] == "delivery.acknowledged")
        evidence = next(ev for ev in events if ev["seq"] == ack["data"]["evidence_seq"])
        self.assertEqual(evidence["source"], "live")
        self.assertEqual(x.result(j2)["text"], "echo: second question")

    def test_duplicates_cursors_and_gaps(self) -> None:
        x = self.x
        job = x.job("codex", x.script({"say": "dup"}, {"duplicate": True}, {"say": "end"}))
        x.wait_state(job, {"completed"})
        full = x.events(job)
        self.assertEqual([e["seq"] for e in full], list(range(1, len(full) + 1)))
        tail = x.events(job, after=5)
        self.assertEqual([e["seq"] for e in tail], [e["seq"] for e in full if e["seq"] > 5])
        res = x.cli("watch", job, "--after", "9999", "--jsonl")
        self.assertError(res, "cursor_ahead", 6)


class A11Settlement(XBTestCase):
    def test_acp_early_end_turn_freezes_session(self) -> None:
        x = self.x
        job = x.job("agy", x.script({"say": "part1 "}, {"stop_early": "end_turn"}, {"sleep": 0.4}, {"say": "late words"}))
        x.wait_state(job, {"completed"})
        x.wait_event(job, "native.late_activity")
        st = x.status(job)
        self.assertEqual(st["session_frozen"]["reason"], "late_native_activity")
        res = x.result(job)
        self.assertIn("late_activity_after_stop", res["gaps"])
        self.assertEqual(res["completeness"], "partial")
        follow = x.job("agy", x.script({"say": "next"}), extra=("--resume", job))
        time.sleep(0.8)
        self.assertEqual(x.status(follow)["state"], "queued")
        ack = x.cli("cancel", job, "--json")
        self.assertEqual(ack.data["effect"], "acknowledged")
        x.wait_state(follow, {"completed"})

    def test_acp_unfinished_tool_is_a_gap(self) -> None:
        x = self.x
        job = x.job("agy", x.script({"say": "a"}, {"tool_open": {"id": "t9", "title": "never ends"}}, {"stop_early": "end_turn"}))
        st = x.wait_state(job, {"completed"}, timeout=10)
        res = x.result(job)
        self.assertIn("tool_calls_unfinished", res["gaps"])
        self.assertEqual(res["completeness"], "partial")
        self.assertEqual(st["result"], "partial")

    def test_codex_completion_without_items_is_reconciled(self) -> None:
        x = self.x
        job = x.job("codex", x.script({"hidden": True}, {"say": "answer kept in history"}))
        x.wait_state(job, {"completed"})
        res = x.result(job)
        self.assertEqual(res["text"], "answer kept in history")
        self.assertEqual(res["evidence"]["source"], "reconcile")
        self.assertEqual(res["completeness"], "complete")
        rec = [ev for ev in x.events(job) if ev["kind"] == "result.reconciled"]
        self.assertEqual(rec[0]["source"], "reconcile")
        self.assertEqual(len(x.business("codex")), 1, "reconciliation reads history; it never prompts again")

    def test_codex_empty_items_uses_live_items(self) -> None:
        x = self.x
        job = x.job("codex", x.script({"say": "live text"}, {"empty_items": True}))
        x.wait_state(job, {"completed"})
        res = x.result(job)
        self.assertEqual(res["text"], "live text")
        self.assertEqual(res["evidence"]["source"], "live")


class A12Isolation(XBTestCase):
    def test_parallel_engines_workspaces_and_reused_rpc_ids(self) -> None:
        x = self.x
        jobs = {}
        for engine in ENGINES:
            for ws in ("ws1", "ws2"):
                marker = f"M-{engine}-{ws}-{uuid.uuid4().hex[:6]}"
                jobs[marker] = x.job(engine, x.script({"sleep": 0.3}, {"say": marker}), cwd=x.ws[ws])
        for marker, job in jobs.items():
            x.wait_state(job, {"completed"})
            self.assertEqual(x.result(job)["text"], marker)
            for ev in x.events(job):
                text = ev["data"].get("text") if isinstance(ev["data"], dict) else None
                if text:
                    self.assertEqual(text, marker)
        rpc_ids = [r["rpc_id"] for r in x.rows("SELECT rpc_id FROM attempts")]
        self.assertLess(len(set(rpc_ids)), len(rpc_ids), "numeric RPC ids repeat across connections")
        workspaces = {r["workspace"] for r in x.rows("SELECT workspace FROM sessions")}
        self.assertEqual(len(workspaces), 2)

    def test_storage_failure_stops_new_dispatch(self) -> None:
        x = self.x
        x.stop_service()
        x.start_service(faults="store_fail_event=message.delta")
        job = x.job("agy", x.script({"say": "will not persist"}))
        x.wait_for(lambda: x.cli("doctor", "--json").data["service"]["storage"]["status"] == "failed", 10, desc="storage failed")
        res = x.submit("agy", x.script({"say": "x"}), expect_ok=False)
        self.assertError(res, "storage_failure", 3)
        self.assertEqual(len(x.business("agy")), 1)
        self.assertEqual(x.status(job)["service"]["storage"], "failed")


class A12SharedProcess(XBTestCase):
    config = {"engines": {"agy": {"process_mode": "shared"}}}

    def test_two_sessions_on_one_acp_process(self) -> None:
        x = self.x
        gate = x.gate("a12-shared")
        j1 = x.job("agy", gate_script(x, gate, before="one ", after="ONE"), cwd=x.ws["ws1"])
        j2 = x.job("agy", x.script({"say": "TWO"}), cwd=x.ws["ws2"])
        x.wait_state(j2, {"completed"})
        x.cli("cancel", j1, "--json")
        x.wait_state(j1, {"cancelled"})
        self.assertEqual(x.result(j2)["text"], "TWO")
        self.assertNotIn("TWO", x.result(j1)["text"] or "")
        conns = x.rows("SELECT * FROM connections WHERE engine='agy'")
        self.assertEqual(len(conns), 1)
        cancels = x.controls("agy", "session/cancel")
        self.assertEqual(len(cancels), 1)
        self.assertEqual(cancels[0]["session"], x.status(j1)["native_session_id"])


class AgyModeProfile(XBTestCase):
    """档案指定的 ACP 模式在新建和冷恢复后都要重新设置；引擎不提供该模式时不派送。"""

    config = {"engines": {"agy": {"session": {"mode": "plan"}}}}

    def test_mode_is_applied_after_new_and_resume(self) -> None:
        x = self.x
        j1 = x.job("agy", "first")
        x.wait_state(j1, {"completed"})
        x.stop_service(force=False)
        x.start_service()
        j2 = x.job("agy", "second", extra=("--resume", j1))
        x.wait_state(j2, {"completed"})
        opened = next(ev for ev in x.events(j2) if ev["kind"] == "session.opened")
        self.assertEqual(opened["data"]["mode"], "resume")
        log = x.sim_log("agy")
        modes = [(r["method"], r.get("mode")) for r in log if r["method"] in ("session/new", "session/resume", "session/set_mode")]
        self.assertEqual(
            modes,
            [("session/new", None), ("session/set_mode", "plan"), ("session/resume", None), ("session/set_mode", "plan")],
        )

    def test_unknown_mode_fails_before_dispatch(self) -> None:
        x = self.x
        cfg = json.loads((x.home / "config.json").read_text())
        cfg["engines"]["agy"]["session"]["mode"] = "auto"
        (x.home / "config.json").write_text(json.dumps(cfg))
        x.stop_service(force=False)
        x.start_service()
        job = x.job("agy", "never sent")
        st = x.wait_state(job, {"failed"})
        self.assertEqual(st["error"]["code"], "invalid_argument")
        self.assertEqual(len(x.business("agy")), 0)


class AcpResumeFallback(XBTestCase):
    """session/resume 失败（AGY 的 -32603）时降级为 session/load，回放单独标记，不新建会话。"""

    sim_args = {"agy": ["--resume-fails"]}

    def test_failed_resume_falls_back_to_load(self) -> None:
        x = self.x
        j1 = x.job("agy", "first question")
        x.wait_state(j1, {"completed"})
        x.stop_service(force=False)
        x.start_service()
        j2 = x.job("agy", "second question", extra=("--resume", j1))
        st = x.wait_state(j2, {"completed"})
        self.assertEqual(st["native_session_id"], x.status(j1)["native_session_id"])
        opened = next(ev for ev in x.events(j2) if ev["kind"] == "session.opened")
        self.assertEqual(opened["data"]["mode"], "load")
        self.assertIn("session/load", opened["data"]["resume_fallback"])
        methods = [r["method"] for r in x.sim_log("agy") if r["kind"] == "lifecycle"]
        self.assertEqual(methods.count("session/new"), 1, "never a silent new session")
        self.assertIn("session/resume:failed", methods)
        self.assertTrue([ev for ev in x.events(j2) if ev["source"] == "replay"])


class FullAccess(XBTestCase):
    """--access full：工具权限由 XBridge 自动批准一次，问答仍不作答；Codex 沙箱随访问级别；隔离门槛只管 read-only。"""

    config = {"policy": {"permission": "hold", "permission_timeout_s": 1.5}}
    FULL = ("--access", "full")

    def test_permissions_are_allowed_once_but_questions_are_not_answered(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                job = x.job(engine, x.script({"permission": {"title": "write a file"}}, {"say": "written"}), extra=self.FULL)
                x.wait_state(job, {"completed"})
                answer = [r for r in x.controls(engine) if r["method"].endswith(":answer")][-1]
                if engine == "agy":
                    # 选“允许一次”，不选会持久化规则的 allow_always。
                    self.assertEqual(answer["outcome"], {"outcome": "selected", "optionId": "opt-allow_once"})
                else:
                    self.assertEqual(answer["answer"], {"decision": "accept"})
                res = x.result(job)
                self.assertEqual([p["outcome"] for p in res["permissions"]], ["allowed"])
                self.assertNotIn("permission_refused_during_turn", res["gaps"])
                self.assertIn("written", res["text"])
                self.assertTrue([e for e in x.events(job) if e["kind"] == "permission.auto_allowed"])

                q = x.job(engine, x.script({"question": {}}, {"say": "after"}), extra=self.FULL)
                x.wait_state(q, {"cancelled"}, timeout=10)
                asked = [e for e in x.events(q) if e["kind"] == "permission.requested"]
                self.assertEqual([e["data"]["kind"] for e in asked], ["question"])

    def test_codex_sandbox_follows_access_level(self) -> None:
        x = self.x
        full = x.job("codex", x.script({"say": "f"}), extra=self.FULL)
        ro = x.job("codex", x.script({"say": "r"}), cwd=x.ws["ws2"])
        x.wait_state(full, {"completed"})
        x.wait_state(ro, {"completed"})
        sandbox = {j: next(e for e in x.events(j) if e["kind"] == "session.opened")["data"]["sandbox"] for j in (full, ro)}
        self.assertEqual(sandbox, {full: "dangerFullAccess", ro: "readOnly"})

    def test_isolation_gate_applies_to_read_only_only(self) -> None:
        x = self.x
        cfg = json.loads((x.home / "config.json").read_text())
        cfg["engines"]["agy"]["isolation_verified"] = False
        (x.home / "config.json").write_text(json.dumps(cfg))
        x.stop_service(force=False)
        x.start_service()
        self.assertError(x.submit("agy", "hi", expect_ok=False), "isolation_unverified", 4)
        ok = x.job("agy", "hi", extra=self.FULL)
        x.wait_state(ok, {"completed"})

    def test_resume_with_another_access_level_is_refused(self) -> None:
        x = self.x
        job = x.job("agy", "first", extra=self.FULL)
        x.wait_state(job, {"completed"})
        res = x.submit("agy", "second", extra=("--resume", job), expect_ok=False)
        self.assertError(res, "binding_mismatch", 4)
        self.assertEqual(res.data["error"]["details"]["access"], {"session": "full", "requested": "read-only"})
        same = x.job("agy", "second", extra=("--resume", job, *self.FULL))
        x.wait_state(same, {"completed"})

    def test_agy_read_only_process_runs_with_sandbox_flag(self) -> None:
        x = self.x
        ro = x.job("agy", x.script({"say": "r"}))
        full = x.job("agy", x.script({"say": "f"}), cwd=x.ws["ws2"], extra=self.FULL)
        x.wait_state(ro, {"completed"})
        x.wait_state(full, {"completed"})
        starts = [r["argv"] for r in x.sim_log("agy") if r["method"] == "start"]
        self.assertEqual(sorted("--sandbox" in a for a in starts), [False, True])
        codex = x.job("codex", x.script({"say": "c"}))
        x.wait_state(codex, {"completed"})
        self.assertTrue(all("--sandbox" not in r["argv"] for r in x.sim_log("codex") if r["method"] == "start"))
