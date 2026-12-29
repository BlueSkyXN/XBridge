"""从独立 CLI 进程验证无头任务的控制权、结果归属和问答。"""

import errno
import io
import json
import os
import signal
import socket
import sqlite3
import time
from contextlib import closing, redirect_stderr, redirect_stdout
from unittest.mock import patch

from src.xbridge import cli
from src.xbridge.client import ServiceClient
from src.xbridge.config import Paths
from src.xbridge.errors import XBError
from tests.harness import XBTestCase


class DirectQuestions(XBTestCase):
    def answer(self, engine, job, key, text, rid="answer", client="client-a", *, extra=()):
        return self.x.cli(
            "submit", engine, "--respond", job, "--question-key", key, "--request-id", rid,
            "--prompt-file", "-", "--json", *extra, stdin=text, client=client,
        )

    def test_both_engines_answer_once_and_continue_same_turn(self):
        x = self.x
        for engine in ("agy", "codex"):
            with self.subTest(engine=engine):
                j = x.job(engine, x.script({"question": {"text": "Choose?"}}, {"say": "done"}))
                st = x.wait_state(j, {"waiting_permission"})
                q, = st["pending_requests"]
                self.assertEqual(q["kind"], "question")
                self.assertTrue(q["answerable"])
                self.assertEqual(q["fields"][0]["question"], "Choose?")
                text = "b" if engine == "agy" else "synthetic-free-text"
                rid = "answer-" + engine
                self.assertError(self.answer(engine, j, q["key"], text, rid, "observer"), "not_controller")
                self.assertError(self.answer(engine, j, "stale", text, rid), "wrong_target")
                if engine == "agy":
                    self.assertError(self.answer(engine, j, q["key"], "invalid", rid), "invalid_argument")
                response = self.answer(engine, j, q["key"], text, rid)
                self.assertEqual(response.rc, 0, response.stderr)
                self.assertEqual(response.data["effect"], "answered")
                end = x.wait_state(j, {"completed"})
                self.assertEqual(end["attempt_id"], st["attempt_id"])
                self.assertEqual(end["native_turn_id"], st["native_turn_id"])
                self.assertFalse(end["pending_requests"])
                self.assertEqual(x.result(j)["permissions"][0]["outcome"], "answered")
                self.assertEqual(x.result(j)["text"], "done")
                self.assertTrue(self.answer(engine, j, q["key"], text, rid).data["replayed"])
                self.assertError(self.answer(engine, j, q["key"], "other", rid), "request_conflict")
                self.assertError(self.answer(engine, j, q["key"], text, rid + "-2"), "wrong_target")
                sent, = [v for v in x.controls(engine) if v["method"].endswith(":answer")]
                if engine == "agy":
                    self.assertEqual(sent["outcome"], {"outcome": "selected", "optionId": "b"})
                else:
                    self.assertEqual(sent["answer"], {"answers": {"q1": {"answers": [text]}}})
                    self.assertNotIn(text, json.dumps([x.events(j), x.status(j), x.result(j)]))
                self.assertEqual(len(x.business(engine)), 1)

    def test_codex_multi_question_and_stale_key(self):
        x = self.x
        fields = [
            {"id": "a", "header": "Color", "question": "Which?", "options": [{"label": "Blue", "description": "Ocean"}]},
            {"id": "b", "header": "Reason", "question": "Why?", "options": None},
        ]
        j = x.job("codex", x.script({"question": {"questions": fields}}, {"question": {}}, {"say": "ok"}))
        q, = x.wait_state(j, {"waiting_permission"})["pending_requests"]
        self.assertEqual(q["fields"][0]["options"][0]["id"], "Blue")
        for bad in ("broken", '{"a":"Blue"}', '{"a":"Red","b":"reason"}', '{"a":"Blue","b":true}',
                    '{"a":"Blue","b":"first","b":"second"}'):
            self.assertError(self.answer("codex", j, q["key"], bad), "invalid_argument")
        data = '{"a":"Blue","b":"reason"}'
        self.assertEqual(self.answer("codex", j, q["key"], data).rc, 0)
        x.wait_for(lambda: any(p["key"] != q["key"] for p in x.status(j)["pending_requests"]))
        q2, = x.status(j)["pending_requests"]
        self.assertError(self.answer("codex", j, q["key"], data, "stale"), "wrong_target")
        self.assertEqual(self.answer("codex", j, q2["key"], "yes", "next").rc, 0)
        x.wait_state(j, {"completed"})
        sent = x.controls("codex", "item/tool/requestUserInput:answer")
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["answer"], {"answers": {"a": {"answers": ["Blue"]}, "b": {"answers": ["reason"]}}})

    def test_agy_native_form_returns_selected_ids_in_the_same_prompt(self):
        x = self.x
        choice = {"type": "string", "title": "Color", "oneOf": [
            {"const": "1", "title": "Blue"}, {"const": "2", "title": "Green"},
        ]}
        props = {"q1": choice, "q1_other": {"type": "string", "title": "Other"}}
        for values in ({"q1": "2"}, {"q1": "1", "q2": "2"}):
            if "q2" in values:
                props["q2"] = dict(choice, title="Second color")
            form = {"type": "object", "properties": props}
            j = x.job("agy", x.script({"question": {"form": form}}, {"say": "done"}))
            w = x.cli("wait", j, "--timeout", "5", "--json")
            self.assertEqual(w.data["reason"], "input_required")
            q, = w.data["jobs"][0]["pending_requests"]
            self.assertTrue(q["answerable"])
            self.assertEqual([f["id"] for f in q["fields"]], list(values))
            self.assertEqual(q["fields"][0]["options"][0], {"id": "1", "label": "Blue"})
            self.assertFalse(q["fields"][0]["allow_text"])
            self.assertError(self.answer("agy", j, q["key"], "Blue", "bad-" + j), "invalid_argument")
            text = json.dumps(values) if len(values) > 1 else values["q1"]
            response = self.answer("agy", j, q["key"], text, "choose-" + j)
            self.assertEqual(response.data["effect"], "answered")
            x.wait_state(j, {"completed"})
            result = x.result(j)
            self.assertEqual(result["business_inputs"], 1)
            self.assertEqual(result["completeness"], "complete")
            self.assertEqual(result["permissions"][0]["outcome"], "answered")
            sent = x.controls("agy", "elicitation/create:answer")[-1]
            self.assertEqual(sent["answer"], {"action": "accept", "content": values})

    def test_agy_other_tools_and_unsupported_forms_cannot_be_answered(self):
        x = self.x
        choice = {"type": "string", "title": "Color", "oneOf": [{"const": "1", "title": "Blue"}]}
        for tool, prop in (
            ("other_tool", choice), ("ask_question", {"type": "string", "title": "Private field"}),
            ("ask_question", dict(choice, isSecret=True)), ("ask_question", dict(choice, oneOf=choice["oneOf"] * 2)),
        ):
            form = {"type": "object", "properties": {"q1": prop}}
            j = x.job("agy", x.script({"question": {"form": form, "tool": tool}}))
            q, = x.wait_state(j, {"waiting_permission"})["pending_requests"]
            self.assertFalse(q["answerable"])
            self.assertEqual(q["fields"], [])
            self.assertError(self.answer("agy", j, q["key"], "1", "bad-" + j), "wrong_target")
            x.cli("cancel", j, "--json")
            x.wait_state(j, {"cancelled"})
            self.assertEqual(x.controls("agy", "elicitation/create:answer")[-1]["answer"], {"action": "cancel"})
            self.assertNotIn("Private field", json.dumps([x.events(j), x.result(j)]))

    def test_no_permission_grant_or_secret_response_via_answer(self):
        x = self.x
        secret = {"id": "token", "question": "sensitive-question", "isSecret": True, "header": "Secret"}
        for engine, step in (
            ("agy", {"permission": {}}), ("codex", {"permission": {}}),
            ("codex", {"question": {"questions": [secret]}}),
        ):
            j = x.job(engine, x.script(step))
            q, = x.wait_state(j, {"waiting_permission"})["pending_requests"]
            self.assertFalse(q["answerable"])
            self.assertNotIn("sensitive-question", json.dumps([q, x.events(j)]))
            self.assertError(self.answer(engine, j, q["key"], "allow", "no-" + j), "wrong_target")
            self.assertEqual(x.status(j)["state"], "waiting_permission")
            x.cli("cancel", j, "--json")
            x.wait_state(j, {"cancelled"})

    def test_resolved_question_before_start_response_stays_resolved(self):
        x = self.x
        gate = x.gate("next-question")
        j = x.job("codex", x.script({"ask_before_ack": True, "resolve_before_ack": True},
                                   {"wait_gate": str(gate)}, {"question": {"text": "Still open?"}}, {"say": "ok"}))
        x.wait_event(j, "native.turn_started")
        self.assertEqual(x.status(j)["pending_requests"], [])
        self.assertEqual(x.cli("wait", j, "--timeout", "0", "--json").data["reason"], "timeout")
        self.assertFalse(any(e["kind"] == "permission.requested" for e in x.events(j)))
        x.release(gate, "go")
        q, = x.wait_state(j, {"waiting_permission"})["pending_requests"]
        self.assertEqual(q["fields"][0]["question"], "Still open?")
        self.assertEqual(self.answer("codex", j, q["key"], "yes").rc, 0)
        x.wait_state(j, {"completed"})
        self.assertEqual(len(x.controls("codex", "item/tool/requestUserInput:answer")), 1)

    def test_conflicting_answer_sources_leave_question_open(self):
        x = self.x
        j = x.job("agy", x.script({"question": {}}, {"say": "ok"}))
        q, = x.wait_state(j, {"waiting_permission"})["pending_requests"]
        self.assertError(self.answer("agy", j, q["key"], "a", extra=("--prompt", "b")), "invalid_argument", 2)
        self.assertEqual(x.status(j)["pending_requests"], [q])
        self.assertEqual(self.answer("agy", j, q["key"], "b").rc, 0)
        x.wait_state(j, {"completed"})
        sent, = x.controls("agy", "session/request_permission:answer")
        self.assertEqual(sent["outcome"]["optionId"], "b")

    def test_question_before_start_response_and_explicit_takeover(self):
        x = self.x
        j = x.job("codex", x.script({"ask_before_ack": True}, {"say": "done"}))
        st = x.wait_state(j, {"waiting_permission", "cancelled", "failed"})
        self.assertEqual(st["state"], "waiting_permission")
        q, = st["pending_requests"]
        res = self.answer("codex", j, q["key"], "blue", "take", "B", extra=("--take-control", "--expect-epoch", "1"))
        self.assertEqual(res.rc, 0, res.stderr)
        self.assertEqual(x.wait_state(j, {"completed"})["controller"], {"id": "B", "epoch": 2})
        self.assertEqual(len(x.controls("codex", "item/tool/requestUserInput:answer")), 1)

    def test_racing_replies_send_only_once(self):
        x = self.x
        j = x.job("agy", x.script({"question": {}}, {"say": "done"}))
        q, = x.wait_state(j, {"waiting_permission"})["pending_requests"]
        def race(choice):
            return x.popen_cli("submit", "agy", "--respond", j, "--question-key", q["key"],
                               "--prompt", choice, "--request-id", "try-" + choice, "--json")
        attempts = [race("a"), race("b")]
        for child in attempts:
            child.communicate(timeout=8)
        self.assertCountEqual([p.returncode for p in attempts], [0, 4])
        x.wait_state(j, {"completed"})
        self.assertEqual(len(x.controls("agy", "session/request_permission:answer")), 1)


