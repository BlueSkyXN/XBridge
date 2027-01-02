"""用独立的 Codex 历史和队列夹具验证桌面协同，不需要登录。"""

import json
import os
import sqlite3
import time
from contextlib import closing
from typing import ClassVar

from tests.harness import XBTestCase


DELEGATION = {
    "type": "functionCallOutput", "namespace": "codex_app", "name": "send_message_to_thread",
    "output": "<codex_delegation><source_thread_id>fixture</source_thread_id><input>check B</input></codex_delegation>",
}
AUTOMATION = {"type": "functionCallOutput", "namespace": "agent", "name": "automation_run", "output": "check C"}


class DesktopQueue(XBTestCase):
    config: ClassVar[dict] = {"timeouts": {"queue_poll_s": 0.08, "queue_missing_s": 0.65, "control_s": 0.3}}

    def setUp(self):
        super().setUp()
        self.tid = "thr_desktop"
        self.path = self.x.sim_state["codex"] / "sessions" / (self.tid + ".json")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.save({"cwd": str(self.x.ws["ws1"].resolve()), "turns": [], "queue": []})

    def load(self):
        return json.loads(self.path.read_text())

    def save(self, data):
        tmp = self.path.with_suffix(".fixture")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.path)

    def submit(self, text="same", rid="native", extra=()):
        return self.x.job(
            "codex", text, request_id=rid, extra=("--native-session", self.tid, "--access", "full", *extra)
        )

    def pending(self, jid):
        return self.x.wait_state(jid, {"native_queued"})

    def control(self, op, jid, *args, client="client-a"):
        return self.x.cli("submit", "codex", "--" + op, jid, *args, "--json", client=client)

    @staticmethod
    def turn(client_id, tid, text="answer", status="completed", end=100, prompt="same"):
        return {
            "id": tid,
            "status": status,
            "completedAt": end,
            "items": [
                {"type": "userMessage", "clientId": client_id, "content": [{"type": "text", "text": prompt}]},
                {"type": "agentMessage", "phase": "final_answer", "text": text},
            ],
        }

    def consume(self, st, **kw):
        d = self.load()
        d["queue"] = [q for q in d["queue"] if q["id"] != st["queued_submission_id"]]
        d["turns"].append(self.turn(st["client_message_id"], "mine", **kw))
        self.save(d)

    def test_identity_over_text_order_foreign_turns_and_duplicate_request(self):
        j = self.submit()
        st = self.pending(j)
        self.assertEqual(self.submit(), j)
        d = self.load()
        self.assertEqual(d["queue"][0]["clientUserMessageId"], st["client_message_id"])
        self.assertNotEqual(st["client_message_id"], st["queued_submission_id"])
        d["queue"] = []
        d["turns"] = [self.turn(st["client_message_id"], "mine")] + [
            self.turn(str(i), f"foreign{i}", "unrelated") for i in range(4)
        ]
        self.save(d)
        done = self.x.wait_state(j, {"completed"})
        self.assertEqual(done["native_turn_id"], "mine")
        self.assertEqual(self.x.result(j)["text"], "answer")
        self.assertEqual(self.x.result(j)["evidence"]["source"], "reconcile")
        self.assertEqual(len(self.x.business("codex")), 1)
        self.assertFalse(
            any(r["method"] in ("thread/resume", "turn/start", "thread/queue/start") for r in self.x.sim_log("codex"))
        )

    def test_changed_profile_stops_new_submissions_but_preserves_queued_receipt(self):
        x = self.x
        j = self.submit()
        st = self.pending(j)
        path = x.home / "config.json"
        cfg = json.loads(path.read_text())
        cfg["engines"]["codex"]["thread"] = {"config": {"model_reasoning_effort": "high"}}
        path.write_text(json.dumps(cfg))
        for route in ("auto", "desktop", "direct"):
            with self.subTest(route=route):
                r = x.submit("codex", "new", expect_ok=False, extra=(
                    "--access", "full", "--native-session", self.tid, "--route", route,
                ))
                self.assertError(r, "binding_mismatch")
                self.assertIn("restart", r.data["error"]["next"])
        self.assertEqual(self.submit(), j)
        self.consume(st)
        x.wait_state(j, {"completed"})
        self.assertEqual(self.submit(), j)
        self.assertEqual([r["method"] for r in x.business("codex")], ["thread/queue/add"])

    def test_cross_process_interrupted_without_end_is_not_final(self):
        j = self.submit()
        st = self.pending(j)
        self.consume(st, status="interrupted", end=None, text="partial")
        self.x.wait_state(j, {"running"})
        time.sleep(0.24)
        self.assertFalse(self.x.result(j)["final"])
        refusal = self.control("steer", j, "--prompt", "ignore")
        self.assertError(refusal, "session_busy")
        self.assertEqual(refusal.data["error"]["ids"]["native_turn_id"], "mine")
        self.assertIn(self.tid, refusal.data["error"]["next"])
        cancel = self.x.cli("cancel", j, "--request-id", "stop-desktop", "--json")
        self.assertEqual(cancel.rc, 8)
        self.assertEqual(cancel.data["effect"], "unconfirmed")
        self.assertFalse(cancel.data["ok"])
        self.assertEqual(cancel.data["native_session_id"], self.tid)
        self.assertIn("mine", cancel.data["next"])
        repeat = self.x.cli("cancel", j, "--request-id", "stop-desktop", "--json")
        self.assertEqual(repeat.rc, 8)
        self.assertTrue(repeat.data["replayed"])
        self.assertEqual(len(self.x.business("codex")), 1)
        self.assertNotIn("cancel.sent", {e["kind"] for e in self.x.events(j)})
        self.x.wait_for(lambda: self.x.status(j)["cancel"] == "unconfirmed")
        d = self.load()
        d["turns"][0] = self.turn(st["client_message_id"], "mine", "finished")
        self.save(d)
        self.assertEqual(self.x.wait_state(j, {"completed"})["cancel"], "too_late")
        self.assertFalse(self.x.controls("codex", "turn/interrupt"))

    def test_desktop_preflight_rejects_unreadable_queue_or_history_before_dispatch(self):
        for i, failure in enumerate(
            (
                {"missing_methods": ["thread/queue/list"]},
                {"missing_methods": ["thread/turns/list"]},
                {"queue": [{"id": "q", "input": []}]},
                {"turns": [{**self.turn("prior", "previous"), "itemsView": "summary"}]},
            )
        ):
            with self.subTest(failure=failure):
                self.save({"cwd": str(self.x.ws["ws1"].resolve()), "turns": [], "queue": [], **failure})
                j = self.submit(rid=f"preflight-{i}")
                failed = self.x.wait_state(j, {"failed"})
                self.assertEqual(failed["error"]["code"], "engine_protocol_error")
                self.assertEqual(failed["delivery"], "not_sent")
                self.assertIsNone(failed["attempt_id"])
                self.assertIn("--plan desktop", failed["next"])
                self.assertNotIn("delivery.intent", {e["kind"] for e in self.x.events(j)})
        self.assertFalse(self.x.business("codex"))
        self.assertFalse(self.x.controls("codex", "thread/resume"))

    def test_queue_removed_after_restart_recovers_from_history_without_resending(self):
        self.x.stop_service()
        self.x.start_service("crash_after_queue_admission")
        job = self.submit()
        self.assertEqual(self.x.service.wait(8), 86)
        st = self.x.status(job)
        self.consume(st, text="after upgrade")
        self.save({**self.load(), "missing_methods": ["thread/queue/list"]})
        self.x.start_service()
        self.x.wait_state(job, {"completed"})
        self.assertEqual(self.x.result(job)["text"], "after upgrade")
        self.assertEqual(len(self.x.business("codex")), 1)

    def test_native_client_refuses_input_before_enqueue(self):
        self.save({**self.load(), "canAcceptDirectInput": False})
        failed = self.x.wait_state(self.submit(), {"failed"})
        self.assertEqual(failed["error"]["code"], "wrong_target")
        self.assertEqual(failed["delivery"], "not_sent")
        self.assertFalse(self.x.business("codex"))

    def test_queue_removed_without_matching_history_freezes_until_reconciled(self):
        job = self.submit()
        st = self.pending(job)
        self.save({**self.load(), "missing_methods": ["thread/queue/list"]})
        lost = self.x.wait_state(job, {"outcome_unknown"})
        self.assertEqual(lost["session_frozen"]["job_id"], job)
        self.assertEqual(self.submit(), job)
        self.consume(st)
        self.assertEqual(self.control("reconcile", job).data["effect"], "reconciling")
        self.x.wait_state(job, {"completed"})
        self.assertEqual(len(self.x.business("codex")), 1)

    def test_deleted_elsewhere_unknown_then_explicit_reconcile(self):
        j = self.submit()
        st = self.pending(j)
        self.save({**self.load(), "queue": []})
        self.x.wait_state(j, {"outcome_unknown"})
        self.assertEqual(self.submit(), j)
        self.consume(st, status="interrupted", end=123, text="")
        ctl = self.control("reconcile", j)
        self.assertEqual(ctl.rc, 0, ctl.stderr)
        final = self.x.wait_state(j, {"cancelled"})
        self.assertIsNone(final["session_frozen"])
        self.assertEqual(len(self.x.business("codex")), 1)

    def test_ack_lost_matches_existing_native_entry(self):
        self.save({**self.load(), "lose_receipt": True})
        j = self.submit()
        st = self.pending(j)
        self.consume(st)
        self.assertEqual(self.x.wait_state(j, {"completed"})["business_inputs"], 1)
        self.assertEqual(len(self.x.business("codex")), 1)

    def test_restart_sends_no_second_message(self):
        x = self.x
        x.stop_service()
        x.start_service("crash_after_queue_admission")
        j = self.submit()
        self.assertEqual(x.service.wait(8), 86)
        st = x.status(j)
        x.start_service()
        self.pending(j)
        self.consume(st)
        self.assertEqual(x.wait_state(j, {"completed"})["queued_submission_id"], st["queued_submission_id"])
        self.assertEqual(len([e for e in x.events(j) if e["kind"] == "queue.admitted"]), 1)
        self.assertEqual(len(x.business("codex")), 1)

    def test_unrelated_and_edited_native_inputs_cannot_complete_the_original_as_written(self):
        j = self.submit()
        st = self.pending(j)
        d = self.load()
        d["queue"][0]["input"][0]["text"] = "desktop edit"
        self.save(d)
        self.assertError(self.control("edit", j, "--prompt", "local edit"), "binding_mismatch")
        self.consume(st, prompt="desktop edit")
        self.x.wait_state(j, {"completed"})
        result = self.x.result(j)
        self.assertEqual(result["completeness"], "partial")
        self.assertIn("native_input_changed", result["gaps"])

    def test_ambiguous_queue_identity_freezes_without_mutating_items(self):
        j = self.submit()
        self.pending(j)
        d = self.load()
        d["queue"].append({**d["queue"][0], "id": "different"})
        self.save(d)
        self.x.wait_state(j, {"outcome_unknown"})
        self.assertEqual(self.load()["queue"], d["queue"])
        self.assertEqual(len(self.x.business("codex")), 1)

    def test_pending_native_job_blocks_second_admission(self):
        j = self.submit()
        st = self.pending(j)
        k = self.submit("next", "another")
        self.assertEqual(self.x.status(k)["state"], "queued")
        self.assertEqual(len(self.load()["queue"]), 1)
        self.consume(st)
        self.x.wait_state(j, {"completed"})
        self.pending(k)
        self.assertEqual([b["text"] for b in self.x.business("codex")], ["same", "next"])
        self.x.cli("cancel", k, "--json")
        self.x.wait_state(k, {"cancelled"})

    def test_promotion_edit_and_targeted_withdraw_keep_others(self):
        others = [{"id": "q" + k, "clientUserMessageId": k, "input": []} for k in "abc"]
        self.save({**self.load(), "queue": others})
        j = self.submit()
        st = self.pending(j)
        self.assertError(self.control("promote", j, client="another"), "not_controller")
        self.assertEqual(self.control("promote", j).data["effect"], "promoted")
        self.assertEqual(self.load()["queue"][1:], others)
        args = ("--request-id", "edit-1", "--prompt", "updated")
        self.assertEqual(self.control("edit", j, *args).data["effect"], "edited")
        self.assertTrue(self.control("edit", j, *args).data["replayed"])
        self.assertError(self.control("edit", j, "--request-id", "edit-1", "--prompt", "other"), "request_conflict")
        self.assertEqual(self.load()["queue"][0]["input"][0]["text"], "updated")
        self.assertEqual(self.load()["queue"][0]["id"], st["queued_submission_id"])
        self.x.cli("cancel", j, "--json")
        self.assertEqual(self.x.wait_state(j, {"cancelled"})["cancel"], "withdrawn")
        self.assertEqual(self.load()["queue"], others)

    def test_access_workspace_and_unsupported_routes(self):
        res = self.x.submit(
            "codex", "test", extra=("--route", "desktop", "--native-session", self.tid), expect_ok=False
        )
        self.assertError(res, "binding_mismatch")
        self.assertError(
            self.x.submit("agy", "test", extra=("--route", "desktop"), expect_ok=False), "binding_mismatch"
        )
        self.save({**self.load(), "cwd": str(self.x.ws["ws2"])})
        j = self.submit()
        self.assertEqual(self.x.wait_state(j, {"failed"})["business_inputs"], 0)
        self.assertEqual(self.x.business("codex"), [])

    def test_full_managed_resume_switches_only_on_owner_conflict(self):
        x = self.x
        j = x.job("codex", x.script({"say": "ok"}), extra=("--access", "full"))
        st = x.wait_state(j, {"completed"})
        self.assertEqual(self.control("release", j).data["effect"], "detached")
        (x.sim_state["codex"] / "resume_held").touch()
        k = x.job("codex", "next", extra=("--access", "full", "--resume", j))
        queued = self.pending(k)
        self.assertEqual(queued["native_session_id"], st["native_session_id"])
        self.assertEqual(queued["route"], "desktop")
        self.assertEqual([b["method"] for b in x.business("codex")], ["turn/start", "thread/queue/add"])

    def test_correct_claim_after_first_preflight_used_wrong_workspace(self):
        x = self.x
        args = ("--native-session", self.tid, "--access", "full")
        bad = x.job("codex", "wrong", cwd=x.ws["ws2"], extra=args)
        self.assertEqual(x.wait_state(bad, {"failed"})["error"]["code"], "binding_mismatch")
        x.stop_service()
        x.start_service()
        j = self.submit()
        self.pending(j)
        self.assertEqual([b["text"] for b in x.business("codex")], ["same"])
        self.assertError(x.submit("codex", "other", cwd=x.ws["ws2"], extra=args, expect_ok=False), "binding_mismatch")
        x.cli("cancel", j, "--json")
        x.wait_state(j, {"cancelled"})

    def test_recovered_pending_input_can_be_withdrawn_again_explicitly(self):
        x = self.x
        x.stop_service()
        x.start_service("delay_cancel_send=8")
        j = self.submit()
        self.pending(j)
        original = ("cancel", j, "--request-id", "first", "--json")
        self.assertEqual(x.cli(*original).data["effect"], "requested")
        x.service.kill()
        x.service.wait(5)
        x.start_service()
        self.assertEqual(self.pending(j)["cancel"], "unconfirmed")
        self.assertTrue(x.cli(*original).data["replayed"])
        self.assertEqual(len(self.load()["queue"]), 1)
        self.assertEqual(x.cli("cancel", j, "--request-id", "retry", "--json").data["effect"], "requested")
        self.assertEqual(x.wait_state(j, {"cancelled"})["cancel"], "withdrawn")
        self.assertFalse(self.load()["queue"])
        self.assertEqual(len(x.business("codex")), 1)

    def test_withdraw_preserves_desktop_edits(self):
        j = self.submit()
        self.pending(j)
        d = self.load()
        d["queue"][0]["input"][0]["text"] = "edited by user"
        self.save(d)
        self.x.cli("cancel", j, "--json")
        self.x.wait_for(lambda: self.x.status(j)["cancel"] in ("withdrawn", "unconfirmed"))
        self.assertEqual(self.load()["queue"], d["queue"])
        self.assertEqual(self.x.status(j)["cancel"], "unconfirmed")

    def test_ambiguous_message_id_across_pages_freezes(self):
        j = self.submit()
        mid = self.pending(j)["client_message_id"]
        turns = [self.turn(mid, "one"), self.turn("other", "other"), self.turn(mid, "two")]
        self.save({**self.load(), "queue": [], "turns": turns})
        st = self.x.wait_state(j, {"completed", "outcome_unknown"})
        self.assertEqual(st["state"], "outcome_unknown")
        self.assertIsNotNone(st["session_frozen"])

    def test_desktop_partial_answer_is_not_a_complete_handoff(self):
        j = self.submit()
        st = self.pending(j)
        turn = self.turn(st["client_message_id"], "mine", "partial")
        turn["items"][1]["phase"] = "partial_answer"
        self.save({**self.load(), "queue": [], "turns": [turn]})
        self.x.wait_state(j, {"completed"})
        self.assertEqual(self.x.result(j)["completeness"], "partial")
        self.assertError(self.x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")

    def test_native_tool_status_belongs_to_the_matched_turn(self):
        for status in ("inProgress", "completed"):
            with self.subTest(status=status):
                j = self.submit(rid=status)
                mine = self.turn(self.pending(j)["client_message_id"], "mine-" + status)
                other = self.turn("other", "foreign")
                tool = {"type": "mcpToolCall", "id": "build", "status": status}
                mine["items"].insert(1, tool)
                other["items"].insert(1, {**tool, "status": "completed" if status == "inProgress" else "inProgress"})
                self.save({**self.load(), "turns": [mine, other], "queue": []})
                self.x.wait_state(j, {"completed"})
                self.assertEqual(self.x.result(j)["gaps"], ["tool_calls_unfinished"] if status == "inProgress" else [])

    def test_shared_turn_blocks_handoff_but_tool_receipts_do_not(self):
        scheduled = {**AUTOMATION, "namespace": "codex_app", "name": "automation_update"}
        cases = [
            ({"type": "userMessage", "clientId": "other", "content": []}, True),
            ({**DELEGATION, "kind": "delegation", "isSteer": True}, True),
            (DELEGATION, True),
            ({**AUTOMATION, "kind": "automation", "isSteer": True}, True),
            ({**AUTOMATION, "kind": None}, True),
            ({**scheduled, "output": "Automation: check\nAutomation ID: fixture"}, True),
            ({**scheduled, "output": "<heartbeat><current_time_iso>now</current_time_iso><instructions>check</instructions></heartbeat>"}, True),
            ({**scheduled, "output": "updated"}, False),
            ({**DELEGATION, "kind": "toolResult", "isSteer": True}, False),
            ({**DELEGATION, "output": "delivered"}, False),
            ({**DELEGATION, "namespace": "example"}, False),
        ]
        for index, (item, shared) in enumerate(cases):
            with self.subTest(index=index):
                j = self.submit(rid=f"queue-{index}")
                mid = self.pending(j)["client_message_id"]
                turn = self.turn(mid, f"mine-{index}")
                # 既可能是别的输入插话，也可能是本任务并入已有轮次。
                turn["items"].insert(index % 2, item)
                self.save({**self.load(), "queue": [], "turns": [turn]})
                self.x.wait_state(j, {"completed"})
                result = self.x.result(j)
                self.assertEqual(result["text"], "answer")
                self.assertEqual(result["gaps"], ["shared_turn"] if shared else [])
                self.assertEqual(result["completeness"], "partial" if shared else "complete")
                handoff = self.x.submit("agy", "review", extra=("--handoff", j), expect_ok=not shared)
                if shared:
                    self.assertError(handoff, "wrong_target")
                else:
                    self.x.wait_state(handoff.data["job_id"], {"completed"})
        self.assertEqual(len(self.x.business("agy")), sum(not shared for _, shared in cases))


class CodexProfileRoute(XBTestCase):
    config = {"engines": {"codex": {"profiles": {
        "effort": {"thread": {"config": {"model_reasoning_effort": "high"}}},
        "model": {"thread": {"config": {"model": "sim-model"}}},
        "mismatch": {"thread": {"config": {"model": "sim-codex"}}},
        "conflict": {"thread": {"model": "sim-model", "config": {"model": "sim-codex"}}},
        "ordinary": {},
    }}}}

    def test_same_named_profile_changes_are_checked_by_value(self):
        x = self.x
        path = x.home / "config.json"
        cfg = json.loads(path.read_text())
        profiles = cfg["engines"]["codex"]["profiles"]
        profiles["effort"]["thread"]["config"]["model_reasoning_effort"] = "low"
        profiles["ordinary"] = profiles["effort"]
        profiles["model"] = profiles["mismatch"]
        path.write_text(json.dumps(cfg))
        for profile, route in (("ordinary", "desktop"), ("ordinary", "auto"), ("model", "direct"), ("effort", "direct")):
            with self.subTest(profile=profile, route=route):
                r = x.submit("codex", "keep settings", expect_ok=False, extra=(
                    "--access", "full", "--native-session", "thr_desktop", "--profile", profile, "--route", route,
                ))
                self.assertError(r, "binding_mismatch")
                self.assertIn("restart", r.data["error"]["next"])
        self.assertFalse(x.sim_log("codex"))

    def test_direct_checks_profile_model_and_effort_before_turn(self):
        x = self.x
        for profile in ("mismatch", "effort"):
            with self.subTest(profile=profile):
                if profile == "effort":
                    (x.sim_state["codex"] / "effort_override").write_text("low")
                j = x.job("codex", "never send", extra=("--profile", profile, "--route", "direct"))
                st = x.wait_state(j, {"failed", "completed"})
                self.assertEqual((st["state"], st["delivery"]), ("failed", "not_sent"))
                self.assertEqual(st["error"]["code"], "binding_mismatch")
        self.assertFalse(x.business("codex"))

    def test_conflicting_profile_models_and_explicit_selection(self):
        x = self.x
        r = x.submit("codex", "conflict", extra=("--profile", "conflict"), expect_ok=False)
        self.assertError(r, "binding_mismatch")
        self.assertFalse(x.sim_log("codex"))
        j = x.job("codex", "explicit", extra=("--profile", "model", "--model", "sim-codex"))
        x.wait_state(j, {"completed"})
        self.assertEqual(len(x.business("codex")), 1)

    def test_resume_and_fork_require_confirmation_of_pinned_effort(self):
        x = self.x
        args = ("--profile", "effort", "--route", "direct")
        j = x.job("codex", "first", extra=args)
        x.wait_state(j, {"completed"})
        self.assertEqual(x.cli("submit", "codex", "--release", j, "--json").data["effect"], "detached")
        (x.sim_state["codex"] / "effort_override").write_text("")
        for target in ("--fork", "--resume"):
            with self.subTest(target=target):
                k = x.job("codex", "do not send", extra=(*args, target, j))
                st = x.wait_state(k, {"failed", "completed"})
                self.assertEqual((st["state"], st["delivery"]), ("failed", "not_sent"))
                self.assertEqual(st["error"]["code"], "binding_mismatch")
        self.assertEqual(len(x.business("codex")), 1)

    def test_pinned_profile_does_not_fall_back_to_native_queue(self):
        x = self.x
        for profile in ("effort", "model"):
            with self.subTest(profile=profile):
                flag = x.sim_state["codex"] / "resume_held"
                flag.unlink(missing_ok=True)
                args = ("--profile", profile, "--access", "full")
                j = x.job("codex", x.script({"say": "ok"}), extra=args)
                x.wait_state(j, {"completed"})
                self.assertEqual(x.cli("submit", "codex", "--release", j, "--json").data["effect"], "detached")
                flag.touch()
                k = x.job("codex", "next", extra=(*args, "--resume", j))
                st = x.wait_state(k, {"failed", "native_queued"})
                self.assertEqual((st["state"], st["delivery"]), ("failed", "not_sent"))
                self.assertEqual(st["error"]["details"]["reason"], "held_by_other_client")
                self.assertFalse(any(row["method"] == "thread/queue/add" for row in x.business("codex")))

    def test_explicit_desktop_rejects_incompatible_profile(self):
        for profile in ("effort", "model"):
            with self.subTest(profile=profile):
                plan = self.x.cli("doctor", "codex", "--plan", "desktop", "--profile", profile, "--json")
                engine = plan.data["engines"]["codex"]
                self.assertTrue(engine["desktop"]["profile_requires_direct"])
                self.assertTrue(any("native queue" in gap for gap in engine["gaps"]))
                r = self.x.submit("codex", "keep settings", expect_ok=False, extra=(
                    "--access", "full", "--native-session", "thr_desktop", "--profile", profile, "--route", "desktop",
                ))
                self.assertError(r, "binding_mismatch", 4)
        self.assertFalse(self.x.sim_log("codex"))

    def test_unsent_desktop_input_rechecks_profile_after_restart(self):
        x = self.x
        x.stop_service()
        x.start_service("crash_after_accept_commit")
        args = ("--access", "full", "--native-session", "thr_desktop", "--route", "desktop")
        original = x.submit("codex", "next", request_id="held", extra=args, expect_ok=False)
        self.assertEqual(x.service.wait(15), 86)
        self.assertError(original, "service_unavailable")
        path = x.home / "config.json"
        cfg = json.loads(path.read_text())
        cfg["engines"]["codex"]["thread"] = {"config": {"model_reasoning_effort": "high"}}
        path.write_text(json.dumps(cfg))
        x.start_service()
        replay = x.submit("codex", "next", request_id="held", extra=args)
        self.assertTrue(replay.data["replayed"])
        st = x.wait_state(replay.data["job_id"], {"failed"})
        self.assertEqual((st["error"]["code"], st["delivery"]), ("binding_mismatch", "not_sent"))
        self.assertFalse(x.sim_log("codex"))


class SharedCodexProfile(XBTestCase):
    config = {"engines": {"codex": {
        "process_mode": "shared", "thread": {"config": {"model_reasoning_effort": "high"}},
    }}}

    def test_failed_settings_unsubscribe_only_the_opened_thread(self):
        x = self.x
        args = ("--access", "full", "--route", "direct")
        gate = x.gate("pending")
        a = x.job("codex", x.script({"tool": {"wait_file": str(gate)}}, {"say": "safe"}), extra=args)
        active = x.wait_state(a, {"running"})["native_session_id"]
        b = x.job("codex", "first", extra=args)
        native = x.wait_state(b, {"completed"})["native_session_id"]
        self.assertEqual(x.cli("submit", "codex", "--release", b, "--json").data["effect"], "detached")
        (x.sim_state["codex"] / "effort_override").write_text("low")
        resumed = x.job("codex", "stop", extra=(*args, "--resume", b))
        new = x.job("codex", "stop", extra=args)
        for j in (resumed, new):
            st = x.wait_state(j, {"failed", "completed"})
            self.assertEqual((st["state"], st["delivery"], st["error"]["code"]), ("failed", "not_sent", "binding_mismatch"))
        log = x.sim_log("codex")
        self.assertEqual(len({r["pid"] for r in log if r["method"] == "thread/start"}), 1)
        releases = [r["session"] for r in log if r["method"] == "thread/unsubscribe"]
        self.assertCountEqual(releases, [native, native, x.status(new)["native_session_id"]])
        self.assertNotIn(active, releases)
        self.assertEqual(x.status(a)["state"], "running")
        self.assertEqual(len(x.business("codex")), 2)
        x.release(gate, "go")
        x.wait_state(a, {"completed"})


class DisconnectedResults(XBTestCase):
    def disconnect(self, *steps, legacy=False):
        x = self.x
        prompt = x.script(*steps, {"exit": 7})
        j = x.job("codex", prompt, extra=("--route", "direct"))
        st = x.wait_state(j, {"outcome_unknown"})
        before = x.result(j)
        self.assertIn("connection_lost", before["gaps"])
        x.stop_service(force=False)
        if legacy:
            # 只在本次临时库中模拟旧版断连时未保存核实标记的未决结果。
            with closing(sqlite3.connect(x.home / "xbridge.db")) as db, db:
                gaps = ["outcome_unknown", "connection_lost"]
                db.execute("UPDATE results SET gaps=? WHERE job_id=?", (json.dumps(gaps), j))
            before = x.result(j)
        path = x.sim_state["codex"] / "sessions" / (st["native_session_id"] + ".json")
        data = json.loads(path.read_text())
        turn = DesktopQueue.turn(st["client_message_id"], st["native_turn_id"], "report", prompt=prompt)
        data["turns"] = [turn]
        path.write_text(json.dumps(data))
        x.start_service()
        self.assertEqual(x.result(j), before)
        return j, before, path, data

    def check_again(self, j, rid):
        cmd = ("submit", "codex", "--reconcile", j, "--request-id", rid, "--json")
        self.assertEqual(self.x.cli(*cmd).data["effect"], "reconciling")
        self.x.wait_state(j, {"completed", "outcome_unknown"})
        self.assertTrue(self.x.cli(*cmd).data["replayed"])
        return self.x.result(j)

    def test_disconnect_keeps_delegation_even_when_later_history_omits_it(self):
        x = self.x
        answer = {"type": "agentMessage", "phase": "final_answer", "text": "report"}
        for kind, live in [("delegation", True), ("delegation", False), ("toolResult", True)]:
            with self.subTest(kind=kind, live=live):
                steps = [{"native_item": {**DELEGATION, "kind": kind}}]
                if live:
                    steps.append({"native_item": answer})
                j, before, _, _ = self.disconnect(*steps)
                result = self.check_again(j, "check-" + j)
                shared = kind == "delegation"
                self.assertEqual(result["gaps"], ["shared_turn"] if shared else [])
                self.assertEqual(result["completeness"], "partial" if shared else "complete")
                self.assertEqual(result["text"], "report")
                if live:
                    self.assertEqual(result["evidence"], before["evidence"])
                hand = x.submit("agy", "review", extra=("--handoff", j), expect_ok=not shared)
                if shared:
                    self.assertError(hand, "wrong_target")
                else:
                    x.wait_state(hand.data["job_id"], {"completed"})
        self.assertEqual(len(x.business("codex")), 3)
        self.assertEqual(len(x.business("agy")), 1)

    def test_repeated_crashes_before_reconcile_commit_keep_the_original_attempt(self):
        x = self.x
        for kind in ("delegation", "toolResult"):
            with self.subTest(kind=kind):
                j, before, _, _ = self.disconnect({"native_item": {**DELEGATION, "kind": kind}})
                shared = kind == "delegation"
                self.assertIsNone(before["text"])
                self.assertEqual("shared_turn" in before["gaps"], shared)
                for i in range(2):
                    x.stop_service(force=False)
                    x.start_service("crash_before_terminal_commit")
                    cmd = ("submit", "codex", "--reconcile", j, "--request-id", f"crash-{j}-{i}", "--json")
                    self.assertEqual(x.cli(*cmd).data["effect"], "reconciling")
                    self.assertEqual(x.service.wait(8), 86)
                    self.assertEqual("shared_turn" in x.result(j)["gaps"], shared)
                    x.start_service()
                    st = x.wait_state(j, {"outcome_unknown"})
                    self.assertEqual(st["session_frozen"]["job_id"], j)
                    self.assertEqual(st["attempt_id"], before["attempt_id"])
                    r = x.result(j)
                    self.assertEqual("shared_turn" in r["gaps"], shared)
                    self.assertEqual(r["gaps"].count("service_restarted"), 1)
                    self.assertEqual(r["evidence"], before["evidence"])
                    self.assertTrue(x.cli(*cmd).data["replayed"])
                result = self.check_again(j, "finish-" + j)
                self.assertEqual(result["gaps"], ["shared_turn"] if shared else [])
                self.assertEqual(result["completeness"], "partial" if shared else "complete")
                args = {"extra": ("--handoff", j), "request_id": "send-" + j}
                hand = x.submit("agy", "review", **args, expect_ok=not shared)
                if shared:
                    self.assertError(hand, "wrong_target")
                else:
                    x.wait_state(hand.data["job_id"], {"completed"})
                    self.assertTrue(x.submit("agy", "review", **args).data["replayed"])
        self.assertEqual(len(x.business("codex")), 2)
        self.assertEqual(len(x.business("agy")), 1)

    def test_stopping_an_observer_cannot_clear_a_known_delegation(self):
        x = self.x
        for controlled in (False, True):
            with self.subTest(controlled=controlled):
                j, before, path, data = self.disconnect({"native_item": {**DELEGATION, "kind": "delegation"}})
                turn, = data["turns"]
                # 核对连接只看见原输入，委派和最终答复暂时都不在历史中。
                pending = dict(turn, items=turn["items"][:1], status="inProgress", completedAt=None)
                path.write_text(json.dumps({**data, "turns": [pending]}))
                self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
                x.wait_state(j, {"running"})
                if controlled:
                    self.assertError(x.cli("service", "stop", "--json"), "session_busy")
                    self.assertEqual(x.cli("service", "stop", "--force", "--json").rc, 0)
                    self.assertEqual(x.service.wait(8), 0)
                else:
                    x.service.kill()
                    x.service.wait(8)
                x.start_service()
                x.wait_state(j, {"outcome_unknown"})
                r = x.result(j)
                self.assertIn("shared_turn", r["gaps"])
                self.assertEqual(r["evidence"], before["evidence"])
                path.write_text(json.dumps(data))
                result = self.check_again(j, "finish-" + j)
                self.assertEqual((result["text"], result["completeness"]), ("report", "partial"))
                self.assertError(x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertEqual(len(x.business("codex")), 2)
        self.assertFalse(x.business("agy"))

    def test_incomplete_history_keeps_disconnected_final_answer_retryable(self):
        x = self.x
        j, before, path, data = self.disconnect(
            {"native_item": {"type": "agentMessage", "phase": "final_answer", "text": "report"}}
        )
        user, answer = data["turns"][0]["items"]
        for rid, items in [("no-reply", [user]), ("untyped", [user, {"text": "report"}])]:
            data["turns"][0]["items"] = items
            path.write_text(json.dumps(data))
            r = self.check_again(j, rid)
            self.assertEqual((r["text"], r["evidence"]), ("report", before["evidence"]))
            self.assertEqual((r["state"], r["completeness"]), ("outcome_unknown", "partial"))
            self.assertIn("turn_history_unverified", r["gaps"])
            self.assertEqual(x.cli("wait", j, "--timeout", "0", "--json").rc, 8)
            self.assertError(x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")
            x.stop_service(force=False)
            x.start_service()
        data["turns"][0]["items"] = [user, answer]
        path.write_text(json.dumps(data))
        result = self.check_again(j, "synced")
        self.assertEqual(result["completeness"], "complete")
        self.assertEqual(result["evidence"], before["evidence"])
        self.assertEqual(len(x.business("codex")), 1)

    def test_disconnected_draft_never_replaces_the_final_answer(self):
        j, _, path, data = self.disconnect({"say": "draft"})
        turn = data["turns"][0]
        answer = turn["items"].pop()
        path.write_text(json.dumps(data))
        draft = self.check_again(j, "incomplete")
        self.assertEqual((draft["text"], draft["state"]), ("draft", "outcome_unknown"))
        self.assertIn("partial_answer", draft["gaps"])
        self.assertError(self.x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")
        turn["items"].append(answer)
        path.write_text(json.dumps(data))
        r = self.check_again(j, "final")
        self.assertEqual((r["text"], r["completeness"], r["evidence"]["source"]), ("report", "complete", "reconcile"))

    def test_old_disconnect_without_phase_checks_messages_from_the_same_attempt(self):
        x = self.x
        final = {"native_item": {"type": "agentMessage", "phase": "final_answer", "text": "report"}}
        for step, text, source in [(final, "report", "live"), ({"say": "draft"}, "draft", "reconcile")]:
            with self.subTest(text=text):
                j, before, path, data = self.disconnect(step, legacy=True)
                x.stop_service(force=False)
                turn = data["turns"][0]
                answer = turn["items"].pop()
                path.write_text(json.dumps(data))
                x.start_service()
                pending = self.check_again(j, "pending-" + j)
                self.assertEqual((pending["state"], pending["text"]), ("outcome_unknown", text))
                self.assertEqual(pending["evidence"], before["evidence"])
                self.assertEqual("partial_answer" in pending["gaps"], text == "draft")
                turn["items"].append(answer)
                path.write_text(json.dumps(data))
                r = self.check_again(j, "ready-" + j)
                self.assertEqual((r["text"], r["evidence"]["source"], r["completeness"]), ("report", source, "complete"))
        self.assertEqual(len(x.business("codex")), 2)

    def test_watch_keeps_old_disconnect_evidence_after_recheck(self):
        x = self.x
        item = {**DELEGATION, "id": "out-1", "kind": "toolResult"}
        j, before, path, data = self.disconnect(
            {"native_item": item},
            {"native_item": {"type": "agentMessage", "phase": "final_answer", "text": "live"}},
            legacy=True,
        )
        self.assertNotIn("turn_history_unverified", before["gaps"])
        turn, = data["turns"]
        answer = turn["items"].pop()
        path.write_text(json.dumps(data))
        pending = self.check_again(j, "input-only")
        self.assertEqual((pending["state"], pending["text"]), ("outcome_unknown", "live"))
        self.assertIn("turn_history_unverified", pending["gaps"])

        # 重查会更新结果中的缺口。主控仍可通过同次尝试的原始事件定位断连前的条目。
        events = [e for e in x.events(j) if e["attempt_id"] == before["attempt_id"]]
        lost, = [e for e in events if e["kind"] == "job.outcome_unknown" and e["data"].get("reason") == "connection_lost"]
        output, = [e for e in events if e["kind"] == "item.completed" and e["data"]["type"] == "functionCallOutput"]
        self.assertLess(output["seq"], lost["seq"])
        self.assertEqual((output["source"], output["data"]["id"]), ("live", item["id"]))
        self.assertEqual(pending["evidence"]["native_turn_id"], turn["id"])

        # 原生同轮补齐普通回执，历史显示的文字与实时终稿不同。
        turn["items"].extend([item, answer])
        path.write_text(json.dumps(data))
        result = self.check_again(j, "confirmed")
        self.assertEqual((result["completeness"], result["text"]), ("complete", "live"))
        self.assertEqual(result["evidence"], before["evidence"])
        self.assertEqual(len(x.business("codex")), 1)

    def test_history_only_final_answer_survives_an_untyped_sibling(self):
        x = self.x
        j = x.job("codex", x.script(
            {"hidden": True}, {"native_item": {"id": "other", "type": "  "}, "terminal_only": True},
            {"say": "report", "phase": "final_answer"},
        ))
        st = x.wait_state(j, {"completed", "outcome_unknown"})
        before = x.result(j)
        self.assertEqual((st["state"], before["text"], before["completeness"]), ("outcome_unknown", "report", "partial"))
        self.assertEqual(before["evidence"]["source"], "reconcile")
        self.assertIn("turn_history_unverified", before["gaps"])
        self.assertError(x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")
        x.stop_service(force=False)
        path = x.sim_state["codex"] / "sessions" / (st["native_session_id"] + ".json")
        data = json.loads(path.read_text())
        data["turns"][0]["items"][1].update(type="mcpToolCall", status="completed")
        path.write_text(json.dumps(data))
        x.start_service()
        r = self.check_again(j, "verified")
        self.assertEqual((r["text"], r["completeness"], r["evidence"]), ("report", "complete", before["evidence"]))
        h = x.job("agy", "review", extra=("--handoff", j))
        x.wait_state(h, {"completed"})
        self.assertEqual(len(x.business("codex")), 1)
        self.assertEqual(len(x.business("agy")), 1)

    def test_verified_final_answer_supersedes_a_provisional_history_reply(self):
        x = self.x
        j = x.job("codex", x.script(
            {"hidden": True},
            {"native_item": {"id": "a", "type": "agentMessage", "text": "A"}},
            {"native_item": {"id": "b", "phase": "final_answer", "text": "B"}},
        ))
        st = x.wait_state(j, {"outcome_unknown"})
        before = x.result(j)
        self.assertEqual((before["text"], before["evidence"]["source"]), ("A", "reconcile"))
        self.assertIn("turn_history_unverified", before["gaps"])
        self.assertEqual(self.check_again(j, "still-incomplete"), before)
        self.assertError(x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")

        x.stop_service(force=False)
        path = x.sim_state["codex"] / "sessions" / (st["native_session_id"] + ".json")
        data = json.loads(path.read_text())
        # 原轮次、输入、两条消息的次序和正文不变，只补齐第二条的类型。
        data["turns"][0]["items"][-1]["type"] = "agentMessage"
        path.write_text(json.dumps(data))
        x.start_service()
        result = self.check_again(j, "verified")
        self.assertEqual((result["completeness"], result["evidence"]["source"]), ("complete", "reconcile"))
        self.assertEqual(result["evidence"]["native_turn_id"], st["native_turn_id"])
        self.assertEqual(result["attempt_id"], before["attempt_id"])
        h = x.job("agy", "review", extra=("--handoff", j))
        x.wait_state(h, {"completed"})
        sent, = x.business("agy")
        self.assertEqual((result["text"], json.loads(sent["text"].splitlines()[1])["result"]), ("B", "B"))
        self.assertEqual(len(x.business("codex")), 1)


class DirectControls(XBTestCase):
    def _pending_answer(self, mode, item, *live_steps):
        x = self.x
        if mode is not None:
            marker = x.sim_state["codex"] / "next_thread_read"
            marker.parent.mkdir(exist_ok=True)
            marker.write_text(mode)
        j = x.job("codex", x.script(
            {"empty_items": True}, *live_steps, {"native_item": item, "terminal_only": True},
            {"say": "live report", "phase": "final_answer"},
        ), extra=("--route", "direct"))
        st = x.wait_state(j, {"completed", "outcome_unknown"})
        self.assertEqual(st["state"], "outcome_unknown")
        self.assertEqual(st["session_frozen"]["job_id"], j)
        self.assertIn("--reconcile", st["next"])
        self.assertEqual(x.cli("wait", j, "--timeout", "0", "--json").rc, 8)
        reply = x.cli("result", j, "--json")
        self.assertEqual(reply.rc, 8)
        r = reply.data
        self.assertFalse(r["final"])
        self.assertEqual((r["native_status"], r["delivery"]), ("completed", "acknowledged"))
        self.assertEqual((r["text"], r["completeness"]), ("live report", "partial"))
        self.assertIn("turn_history_unverified", r["gaps"])
        self.assertEqual(r["evidence"]["source"], "live")
        self.assertEqual(r["evidence"]["native_turn_id"], st["native_turn_id"])
        self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
        return j, r

    def test_untyped_history_stays_pending_until_the_same_turn_is_verifiable(self):
        x = self.x
        item = {"id": "build", "status": "inProgress"}
        for started in (False, True):
            with self.subTest(started=started):
                steps = [{"tool_open": {"id": "build"}}] if started else []
                j, before = self._pending_answer(None, item, *steps)
                self.assertEqual("tool_calls_unfinished" in before["gaps"], started)
                path = x.sim_state["codex"] / "sessions" / (before["evidence"]["native_session_id"] + ".json")
                data = json.loads(path.read_text())
                turn, = data["turns"]
                self.assertEqual(turn["items"][1], item)
                x.stop_service(force=False)
                x.start_service()
                # 重查完全相同的缺类型条目，或根本没有同轮记录，都不能解除冻结。
                for label, turns in [("same", [turn]), ("absent", [])]:
                    path.write_text(json.dumps({**data, "turns": turns}))
                    cmd = ("submit", "codex", "--reconcile", j, "--request-id", label + j, "--json")
                    self.assertEqual(x.cli(*cmd).data["effect"], "reconciling")
                    st = x.wait_state(j, {"completed", "outcome_unknown"})
                    self.assertEqual(st["state"], "outcome_unknown")
                    self.assertEqual(st["session_frozen"]["job_id"], j)
                    self.assertTrue(x.cli(*cmd).data["replayed"])
                    self.assertEqual(x.result(j), before)
                    self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")

                # 原轮次已补齐工具结束记录。其他轮次的残缺条目不影响本次核对。
                turn["items"][1].update(type="mcpToolCall", status="completed")
                turn["items"][-1]["text"] = "history only"
                data["turns"].append({**turn, "id": "other", "items": [item]})
                path.write_text(json.dumps(data))
                self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
                self.assertEqual(x.wait_state(j, {"completed", "outcome_unknown"})["state"], "completed")
                result = x.result(j)
                self.assertEqual((result["text"], result["evidence"]), (before["text"], before["evidence"]))
                self.assertEqual(result["completeness"], "complete")
                self.assertEqual(result["tools"][0]["status"], "completed")
                h = x.job("agy", "check", extra=("--handoff", j))
                x.wait_state(h, {"completed"})
        self.assertEqual(len(x.business("codex")), 2)
        self.assertEqual(len(x.business("agy")), 2)

    def test_untyped_item_does_not_hide_known_gaps_in_the_same_turn(self):
        x = self.x
        for item, gap in [
            ({"type": "mcpToolCall", "id": "build", "status": "inProgress"}, "tool_calls_unfinished"),
            ({"type": "userMessage", "clientId": "other", "content": []}, "shared_turn"),
        ]:
            with self.subTest(gap=gap):
                j, before = self._pending_answer(None, {"id": "unknown"}, {"native_item": item, "terminal_only": True})
                self.assertIn(gap, before["gaps"])
                path = x.sim_state["codex"] / "sessions" / (before["evidence"]["native_session_id"] + ".json")
                data = json.loads(path.read_text())
                del data["turns"][0]["items"][1:-1]
                path.write_text(json.dumps(data))
                self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
                x.wait_state(j, {"completed", "outcome_unknown"})
                self.assertIn(gap, x.result(j)["gaps"])
                self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertFalse(x.business("agy"))

    def test_malformed_type_cannot_verify_a_live_or_recovered_answer(self):
        x = self.x
        for value in (None, 42, "", " \t"):
            with self.subTest(value=value):
                self._pending_answer(None, {"id": "unknown", "type": value})
        draft = x.job("codex", x.script(
            {"native_item": {"id": "unknown"}, "terminal_only": True}, {"say": "draft", "phase": "partial_answer"},
        ))
        self.assertEqual(x.wait_state(draft, {"completed", "outcome_unknown"})["state"], "completed")
        self.assertEqual(x.result(draft)["gaps"], ["partial_answer"])
        self.assertError(x.submit("agy", "check", extra=("--handoff", draft), expect_ok=False), "wrong_target")
        for crash in (False, True):
            with self.subTest(crash=crash):
                if crash:
                    x.stop_service(force=False)
                    x.start_service("crash_before_terminal_commit")
                j = x.job("codex", x.script(
                    {"native_item": {"id": "unknown"}, "terminal_only": True},
                    {"say": "report", "phase": "final_answer"},
                ))
                if crash:
                    self.assertEqual(x.service.wait(8), 86)
                    x.start_service()
                    self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
                self.assertEqual(x.wait_state(j, {"completed", "outcome_unknown"})["state"], "outcome_unknown")
                r = x.result(j)
                self.assertEqual((r["text"], r["completeness"]), ("report", "partial"))
                self.assertIn("turn_history_unverified", r["gaps"])
                self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertFalse(x.business("agy"))

    def test_unverified_live_answer_rechecks_original_input_and_tools(self):
        x = self.x
        tool = {"type": "mcpToolCall", "id": "build", "status": "inProgress"}
        for mode, item, gap in [
            ("rpc", {**DELEGATION, "kind": "delegation"}, "shared_turn"),
            ("lag", {"type": "userMessage", "content": []}, "shared_turn"),
            ("empty", tool, "tool_calls_unfinished"),
            ("rpc", {**tool, "status": "completed"}, None),
        ]:
            with self.subTest(mode=mode, gap=gap):
                steps = [{"tool_open": {"id": "build"}}] if item.get("status") == "completed" else []
                j, before = self._pending_answer(mode, item, *steps)
                cmd = ("submit", "codex", "--reconcile", j, "--request-id", "verify-" + j, "--json")
                self.assertEqual(x.cli(*cmd).data["effect"], "reconciling")
                st = x.wait_state(j, {"completed", "outcome_unknown"})
                self.assertEqual(st["state"], "completed")
                self.assertIsNone(st["session_frozen"])
                self.assertTrue(x.cli(*cmd).data["replayed"])
                r = x.result(j)
                self.assertEqual(r["evidence"], before["evidence"])
                self.assertEqual(r["attempt_id"], before["attempt_id"])
                self.assertEqual(r["gaps"], [gap] if gap else [])
                self.assertEqual(r["completeness"], "partial" if gap else "complete")
                h = x.submit("agy", "check", extra=("--handoff", j), expect_ok=not gap)
                if gap:
                    self.assertError(h, "wrong_target")
                else:
                    self.assertEqual(r["tools"][0]["status"], "completed")
                    x.wait_state(h.data["job_id"], {"completed"})
        self.assertEqual([r["method"] for r in x.business("codex")], ["turn/start"] * 4)
        self.assertEqual(len(x.business("agy")), 1)

    def test_pending_native_tools_need_their_own_completion(self):
        x = self.x
        tool = {"type": "mcpToolCall", "id": "build", "status": "inProgress"}
        done = {**tool, "status": "completed"}
        for label, later in [
            ("missing", []), ("tool_only", []), ("other_id", [{**done, "id": "other"}]),
            ("other_type", [{**done, "type": "commandExecution"}]), ("unknown", [{**done, "status": "futureState"}]),
            ("still_running", [tool]), ("matching", [done]),
        ]:
            with self.subTest(label=label):
                j, before = self._pending_answer("tool_only" if label == "tool_only" else "before_answer", tool)
                self.assertIn("tool_calls_unfinished", before["gaps"])
                path = x.sim_state["codex"] / "sessions" / (before["evidence"]["native_session_id"] + ".json")
                data = json.loads(path.read_text())
                turn, = data["turns"]
                turn["items"][1:-1] = later
                path.write_text(json.dumps(data))
                if label == "other_type":
                    x.stop_service(force=False)
                    x.start_service()
                self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
                x.wait_state(j, {"completed", "outcome_unknown"})
                result = x.result(j)
                self.assertEqual((result["text"], result["evidence"]), (before["text"], before["evidence"]))
                good = label == "matching"
                self.assertEqual(result["completeness"], "complete" if good else "partial")
                self.assertEqual("tool_calls_unfinished" in result["gaps"], not good)
                statuses = [t["status"] for t in result["tools"] if t["kind"] == tool["type"] and t["id"] == tool["id"]]
                self.assertEqual(statuses, ["completed" if good else "inProgress"])
                h = x.submit("agy", "review", extra=("--handoff", j), expect_ok=good)
                if good:
                    x.wait_state(h.data["job_id"], {"completed"})
                else:
                    self.assertError(h, "wrong_target")
        self.assertEqual(len(x.business("codex")), 7)
        self.assertEqual(len(x.business("agy")), 1)

    def test_pending_tool_evidence_survives_separate_reads_and_restart(self):
        x = self.x
        build = {"type": "mcpToolCall", "id": "build", "status": "inProgress"}
        command = {**build, "type": "commandExecution"}
        j, before = self._pending_answer("before_answer", command, {"native_item": build, "terminal_only": True})
        path = x.sim_state["codex"] / "sessions" / (before["evidence"]["native_session_id"] + ".json")
        data = json.loads(path.read_text())
        turn, = data["turns"]
        self.assertEqual(len(before["tools"]), 2)
        for n, tools in enumerate(([{**build, "status": "completed"}], [], [{**command, "status": "completed"}])):
            turn["items"][1:-1] = tools
            path.write_text(json.dumps(data))
            x.stop_service(force=False)
            x.start_service()
            cmd = ("submit", "codex", "--reconcile", j, "--request-id", f"check-{n}", "--json")
            self.assertEqual(x.cli(*cmd).data["effect"], "reconciling")
            st = x.wait_state(j, {"completed", "outcome_unknown"})
            self.assertTrue(x.cli(*cmd).data["replayed"])
            self.assertEqual(st["attempt_id"], before["attempt_id"])
            if n < 2:
                self.assertEqual(st["state"], "outcome_unknown")
                self.assertIn("tool_calls_unfinished", x.result(j)["gaps"])
                self.assertError(x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")
        result = x.result(j)
        self.assertEqual(result["completeness"], "complete")
        self.assertEqual({(t["kind"], t["status"]) for t in result["tools"]},
                         {("mcpToolCall", "completed"), ("commandExecution", "completed")})
        h = x.job("agy", "review", extra=("--handoff", j))
        x.wait_state(h, {"completed"})
        self.assertEqual(len(x.business("codex")), 1)
        self.assertEqual(len(x.business("agy")), 1)

    def test_old_pending_tool_gap_without_identity_cannot_be_cleared_by_another_tool(self):
        x = self.x
        tool = {"type": "mcpToolCall", "id": "build", "status": "inProgress"}
        j, before = self._pending_answer("before_answer", tool)
        x.stop_service(force=False)
        # 仅在临时库还原旧版只存缺口、没有原生工具标识的待核实记录。
        with closing(sqlite3.connect(x.home / "xbridge.db")) as db, db:
            db.execute("UPDATE results SET tools='[]' WHERE job_id=?", (j,))
        path = x.sim_state["codex"] / "sessions" / (before["evidence"]["native_session_id"] + ".json")
        data = json.loads(path.read_text())
        data["turns"][0]["items"][1] = {**tool, "id": "other", "status": "completed"}
        path.write_text(json.dumps(data))
        x.start_service()
        self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
        x.wait_state(j, {"completed", "outcome_unknown"})
        self.assertIn("tool_calls_unfinished", x.result(j)["gaps"])
        self.assertError(x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertEqual(len(x.business("codex")), 1)
        self.assertFalse(x.business("agy"))

    def test_repeated_inconclusive_reconcile_keeps_live_answer_across_restart(self):
        x = self.x
        j, original = self._pending_answer("empty", {**DELEGATION, "kind": "toolResult"})
        path = x.sim_state["codex"] / "sessions" / (original["evidence"]["native_session_id"] + ".json")
        data = json.loads(path.read_text())
        turn, = data["turns"]
        turn["items"][-1]["text"] = "different history text"
        x.stop_service(force=False)
        self.assertEqual(x.result(j), original)
        x.start_service()
        for change in [
            {"items": []}, {"id": "wrong-turn"}, {"status": "inProgress", "completedAt": None},
            {"items": turn["items"][:1]}, {},
        ]:
            with self.subTest(change=change):
                path.write_text(json.dumps({**data, "turns": [{**turn, **change}]}))
                self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
                st = x.wait_state(j, {"completed", "outcome_unknown"}, timeout=5)
                if change:
                    self.assertEqual(st["state"], "outcome_unknown")
                    self.assertEqual(x.result(j), original)
                    self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertEqual(st["state"], "completed")
        self.assertEqual(x.result(j)["evidence"], original["evidence"])
        self.assertEqual(x.result(j)["text"], "live report")
        h = x.job("agy", "check", extra=("--handoff", j))
        x.wait_state(h, {"completed"})
        sent, = x.business("agy")
        self.assertEqual(json.loads(sent["text"].splitlines()[1]), {"result": "live report"})
        self.assertEqual(len(x.business("codex")), 1)
        self.assertFalse(any(e["method"] == "thread/resume" for e in x.sim_log("codex")))

    def test_restarting_during_verification_keeps_live_shared_turn(self):
        x = self.x
        j, before = self._pending_answer("lag", {**DELEGATION, "kind": "toolResult"}, {"native_item": AUTOMATION})
        self.assertIn("shared_turn", before["gaps"])
        x.stop_service(force=False)
        path = x.sim_state["codex"] / "sessions" / (before["evidence"]["native_session_id"] + ".json")
        data = json.loads(path.read_text())
        # 重查时原生存档已不含实时看到的自动化输入。
        items = data["turns"][0]["items"]
        items.remove(next(i for i in items if i.get("name") == AUTOMATION["name"]))
        path.write_text(json.dumps(data))
        x.start_service("crash_before_terminal_commit")
        self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
        self.assertEqual(x.service.wait(8), 86)
        x.start_service()
        x.wait_state(j, {"completed"})
        result = x.result(j)
        self.assertEqual((result["text"], result["evidence"]), (before["text"], before["evidence"]))
        self.assertEqual(result["gaps"], ["shared_turn"])
        self.assertError(x.submit("agy", "check", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertEqual(len(x.business("codex")), 1)
        self.assertFalse(x.business("agy"))

    def test_empty_terminal_items_check_history_even_with_live_final_answer(self):
        x = self.x
        user = {"type": "userMessage", "content": [{"type": "text", "text": "another input"}]}
        tool = {"type": "mcpToolCall", "id": "lookup", "server": "fixture", "tool": "read", "arguments": {}}
        cases = [
            ({**DELEGATION, "kind": "delegation"}, True, "shared_turn"),
            (AUTOMATION, True, "shared_turn"),
            ({**user, "clientId": "other"}, True, "shared_turn"),
            (user, True, "shared_turn"),
            (user, False, "shared_turn"),
            ({**tool, "status": "inProgress"}, True, "tool_calls_unfinished"),
            ({**tool, "status": "completed"}, True, None),
            ({**DELEGATION, "kind": "toolResult"}, True, None),
        ]
        for item, history_only, gap in cases:
            with self.subTest(item=item, history_only=history_only):
                j = x.job("codex", x.script(
                    {"empty_items": True}, {"native_item": item, "terminal_only": history_only},
                    {"say": "same answer", "phase": "final_answer"},
                ), extra=("--route", "direct"))
                x.wait_state(j, {"completed"})
                result = x.result(j)
                self.assertEqual(result["text"], "same answer")
                self.assertEqual(result["evidence"]["source"], "live")
                self.assertEqual(result["gaps"], [gap] if gap else [])
                self.assertEqual(result["completeness"], "partial" if gap else "complete")
                handoff = x.submit("agy", "check", extra=("--handoff", j), expect_ok=not gap)
                if gap:
                    self.assertError(handoff, "wrong_target")
                else:
                    x.wait_state(handoff.data["job_id"], {"completed"})
        self.assertEqual(len(x.business("codex")), len(cases))
        self.assertEqual(len(x.business("agy")), 2)

    def test_empty_snapshot_does_not_import_other_turns_or_count_own_steer(self):
        x = self.x
        first = x.job("codex", x.script({"native_item": DELEGATION}, {"say": "mixed"}))
        x.wait_state(first, {"completed"})
        self.assertEqual(x.result(first)["gaps"], ["shared_turn"])
        gate = x.gate("empty-snapshot")
        j = x.job("codex", x.script(
            {"empty_items": True}, {"wait_gate": str(gate)}, {"say": "mine", "phase": "final_answer"},
        ), extra=("--resume", first, "--route", "direct"))
        x.wait_state(j, {"running"})
        self.assertEqual(x.cli("submit", "codex", "--steer", j, "--prompt", "clarify", "--json").data["effect"], "steered")
        x.release(gate, "go")
        x.wait_state(j, {"completed"})
        result = x.result(j)
        self.assertEqual(result["text"], "mine")
        self.assertEqual(result["gaps"], [])
        self.assertEqual(result["steer_writes"], 1)
        self.assertEqual(len(x.controls("codex", "thread/read")), 1)
        target = x.job("agy", "check", extra=("--handoff", j))
        x.wait_state(target, {"completed"})
        self.assertEqual(len(x.business("agy")), 1)

    def test_foreign_input_in_live_events_terminal_items_or_readback(self):
        x = self.x
        for flags, step in [
            ({"empty_items": True}, {"native_item": {**DELEGATION, "kind": "delegation", "isSteer": True}}),
            ({}, {"native_item": DELEGATION, "terminal_only": True}),
            ({"hidden": True}, {"native_item": {**AUTOMATION, "namespace": "other", "kind": "automation"}}),
            ({}, {"native_item": {"type": "userMessage", "clientId": "other", "content": []}}),
            ({}, {"native_item": {"type": "userMessage", "content": []}}),
        ]:
            with self.subTest(flags=flags, step=step):
                j = x.job("codex", x.script(flags, step, {"say": "mixed", "phase": "final_answer"}))
                x.wait_state(j, {"completed"})
                result = x.result(j)
                self.assertEqual(result["text"], "mixed")
                self.assertEqual(result["evidence"]["source"], "reconcile" if flags.get("hidden") else "live")
                self.assertEqual(result["completeness"], "partial")
                self.assertEqual(result["gaps"], ["shared_turn"])
                self.assertError(x.submit("agy", "review", extra=("--handoff", j), expect_ok=False), "wrong_target")
        self.assertEqual(x.business("agy"), [])

    def test_reconcile_distinguishes_own_steer_from_incoming_delegation(self):
        x = self.x
        for shared in (False, True):
            with self.subTest(shared=shared):
                x.stop_service()
                x.start_service("crash_before_terminal_commit")
                gate = x.gate(f"steer-{shared}")
                item = DELEGATION if shared else {**DELEGATION, "kind": "toolResult"}
                j = x.job("codex", x.script({"wait_gate": str(gate)}, {"native_item": item}, {"say": "done"}))
                x.wait_state(j, {"running"})
                ctl = x.cli("submit", "codex", "--steer", j, "--prompt", "clarify", "--json")
                self.assertEqual(ctl.data["effect"], "steered")
                x.release(gate, "ok")
                self.assertEqual(x.service.wait(8), 86)
                x.start_service()
                self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
                x.wait_state(j, {"completed"})
                result = x.result(j)
                self.assertEqual(result["gaps"], ["shared_turn"] if shared else [])
                self.assertEqual(result["completeness"], "partial" if shared else "complete")
                self.assertEqual(result["steer_writes"], 1)
        self.assertEqual([row["method"] for row in x.business("codex")], ["turn/start", "turn/steer"] * 2)

    def test_control_replay_and_targeted_steering(self):
        x = self.x
        gate = x.gate("work")
        j = x.job("codex", x.script({"tool": {"wait_file": str(gate)}}, {"say": "finished"}))
        st = x.wait_state(j, {"running"})
        args = ["submit", "codex", "--steer", j, "--prompt", "correct", "--json"]
        self.assertError(x.cli(*args, "--expect-turn", "stale"), "wrong_target")
        self.assertError(x.cli(*args, client="reader"), "not_controller")
        args += ["--request-id", "steer1", "--expect-turn", st["native_turn_id"]]
        r = x.cli(*args)
        self.assertEqual(r.data["effect"], "steered", r.stderr)
        self.assertTrue(x.cli(*args).data["replayed"])
        x.release(gate, "OK")
        self.assertEqual(x.wait_state(j, {"completed"})["native_turn_id"], st["native_turn_id"])
        self.assertEqual(x.result(j)["steer_writes"], 1)
        self.assertEqual(x.result(j)["completeness"], "complete")
        self.assertEqual([v["method"] for v in x.business("codex")], ["turn/start", "turn/steer"])
        self.assertError(x.cli("submit", "codex", "--steer", j, "--prompt", "late", "--json"), "wrong_target")

    def test_acp_early_response_does_not_end_steered_prompt(self):
        x = self.x
        j = x.job("agy", x.script({"say": "first "}, {"sleep": 0.55}))
        x.wait_state(j, {"running"})
        gate = x.gate("second")
        steer = x.script({"tool": {"wait_file": str(gate)}}, {"say": "after"})
        ctl = x.cli("submit", "agy", "--steer", j, "--prompt", steer, "--json")
        self.assertEqual(ctl.data["effect"], "written", ctl.stderr)
        time.sleep(0.7)
        self.assertFalse(x.result(j)["final"])
        x.release(gate, "go")
        x.wait_state(j, {"completed"})
        self.assertIn("after", x.result(j)["text"])
        self.assertEqual(x.result(j)["steer_writes"], 1)

    def test_priority_and_edit_are_local_before_dispatch(self):
        x = self.x
        gate = x.gate("blocked")
        j = x.job("agy", x.script({"say": "first"}, {"tool": {"wait_file": str(gate)}}))
        x.wait_state(j, {"running"})
        second, third = [x.job("agy", text, extra=("--resume", j)) for text in ("second", "third")]
        self.assertError(x.cli("submit", "agy", "--release", j, "--json"), "session_busy")
        self.assertEqual(x.cli("submit", "agy", "--promote", third, "--json").data["effect"], "promoted")
        self.assertEqual(
            x.cli("submit", "agy", "--edit", third, "--prompt", "revised", "--json").data["effect"], "edited"
        )
        x.release(gate, "go")
        x.wait_state(second, {"completed"})
        self.assertEqual([m["text"] for m in x.business("agy")][1:], ["revised", "second"])

    def test_planning_and_selected_model(self):
        x = self.x
        x.stop_service()
        for engine in ("agy", "codex"):
            d = x.cli("doctor", engine, "--plan", "steer", "--json")
            self.assertEqual(
                d.data["engines"][engine]["plan"], ["turn/steer" if engine == "codex" else "session/prompt"]
            )
        self.assertFalse(x.socket_ok())
        x.start_service()
        for engine in ("agy", "codex"):
            bad = x.job(engine, "no", extra=("--model", "wrong"))
            self.assertEqual(x.wait_state(bad, {"failed"})["business_inputs"], 0)
            model = "sim-" + engine
            j = x.job(engine, "good", extra=("--model", model))
            x.wait_state(j, {"completed"})
            d = x.cli("doctor", engine, "--plan", "submit", "--json").data
            self.assertEqual(d["engines"][engine]["last_session"]["model"], model)
            self.assertIn(model, d["engines"][engine]["last_session"]["models"])

    def test_fork_and_handoff_preserve_lineage_and_limit_context(self):
        x = self.x
        j = x.job("codex", x.script({"say": "visible-result"}, {"think": "private"}))
        st = x.wait_state(j, {"completed"})
        child = x.job("codex", "new", extra=("--fork", j), cwd=False)
        child_status = x.wait_state(child, {"completed"})
        self.assertNotEqual(child_status["native_session_id"], st["native_session_id"])
        self.assertEqual(child_status["parent_job"], j)
        fork_log = next(e for e in x.sim_log("codex") if e["method"] == "thread/fork")
        self.assertEqual(fork_log["last"], st["native_turn_id"])
        agy = x.job("agy", "new question", extra=("--handoff", j))
        self.assertEqual(x.wait_state(agy, {"completed"})["branch"], "handoff")
        prompt = x.business("agy")[0]["text"]
        self.assertIn("visible-result", prompt)
        self.assertNotIn("private", prompt)
        branch = x.job("agy", "new", extra=("--fork", agy), cwd=False)
        self.assertEqual(x.wait_state(branch, {"completed"})["parent_job"], agy)
        self.assertError(x.submit("agy", "new", extra=("--fork", j), expect_ok=False), "binding_mismatch")

    def test_direct_unknown_terminal_reconciled_without_resume(self):
        x = self.x
        x.stop_service()
        x.start_service("crash_before_terminal_commit")
        j = x.job("codex", x.script({"say": "found"}))
        self.assertEqual(x.service.wait(8), 86)
        x.start_service()
        self.assertEqual(x.status(j)["state"], "outcome_unknown")
        self.assertEqual(x.cli("submit", "codex", "--reconcile", j, "--json").data["effect"], "reconciling")
        x.wait_state(j, {"completed"})
        self.assertEqual(x.result(j)["text"], "found")
        self.assertEqual(len(x.business("codex")), 1)
        self.assertFalse(any(r["method"] == "thread/resume" for r in x.sim_log("codex")))

    def test_upgrade_from_v1_and_protect_active_work(self):
        x = self.x
        gate = x.gate("upgrade")
        prompt = x.script({"say": "original"}, {"tool": {"wait_file": str(gate)}})
        j = x.job("codex", prompt, request_id="old")
        x.wait_state(j, {"running"})
        self.assertError(x.cli("service", "stop", "--json"), "session_busy")
        x.release(gate, "go")
        old = x.wait_state(j, {"completed"})
        x.stop_service()
        # 只在临时夹具还原 v1 表结构，不触碰既有数据库。
        with closing(sqlite3.connect(x.home / "xbridge.db")) as db, db:
            db.execute("DROP INDEX message_identity")
            db.execute("DROP TABLE session_models")
            for col in ("route", "branch", "parent_job", "native_home", "queued_submission_id", "client_message_id"):
                db.execute(f"ALTER TABLE jobs DROP COLUMN {col}")
            db.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
        self.assertEqual(x.status(j)["last_seq"], old["last_seq"])
        # 在最后写版本号时注入故障，确认所有列在同一事务里回滚，重试仍能迁移。
        with closing(sqlite3.connect(x.home / "xbridge.db")) as db, db:
            db.execute(
                "CREATE TRIGGER block_upgrade BEFORE INSERT ON meta WHEN NEW.key='schema_version' "
                "BEGIN SELECT RAISE(ABORT,'test migration failure'); END"
            )
        failed = x.start_service(wait=False)
        self.assertEqual(failed.wait(8), 3)
        self.assertNotIn("route", {r["name"] for r in x.rows("PRAGMA table_info(jobs)")})
        self.assertEqual(x.rows("SELECT value FROM meta WHERE key='schema_version'")[0]["value"], "1")
        with closing(sqlite3.connect(x.home / "xbridge.db")) as db, db:
            db.execute("DROP TRIGGER block_upgrade")
        x.start_service()
        self.assertEqual(x.rows("SELECT value FROM meta WHERE key='schema_version'")[0]["value"], "2")
        self.assertEqual(x.job("codex", prompt, request_id="old"), j)
        self.assertEqual(x.status(j)["native_turn_id"], old["native_turn_id"])
        self.assertEqual(len(x.business("codex")), 1)
