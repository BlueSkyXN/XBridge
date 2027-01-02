"""A04 崩溃窗口、C07 重启与单实例，以及 B00、B08 的离线对应项。"""

from __future__ import annotations

import json
import subprocess
import time

from tests.harness import ENGINES, PY, XBTestCase, alive

SESSION_OPEN = {"agy": "session/new", "codex": "thread/start"}


class A04CrashWindows(XBTestCase):
    autostart = False
    extra_engines = {"agylinger": {"protocol": "acp", "args": ["--linger-after-eof", "30"]}}

    def crash_run(self, engine: str, fault: str, rid: str, prompt: str):
        x = self.x
        x.start_service(faults=f"crash_{fault}")
        res = x.submit(engine, prompt, request_id=rid, expect_ok=False)
        self.assertEqual(x.service.wait(15), 86, "service should die at the injected point")
        x.start_service()
        return res

    def test_crash_before_accept_commit(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                rid, prompt = f"w1-{engine}", x.script({"say": "w1"})
                res = self.crash_run(engine, "before_accept_commit", rid, prompt)
                self.assertError(res, "service_unavailable", 3)
                self.assertError(x.cli("status", "--request-id", rid, "--json"), "not_found", 5)
                again = x.submit(engine, prompt, request_id=rid)
                self.assertFalse(again.data["replayed"])
                x.wait_state(again.data["job_id"], {"completed"})
                self.assertEqual(len(x.business(engine)), 1)
                x.stop_service()

    def test_crash_after_accept_commit(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                rid, prompt = f"w2-{engine}", x.script({"say": "w2"})
                res = self.crash_run(engine, "after_accept_commit", rid, prompt)
                self.assertError(res, "service_unavailable", 3)
                st = x.cli("status", "--request-id", rid, "--json").data
                self.assertEqual(st["state"], "queued")
                self.assertEqual(st["hold"], "service_restarted")
                time.sleep(0.5)
                self.assertEqual(len(x.business(engine)), 0, "restart must not send old prompts by itself")
                again = x.submit(engine, prompt, request_id=rid)
                self.assertTrue(again.data["replayed"])
                self.assertEqual(again.data["job_id"], st["job_id"])
                x.wait_state(st["job_id"], {"completed"})
                self.assertEqual(len(x.business(engine)), 1)
                x.stop_service()

    def test_crash_after_native_session_created(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                rid, prompt = f"w3-{engine}", x.script({"say": "w3"})
                res = self.crash_run(engine, "after_native_session_created", rid, prompt)
                self.assertEqual(res.rc, 0)
                job = res.data["job_id"]
                st = x.status(job)
                self.assertEqual((st["state"], st["hold"]), ("queued", "session_open_unknown"))
                self.assertTrue([e for e in x.events(job) if e["kind"] == "session.open_unknown"])
                self.assertEqual(len(x.business(engine)), 0)
                x.submit(engine, prompt, request_id=rid)
                x.wait_state(job, {"completed"})
                opened = [e for e in x.events(job) if e["kind"] == "session.opened"]
                self.assertTrue(opened[-1]["data"]["previous_open_unknown"])
                opens = [r for r in x.sim_log(engine) if r["method"] == SESSION_OPEN[engine]]
                self.assertEqual(len(opens), 2, "the second native session is opened explicitly, not silently")
                self.assertEqual(len(x.business(engine)), 1)
                x.stop_service()

    def test_held_read_only_requires_current_isolation_consent(self) -> None:
        self._check_held_isolation(False)

    def test_held_read_only_does_not_trust_text_as_isolation_consent(self) -> None:
        self._check_held_isolation("false")

    def _check_held_isolation(self, verified) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                x.start_service("crash_after_accept_commit")
                rid = "isolation-" + engine
                self.assertError(x.submit(engine, "review", request_id=rid, expect_ok=False), "service_unavailable")
                self.assertEqual(x.service.wait(15), 86)
                path = x.home / "config.json"
                cfg = json.loads(path.read_text())
                cfg["engines"][engine]["isolation_verified"] = verified
                path.write_text(json.dumps(cfg))
                x.start_service()
                held = x.cli("status", "--request-id", rid, "--json").data
                self.assertError(x.submit(engine, "review", request_id=rid, expect_ok=False), "isolation_unverified")
                self.assertEqual(x.status(held["job_id"])["hold"], "service_restarted")
                self.assertFalse(x.sim_log(engine))
                j = x.job(engine, "review", request_id=rid, extra=("--accept-unverified-isolation",))
                self.assertEqual(j, held["job_id"])
                x.wait_state(j, {"completed"})
                self.assertEqual(x.job(engine, "review", request_id=rid), j)
                self.assertEqual(len(x.business(engine)), 1)
                x.stop_service()

    def test_crash_after_intent(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                rid, prompt = f"w4-{engine}", x.script({"say": "w4"})
                res = self.crash_run(engine, "after_intent", rid, prompt)
                job = res.data["job_id"]
                st = x.status(job)
                self.assertEqual(st["state"], "delivery_unknown")
                self.assertEqual(st["session_frozen"]["reason"], "delivery_unknown")
                again = x.submit(engine, prompt, request_id=rid)
                self.assertEqual(again.data["state"], "delivery_unknown")
                time.sleep(0.8)
                self.assertEqual(len(x.business(engine)), 0)
                self.assertEqual(x.cli("cancel", job, "--json").data["effect"], "abandoned")
                self.assertIsNone(x.status(job)["session_frozen"])
                x.stop_service()

    def test_crash_after_write_terminates_orphan(self) -> None:
        x = self.x
        for engine in ("agylinger", "codex"):
            with self.subTest(engine=engine):
                rid, prompt = f"w5-{engine}", x.script({"sleep": 0.2}, {"say": "w5"})
                res = self.crash_run(engine, "after_write", rid, prompt)
                job = res.data["job_id"]
                st = x.status(job)
                self.assertIn(st["state"], ("delivery_unknown", "outcome_unknown"))
                self.assertLessEqual(len(x.business(engine)), 1)
                conns = x.rows("SELECT * FROM connections WHERE engine=?", (engine,))
                self.assertEqual(len(conns), 1)
                if engine == "agylinger":
                    self.assertEqual(conns[0]["close_reason"], "recovered:orphan_terminated")
                    x.wait_for(lambda: not alive(conns[0]["pid"]), 10, desc="orphan gone")
                time.sleep(0.5)
                self.assertLessEqual(len(x.business(engine)), 1, "never resent")
                x.stop_service()

    def test_crash_before_terminal_commit(self) -> None:
        x = self.x
        for engine in ENGINES:
            with self.subTest(engine=engine):
                rid, prompt = f"w6-{engine}", x.script({"say": "w6"})
                res = self.crash_run(engine, "before_terminal_commit", rid, prompt)
                job = res.data["job_id"]
                st = x.status(job)
                self.assertEqual(st["state"], "outcome_unknown")
                self.assertEqual(len(x.business(engine)), 1)
                result = x.cli("result", job, "--json")
                self.assertEqual(result.rc, 8)
                self.assertIn("service_restarted", result.data["gaps"])
                x.stop_service()


class C07Restart(XBTestCase):
    def test_restart_single_instance_and_history(self) -> None:
        x = self.x
        job = x.job("agy", x.script({"say": "keep"}), client="A")
        x.wait_state(job, {"completed"})
        second = subprocess.Popen([PY, "-m", "xbridge", "service", "run"], env=x.env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(second.wait(10), 3, "a second instance must refuse to start")
        x.stop_service(force=False)
        # 只读命令在服务未运行时可用，且不会启动服务。
        offline = x.cli("status", job, "--json")
        self.assertEqual(offline.data["state"], "completed")
        self.assertFalse(offline.data["service"]["running"])
        self.assertEqual(x.cli("result", job, "--json").data["text"], "keep")
        self.assertFalse(x.socket_ok())
        x.start_service()
        self.assertEqual(x.result(job)["text"], "keep")
        events = x.events(job)
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(events[-1]["kind"], "job.completed")
        res = x.submit("agy", x.script({"say": "B"}), client="B", extra=("--resume", job), expect_ok=False)
        self.assertError(res, "not_controller", 4)

    def test_graceful_stop_refuses_running_jobs(self) -> None:
        x = self.x
        gate = x.gate("c07")
        job = x.job("codex", x.script({"tool": {"id": "g", "wait_file": str(gate)}}, {"say": "done"}))
        x.wait_state(job, {"running"})
        res = x.cli("service", "stop", "--json")
        self.assertError(res, "session_busy", 4)
        x.release(gate, "v")
        x.wait_state(job, {"completed"})


class IdleRelease(XBTestCase):
    """B08 的离线对应项：依次释放原生会话、原生进程和服务。"""

    config = {"idle": {"session_release_s": 0.5, "service_exit_s": 1.5}}

    def test_idle_release_then_service_exit(self) -> None:
        x = self.x
        jobs = {e: x.job(e, x.script({"say": f"idle {e}"})) for e in ENGINES}
        for job in jobs.values():
            x.wait_state(job, {"completed"})
        x.wait_for(lambda: x.service.poll() is not None, 15, desc="service idle exit")
        self.assertEqual(x.service.returncode, 0)
        conns = {r["engine"]: r for r in x.rows("SELECT * FROM connections")}
        self.assertTrue(conns["agy"]["close_reason"].startswith("idle_release:closed"))
        self.assertTrue(conns["codex"]["close_reason"].startswith("idle_release:unsubscribed"))
        for row in conns.values():
            self.assertTrue(row["close_reason"].endswith(":eof_exit"), row["close_reason"])
        for row in conns.values():
            self.assertFalse(alive(row["pid"]))
        released = [r["method"] for r in x.sim_log("agy") if r["method"] == "session/close"]
        self.assertEqual(released, ["session/close"])
        unsub = [r["method"] for r in x.sim_log("codex") if r["method"] == "thread/unsubscribe"]
        self.assertEqual(unsub, ["thread/unsubscribe"])
        inst = x.rows("SELECT end_reason FROM instances")
        self.assertEqual(inst[-1]["end_reason"], "idle")


class DoctorOffline(XBTestCase):
    """B00/B01 的离线对应项：不加 --handshake 时 doctor 只读。"""

    autostart = False

    def test_doctor_does_not_start_anything(self) -> None:
        x = self.x
        res = x.cli("doctor", "--json")
        self.assertEqual(res.rc, 0, res.stderr)
        data = res.data
        self.assertFalse(data["service"]["running"])
        for engine in ENGINES:
            entry = data["engines"][engine]
            self.assertTrue(entry["discovered"])
            self.assertEqual(entry["version"], "0.0.0")
            self.assertTrue(entry["version_matches_baseline"])
            self.assertEqual(entry["handshake"]["status"], "not_checked")
        self.assertFalse(x.socket_ok())
        self.assertEqual(x.sim_log("agy"), [])

    def test_handshake_initializes_only(self) -> None:
        x = self.x
        for engine in ENGINES:
            res = x.cli("doctor", engine, "--handshake", "--json")
            entry = res.data["engines"][engine]
            self.assertEqual(entry["handshake"]["status"], "ok", entry)
            methods = {r["method"] for r in x.sim_log(engine)}
            self.assertEqual(methods, {"start", "eof"}, "no session, no prompt")
            conn = x.rows("SELECT close_reason FROM connections WHERE connection_id=?", (entry["handshake"]["connection_id"],))
            self.assertEqual(conn[0]["close_reason"], "doctor_handshake:eof_exit")
        agy = x.cli("doctor", "agy", "--json").data["engines"]["agy"]["handshake"]
        self.assertEqual(agy["status"], "recorded")
        self.assertIn("resume", agy["summary"]["sessionCapabilities"])

    def test_unverified_isolation_is_refused(self) -> None:
        x = self.x
        cfg = json.loads((x.home / "config.json").read_text())
        cfg["engines"]["agy"]["isolation_verified"] = False
        (x.home / "config.json").write_text(json.dumps(cfg))
        res = x.submit("agy", "hi", expect_ok=False)
        self.assertError(res, "isolation_unverified", 4)
        ok = x.submit("agy", "hi", extra=("--accept-unverified-isolation",))
        x.wait_state(ok.data["job_id"], {"completed"})

    def test_only_boolean_true_verifies_isolation(self) -> None:
        x = self.x
        path = x.home / "config.json"
        cfg = json.loads(path.read_text())
        for engine in ENGINES:
            cfg["engines"][engine]["profiles"] = {"check": {"isolation_verified": True}}
        path.write_text(json.dumps(cfg))
        x.start_service()
        args = ("--profile", "check")
        for engine, value in (("agy", "false"), ("codex", 1)):
            cfg["engines"][engine]["profiles"]["check"]["isolation_verified"] = value
        path.write_text(json.dumps(cfg))
        for engine in ENGINES:
            with self.subTest(engine=engine):
                report = x.cli("doctor", engine, *args, "--json").data["engines"][engine]
                self.assertIs(report["isolation_verified"], False)
                self.assertError(x.submit(engine, "stop", extra=args, expect_ok=False), "binding_mismatch")
                self.assertFalse(x.sim_log(engine))
                j = x.job(engine, "allowed", extra=(*args, "--access", "full"))
                x.wait_state(j, {"completed"})
        x.stop_service()
        x.start_service()
        for engine in ENGINES:
            self.assertError(x.submit(engine, "still unverified", extra=args, expect_ok=False), "isolation_unverified")
            j = x.job(engine, "allowed", extra=(*args, "--accept-unverified-isolation"))
            x.wait_state(j, {"completed"})
            self.assertEqual(len(x.business(engine)), 2)


class EngineStopMode(XBTestCase):
    """关闭 stdin 后不退出的引擎会收到 SIGTERM，连接记录写明结束方式。"""

    autostart = False
    config = {"timeouts": {"close_s": 0.5}}
    extra_engines = {"agylinger": {"protocol": "acp", "args": ["--linger-after-eof", "30"]}}

    def test_engine_ignoring_eof_is_terminated(self) -> None:
        x = self.x
        res = x.cli("doctor", "agylinger", "--handshake", "--json")
        entry = res.data["engines"]["agylinger"]
        self.assertEqual(entry["handshake"]["status"], "ok", entry)
        conn = x.rows("SELECT pid, close_reason FROM connections WHERE connection_id=?", (entry["handshake"]["connection_id"],))
        self.assertEqual(conn[0]["close_reason"], "doctor_handshake:sigterm")
        self.assertFalse(alive(conn[0]["pid"]))


class SpawnFailure(XBTestCase):
    """状态目录不可写（例如调用端在沙箱里）时，CLI 返回结构化错误，不抛 Python 堆栈。"""

    autostart = False

    def test_unwritable_home_gives_structured_error(self) -> None:
        x = self.x
        locked = x.home / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            res = x.cli("--home", str(locked / "home"), "submit", "agy", "--cwd", str(x.ws["ws1"]), "--prompt", "hi", "--json")
        finally:
            locked.chmod(0o700)
        self.assertError(res, "service_unavailable", 3)
        self.assertNotIn("Traceback", res.stderr)
        self.assertIn("xbridge service start", res.data["error"]["next"])


class EngineProcessLimit(XBTestCase):
    """limits.max_engine_processes：先提前释放空闲会话；没有可释放的就排队等待，等待中可撤回。"""

    config = {"limits": {"max_engine_processes": 1}}

    def test_idle_session_is_released_early_to_make_room(self) -> None:
        x = self.x
        a = x.job("agy", x.script({"say": "A"}))
        x.wait_state(a, {"completed"})
        b = x.job("codex", x.script({"say": "B"}), cwd=x.ws["ws2"])
        x.wait_state(b, {"completed"})
        closes = [r for r in x.sim_log("agy") if r["method"] == "session/close"]
        self.assertEqual(len(closes), 1, "the idle AGY session is closed to free its process")
        agy = x.rows("SELECT close_reason FROM connections WHERE engine='agy'")
        self.assertTrue(agy[0]["close_reason"].startswith("capacity:closed"), agy)
        again = x.job("agy", x.script({"say": "A2"}), extra=("--resume", a))
        st = x.wait_state(again, {"completed"})
        self.assertEqual(st["native_session_id"], x.status(a)["native_session_id"], "cold resume of the released session")

    def test_waits_when_no_idle_session_and_can_be_withdrawn(self) -> None:
        x = self.x
        gate = x.gate("cap")
        busy = x.job("agy", x.script({"tool": {"id": "g", "wait_file": str(gate)}}, {"say": "done"}))
        x.wait_state(busy, {"running"})
        waiting = x.job("codex", x.script({"say": "never"}), cwd=x.ws["ws2"])
        x.wait_for(lambda: [e for e in x.events(waiting) if e["kind"] == "engine.waiting_capacity"], 10, desc="waiting event")
        self.assertEqual(x.status(waiting)["state"], "opening")
        res = x.cli("cancel", waiting, "--json")
        self.assertEqual(res.data["effect"], "requested")
        x.wait_state(waiting, {"cancelled"})
        self.assertEqual(x.sim_log("codex"), [], "no codex process was started for the withdrawn job")
        x.release(gate, "v")
        x.wait_state(busy, {"completed"})
        later = x.job("codex", x.script({"say": "later"}), cwd=x.ws["ws2"])
        x.wait_state(later, {"completed"})


class CodexThreadHeldElsewhere(XBTestCase):
    """线程被另一个 Codex 客户端（如桌面应用）占着写权时，恢复失败并给出处理办法，不新建线程、不派送。"""

    def test_resume_of_thread_held_by_other_client_fails_cleanly(self) -> None:
        x = self.x
        j1 = x.job("codex", x.script({"say": "first"}))
        x.wait_state(j1, {"completed"})
        x.stop_service(force=False)
        (x.sim_state["codex"] / "resume_held").write_text("1")
        x.start_service()
        j2 = x.job("codex", x.script({"say": "second"}), extra=("--resume", j1))
        st = x.wait_state(j2, {"failed"})
        self.assertEqual(st["error"]["code"], "resume_failed")
        self.assertIn("another Codex client", st["error"]["next"])
        self.assertEqual(st["error"]["details"]["reason"], "held_by_other_client")
        self.assertEqual(st["business_inputs"], 0)
        starts = [r for r in x.sim_log("codex") if r["method"] == "thread/start"]
        self.assertEqual(len(starts), 1, "never a silent new thread")


class StopThenSubmit(XBTestCase):
    """service stop 等旧服务完全退出再返回；紧接着提交会拉起新服务，不撞上正在关闭的旧服务。"""

    config = {"timeouts": {"close_s": 3}}
    extra_engines = {"agyslow": {"protocol": "acp", "args": ["--linger-after-eof", "1.5"]}}

    def test_submit_right_after_stop(self) -> None:
        x = self.x
        job = x.job("agyslow", x.script({"say": "warm"}))
        x.wait_state(job, {"completed"})
        stop = x.cli("service", "stop", "--json")
        self.assertEqual(stop.rc, 0, stop.stderr)
        self.assertTrue(stop.data["stopped"])
        x.service.wait(10)
        again = x.job("agy", x.script({"say": "after stop"}))
        x.wait_state(again, {"completed"})
