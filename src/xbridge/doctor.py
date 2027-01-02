"""轻量检查：不登录、不创建会话、不调用模型。

可选的握手会启动引擎一次，只发送 `initialize`，随后关闭。
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from typing import Any

from . import SCHEMA_VERSION, __version__
from .adapters.queue_protocol import DESKTOP_PLAN, desktop_check
from .client import ServiceClient
from .config import Paths, agy_access_flags, engine_profile, native_env, profile_requires_direct
from .errors import XBError
from .store import Store
from .util import loads_or

VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")


def _engine_version(path: str, args: list[str], env: dict[str, str]) -> tuple[str | None, str | None]:
    try:
        out = subprocess.run([path, *args], env=env, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"version check failed: {exc}"
    text = (out.stdout or "") + (out.stderr or "")
    match = VERSION_RE.search(text)
    if not match:
        return None, "version output not recognised"
    return match.group(1), None


def _operations(protocol: str) -> dict:
    """给出适配器的预期路径。真实线程的模型和写权在派送时核验。"""
    if protocol == "acp":
        return {"submit": ["session/new", "session/prompt"], "resume": ["session/resume or session/load", "session/prompt"],
                "steer": ["session/prompt"],
                "respond": ["elicitation/create (ask_question)", "session/request_permission (interaction_)"],
                "fork": ["session/fork", "session/prompt"],
                "handoff": ["session/new", "session/prompt"]}
    return {"submit": ["thread/start", "turn/start"], "resume": ["thread/resume", "turn/start"],
            "desktop": DESKTOP_PLAN,
            "steer": ["turn/steer"], "respond": ["item/tool/requestUserInput"],
            "fork": ["thread/fork", "turn/start"], "handoff": ["thread/start", "turn/start"]}


def run_doctor(
    paths: Paths, cfg: dict[str, Any], client: ServiceClient, engine: str | None, profile: str, handshake: bool,
    *, plan: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "xbridge": {
            "version": __version__,
            "python": sys.version.split()[0],
            "home": str(paths.home),
            "socket": str(paths.socket),
        },
        "checks": [],
    }
    checks = out["checks"]
    if paths.home.exists():
        mode = stat.S_IMODE(os.stat(paths.home).st_mode)
        checks.append({"name": "home_permissions", "ok": mode & 0o077 == 0, "detail": oct(mode)})
    else:
        checks.append({"name": "home_permissions", "ok": True, "detail": "not created yet"})

    live_flags = None
    try:
        query = {"agy_profile": profile} if engine in (None, "agy") else {}
        info = client.call("service_info", query, autostart=False)
        live_flags = info.get("agy_access_flags")
        out["service"] = {"running": True, **{k: info.get(k) for k in ("instance_id", "pid", "version", "started_at", "storage", "hosts", "active_attempts", "observers")}}
    except XBError as exc:
        if exc.code != "service_unavailable":
            raise
        if not exc.retryable:
            out["service"] = {"running": None, "error": exc.to_dict()}
        else:
            out["service"] = {"running": False, "note": "starts on demand with submit or cancel"}

    store = None
    if paths.db.exists():
        store = Store(paths.db, readonly=True)
        held = [j for j in store.jobs_in_states(("queued",)) if j.get("hold_reason")]
        out["store"] = {
            "schema_version": store.schema_version(),
            "jobs_by_state": store.job_counts(),
            "held_jobs": len(held),
            "frozen_sessions": [
                {"session_id": s["session_id"], "reason": s["frozen_reason"], "job_id": s["frozen_job_id"]}
                for s in store.frozen_sessions()
            ],
        }
    else:
        out["store"] = {"schema_version": None, "note": "no state yet"}

    names = [engine] if engine else sorted(cfg.get("engines") or {})
    engines: dict[str, Any] = {}
    for name in names:
        pcfg = engine_profile(cfg, name, profile)
        cmd = list(pcfg["command"])
        exe = cmd[0]
        path = exe if "/" in exe else shutil.which(exe, path=native_env(pcfg).get("PATH"))
        if path and not os.access(path, os.X_OK):
            path = None
        entry: dict[str, Any] = {
            "profile": profile,
            "protocol": pcfg["protocol"],
            "process_mode": pcfg.get("process_mode"),
            "discovered": bool(path),
            "path": path,
            "baseline_version": pcfg.get("baseline_version"),
            "isolation_verified": pcfg["isolation_verified"],
            "acceptance": "not_recorded",
            "operations": _operations(pcfg["protocol"]),
            "last_session": None,
            "gaps": [],
        }
        if name == "agy" and pcfg["protocol"] == "acp":
            configured = agy_access_flags(pcfg)
            entry["access_flags"] = {"configured": configured, "service": live_flags}
            if out["service"]["running"] and live_flags is None:
                entry["gaps"].append("running service did not report AGY flags for this profile")
            elif live_flags is not None and configured != live_flags:
                entry["gaps"].append("AGY flags changed on disk; finish pending jobs before a service restart")
            if any(flags["read-only"]["skip_permissions"] for flags in (configured, live_flags) if flags):
                entry["gaps"].append("read-only conflicts with --dangerously-skip-permissions; use args_by_access.full only")
            if any(not flags["read-only"]["sandbox"] for flags in (configured, live_flags) if flags):
                entry["gaps"].append("AGY read-only requires --sandbox in args_by_access.read-only")
        if not path:
            where = "is not executable" if "/" in exe else "not found on PATH"
            entry["gaps"].append(
                f"{exe} {where}; install {name} and sign in with its own CLI, "
                f"or set engines.{name}.command[0] in {paths.config_file} to the absolute path"
            )
        else:
            vcmd = pcfg.get("version_command") or [path, *(pcfg.get("version_args") or ["--version"])]
            version, err = _engine_version(vcmd[0], list(vcmd[1:]), native_env(pcfg))
            entry["version"] = version
            entry["version_matches_baseline"] = bool(version and version == pcfg.get("baseline_version"))
            if err:
                entry["gaps"].append(err)
            elif not entry["version_matches_baseline"]:
                entry["gaps"].append("version differs from the verified baseline; capabilities need a fresh handshake")
        if plan == "desktop" and pcfg["protocol"] == "codex":
            entry["desktop"] = desktop_check(pcfg, path)
            entry["desktop"]["profile_requires_direct"] = profile_requires_direct(pcfg)
            if entry["desktop"]["profile_requires_direct"]:
                entry["gaps"].append("the native queue cannot apply this profile's model or reasoning effort")
            if entry["desktop"]["status"] != "compatible":
                entry["gaps"].append("desktop queue compatibility not confirmed; check desktop.status and desktop.missing")
        hs_entry: dict[str, Any] = {"status": "not_checked"}
        if store is not None:
            opened = store.last_open(name, profile)
            if opened:
                snapshot = loads_or(opened["data"], {})
                entry["last_session"] = {"at": opened["ts"], "mode": snapshot.get("mode"),
                                         "model": snapshot.get("model"), "models": snapshot.get("models")}
            last = store.last_handshake(name, profile)
            if last:
                hs_entry = {
                    "status": "recorded",
                    "at": last["opened_at"],
                    "connection_id": last["connection_id"],
                    "summary": loads_or(last["handshake"], {}),
                }
        if handshake and path:
            try:
                res = client.call("handshake", {"engine": name, "profile": profile}, autostart=True)
                hs_entry = {"status": "ok", "summary": res.get("handshake"), "connection_id": res.get("connection_id")}
            except XBError as exc:
                hs_entry = {"status": "failed", "error": exc.to_dict()}
                entry["gaps"].append(f"handshake failed: {exc.code}")
        if hs_entry["status"] == "not_checked" and path:
            prof = "" if profile == "default" else f" --profile {profile}"
            entry["gaps"].append(
                f"not handshaken; run `xbridge doctor {name}{prof} --handshake` to start it once with initialize only"
            )
        if not entry["isolation_verified"]:
            entry["gaps"].append("isolation boundary not verified (acceptance B07)")
        entry["handshake"] = hs_entry
        engines[name] = entry
    out["engines"] = engines
    if store is not None:
        store.close()
    return out