class CodexQuestionProfile(XBTestCase):
    config = {"engines": {"codex": {"thread": {"config": {
        "features.code_mode.excluded_tool_namespaces": ["existing"], "unrelated": "keep",
    }}}}}

    def test_same_native_thread_keeps_binding_across_builtin_profiles(self):
        x = self.x
        for original, other in (("questions", "default"), ("default", "questions")):
            with self.subTest(original=original):
                j = x.job("codex", "first", extra=("--profile", original))
                st = x.wait_state(j, {"completed"})
                tid = st["native_session_id"]
                target = ("--native-session", tid, "--route", "direct")
                conflict = x.submit("codex", "second", client="other", extra=(*target, "--profile", other),
                                    expect_ok=False)
                self.assertError(conflict, "binding_mismatch")
                same = x.submit("codex", "second", client="other", extra=(*target, "--profile", original),
                                expect_ok=False)
                self.assertError(same, "not_controller")
                self.assertEqual(len(x.business("codex", tid)), 1)

    def test_native_question_settings_are_opt_in_and_survive_resume(self):
        x = self.x
        profile = ("--profile", "questions", "--route", "direct")
        plan = x.cli("doctor", "codex", "--profile", "questions", "--plan", "respond", "--json")
        self.assertEqual(plan.data["engines"]["codex"]["profile"], "questions")
        first = x.job("codex", "one", extra=profile)
        st = x.wait_state(first, {"completed"})
        self.assertEqual(st["profile"], "questions")
        self.assertEqual(x.cli("submit", "codex", "--release", first, "--json").data["effect"], "detached")
        second = x.job("codex", "two", extra=(*profile, "--resume", first))
        self.assertEqual(x.wait_state(second, {"completed"})["native_session_id"], st["native_session_id"])
        default = x.job("codex", "default")
        x.wait_state(default, {"completed"})
        settings = [r["config"] for r in x.sim_log("codex") if r["method"] in ("thread/start", "thread/resume")]
        expected = {
            "features.default_mode_request_user_input": True,
            "features.code_mode.excluded_tool_namespaces": ["existing", "message_user"], "unrelated": "keep",
        }
        self.assertEqual(settings, [expected, expected, self.config["engines"]["codex"]["thread"]["config"]])


class CustomQuestionProfile(XBTestCase):
    config = {"engines": {"codex": {"profiles": {"questions": {"thread": {"config": {"custom": True}}}}}}}

    def test_existing_named_profile_wins(self):
        x = self.x
        j = x.job("codex", "custom", extra=("--profile", "questions"))
        x.wait_state(j, {"completed"})
        opened, = [r for r in x.sim_log("codex") if r["method"] == "thread/start"]
        self.assertEqual(opened["config"], {"custom": True})


