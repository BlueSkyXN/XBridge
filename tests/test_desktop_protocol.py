"""离线模拟 Codex 升级前后的协议导出和同一版本的实际服务。"""

import json
from typing import ClassVar

from tests.harness import PY, XBTestCase


def schema_fixture():
    def fields(names):
        return {"properties": {key: {} for key in names.split()}}

    def ref(name):
        return {"$ref": "#/definitions/v2/" + name}

    def variant(tag, names):
        return {"properties": {"type": {"enum": [tag]}, **fields(names)["properties"]}}

    params = {
        "thread/read": fields("threadId includeTurns"),
        "thread/turns/list": fields("threadId cursor limit sortDirection itemsView"),
        "thread/queue/list": fields("threadId cursor limit"),
        "thread/queue/add": fields("threadId clientUserMessageId input"),
        "thread/queue/update": fields("threadId queuedSubmissionId input"),
        "thread/queue/reorder": fields("threadId queuedSubmissionIds"),
        "thread/queue/delete": fields("threadId queuedSubmissionId"),
    }
    params["thread/turns/list"]["properties"]["itemsView"] = {"anyOf": [{"enum": ["full"]}]}
    params["thread/queue/add"]["properties"]["input"] = {"items": {"oneOf": [variant("text", "text")]}}
    # 类型名可以变化，且有的客户端用 anyOf 包裹消息的不同表示。
    types = {
        "ThreadReadResponse": {"properties": {"thread": fields("id cwd ephemeral")}},
        "QueueItem": fields("id clientUserMessageId input"),
        "ThreadQueueListResponse": {"properties": {"data": {"items": ref("QueueItem")}, "nextCursor": {}}},
        "ThreadQueueAddResponse": {"properties": {"queuedSubmission": ref("QueueItem")}},
        "ThreadQueueUpdateResponse": {"properties": {"queuedSubmission": ref("QueueItem")}},
        "ThreadQueueDeleteResponse": {"properties": {"deleted": {"type": "boolean"}}},
        "ThreadTurnsListResponse": {"properties": {"data": {"items": ref("Row")}, "nextCursor": {}}},
        "Row": fields("id status completedAt items"),
        "Message": {"oneOf": [variant("userMessage", "clientId content"), variant("agentMessage", "text phase")]},
    }
    types["Row"]["properties"]["items"] = {"items": {"anyOf": [ref("Message")]}}
    methods = [{"properties": {"method": {"enum": [method]}, "params": shape}} for method, shape in params.items()]
    return {"definitions": {"v2": types, "ClientRequest": {"oneOf": methods}}}


class DesktopProtocol(XBTestCase):
    autostart = False
    config: ClassVar[dict] = {"timeouts": {"queue_poll_s": 0.08}}

    def setUp(self):
        super().setUp()
        home = self.x.home
        self.schema = schema_fixture()
        self.schema_path = home / "schema.json"
        self.thread = self.x.sim_state["codex"] / "sessions/thr_probe.json"
        self.thread.parent.mkdir(parents=True)
        self.thread.write_text(json.dumps({"cwd": str(self.x.ws["ws1"].resolve()), "queue": [], "turns": []}))
        cfg = json.loads((home / "config.json").read_text())
        engine = cfg["engines"]["codex"]
        launcher = home / "codex"
        launcher.write_text(
            f"#!{PY}\n"
            "import os, pathlib, shutil, sys\n"
            "if sys.argv[1:3] == ['app-server', 'generate-json-schema']:\n"
            "    assert '--experimental' in sys.argv\n"
            "    out = pathlib.Path(sys.argv[sys.argv.index('--out') + 1])\n"
            f"    shutil.copyfile({str(self.schema_path)!r}, out / 'codex_app_server_protocol.schemas.json')\n"
            "else:\n"
            f"    os.execv({PY!r}, {engine['command']!r})\n"
        )
        launcher.chmod(0o700)
        engine["command"] = [str(launcher), "app-server"]
        (home / "config.json").write_text(json.dumps(cfg))

    def plan(self):
        self.schema_path.write_text(json.dumps(self.schema))
        result = self.x.cli("doctor", "codex", "--plan", "desktop", "--json")
        self.assertFalse(self.x.socket_ok())
        self.assertFalse(self.x.sim_log("codex"))
        return result.data["engines"]["codex"]["desktop"]

    def submit(self):
        return self.x.job("codex", "check", extra=("--native-session", "thr_probe", "--access", "full"))

    def test_plan_follows_new_names_and_checks_new_required_parameters(self):
        self.assertEqual(self.plan()["status"], "compatible")
        for req in self.schema["definitions"]["ClientRequest"]["oneOf"]:
            if "thread/queue/add" in req["properties"]["method"]["enum"]:
                req["properties"]["params"]["required"] = ["serverNonce"]
        self.assertIn("thread/queue/add", self.plan()["missing"])
        job = self.x.wait_state(self.submit(), {"failed"})
        self.assertEqual(job["delivery"], "not_sent")
        self.assertEqual(job["error"]["details"]["desktop"]["status"], "incompatible")
        self.assertFalse(self.x.business("codex"))
        # 仅阻止桌面入队，直接会话仍能独立执行。
        direct = self.x.job("codex", "direct")
        self.x.wait_state(direct, {"completed"})
        self.assertEqual([r["method"] for r in self.x.business("codex")], ["turn/start"])

    def test_missing_history_identity_and_bad_schema_prevent_writes(self):
        types = self.schema["definitions"]["v2"]
        del types["Message"]["oneOf"][0]["properties"]["clientId"]
        self.assertIn("userMessage.clientId", self.plan()["missing"])
        self.schema = {}
        self.assertEqual(self.plan()["status"], "unavailable")
        self.assertEqual(self.x.wait_state(self.submit(), {"failed"})["delivery"], "not_sent")
        self.assertFalse(self.x.business("codex"))

    def test_missing_optional_control_blocks_only_that_action(self):
        self.schema["definitions"]["v2"].pop("ThreadQueueUpdateResponse")
        check = self.plan()
        self.assertEqual(check["status"], "compatible")
        self.assertEqual(check["controls"], {"edit": False, "promote": True, "withdraw": True})
        job = self.submit()
        self.x.wait_state(job, {"native_queued"})
        result = self.x.cli("submit", "codex", "--edit", job, "--prompt", "changed", "--json")
        self.assertError(result, "engine_protocol_error", 7)
        self.assertEqual(json.loads(self.thread.read_text())["queue"][0]["input"][0]["text"], "check")
        self.x.cli("cancel", job, "--json")
        self.assertEqual(self.x.wait_state(job, {"cancelled"})["cancel"], "withdrawn")
