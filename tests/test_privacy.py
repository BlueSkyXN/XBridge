"""只用合成标记检查进程环境和启动诊断。"""

import json
import os
from unittest.mock import patch

from tests.harness import PY, XBTestCase


class PrivateStartup(XBTestCase):
    autostart = False

    def setUp(self):
        super().setUp()
        self.probe = self.x.home / "probe.py"
        self.probe.write_text(
            """import json, os, sys
from pathlib import Path
flags = {k: os.getenv(k) is not None for k in ("PRIVATE_FIXTURE", "ALLOWED_FIXTURE", "PROFILE_FIXTURE")}
Path(sys.argv[1]).write_text(json.dumps(flags))
if sys.argv[2] == "version":
    print("probe 0.0.0")
else:
    req = json.loads(sys.stdin.readline())
    print("synthetic-engine-diagnostic", file=sys.stderr, flush=True)
    if sys.argv[2] == "agy":
        error = {"code": -32600, "message": "synthetic-error-body", "data": "synthetic-rpc-data"}
        print(json.dumps({"id": req["id"], "error": error}), flush=True)
"""
        )
        config = self.x.home / "config.json"
        cfg = json.loads(config.read_text())
        cfg["service_env_passthrough"] = ["ALLOWED_FIXTURE"]
        for name, spec in cfg["engines"].items():
            spec["env"] = {"PROFILE_FIXTURE": "enabled"}
            spec["version_command"] = [PY, str(self.probe), str(self.x.home / "version"), "version"]
            spec["command"] = [PY, str(self.probe), str(self.x.home / name), name, "synthetic-private-argument"]
        config.write_text(json.dumps(cfg))

    def assert_environment(self, name):
        self.assertEqual(
            json.loads((self.x.home / name).read_text()),
            {"PRIVATE_FIXTURE": False, "ALLOWED_FIXTURE": True, "PROFILE_FIXTURE": True},
        )

    def test_foreground_and_doctor_use_explicit_environment(self):
        with patch.dict(os.environ, PRIVATE_FIXTURE="hidden", ALLOWED_FIXTURE="allowed"):
            self.x.start_service()
            result = self.x.cli("doctor", "agy", "--handshake", "--json")
        self.assertEqual(result.data["engines"]["agy"]["handshake"]["status"], "failed")
        self.assert_environment("version")
        self.assert_environment("agy")
        self.assertNotIn("synthetic-", result.stdout + result.stderr)

    def test_autostart_does_not_persist_launch_arguments_or_diagnostics(self):
        with patch.dict(os.environ, PRIVATE_FIXTURE="hidden", ALLOWED_FIXTURE="allowed"):
            for engine in ("agy", "codex"):
                job = self.x.job(engine, "test")
                status = self.x.wait_state(job, {"failed"})
                self.assertEqual(status["delivery"], "not_sent")
                self.assert_environment(engine)
                self.assertNotIn("synthetic-", json.dumps([status, self.x.events(job), self.x.result(job)]))
        rows = self.x.rows("SELECT argv FROM connections")
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(json.loads(row["argv"]), [PY])
        self.x.stop_service()
        self.assertNotIn("synthetic-", (self.x.home / "logs/service.log").read_text())
