"""进程级测试夹具：真实服务、真实 CLI 进程、经管道通信的模拟引擎。"""

from __future__ import annotations

import copy
import json
import os
import queue
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
SIM = REPO / "tests" / "sims" / "engine_sim.py"
PY = sys.executable
ENGINES = ("agy", "codex")


@dataclass
class CliResult:
    rc: int
    data: Any
    stdout: str
    stderr: str

    @property
    def code(self) -> str | None:
        if isinstance(self.data, dict) and isinstance(self.data.get("error"), dict):
            return self.data["error"].get("code")
        return None


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class XEnv:
    def __init__(self, config: dict | None = None, sim_args: dict[str, list[str]] | None = None, extra_engines: dict | None = None) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="xbt", dir="/tmp"))
        self.ws = {}
        for name in ("ws1", "ws2"):
            path = self.home / name
            path.mkdir()
            self.ws[name] = path
        (self.home / "prompts").mkdir()
        (self.home / "gates").mkdir()
        sim_args = sim_args or {}
        self.sim_state = {e: self.home / f"sim-{e}" for e in ENGINES}
        protocols = {"agy": "acp", "codex": "codex"}
        engines = {}
        for e in ENGINES:
            engines[e] = {
                "command": [PY, str(SIM), "--protocol", protocols[e], "--state-dir", str(self.sim_state[e]), *sim_args.get(e, [])],
                "version_command": [PY, str(SIM), "--version"],
                "isolation_verified": True,
                "baseline_version": "0.0.0",
            }
        for name, spec in (extra_engines or {}).items():
            state = self.home / f"sim-{name}"
            self.sim_state[name] = state
            engines[name] = {
                "protocol": spec["protocol"],
                "command": [PY, str(SIM), "--protocol", spec["protocol"], "--state-dir", str(state), *spec.get("args", [])],
                "isolation_verified": True,
                "baseline_version": "0.0.0",
            }
        cfg = {
            "engines": engines,
            "timeouts": {"cancel_confirm_s": 3, "settle_s": 2, "acp_next_prompt_guard_s": 0.2, "quiet_warn_s": 600},
            "idle": {"session_release_s": 120, "service_exit_s": 0},
            "policy": {"permission": "hold", "permission_timeout_s": 120},
        }
        cfg = _merge(cfg, config or {})
        (self.home / "config.json").write_text(json.dumps(cfg, indent=2))
        self.service: subprocess.Popen | None = None
        self._log = open(self.home / "service-test.log", "ab")

    # -- 进程 -----------------------------------------------------------------
    def env(self, client: str = "client-a", faults: str | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("XBRIDGE_")}
        env.update(XBRIDGE_HOME=str(self.home), PYTHONPATH=str(SRC), XBRIDGE_CLIENT_ID=client)
        if faults:
            env["XBRIDGE_FAULTS"] = faults
        return env

    def start_service(self, faults: str | None = None, wait: bool = True) -> subprocess.Popen:
        self.service = subprocess.Popen(
            [PY, "-m", "xbridge", "service", "run"],
            env=self.env(faults=faults),
            stdout=subprocess.DEVNULL,
            stderr=self._log,
            cwd=str(self.home),
            start_new_session=True,
        )
        if wait:
            self.wait_socket()
        return self.service

    def socket_ok(self) -> bool:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(str(self.home / "xbridge.sock"))
            return True
        except OSError:
            return False
        finally:
            sock.close()

    def wait_socket(self, timeout: float = 10) -> None:
        self.wait_for(self.socket_ok, timeout, desc="service socket")

    def service_pid(self) -> int | None:
        try:
            raw = (self.home / "service.lock").read_text().split()
            return int(raw[0]) if raw else None
        except (OSError, ValueError):
            return None

    def cli(self, *args: str, client: str = "client-a", stdin: str | None = None, timeout: float = 60) -> CliResult:
        p = subprocess.run(
            [PY, "-m", "xbridge", *args],
            env=self.env(client),
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        data = None
        lines = [l for l in p.stdout.strip().splitlines() if l.strip()]
        if lines:
            try:
                data = json.loads(lines[-1])
            except ValueError:
                data = None
        return CliResult(p.returncode, data, p.stdout, p.stderr)

    def popen_cli(self, *args: str, client: str = "client-a") -> subprocess.Popen:
        return subprocess.Popen(
            [PY, "-m", "xbridge", *args],
            env=self.env(client),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    @staticmethod
    def finish(proc: subprocess.Popen, timeout: float = 5) -> None:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    # -- 便捷方法 -------------------------------------------------------------
    @staticmethod
    def script(*steps: dict[str, Any]) -> str:
        return json.dumps({"sim": list(steps)})

    def prompt_file(self, prompt: str) -> Path:
        path = self.home / "prompts" / f"{uuid.uuid4().hex}.txt"
        path.write_text(prompt)
        return path

    def submit(
        self,
        engine: str,
        prompt: str,
        *,
        client: str = "client-a",
        request_id: str | None = None,
        cwd: Path | None | bool = None,
        extra: tuple[str, ...] = (),
        expect_ok: bool = True,
    ) -> CliResult:
        rid = request_id or f"req-{uuid.uuid4().hex[:12]}"
        args = ["submit", engine, "--request-id", rid, "--prompt-file", str(self.prompt_file(prompt)), "--json", *extra]
        if "--access" not in extra:
            # 既有用例测的是只读路径；full 由专门的用例显式传入。
            args += ["--access", "read-only"]
        if cwd is not False and "--resume" not in extra:
            args += ["--cwd", str(cwd or self.ws["ws1"])]
        res = self.cli(*args, client=client)
        if expect_ok and res.rc != 0:
            raise AssertionError(f"submit failed rc={res.rc}: {res.stdout} {res.stderr}")
        return res

    def job(self, engine: str, prompt: str, **kw: Any) -> str:
        return self.submit(engine, prompt, **kw).data["job_id"]

    def status(self, job_id: str, client: str = "client-a") -> dict[str, Any]:
        res = self.cli("status", job_id, "--json", client=client)
        if res.rc != 0:
            raise AssertionError(f"status failed: {res.stdout} {res.stderr}")
        return res.data

    def result(self, job_id: str) -> dict[str, Any]:
        return self.cli("result", job_id, "--json").data

    @staticmethod
    def wait_for(fn: Callable[[], Any], timeout: float = 15, interval: float = 0.05, desc: str = "condition") -> Any:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = fn()
            if last:
                return last
            time.sleep(interval)
        raise AssertionError(f"timed out waiting for {desc}; last={last!r}")

    def wait_state(self, job_id: str, states: set[str] | tuple[str, ...], timeout: float = 15) -> dict[str, Any]:
        holder: dict[str, Any] = {}

        def check() -> bool:
            holder["s"] = self.status(job_id)
            return holder["s"]["state"] in states

        try:
            self.wait_for(check, timeout, interval=0.1, desc=f"{job_id} in {states}")
        except AssertionError as exc:
            raise AssertionError(f"{exc}; state={holder.get('s', {}).get('state')} status={holder.get('s')}") from None
        return holder["s"]

    def events(self, job_id: str, after: int = 0) -> list[dict[str, Any]]:
        res = self.cli("watch", job_id, "--after", str(after), "--jsonl", "--no-follow")
        out = []
        for line in res.stdout.splitlines():
            item = json.loads(line)
            if item.get("type") == "event":
                ev = dict(item["event"])
                ev["delivery"] = item["delivery"]
                out.append(ev)
        return out

    def wait_event(self, job_id: str, kind: str, pred: Callable[[dict], bool] | None = None, timeout: float = 15) -> dict[str, Any]:
        def find() -> dict | None:
            for ev in self.events(job_id):
                if ev["kind"] == kind and (pred is None or pred(ev)):
                    return ev
            return None

        return self.wait_for(find, timeout, interval=0.1, desc=f"event {kind} on {job_id}")

    def sim_log(self, engine: str) -> list[dict[str, Any]]:
        path = self.sim_state[engine] / "inputs.jsonl"
        if not path.exists():
            return []
        return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]

    def business(self, engine: str, session: str | None = None) -> list[dict[str, Any]]:
        return [r for r in self.sim_log(engine) if r["kind"] == "business" and (session is None or r["session"] == session)]

    def controls(self, engine: str, method_prefix: str = "") -> list[dict[str, Any]]:
        return [r for r in self.sim_log(engine) if r["kind"] == "control" and r["method"].startswith(method_prefix)]

    def gate(self, name: str) -> Path:
        return self.home / "gates" / name

    @staticmethod
    def release(gate: Path, value: str) -> None:
        tmp = gate.with_suffix(".tmp")
        tmp.write_text(value)
        os.replace(tmp, gate)

    def db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.home / 'xbridge.db'}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def rows(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        conn = self.db()
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    # -- 清理 ---------------------------------------------------------------
    def stop_service(self, force: bool = True) -> None:
        if self.socket_ok():
            args = ["service", "stop"] + (["--force"] if force else [])
            self.cli(*args)
        pid = self.service.pid if self.service else self.service_pid()
        if self.service is not None:
            try:
                self.service.wait(10)
            except subprocess.TimeoutExpired:
                self.service.kill()
                self.service.wait(5)
        elif pid:
            self.wait_for(lambda: not _alive(pid), 10, desc="service exit")

    def cleanup(self) -> None:
        try:
            self.stop_service()
        except Exception:
            pid = self.service_pid()
            if pid and _alive(pid):
                os.kill(pid, signal.SIGKILL)
        if (self.home / "xbridge.db").exists():
            try:
                for row in self.rows("SELECT pid FROM connections WHERE pid IS NOT NULL"):
                    if _alive(row["pid"]):
                        try:
                            os.killpg(row["pid"], signal.SIGKILL)
                        except OSError:
                            pass
            except sqlite3.Error:
                pass
        self._log.close()
        if os.environ.get("XBRIDGE_KEEP_TEST_HOME"):
            print(f"kept test home: {self.home}", file=sys.stderr)
        else:
            shutil.rmtree(self.home, ignore_errors=True)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # 本进程的僵尸子进程仍能响应 kill(0)，按已退出处理
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return bool(out.stdout.strip()) and not out.stdout.strip().startswith("Z")
    except (OSError, subprocess.SubprocessError):
        return True


alive = _alive


class LineReader:
    def __init__(self, proc) -> None:
        self.proc = proc
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        try:
            for line in self.proc.stdout:
                self.q.put(line)
        except (ValueError, OSError):
            pass
        self.q.put(None)

    def until(self, pred, timeout: float = 15) -> list[dict]:
        seen = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self.q.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                break
            item = json.loads(line)
            seen.append(item)
            if pred(item):
                return seen
        raise AssertionError(f"condition not met; saw {len(seen)} lines: {seen[-3:]}")


class XBTestCase(unittest.TestCase):
    config: dict | None = None
    sim_args: dict[str, list[str]] | None = None
    extra_engines: dict | None = None
    autostart = True

    def setUp(self) -> None:
        self.x = XEnv(self.config, self.sim_args, self.extra_engines)
        self.addCleanup(self.x.cleanup)
        if self.autostart:
            self.x.start_service()

    def assertError(self, res: CliResult, code: str, rc: int | None = None) -> None:
        self.assertEqual(res.code, code, f"expected {code}, got rc={res.rc} out={res.stdout} err={res.stderr}")
        if rc is not None:
            self.assertEqual(res.rc, rc)