class WaitForJobs(XBTestCase):
    def test_watch_rejects_invalid_socket_timeouts_as_json(self):
        x = self.x
        j = x.job("codex", "probe")
        x.wait_state(j, {"completed"})
        for seconds in ("0", "-1", "nan", "inf", "1e25"):
            with self.subTest(seconds=seconds):
                result = x.cli("watch", j, "--timeout", seconds, "--jsonl")
                self.assertError(result, "invalid_argument", 2)
        self.assertEqual(x.cli("watch", j, "--no-follow", "--jsonl").data["reason"], "terminal")

    def test_waiting_only_for_a_followup_reports_earlier_question(self):
        x = self.x
        gate = x.gate("ask")
        first = x.job("codex", x.script({"tool": {"wait_file": str(gate)}}, {"question": {}}, {"say": "done"}))
        x.wait_state(first, {"running"})
        second = x.job("codex", "next", extra=("--resume", first))
        self.assertIsNone(x.status(second)["blocked_by"])
        waiter = x.popen_cli("wait", second, "--timeout", "5", "--json")
        x.release(gate, "ok")
        reply, _ = waiter.communicate(timeout=8)
        result = json.loads(reply)
        self.assertEqual(result["reason"], "blocked")
        self.assertEqual(result["jobs"][0]["blocked_by"], first)
        self.assertIn(first, result["jobs"][0]["next"])
        x.cli("cancel", first, "--json")
        self.assertEqual(x.cli("wait", second, "--json", "--timeout", "5").data["ready"], [second])

    def test_any_all_and_timeout_are_read_only(self):
        x = self.x
        gate = x.gate("waiting")
        slow = x.job("agy", x.script({"tool": {"wait_file": str(gate)}}, {"say": "end"}))
        x.wait_state(slow, {"running"})
        fast = x.job("codex", "fast")
        any_result = x.cli("wait", slow, fast, "--any", "--json", "--timeout", "5", client="observer")
        self.assertEqual(any_result.rc, 0, any_result.stderr)
        self.assertEqual(any_result.data["ready"], [fast])
        limit = x.cli("wait", fast, slow, "--all", "--timeout", "0.1", "--json")
        self.assertEqual(limit.rc, 10)
        self.assertEqual(limit.data["reason"], "timeout")
        waiter = x.popen_cli("wait", fast, slow, "--all", "--json", "--timeout", "5")
        time.sleep(0.25)
        self.assertIsNone(waiter.poll())
        x.release(gate, "ok")
        out, err = waiter.communicate(timeout=8)
        self.assertEqual(waiter.returncode, 0, err)
        self.assertEqual(json.loads(out)["ready"], [fast, slow])
        self.assertEqual(x.status(slow)["controller"]["id"], "client-a")
        self.assertError(x.cli("wait", fast, "nonexistent", "--json"), "not_found")
        self.assertError(x.cli("wait", fast, "--timeout", "-1", "--json"), "invalid_argument")
        x.stop_service()
        self.assertEqual(x.cli("wait", slow, fast, "--all", "--json").data["reason"], "terminal")
        self.assertFalse(x.socket_ok())

    def test_all_returns_on_question_and_unknown(self):
        x = self.x
        j = x.job("codex", x.script({"question": {"text": "which?"}}))
        other = x.job("agy", x.script({"say": "start"}, {"wait_cancel": True}))
        wait = x.cli("wait", j, other, "--all", "--timeout", "5", "--json")
        self.assertEqual(wait.rc, 10, wait.stderr)
        self.assertEqual(wait.data["reason"], "input_required")
        self.assertEqual(wait.data["attention"], [j])
        self.assertEqual(wait.data["jobs"][0]["pending_requests"][0]["fields"][0]["question"], "which?")
        lost = x.job("codex", x.script({"say": "before"}, {"exit": 3}))
        wait = x.cli("wait", other, lost, "--all", "--timeout", "5", "--json")
        self.assertEqual(wait.rc, 8)
        self.assertEqual(wait.data["reason"], "unknown")
        self.assertEqual(wait.data["attention"], [lost])
        for job in (j, other):
            x.cli("cancel", job, "--json")
            x.wait_state(job, {"cancelled"})


