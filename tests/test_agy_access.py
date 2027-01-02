"""在临时配置中验证 AGY 启动参数、只读冲突与服务重载。"""

import json
from unittest.mock import Mock

from src.xbridge import cli
from src.xbridge.errors import XBError
from tests.harness import XBTestCase

SKIP = "--dangerously-skip-permissions"


class AgyAccess(XBTestCase):
    autostart = False

    def configure(self, **settings):
        path = self.x.home / "config.json"
        data = json.loads(path.read_text())
        data["engines"]["agy"].update(settings)
        path.write_text(json.dumps(data))

    def doctor(self, *extra):
        r = self.x.cli("doctor", "agy", "--plan", "submit", *extra, "--json")
        self.assertEqual(r.rc, 0, r.stderr)
        return r.data["engines"]["agy"]

    def test_full_default_and_read_only_use_separate_processes(self):
        x = self.x
        self.configure(process_mode="shared", args_by_access={"full": [SKIP]})
        full = x.cli("submit", "agy", "--cwd", str(x.ws["ws1"]), "--prompt", "ordinary",
                     "--request-id", "full", "--json").data["job_id"]
        x.wait_state(full, {"completed"})
        ro = x.job("agy", "review")
        x.wait_state(ro, {"completed"})
        starts = [e["argv"] for e in x.sim_log("agy") if e["method"] == "start"]
        self.assertEqual([(SKIP in a, "--sandbox" in a) for a in starts], [(True, False), (False, True)])
        self.assertEqual(x.status(full)["access"], "full")
        self.assertEqual(x.status(ro)["access"], "read-only")
        self.assertEqual(self.doctor()["access_flags"]["service"]["full"],
                         {"sandbox": False, "skip_permissions": True})

    def test_read_only_refuses_common_bypass_before_launch(self):
        x = self.x
        command = json.loads((x.home / "config.json").read_text())["engines"]["agy"]["command"]
        self.configure(command=[*command, SKIP])
        rejected = x.submit("agy", "do not dispatch", expect_ok=False,
                            extra=("--accept-unverified-isolation",))
        self.assertError(rejected, "permission_denied", 4)
        self.assertIn("args_by_access.full", rejected.data["error"]["next"])
        self.assertFalse(x.sim_log("agy"))
        self.assertEqual(x.rows("SELECT COUNT(*) AS n FROM jobs")[0]["n"], 0)

    def test_read_only_requires_enabled_sandbox_even_with_isolation_override(self):
        self.configure(profiles={
            "empty": {"args_by_access": {"read-only": []}},
            "off": {"args_by_access": {"read-only": ["--sandbox", "--sandbox=false"]}},
        })
        for profile in ("empty", "off"):
            with self.subTest(profile=profile):
                args = ("--profile", profile, "--accept-unverified-isolation")
                self.assertError(self.x.submit("agy", "stop", extra=args, expect_ok=False), "permission_denied")
                self.assertFalse(self.doctor("--profile", profile)["access_flags"]["configured"]["read-only"]["sandbox"])
        self.assertFalse(self.x.sim_log("agy"))

    def test_changed_flags_only_affect_selected_access(self):
        x = self.x
        x.start_service()
        self.configure(args_by_access={"full": [SKIP, "synthetic-private-argument"]})
        for access in ((), ("--access", "full")):
            r = x.cli("submit", "agy", "--cwd", str(x.ws["ws1"]), "--prompt", "hold", *access, "--json")
            self.assertError(r, "binding_mismatch")
            self.assertNotIn("synthetic-private-argument", r.stdout + r.stderr)
        j = x.job("agy", "only read", request_id="accepted")
        x.wait_state(j, {"completed"})
        self.configure(args_by_access={"read-only": ["--sandbox", SKIP]})
        self.assertError(x.submit("agy", "stop", expect_ok=False), "binding_mismatch")
        self.assertEqual(x.job("agy", "only read", request_id="accepted"), j)
        self.assertEqual(len(x.business("agy")), 1)

    def test_older_service_cannot_receive_unchecked_submissions(self):
        client = Mock()
        client.call.side_effect = XBError("invalid_argument", "unknown operation 'submit_v3'")
        args = cli.build_parser().parse_args(["submit", "agy", "--prompt", "check", "--access", "read-only", "--json"])
        with self.assertRaises(XBError) as caught:
            cli.cmd_submit(args, client)
        self.assertEqual(caught.exception.code, "service_unavailable")
        self.assertIn("restart", caught.exception.next_step)
        client.call.assert_called_once()
        self.assertEqual(client.call.call_args.args[0], "submit_v3")

    def test_named_profile_cannot_mix_skip_and_read_only(self):
        self.configure(profiles={"bad": {"args_by_access": {"read-only": ["--sandbox", SKIP + "=true"]}},
                                 "safe": {"args_by_access": {"read-only": ["--sandbox", SKIP + "=false"]}}})
        bad = self.doctor("--profile", "bad")
        self.assertTrue(bad["access_flags"]["configured"]["read-only"]["skip_permissions"])
        self.assertTrue(any("read-only" in msg for msg in bad["gaps"]))
        self.assertFalse(self.doctor("--profile", "safe")["access_flags"]["configured"]["read-only"]["skip_permissions"])
        rejected = self.x.submit("agy", "blocked", extra=("--profile", "bad"), expect_ok=False)
        self.assertError(rejected, "permission_denied")
        self.assertFalse(self.x.sim_log("agy"))

    def test_old_job_is_checked_again_after_service_restart(self):
        x = self.x
        x.start_service(faults="crash_after_accept_commit")
        rid, prompt = "old-read-only", "never send this"
        lost = x.submit("agy", prompt, request_id=rid, expect_ok=False)
        self.assertEqual(x.service.wait(15), 86)
        self.assertError(lost, "service_unavailable", 3)
        self.configure(args_by_access={"read-only": ["--sandbox", "-dangerously-skip-permissions=1"]})
        x.start_service()
        held = x.cli("status", "--request-id", rid, "--json").data
        self.assertEqual(held["hold"], "service_restarted")
        receipt = x.submit("agy", prompt, request_id=rid).data
        self.assertEqual(receipt["job_id"], held["job_id"])
        self.assertTrue(receipt["replayed"])
        stopped = x.wait_state(held["job_id"], {"failed"})
        self.assertEqual(stopped["error"]["code"], "permission_denied")
        self.assertEqual(stopped["delivery"], "not_sent")
        self.assertFalse(x.sim_log("agy"))

    def test_malformed_access_args_fail_without_echoing_values(self):
        x = self.x
        self.configure(profiles={"bad": {"args_by_access": {"full": "synthetic-private-value"}}})
        check = x.cli("doctor", "agy", "--profile", "bad", "--json")
        self.assertError(check, "invalid_argument")
        self.assertNotIn("synthetic-private-value", check.stdout + check.stderr)
        rejected = x.submit("agy", "stop", extra=("--access", "full", "--profile", "bad"), expect_ok=False)
        self.assertError(rejected, "invalid_argument")
        self.assertFalse(x.sim_log("agy"))
        self.assertTrue(self.doctor()["access_flags"]["service"]["read-only"]["sandbox"])

    def test_doctor_distinguishes_live_service_from_config_without_exposing_arguments(self):
        x = self.x
        x.start_service()
        self.configure(args_by_access={"full": [SKIP, "synthetic-private-argument"]})
        report = self.doctor()
        flags = report["access_flags"]
        self.assertTrue(flags["configured"]["full"]["skip_permissions"])
        self.assertFalse(flags["service"]["full"]["skip_permissions"])
        self.assertTrue(any("restart" in msg for msg in report["gaps"]))
        self.assertNotIn("synthetic-private-argument", json.dumps(report))
        x.stop_service(force=False)
        stopped = self.doctor()["access_flags"]
        self.assertIsNone(stopped["service"])
        self.assertFalse(x.socket_ok())
        self.assertFalse(x.sim_log("agy"))
