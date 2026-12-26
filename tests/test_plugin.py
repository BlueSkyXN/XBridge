"""在没有全局 CLI 的工作目录里验证插件包。"""

import json
import subprocess
import sys
import tomllib
from zipfile import ZipFile

from tests.harness import ENGINES, REPO, XBTestCase


class PluginBundle(XBTestCase):
    autostart = False

    def setUp(self):
        super().setUp()
        self.dist = self.x.home / "离线 插件"
        self.cwd = self.x.ws["ws1"]
        subprocess.run(
            [sys.executable, "-I", "-B", REPO / "scripts/build_plugin.py", "--out-dir", self.dist],
            check=True,
            cwd=self.cwd,
            capture_output=True,
        )

    def test_marketplace_and_session_plugin_have_the_same_payload(self):
        prefix = "xbridge-marketplace/"
        root = prefix + "plugins/xbridge/"
        with ZipFile(self.dist / "xbridge.zip") as session, ZipFile(self.dist / "xbridge-marketplace.zip") as market:
            cc = json.loads(market.read(prefix + ".claude-plugin/marketplace.json"))
            cx = json.loads(market.read(prefix + ".agents/plugins/marketplace.json"))
            self.assertEqual(cc["plugins"][0]["source"], "./plugins/xbridge")
            self.assertEqual(cx["plugins"][0]["source"], {"source": "local", "path": "./plugins/xbridge"})
            self.assertEqual(cx["name"], cc["name"])
            version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
            self.assertEqual(cc["plugins"][0]["version"], version)
            self.assertIn(f'__version__ = "{version}"', session.read("src/xbridge/__init__.py").decode())
            contents = {
                ".claude-plugin/plugin.json",
                ".codex-plugin/plugin.json",
                "README.md",
                "LICENSE",
                "docs/contract.md",
                "docs/design.md",
                "skills/xbridge/SKILL.md",
                "skills/xbridge/scripts/run.py",
            }
            contents.update(p.relative_to(REPO).as_posix() for p in (REPO / "src/xbridge").rglob("*.py"))
            self.assertCountEqual(session.namelist(), contents)
            self.assertEqual(len(market.namelist()), len(contents) + 2)
            for name in contents:
                self.assertEqual(session.read(name), (REPO / name).read_bytes())
                self.assertEqual(market.read(root + name), session.read(name))

    def test_git_marketplace_matches_archive_and_has_no_extra_files(self):
        with ZipFile(self.dist / "xbridge-marketplace.zip") as market:
            actual = {
                p.relative_to(REPO).as_posix()
                for p in (REPO / "plugins/xbridge").rglob("*")
                if p.is_file() and "__pycache__" not in p.parts
            }
            actual.update({".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"})
            self.assertCountEqual(market.namelist(), ["xbridge-marketplace/" + name for name in actual])
            for name in actual:
                path = REPO / name
                self.assertEqual(path.resolve(), path)
                self.assertEqual(path.read_bytes(), market.read("xbridge-marketplace/" + name), name)

    def test_packaged_cli_autostart_watch_and_offline_result(self):
        package = self.dist / "cache"
        with ZipFile(self.dist / "xbridge.zip") as archive:
            archive.extractall(package)
        # 工作区和状态目录都可能有同名文件。命令行及按需启动的服务均需使用插件自己的代码。
        for folder in (self.cwd, self.x.home):
            (folder / "xbridge.py").write_text("raise RuntimeError('wrong module')\n")
        (self.cwd / "task.txt").write_text("plugin smoke")

        def command(*args, expected=0):
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    package / "skills/xbridge/scripts/run.py",
                    "--client-id",
                    "plugin",
                    *args,
                ],
                env={"HOME": str(self.x.home), "XBRIDGE_HOME": str(self.x.home), "PATH": "/usr/bin:/bin"},
                cwd=self.cwd,
                text=True,
                check=False,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
            return json.loads(result.stdout.splitlines()[-1])

        for name in ("claude", "zcode"):
            err = command("doctor", name, "--plan", "respond", "--json", expected=2)["error"]
            self.assertEqual(err["code"], "invalid_argument")
            self.assertCountEqual(err["details"]["known"], ENGINES)
        for engine in ENGINES:
            profile = ("--profile", "questions") if engine == "codex" else ()
            plan = command("doctor", engine, *profile, "--plan", "respond", "--json")
            self.assertTrue(plan["engines"][engine]["plan"])
            self.assertFalse(self.x.socket_ok())

        for engine in ENGINES:
            with self.subTest(engine=engine):
                job = command(
                    "submit",
                    engine,
                    "--cwd",
                    ".",
                    "--prompt-file",
                    "task.txt",
                    "--request-id",
                    engine,
                    "--access",
                    "read-only",
                    "--json",
                )["job_id"]
                end = command("watch", job, "--timeout", "8", "--jsonl")
                self.assertEqual(end["reason"], "terminal")
                self.assertTrue(command("service", "stop", "--json")["stopped"])
                self.assertEqual(command("result", job, "--json")["text"], "echo: plugin smoke")
                self.assertFalse(self.x.socket_ok())
                self.assertEqual(len(self.x.business(engine)), 1)
        (self.cwd / "ask.txt").write_text(self.x.script({"question": {}}, {"say": "answered"}))
        (self.cwd / "choice.txt").write_text("a\n")
        jobs = []
        for engine in ENGINES:
            profile = ("--profile", "questions") if engine == "codex" else ()
            j = command("submit", engine, *profile, "--route", "direct", "--cwd", ".", "--access", "read-only",
                        "--prompt-file", "ask.txt", "--request-id", "ask-" + engine, "--json")["job_id"]
            jobs.append(j)
            wait = command("wait", j, "--timeout", "8", "--json", expected=10)
            self.assertEqual(wait["reason"], "input_required")
            question, = wait["jobs"][0]["pending_requests"]
            response = command("submit", engine, "--respond", j, "--question-key", question["key"],
                               "--prompt-file", "choice.txt", "--request-id", "reply-" + engine, "--json")
            self.assertEqual(response["effect"], "answered")
        self.assertEqual(command("wait", *jobs, "--all", "--timeout", "8", "--json")["ready"], jobs)
        self.assertTrue(command("service", "stop", "--json")["stopped"])
        for j in jobs:
            self.assertEqual(command("result", j, "--json")["text"], "answered")
        self.assertFalse(list(package.rglob("__pycache__")))