class DirectOwnership(XBTestCase):
    def test_agy_no_model_diagnostic_is_not_a_successful_answer(self):
        x = self.x
        warning = "⚠ failed to construct executor: plan model not specified; you must specify a valid model"
        j = x.job("agy", x.script({"say": "\n" + warning + "\n"}))
        st = x.wait_state(j, {"completed", "failed"})
        self.assertEqual(st["state"], "failed")
        self.assertEqual(st["delivery"], "acknowledged")
        result = x.result(j)
        self.assertEqual(result["error"]["code"], "engine_unavailable")
        self.assertEqual(result["completeness"], "missing")
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertIsNone(result["text"])
        self.assertTrue(any(warning in e["data"]["text"] for e in x.events(j) if e["kind"] == "message.delta"))
        self.assertError(x.submit("codex", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
        for steps in (({"say": "原始错误：" + warning},), ({"usage": True}, {"say": warning})):
            quoted = x.job("agy", x.script(*steps))
            x.wait_state(quoted, {"completed"})
            self.assertEqual(x.result(quoted)["text"], steps[-1]["say"])

    def test_acp_resume_reapplies_bound_model_without_a_fresh_catalog(self):
        x = self.x
        a = x.job("agy", "first", extra=("--model", "sim-agy"))
        first = x.wait_state(a, {"completed"})
        b = x.job("agy", "second", extra=("--resume", a))
        end = x.wait_state(b, {"completed", "failed"})
        self.assertEqual(end["state"], "completed")
        self.assertEqual(end["native_session_id"], first["native_session_id"])
        self.assertEqual([r["model"] for r in x.sim_log("agy") if r["method"] == "session/set_model"], ["sim-agy"] * 2)

    def test_transfer_before_turn_id_discards_deferred_cancel(self):
        x = self.x
        ack = x.gate("ack")
        gate = x.gate("finish")
        j = x.job("codex", x.script({"ack_gate": str(ack)}, {"tool": {"wait_file": str(gate)}}, {"say": "A"}))
        x.wait_state(j, {"dispatching"})
        self.assertEqual(x.cli("cancel", j, "--json").data["effect"], "requested")
        x.wait_event(j, "cancel.deferred")
        b = x.job("codex", "B", client="new", extra=("--resume", j, "--take-control", "--expect-epoch", "1"))
        self.assertEqual(x.status(j)["cancel"], "rejected_stale")
        x.release(ack, "ok")
        x.wait_event(j, "delivery.acknowledged")
        x.release(gate, "ok")
        status = x.wait_state(j, {"completed", "cancelled"})
        self.assertEqual(status["state"], "completed")
        self.assertFalse(x.controls("codex", "turn/interrupt"))
        self.assertNotIn("cancel.sent", [e["kind"] for e in x.events(j)])
        x.wait_state(b, {"completed"})

    def test_deferred_cancel_still_works_for_current_controller(self):
        x = self.x
        ack = x.gate("ack")
        j = x.job("codex", x.script({"ack_gate": str(ack)}, {"wait_cancel": True}))
        x.wait_state(j, {"dispatching"})
        x.cli("cancel", j, "--json")
        x.wait_event(j, "cancel.deferred")
        x.release(ack, "ok")
        self.assertEqual(x.wait_state(j, {"cancelled"})["cancel"], "confirmed")
        self.assertEqual(len(x.controls("codex", "turn/interrupt")), 1)

    def test_acp_late_text_cannot_enter_next_job_or_handoff(self):
        x = self.x
        gate = x.gate("late")
        first = x.job("agy", x.script({"say": "A"}, {"stop_early": "end_turn"}, {"wait_gate": str(gate)}, {"say": "LATE"}))
        a = x.wait_state(first, {"completed"})
        second = x.job("agy", x.script({"say": "B"}, {"wait_gate": str(gate)}, {"sleep": 0.15}, {"say": "2"}), extra=("--resume", first))
        x.wait_state(second, {"running"})
        x.release(gate, "ok")
        b = x.wait_state(second, {"completed"})
        self.assertEqual(a["native_session_id"], b["native_session_id"])
        self.assertEqual(x.result(second)["text"], "B2")
        handoff = x.job("codex", "check", extra=("--handoff", second))
        x.wait_state(handoff, {"completed"})
        self.assertNotIn("LATE", x.business("codex")[0]["text"])
        self.assertNotEqual(x.business("agy")[0]["pid"], x.business("agy")[1]["pid"])

    def test_codex_message_phases_live_and_reconciled(self):
        x = self.x
        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                def run(*steps):
                    j = x.job("codex", x.script({"hidden": hidden}, *steps))
                    x.wait_state(j, {"completed"})
                    return j, x.result(j)

                commentary = {"say": "working", "phase": "commentary"}
                partial = {"say": "interim", "phase": "partial_answer"}
                final = {"say": "done", "phase": "final_answer"}
                j, result = run(commentary)
                self.assertIsNone(result["text"])
                self.assertEqual(result["completeness"], "missing")
                self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
                j, result = run(partial, commentary)
                self.assertEqual(result["text"], "interim")
                self.assertEqual(result["completeness"], "partial")
                self.assertIn("partial_answer", result["gaps"])
                self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
                _, result = run(commentary, partial, final, commentary)
                self.assertEqual(result["text"], "done")
                self.assertEqual(result["completeness"], "complete")

    def test_denied_socket_never_reports_an_offline_service(self):
        x = self.x
        j = x.job("codex", x.script({"wait_cancel": True}))
        x.wait_state(j, {"running"})
        for action in ("status", "watch", "wait", "result"):
            with self.subTest(action=action), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                denied = PermissionError(errno.EACCES, "Permission denied")
                with patch.object(socket.socket, "connect", side_effect=denied):
                    rc = cli.main(["--home", str(x.home), action, j, "--jsonl" if action == "watch" else "--json"])
                self.assertEqual(rc, 3)
                error = json.loads(out.getvalue())["error"]
                self.assertEqual(error["code"], "service_unavailable")
                self.assertFalse(error["retryable"])
                self.assertIn("AF_UNIX", error["next"])
        self.assertEqual(x.status(j)["state"], "running")
        x.cli("cancel", j, "--json")
        x.wait_state(j, {"cancelled"})

    def test_offline_watch_advises_restarting_service(self):
        x = self.x
        j = x.job("codex", x.script({"wait_cancel": True}))
        x.wait_state(j, {"running"})
        x.service.kill()
        x.service.wait(5)
        watch = x.cli("watch", j, "--jsonl")
        self.assertEqual(watch.data["reason"], "service_not_running")
        self.assertIn("service start", watch.data["next"])
        self.assertIn("service start", x.status(j)["next"])
        wait = x.cli("wait", j, "--json")
        self.assertEqual((wait.rc, wait.data["reason"]), (10, "service_not_running"))
        self.assertFalse(x.socket_ok())
        x.start_service()
        self.assertEqual(x.status(j)["state"], "outcome_unknown")


class SharedAcp(XBTestCase):
    config = {"engines": {"agy": {"process_mode": "shared"}}}

    def test_refresh_preserves_other_active_session_on_shared_host(self):
        x = self.x
        gate = x.gate("sibling")
        sibling = x.job("agy", x.script({"say": "S"}, {"wait_gate": str(gate)}, {"say": "1"}))
        x.wait_state(sibling, {"running"})
        parent = x.job("agy", "first", cwd=x.ws["ws2"])
        st = x.wait_state(parent, {"completed"})
        child = x.job("agy", "second", extra=("--resume", parent))
        self.assertEqual(x.wait_state(child, {"completed"})["native_session_id"], st["native_session_id"])
        self.assertEqual(x.status(sibling)["state"], "running")
        x.release(gate, "ok")
        x.wait_state(sibling, {"completed"})
        self.assertEqual(x.result(sibling)["text"], "S1")
        a, b, c = x.business("agy")
        self.assertEqual(a["pid"], b["pid"])
        self.assertNotEqual(b["pid"], c["pid"])


class SessionTargets(XBTestCase):
    autostart = False
    fields = ("handoff", "resume", "fork", "native_session")

    def test_blank_target_does_not_start_service_or_submit_to_cwd(self):
        x = self.x
        for key in self.fields:
            flag = "--" + key.replace("_", "-")
            for value in ("", " \t"):
                with self.subTest(flag=flag, value=value):
                    r = x.cli("submit", "codex", flag, value, "--cwd", str(x.ws["ws1"]),
                              "--access", "read-only", "--prompt", "check", "--json")
                    self.assertError(r, "invalid_argument", 2)
                    self.assertIn(flag, r.data["error"]["message"])
        self.assertFalse(x.socket_ok())
        self.assertFalse((x.home / "xbridge.db").exists())

    def test_service_rejects_blank_target_before_reserving_request(self):
        x = self.x
        x.start_service()
        client = ServiceClient(Paths(x.home), "client-a", {})
        args = {"engine": "agy", "cwd": str(x.ws["ws1"]), "prompt": "check", "access": "read-only"}
        for op in ("submit", "submit_v2"):
            for key in self.fields:
                with self.subTest(op=op, key=key):
                    with self.assertRaises(XBError) as caught:
                        client.call(op, {**args, "request_id": op + key, key: ""})
                    self.assertEqual(caught.exception.code, "invalid_argument")
        self.assertEqual(x.rows("SELECT job_id FROM jobs"), [])
        self.assertEqual(x.rows("SELECT request_id FROM commands"), [])
        job = x.job("agy", "check", request_id="submit_v2handoff")
        x.wait_state(job, {"completed"})
        self.assertEqual(len(x.business("agy")), 1)


class ForkDependency(XBTestCase):
    config = {"limits": {"max_engine_processes": 1}}
    sim_args = {"agy": ["--no-resume"]}

    def test_cancelled_fork_does_not_dispatch_queued_followup_in_blank_thread(self):
        x = self.x
        parent = x.job("codex", "parent")
        x.wait_state(parent, {"completed"})
        blocker = x.job("agy", x.script({"say": "busy"}, {"wait_cancel": True}))
        x.wait_state(blocker, {"running"})
        fork = x.job("codex", "fork", extra=("--fork", parent))
        x.wait_event(fork, "engine.waiting_capacity")
        follow = x.job("codex", "continue", extra=("--resume", fork))
        x.cli("cancel", fork, "--json")
        x.wait_state(fork, {"cancelled"})
        x.cli("cancel", blocker, "--json")
        st = x.wait_state(follow, {"failed", "rejected", "completed"})
        self.assertEqual(st["delivery"], "not_sent")
        self.assertEqual(st["error"]["code"], "resume_failed")
        self.assertEqual(len(x.business("codex")), 1)

    def test_failed_fork_cannot_be_resumed_as_new(self):
        x = self.x
        parent = x.job("agy", "parent")
        x.wait_state(parent, {"completed"})
        fork = x.job("agy", "fork", extra=("--fork", parent))
        x.wait_state(fork, {"failed"})
        self.assertError(x.submit("agy", "next", extra=("--resume", fork), expect_ok=False), "resume_failed")
        self.assertEqual(len(x.business("agy")), 1)


class CancellationAndInput(XBTestCase):
    autostart = False
    config = {"timeouts": {"cancel_confirm_s": 0.4}, "policy": {"permission_timeout_s": 2}}

    def test_questions_after_unconfirmed_cancel_are_closed_without_an_answer(self):
        x = self.x
        x.start_service()
        for engine in ("codex", "agy"):
            with self.subTest(engine=engine):
                gate = x.gate("ask-" + engine)
                finish = x.gate("finish-" + engine)
                j = x.job(engine, x.script({"say": "start"}, {"ignore_cancel": True}, {"wait_gate": str(gate)},
                                           {"question": {}}, {"wait_gate": str(finish)}, {"say": "end"}))
                x.wait_state(j, {"running"})
                follow = x.job(engine, "next", extra=("--resume", j))
                cancel = ("cancel", j, "--request-id", "cancel-" + engine, "--json")
                self.assertEqual(x.cli(*cancel).data["effect"], "requested")
                x.wait_event(j, "cancel.unconfirmed")
                x.release(gate, "go")
                event = x.wait_event(j, "permission.requested")
                wait = x.cli("wait", j, "--timeout", "1", "--json")
                self.assertEqual((wait.rc, wait.data["reason"]), (10, "blocked"))
                self.assertFalse(any(q["answerable"] for q in wait.data["jobs"][0]["pending_requests"]))
                self.assertNotIn("--respond", x.status(j)["next"])
                answer = x.cli("submit", engine, "--respond", j, "--question-key", event["data"]["key"],
                               "--prompt", "b", "--json")
                self.assertError(answer, "wrong_target")
                self.assertTrue(x.cli(*cancel).data["replayed"])
                self.assertEqual(x.cli("cancel", j, "--json").data["effect"], "already_requested")
                self.assertEqual(x.wait_event(j, "permission.resolved")["data"]["outcome"], "cancel")
                self.assertFalse(x.status(j)["pending_requests"])
                self.assertEqual(x.status(follow)["blocked_by"], j)
                x.release(finish, "done")
                self.assertEqual(x.wait_state(j, {"completed"})["cancel"], "too_late")
                self.assertIn("permission_refused_during_turn", x.result(j)["gaps"])
                x.wait_state(follow, {"completed"})
                replies = [r for r in x.controls(engine) if r["method"].endswith(":answer")]
                self.assertEqual(len(replies), 1)
                if engine == "agy":
                    self.assertEqual(replies[0]["outcome"], {"outcome": "cancelled"})
                else:
                    self.assertIn("error", replies[0]["answer"])
                self.assertEqual(len(x.controls(engine, "session/cancel" if engine == "agy" else "turn/interrupt")), 1)

    def test_late_form_and_permission_are_cancelled_even_with_full_access(self):
        x = self.x
        x.start_service()
        form = {"type": "object", "properties": {"q": {
            "type": "string", "title": "Choose", "oneOf": [{"const": "blue", "title": "Blue"}],
        }}}
        for engine in ("agy", "codex"):
            with self.subTest(engine=engine):
                gate = x.gate("after-stop-" + engine)
                steps = [{"say": "start"}, {"ignore_cancel": True}, {"wait_gate": str(gate)}]
                if engine == "agy":
                    steps.append({"question": {"form": form}})
                j = x.job(engine, x.script(*steps, {"permission": {}}, {"say": "end"}), extra=("--access", "full"))
                x.wait_state(j, {"running"})
                x.cli("cancel", j, "--json")
                x.wait_event(j, "cancel.sent")
                x.release(gate, "go")
                end = x.wait_state(j, {"completed", "cancelled"})
                self.assertFalse(end["pending_requests"])
                self.assertFalse(any(e["kind"] == "permission.auto_allowed" for e in x.events(j)))
                if engine == "agy":
                    form_reply, = x.controls(engine, "elicitation/create:answer")
                    self.assertEqual(form_reply["answer"], {"action": "cancel"})
                    reply, = x.controls(engine, "session/request_permission:answer")
                    self.assertEqual(reply["outcome"], {"outcome": "cancelled"})
                else:
                    reply, = x.controls(engine, "item/commandExecution/requestApproval:answer")
                    self.assertEqual(reply["answer"], {"decision": "cancel"})

    def test_revoked_cancel_does_not_close_the_new_controllers_question(self):
        x = self.x
        x.start_service("delay_cancel_send=1.5")
        j = x.job("codex", x.script({"question": {}}, {"say": "ok"}))
        q, = x.wait_state(j, {"waiting_permission"})["pending_requests"]
        x.cli("cancel", j, "--json")
        pending = x.cli("wait", j, "--timeout", "0", "--json").data
        self.assertEqual(pending["reason"], "timeout")
        self.assertFalse(pending["jobs"][0]["pending_requests"][0]["answerable"])
        follow = x.job("codex", "next", client="B", extra=("--resume", j, "--take-control", "--expect-epoch", "1"))
        self.assertEqual(x.cli("wait", j, "--timeout", "0", "--json").data["reason"], "input_required")
        self.assertTrue(x.status(j)["pending_requests"][0]["answerable"])
        answer = x.cli("submit", "codex", "--respond", j, "--question-key", q["key"],
                       "--prompt", "blue", "--json", client="B")
        self.assertEqual(answer.data["effect"], "answered")
        x.wait_state(follow, {"completed"})
        self.assertFalse(x.controls("codex", "turn/interrupt"))


class CodexPermissionRecovery(XBTestCase):
    autostart = False
    config = {"policy": {"permission": "reject"}, "timeouts": {"queue_poll_s": 0.06, "queue_missing_s": 0.5}}

    def recover(self, job):
        x = self.x
        self.assertEqual(x.service.wait(8), 86)
        x.start_service()
        unknown = x.status(job)
        self.assertEqual(unknown["state"], "outcome_unknown")
        self.assertEqual(x.cli("submit", "codex", "--reconcile", job, "--json").data["effect"], "reconciling")
        done = x.wait_state(job, {"completed"})
        self.assertEqual(done["attempt_id"], unknown["attempt_id"])
        self.assertFalse(done["pending_requests"])
        result = x.result(job)
        self.assertEqual(result["evidence"]["source"], "reconcile")
        return result

    def finish_while_stopped(self, job, gate):
        """只暂停服务，让独立执行器写完原生历史。第一次核对时再中断一次。"""
        x = self.x
        history = x.sim_state["codex"] / "sessions" / (x.status(job)["native_session_id"] + ".json")
        self.assertFalse(json.loads(history.read_text())["turns"])
        x.service.send_signal(signal.SIGSTOP)
        try:
            _, status = os.waitpid(x.service.pid, os.WUNTRACED)
            self.assertTrue(os.WIFSTOPPED(status))
            x.release(gate, "finish")
            turns = x.wait_for(lambda: json.loads(history.read_text())["turns"], timeout=5)
            self.assertEqual(turns[-1]["status"], "completed")
        finally:
            x.service.kill()
            x.service.wait(8)
        x.start_service("crash_before_terminal_commit")
        self.assertEqual(x.cli("submit", "codex", "--reconcile", job, "--json").data["effect"], "reconciling")
        return self.recover(job)

    def test_missing_question_decision_cannot_authorize_handoff(self):
        x = self.x
        for action in ("cancel", "answer"):
            with self.subTest(action=action):
                x.stop_service()
                x.start_service("store_fail_event=permission.resolved")
                gate = x.gate(action)
                j = x.job("codex", x.script({"ignore_cancel": True}, {"question": {}},
                                            {"wait_gate": str(gate)}, {"say": "unverified"}))
                q, = x.wait_state(j, {"waiting_permission"})["pending_requests"]
                if action == "cancel":
                    self.assertEqual(x.cli("cancel", j, "--json").data["effect"], "requested")
                else:
                    reply = x.cli("submit", "codex", "--respond", j, "--question-key", q["key"], "--prompt", "yes", "--json")
                    self.assertError(reply, "storage_failure")
                x.wait_for(lambda: x.status(j)["service"]["storage"] == "failed")
                result = self.finish_while_stopped(j, gate)
                self.assertEqual(result["permissions"][0]["outcome"], "pending")
                self.assertEqual(result["text"], "unverified")
                self.assertEqual(result["completeness"], "partial")
                self.assertIn("permission_unresolved", result["gaps"])
                self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertEqual(len(x.business("codex")), 2)
        self.assertEqual(len(x.controls("codex", "item/tool/requestUserInput:answer")), 2)
        self.assertFalse(x.business("agy"))

    def test_storage_failure_stops_unrecorded_automatic_replies(self):
        x = self.x
        for event in ("auto_rejected", "auto_allowed", "requested"):
            with self.subTest(event=event):
                x.stop_service()
                x.start_service("store_fail_event=permission." + event)
                gate = x.gate(event)
                late = event == "requested"
                prompt = x.script({"ignore_cancel": True}, {"wait_gate": str(gate)},
                                  {"question": {}} if late else {"permission": {}}, {"say": "unverified"})
                j = x.job("codex", prompt, extra=("--access", "full" if event == "auto_allowed" else "read-only"))
                sid = x.wait_state(j, {"running"})["native_session_id"]
                if late:
                    x.cli("cancel", j, "--json")
                    x.wait_event(j, "cancel.sent")
                x.release(gate, "go")
                x.wait_for(lambda: x.status(j)["service"]["storage"] == "failed")
                self.assertError(x.submit("agy", "blocked", expect_ok=False), "storage_failure")
                x.service.kill()
                x.service.wait(8)
                x.start_service()
                self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
                done = x.wait_state(j, {"outcome_unknown", "completed"})
                self.assertFalse([r for r in x.controls("codex") if r["session"] == sid and r["method"].endswith(":answer")])
                self.assertEqual(done["state"], "outcome_unknown")
                self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertEqual(len(x.business("codex")), 3)
        self.assertFalse(x.business("agy"))

    def test_unfinished_tool_after_answer_needs_matching_completion(self):
        x = self.x
        for finished in (False, True):
            with self.subTest(finished=finished):
                x.stop_service()
                x.start_service()
                gate = x.gate(f"tool-{finished}")
                steps = [{"tool_open": {"id": "build"}}, {"question": {}}, {"wait_gate": str(gate)},
                         {"tool": {"id": "other", "value": "done"}}]
                if finished:
                    steps.append({"tool_finish": {"id": "build", "value": "done"}})
                j = x.job("codex", x.script(*steps, {"say": "report"}))
                q, = x.wait_state(j, {"waiting_permission"})["pending_requests"]
                reply = x.cli("submit", "codex", "--respond", j, "--question-key", q["key"], "--prompt", "go", "--json")
                self.assertEqual(reply.data["effect"], "answered")
                result = self.finish_while_stopped(j, gate)
                self.assertEqual(result["completeness"], "complete" if finished else "partial")
                self.assertEqual(result["gaps"], [] if finished else ["tool_calls_unfinished"])
                target = x.submit("agy", "check", extra=("--handoff", j), expect_ok=finished)
                if finished:
                    x.wait_state(target.data["job_id"], {"completed"})
                else:
                    self.assertError(target, "wrong_target")
        self.assertEqual(len(x.business("codex")), 2)
        self.assertEqual(len(x.business("agy")), 1)

    def test_native_tool_evidence_without_a_persisted_start(self):
        x = self.x
        build = {"type": "mcpToolCall", "id": "build", "status": "inProgress"}
        done = {**build, "status": "completed"}
        cases = [
            ("paused", [build], False),
            ("write_failed", [build], False),
            ("mixed", [done, {**build, "id": "lint"}], False),
            ("other_kind", [build, {**done, "type": "commandExecution"}], False),
            ("finished", [build, done], True),
            ("stale_snapshot", [done, build], True),
            ("unknown", [{**build, "status": "futureState"}, {**build, "type": "plan"}], True),
            ("plain", [], True),
        ]
        for mode, items, complete in cases:
            with self.subTest(mode=mode):
                x.stop_service()
                failed = mode == "write_failed"
                x.start_service("store_fail_event=item.started" if failed else None)
                gate = x.gate(mode)
                steps = [{"wait_gate": str(gate)}]
                if mode == "paused":
                    steps.append({"tool_open": {"id": "build"}})
                elif failed:
                    steps.insert(0, {"tool_open": {"id": "build"}})
                steps.extend({"native_item": item, "terminal_only": True} for item in items)
                j = x.job("codex", x.script(*steps, {"say": "report", "phase": "final_answer"}))
                x.wait_state(j, {"running"})
                if failed:
                    x.wait_for(lambda: x.status(j)["service"]["storage"] == "failed")
                result = self.finish_while_stopped(j, gate)
                self.assertFalse(any(e["kind"] == "item.started" for e in x.events(j)))
                self.assertEqual(result["text"], "report")
                self.assertEqual(result["completeness"], "complete" if complete else "partial")
                self.assertEqual(result["gaps"], [] if complete else ["tool_calls_unfinished"])
                target = x.submit("agy", "check", extra=("--handoff", j), expect_ok=complete)
                if complete:
                    x.wait_state(target.data["job_id"], {"completed"})
                else:
                    self.assertError(target, "wrong_target")
        self.assertEqual(len(x.business("codex")), len(cases))
        self.assertEqual(len(x.business("agy")), sum(complete for _, _, complete in cases))

    def test_tool_status_from_terminal_or_readback(self):
        x = self.x
        x.start_service()
        for hidden in (False, True):
            for finished in (False, True):
                with self.subTest(hidden=hidden, finished=finished):
                    item = {"type": "mcpToolCall", "id": "build", "status": "completed" if finished else "inProgress"}
                    steps = [{"hidden": hidden}]
                    if finished:
                        steps.append({"tool_open": {"id": "build"}})
                    steps.extend([{"native_item": item, "terminal_only": True}, {"say": "report"}])
                    j = x.job("codex", x.script(*steps))
                    x.wait_state(j, {"completed"})
                    result = x.result(j)
                    self.assertEqual(result["evidence"]["source"], "reconcile" if hidden else "live")
                    self.assertEqual(result["gaps"], [] if finished else ["tool_calls_unfinished"])
                    if hidden:
                        event = x.wait_event(j, "result.reconciled")
                        self.assertEqual(event["data"], {"method": "thread/read", "items": 3})
                    if finished:
                        self.assertEqual(result["tools"][0]["status"], "completed")
                    else:
                        self.assertError(x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")

    def test_distinct_tool_types_with_one_id_survive_readback_and_restart(self):
        x = self.x
        x.start_service()
        command = {"type": "commandExecution", "id": "build", "command": "check", "status": "completed"}
        for readback in (False, True):
            for restart in (False, True):
                with self.subTest(readback=readback, restart=restart):
                    gate = x.gate(f"tools-{readback}-{restart}")
                    final = {"type": "agentMessage", "phase": "final_answer", "text": "report"}
                    prompt = x.script(
                        {"empty_items": readback}, {"tool_open": {"id": "build", "title": "compile"}},
                        {"native_item": command}, {"wait_gate": str(gate)},
                        {"native_item": final, "terminal_only": True} if readback else {"say": "report"},
                    )
                    j = x.job("codex", prompt)
                    x.wait_event(j, "item.completed", lambda e: e["data"]["type"] == "commandExecution")
                    if restart:
                        result = self.finish_while_stopped(j, gate)
                    else:
                        x.release(gate, "go")
                        x.wait_state(j, {"completed"})
                        result = x.result(j)
                    self.assertEqual(result["evidence"]["source"], "reconcile" if restart or readback else "live")
                    self.assertEqual(result["text"], "report")
                    self.assertEqual(result["completeness"], "partial")
                    self.assertEqual(result["gaps"], ["tool_calls_unfinished"])
                    self.assertEqual(
                        [(t["kind"], t["id"], t["title"], t["status"]) for t in result["tools"]],
                        [("mcpToolCall", "build", "compile", "inProgress"),
                         ("commandExecution", "build", "check", "completed")],
                    )
                    self.assertError(x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertEqual(len(x.business("codex")), 4)
        self.assertFalse(x.business("agy"))

    def test_reconcile_preserves_explicit_tool_status_across_summary_versions(self):
        x = self.x
        agent = {"type": "collabAgentToolCall", "id": "same", "tool": "wait", "senderThreadId": "sender",
                 "receiverThreadIds": ["receiver"], "agentsStates": {}}
        image = {"type": "imageGeneration", "id": "same"}
        for legacy in (False, True):
            for statuses in (("interrupted", "failed"), ("inProgress", "completed"), ("completed", "inProgress")):
                with self.subTest(legacy=legacy, statuses=statuses):
                    x.stop_service()
                    x.start_service("crash_before_terminal_commit")
                    items = [{**agent, "status": statuses[0]}, {**image, "status": statuses[1]}]
                    j = x.job("codex", x.script(*[{"native_item": item} for item in items], {"say": "report"}))
                    self.assertEqual(x.service.wait(8), 86)
                    events = [e for e in x.events(j) if e["kind"] == "item.completed" and e["data"]["id"] == "same"]
                    if legacy:
                        # 旧版这两类事件只留类型和 ID。只在本次临时库中还原旧摘要。
                        with closing(sqlite3.connect(x.home / "xbridge.db")) as db, db:
                            for event in events:
                                data = {k: event["data"][k] for k in ("type", "id")}
                                db.execute("UPDATE events SET data=? WHERE job_id=? AND seq=?",
                                           (json.dumps(data), j, event["seq"]))
                    result = self.recover(j)
                    self.assertEqual(tuple(t["status"] for t in result["tools"]), statuses)
                    if not legacy:
                        self.assertEqual(tuple(e["data"].get("status") for e in events), statuses)
                    complete = "inProgress" not in statuses
                    self.assertEqual(result["completeness"], "complete" if complete else "partial")
                    self.assertEqual(result["gaps"], [] if complete else ["tool_calls_unfinished"])
                    target = x.submit("agy", "check", extra=("--handoff", j), expect_ok=complete)
                    if complete:
                        x.wait_state(target.data["job_id"], {"completed"})
                    else:
                        self.assertError(target, "wrong_target")
        self.assertEqual(len(x.business("codex")), 6)
        self.assertEqual(len(x.business("agy")), 2)

    def test_only_matching_tool_can_finish_or_replace_its_content(self):
        x = self.x
        x.start_service()
        opened = {"tool_open": {"id": "build", "title": "compile"}}
        command = {"native_item": {"type": "commandExecution", "id": "build", "status": "completed"}}
        snapshot = {"native_item": {"type": "mcpToolCall", "id": "build", "status": "completed"}, "terminal_only": True}
        dynamic = {"native_item": {"type": "dynamicToolCall", "id": "build", "tool": "review", "status": "completed",
                                   "result": {"content": [{"type": "text", "text": "feedback"}]}}}
        for steps, expected, complete in [
            ([opened, {"tool_finish": {"id": "lint"}}],
             [("mcpToolCall", "build", "inProgress", None), ("mcpToolCall", "lint", "completed", None)], False),
            ([command, opened, snapshot],
             [("commandExecution", "build", "completed", None), ("mcpToolCall", "build", "completed", None)], True),
            ([opened, {"tool_finish": {"id": "build", "value": "compiled"}}, dynamic],
             [("mcpToolCall", "build", "completed", "compiled"), ("dynamicToolCall", "build", "completed", "feedback")], True),
        ]:
            with self.subTest(expected=expected):
                j = x.job("codex", x.script(*steps, {"say": "report"}))
                x.wait_state(j, {"completed"})
                result = x.result(j)
                self.assertEqual([(t["kind"], t["id"], t["status"], t.get("content")) for t in result["tools"]], expected)
                self.assertEqual(result["completeness"], "complete" if complete else "partial")
                target = x.submit("agy", "review", extra=("--handoff", j), expect_ok=complete)
                if complete:
                    x.wait_state(target.data["job_id"], {"completed"})
                else:
                    self.assertError(target, "wrong_target")
        self.assertEqual(len(x.business("agy")), 2)

    def test_cancelled_question_and_normal_followups_keep_their_own_outcomes(self):
        x = self.x
        previous = None
        for mode in ("cancel", "answer", "late_cancel"):
            with self.subTest(mode=mode):
                x.stop_service()
                x.start_service("crash_before_terminal_commit")
                gate = x.gate(mode)
                prompt = x.script({"ignore_cancel": True}, {"question": {}}, {"wait_gate": str(gate)}, {"say": mode})
                j = x.job("codex", prompt, extra=("--resume", previous) if previous else ())
                pending = x.wait_state(j, {"waiting_permission"})
                if previous:
                    self.assertEqual(pending["native_session_id"], x.status(previous)["native_session_id"])
                previous = j
                key = pending["pending_requests"][0]["key"]
                if mode != "cancel":
                    reply = x.cli("submit", "codex", "--respond", j, "--question-key", key, "--prompt", "blue", "--json")
                    self.assertEqual(reply.data["effect"], "answered")
                if mode != "answer":
                    self.assertEqual(x.cli("cancel", j, "--json").data["effect"], "requested")
                    x.wait_event(j, "cancel.sent")
                decision = x.wait_event(j, "permission.resolved")["data"]
                self.assertEqual(decision["outcome"], "cancel" if mode == "cancel" else "answered")
                x.release(gate, "go")
                result = self.recover(j)
                self.assertEqual(result["cancel"], "none" if mode == "answer" else "too_late")
                self.assertEqual(result["text"], mode)
                if mode == "cancel":
                    self.assertEqual(result["completeness"], "partial")
                    self.assertEqual(result["gaps"], ["permission_refused_during_turn"])
                    self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
                    self.assertEqual(x.business("agy"), [])
                else:
                    self.assertEqual(result["completeness"], "complete")
                    target = x.job("agy", "check", extra=("--handoff", j))
                    x.wait_state(target, {"completed"})
                    self.assertEqual(json.loads(x.business("agy")[-1]["text"].splitlines()[1]), {"result": mode})
                request = x.wait_event(j, "permission.requested")["data"]
                self.assertEqual(result["permissions"], [{**request, **decision}])
                self.assertEqual(len([e for e in x.events(j) if e["kind"] == "permission.resolved"]), 1)
        self.assertEqual(len(x.business("codex")), 3)
        self.assertEqual(len(x.business("agy")), 2)
        self.assertEqual(len(x.controls("codex", "item/tool/requestUserInput:answer")), 3)

    def test_reconcile_preserves_automatic_permission_decisions(self):
        x = self.x
        for access, outcome in (("read-only", "rejected"), ("full", "allowed")):
            with self.subTest(access=access):
                x.stop_service()
                x.start_service("crash_before_terminal_commit")
                j = x.job("codex", x.script({"permission": {}}, {"say": "done"}), extra=("--access", access))
                result = self.recover(j)
                self.assertEqual(result["completeness"], "partial" if outcome == "rejected" else "complete")
                self.assertEqual(result["permissions"], [x.wait_event(j, "permission.auto_" + outcome)["data"]])


class HandoffDelivery(XBTestCase):
    autostart = False

    def abandoned_handoff(self, fault, state):
        x = self.x
        x.start_service()
        p = x.job("agy", "parent")
        x.wait_state(p, {"completed"})
        x.stop_service(force=False)
        service = x.start_service("crash_" + fault)
        x.submit("codex", "review", request_id=fault, extra=("--handoff", p), expect_ok=False)
        self.assertEqual(service.wait(8), 86)
        x.start_service()
        origin = x.cli("status", "--request-id", fault, "--json").data
        self.assertEqual(origin["state"], state)
        h = origin["job_id"]
        f = x.job("codex", "follow", extra=("--resume", h))
        self.assertEqual(x.status(f)["session_frozen"]["job_id"], h)
        self.assertEqual(x.cli("cancel", h, "--json").data["effect"], "abandoned")
        end = x.wait_state(f, {"failed", "completed"})
        self.assertIsNone(end["session_frozen"])
        return origin, end

    def test_abandon_unfreezes_but_does_not_prove_handoff_delivery(self):
        origin, end = self.abandoned_handoff("after_intent", "delivery_unknown")
        self.assertEqual(end["delivery"], "not_sent")
        self.assertEqual(end["error"]["code"], "resume_failed")
        self.assertEqual(self.x.business("codex"), [])
        retry = self.x.submit("codex", "later", extra=("--resume", origin["job_id"]), expect_ok=False)
        self.assertError(retry, "resume_failed")

    def test_abandon_after_delivery_allows_followup_on_the_same_thread(self):
        origin, end = self.abandoned_handoff("before_terminal_commit", "outcome_unknown")
        self.assertEqual(origin["delivery"], "acknowledged")
        self.assertEqual(end["state"], "completed")
        self.assertEqual(len(self.x.business("codex", origin["native_session_id"])), 2)

    def test_withdrawal_after_thread_open_blocks_queued_and_new_continuations(self):
        x = self.x
        x.start_service("delay_before_send=1.25")
        p = x.job("agy", "parent")
        x.wait_state(p, {"completed"})
        h = x.job("codex", "review", extra=("--handoff", p))
        x.wait_event(h, "attempt.created")
        thread = x.status(h)["native_session_id"]
        self.assertTrue(thread)
        f = x.job("codex", "follow", extra=("--resume", h))
        claim = x.job("codex", "claimed", extra=("--native-session", thread))
        x.cli("cancel", h, "--json")
        self.assertEqual(x.wait_state(h, {"cancelled"})["business_inputs"], 0)
        for jid in (f, claim):
            st = x.wait_state(jid, {"failed", "completed", "rejected"})
            self.assertEqual((st["delivery"], st["business_inputs"]), ("not_sent", 0))
            self.assertEqual(st["error"]["code"], "resume_failed")
        for target in (("--resume", h), ("--resume", x.status(h)["session_id"]), ("--native-session", thread)):
            self.assertError(x.submit("codex", "later", extra=target, expect_ok=False), "resume_failed")
        self.assertEqual(x.business("codex"), [])

    def test_late_source_downgrade_prevents_first_write_and_followup(self):
        x = self.x
        x.start_service("delay_before_send=1.25")
        gate = x.gate("late")
        p = x.job("agy", x.script({"say": "initial"}, {"stop_early": "end_turn"},
                                   {"wait_gate": str(gate)}, {"say": "late"}))
        self.assertEqual(x.wait_state(p, {"completed"})["result"], "complete")
        h = x.job("codex", "review", extra=("--handoff", p))
        x.wait_event(h, "attempt.created")
        f = x.job("codex", "follow", extra=("--resume", h))
        x.release(gate, "go")
        x.wait_event(p, "native.late_activity")
        self.assertEqual(x.status(h)["delivery"], "not_sent")
        self.assertEqual(x.result(p)["completeness"], "partial")
        self.assertError(x.submit("codex", "later", extra=("--handoff", p), expect_ok=False), "wrong_target")
        st = x.wait_state(h, {"failed", "rejected", "completed"})
        self.assertEqual((st["delivery"], st["business_inputs"]), ("not_sent", 0))
        self.assertEqual(st["error"]["code"], "wrong_target")
        self.assertFalse(any(e["kind"] == "delivery.intent" for e in x.events(h)))
        self.assertEqual(x.wait_state(f, {"failed"})["error"]["code"], "resume_failed")
        self.assertEqual(x.business("codex"), [])

    def test_complete_handoff_keeps_its_native_thread(self):
        x = self.x
        x.start_service()
        p = x.job("codex", "parent")
        x.wait_state(p, {"completed"})
        h = x.job("agy", "review", extra=("--handoff", p))
        f = x.job("agy", "follow", extra=("--resume", h))
        end = x.wait_state(f, {"completed"})
        self.assertEqual(end["native_session_id"], x.status(h)["native_session_id"])
        first, second = x.business("agy")
        self.assertIn("echo: parent", first["text"])
        self.assertEqual(second["text"], "follow")


class CodexHandoffReceipt(XBTestCase):
    config = {"timeouts": {"queue_poll_s": 0.05, "queue_missing_s": 0.25}}

    def setUp(self):
        super().setUp()
        self.source = self.x.job("agy", "source")
        self.x.wait_state(self.source, {"completed"})
        self.sim = self.x.sim_state["codex"]
        self.sim.mkdir(exist_ok=True)

    def handoff(self, fault=None):
        if fault:
            (self.sim / "next_turn_start").write_text(fault)
        return self.x.job("codex", "review", extra=("--handoff", self.source))

    def test_receipt_at_buffer_limit_precedes_immediate_started_notification(self):
        x = self.x
        h = self.handoff("at_limit")
        st = x.wait_state(h, {"completed", "delivery_unknown", "outcome_unknown", "failed"})
        self.assertEqual((st["state"], st["delivery"]), ("completed", "acknowledged"), st["error"])
        events = x.events(h)
        ack, = [e for e in events if e["kind"] == "delivery.acknowledged"]
        started, = [e for e in events if e["kind"] == "native.turn_started"]
        self.assertEqual(ack["data"]["turn_id"], st["native_turn_id"])
        plans = [e["seq"] for e in events if e["kind"] == "plan"]
        self.assertEqual(len(plans), 256)
        self.assertLess(ack["seq"], plans[0])
        self.assertLess(plans[-1], started["seq"])
        self.assertEqual(len(x.business("codex")), 1)

    def test_unconfirmed_start_cannot_unlock_an_empty_thread(self):
        x = self.x
        for fault, reason in (("empty", "turn_id_missing"), ("overflow", "unbound_turn_events"),
                              ("no_turn_id", "turn_id_missing"), ("overflow_late", "unbound_turn_events")):
            with self.subTest(fault=fault):
                h = self.handoff(fault)
                unknown = {"delivery_unknown", "outcome_unknown"}
                first = x.wait_state(h, unknown)
                self.assertEqual(first["error"]["reason"], reason)
                self.assertEqual((first["state"], first["delivery"]), ("delivery_unknown", "written"))
                thread = first["native_session_id"]
                f = x.job("codex", "queued", extra=("--resume", h))
                self.assertEqual(x.cli("submit", "codex", "--reconcile", h, "--json").data["effect"], "reconciling")
                checked = x.wait_state(h, unknown)
                self.assertEqual(checked["state"], "delivery_unknown")
                self.assertIsNone(checked["native_turn_id"])
                self.assertFalse(any(e["kind"] == "delivery.acknowledged" for e in x.events(h)))
                attempt, = x.rows("SELECT acked_at,delivery FROM attempts WHERE job_id=?", (h,))
                self.assertEqual(attempt, {"acked_at": None, "delivery": "written"})
                self.assertEqual(x.cli("cancel", h, "--json").data["effect"], "abandoned")
                follow = x.wait_state(f, {"completed", "failed", "delivery_unknown"})
                self.assertEqual((follow["state"], follow["delivery"]), ("failed", "not_sent"))
                self.assertEqual(follow["error"]["code"], "resume_failed")
                self.assertError(x.submit("codex", "new", extra=("--resume", h), expect_ok=False), "resume_failed")
                self.assertEqual(len(x.business("codex", thread)), 1)
                self.assertEqual(json.loads((self.sim / "sessions" / (thread + ".json")).read_text())["turns"], [])

    def test_matching_history_supplies_missing_receipt_without_redelivery(self):
        x = self.x
        h = self.handoff("history_only")
        first = x.wait_state(h, {"delivery_unknown", "outcome_unknown"})
        self.assertEqual(first["state"], "delivery_unknown")
        self.assertFalse(any(e["kind"] == "delivery.acknowledged" for e in x.events(h)))
        f = x.job("codex", "next", extra=("--resume", h))
        self.assertEqual(x.cli("submit", "codex", "--reconcile", h, "--json").data["effect"], "reconciling")
        found = x.wait_state(h, {"completed"})
        self.assertEqual(found["delivery"], "acknowledged")
        self.assertTrue(found["native_turn_id"])
        ack, = [e["data"] for e in x.events(h) if e["kind"] == "delivery.acknowledged"]
        self.assertEqual(ack["turn_id"], found["native_turn_id"])
        end = x.wait_state(f, {"completed"})
        self.assertEqual(end["native_session_id"], first["native_session_id"])
        self.assertEqual(len(x.business("codex")), 2)

    def test_valid_start_allows_followup_and_rejection_does_not(self):
        x = self.x
        rejected = self.handoff("reject")
        self.assertEqual(x.wait_state(rejected, {"failed"})["delivery"], "rejected")
        self.assertError(x.submit("codex", "new", extra=("--resume", rejected), expect_ok=False), "resume_failed")
        h = self.handoff()
        st = x.wait_state(h, {"completed"})
        self.assertTrue(st["native_turn_id"])
        ack, = [e["data"] for e in x.events(h) if e["kind"] == "delivery.acknowledged"]
        self.assertEqual(ack["turn_id"], st["native_turn_id"])
        f = x.job("codex", "next", extra=("--resume", h))
        self.assertEqual(x.wait_state(f, {"completed"})["native_session_id"], st["native_session_id"])


class ResultAttention(XBTestCase):
    def test_frozen_terminal_is_ready_and_requires_attention_until_acknowledged(self):
        x = self.x
        gate = x.gate("late")
        first = x.job("agy", "previous")
        x.wait_state(first, {"completed"})
        j = x.job("agy", x.script({"say": "early"}, {"stop_early": "end_turn"},
                                  {"wait_gate": str(gate)}, {"say": "late"}), extra=("--resume", first))
        x.wait_state(j, {"completed"})
        other = x.job("codex", x.script({"say": "working"}, {"wait_cancel": True}))
        x.wait_state(other, {"running"})
        waiter = x.popen_cli("wait", j, other, "--all", "--timeout", "3", "--json")
        self.addCleanup(x.finish, waiter)
        x.release(gate, "go")
        x.wait_event(j, "native.late_activity")
        out, err = waiter.communicate(timeout=5)
        self.assertEqual(waiter.returncode, 10, err)
        for data in (json.loads(out), x.cli("wait", j, "--json").data,
                     x.cli("wait", j, other, "--any", "--json").data):
            self.assertEqual((data["reason"], data["ready"], data["attention"]), ("blocked", [j], [j]))
            self.assertIn("cancel", data["jobs"][0]["next"])
        self.assertEqual(x.cli("wait", first, "--json").data["reason"], "terminal")
        self.assertEqual(x.cli("cancel", j, "--json").data["effect"], "acknowledged")
        self.assertEqual(x.cli("wait", j, "--json").data["reason"], "terminal")
        self.assertEqual(x.result(j)["completeness"], "partial")
        x.cli("cancel", other, "--json")
        x.wait_state(other, {"cancelled"})

    def test_agy_whitespace_without_visible_content_is_not_a_handoff(self):
        x = self.x
        j = x.job("agy", x.script({"say": " \t"}, {"say": "\n　"}))
        x.wait_state(j, {"completed"})
        result = x.result(j)
        self.assertEqual(result["completeness"], "missing")
        self.assertIsNone(result["text"])
        self.assertIn("empty_reply", result["gaps"])
        self.assertError(x.submit("codex", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertEqual(x.business("codex"), [])
        valid = x.job("agy", x.script({"say": "  code"}, {"say": "\n"}))
        self.assertEqual(x.wait_state(valid, {"completed"})["result"], "complete")
        self.assertEqual(x.result(valid)["text"], "  code\n")
