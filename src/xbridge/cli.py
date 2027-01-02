"""xbridge 命令行：doctor、submit、status、wait、watch、result、cancel，以及 service 管理命令。"""

from __future__ import annotations

import argparse
import json
import math
import os
import socket
import sys
import uuid
from threading import TIMEOUT_MAX
from typing import Any

from . import SCHEMA_VERSION
from .client import ServiceClient
from .config import load_config, resolve_paths
from .doctor import run_doctor
from .errors import EXIT_NOT_FINAL, EXIT_OK, EXIT_STREAM, EXIT_UNKNOWN, EXIT_USAGE, XBError
from .store import TERMINAL_STATES, UNKNOWN_STATES, Store
from .util import validate_target_ids
from .views import NEXT_STEPS, job_view, live_default, result_view, wait_view


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="xbridge", description="Hold native AGY/Codex sessions for short-lived callers.")
    p.add_argument("--home", help="state directory (default $XBRIDGE_HOME or ~/.xbridge)")
    p.add_argument("--client-id", help="caller identity (default $XBRIDGE_CLIENT_ID or local-user)")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="check paths, versions, service and recorded capabilities")
    d.add_argument("engine", nargs="?", help="target engine (built in: codex, agy)")
    d.add_argument("--profile", default="default")
    d.add_argument("--handshake", action="store_true", help="start the engine once and send initialize only")
    d.add_argument("--plan", choices=["submit", "resume", "desktop", "steer", "respond", "fork", "handoff"],
                   help="preview the native operations without creating a session")
    d.add_argument("--json", action="store_true")

    s = sub.add_parser("submit", help="durably queue one task and return its receipt")
    s.add_argument("engine", help="target engine (built in: codex, agy)")
    s.add_argument("--cwd", help="workspace for a new session")
    s.add_argument("--request-id", help="caller-chosen idempotency key (generated if omitted)")
    s.add_argument("--prompt-file", help="read the task from this file ('-' for stdin)")
    s.add_argument("--prompt", help="task text (prefer --prompt-file)")
    s.add_argument("--profile", default="default", help="engine profile (Codex direct: questions for native user input)")
    s.add_argument("--model", help="exact native model ID for a new session or handoff")
    s.add_argument("--access", default="full", choices=["full", "read-only"], help="full (default): the engine may write and run commands; read-only: writes are blocked")
    s.add_argument("--resume", help="continue the session of this job_ or ses_ id")
    target = s.add_mutually_exclusive_group()
    target.add_argument("--native-session", help="existing native session ID (Codex full: use its native queue)")
    target.add_argument("--fork", metavar="JOB", help="branch from a completed job into a new native session")
    target.add_argument("--handoff", metavar="JOB", help="give a new session the selected job's visible result")
    for action, description in (
        ("steer", "append input to the specified running job"),
        ("respond", "answer a pending business question on this job"),
        ("edit", "replace a waiting job's prompt"),
        ("promote", "move a waiting job to the head of its queue"),
        ("reconcile", "look up an uncertain Codex delivery without sending again"),
        ("release", "detach an idle session for a native client"),
    ):
        target.add_argument("--" + action, metavar="JOB", help=description)
    s.add_argument("--route", choices=["auto", "direct", "desktop"], default="auto",
                   help="auto prefers native queues for external Codex threads, direct never delegates")
    s.add_argument("--expect-turn", help="only steer this active Codex turn")
    s.add_argument("--question-key", help="key from status.pending_requests for --respond")
    s.add_argument("--take-control", action="store_true")
    s.add_argument("--expect-epoch", type=int)
    s.add_argument("--accept-unverified-isolation", action="store_true")
    s.add_argument("--json", action="store_true")

    st = sub.add_parser("status", help="show one job, or recent jobs of this client")
    st.add_argument("job_id", nargs="?")
    st.add_argument("--request-id")
    st.add_argument("--all", action="store_true", help="list jobs of every client")
    st.add_argument("--limit", type=int, default=20)
    st.add_argument("--json", action="store_true")

    wait = sub.add_parser("wait", help="wait for a job to finish or require attention")
    wait.add_argument("job_ids", nargs="+", metavar="JOB")
    mode = wait.add_mutually_exclusive_group()
    mode.add_argument("--any", action="store_true", help="return on the first terminal job (default)")
    mode.add_argument("--all", action="store_true", help="wait for all jobs unless intervention is needed")
    wait.add_argument("--timeout", type=float, help="maximum wait in seconds")
    wait.add_argument("--json", action="store_true")

    w = sub.add_parser("watch", help="replay events after a cursor, then follow live events")
    w.add_argument("job_id")
    w.add_argument("--after", type=int, default=0)
    w.add_argument("--jsonl", action="store_true")
    w.add_argument("--no-follow", action="store_true")
    w.add_argument("--timeout", type=float, help="socket inactivity timeout in seconds (positive)")

    r = sub.add_parser("result", help="show the execution receipt of a job")
    r.add_argument("job_id")
    r.add_argument("--attempt")
    r.add_argument("--json", action="store_true")

    c = sub.add_parser("cancel", help="withdraw, cancel or abandon a job")
    c.add_argument("job_id")
    c.add_argument("--request-id")
    c.add_argument("--attempt")
    c.add_argument("--take-control", action="store_true")
    c.add_argument("--expect-epoch", type=int)
    c.add_argument("--json", action="store_true")

    sv = sub.add_parser("service", help="service administration")
    svsub = sv.add_subparsers(dest="service_cmd", required=True)
    svsub.add_parser("run", help="run in the foreground")
    svsub.add_parser("start", help="start in the background if not running")
    stop = svsub.add_parser("stop", help="stop the service")
    stop.add_argument("--force", action="store_true")
    stop.add_argument("--json", action="store_true")
    return p


# ---------------------------------------------------------------------------
# 输出辅助
# ---------------------------------------------------------------------------
def _print_json(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _human(obj: dict[str, Any], keys: tuple[str, ...]) -> None:
    for key in keys:
        if key in obj and obj[key] not in (None, [], {}):
            value = obj[key]
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            print(f"{key}: {value}")


def _error(exc: XBError, machine: bool) -> int:
    if machine:
        _print_json({"schema_version": SCHEMA_VERSION, "ok": False, "error": exc.to_dict()})
    msg = f"xbridge: {exc.code}: {exc.message}"
    if exc.next_step:
        msg += f"\n  next: {exc.next_step}"
    sys.stderr.write(msg + "\n")
    return exc.exit_code


def _read_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file is not None and args.prompt is not None:
        raise XBError("invalid_argument", "请只用 --prompt-file 或 --prompt 中的一种提供正文。")
    if args.prompt_file is not None:
        if args.prompt_file == "-":
            return sys.stdin.read()
        try:
            with open(args.prompt_file, encoding="utf-8") as f:
                return f.read()
        except OSError as exc:
            raise XBError("invalid_argument", f"cannot read prompt file: {exc}") from exc
    if args.prompt is not None:
        return args.prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise XBError("invalid_argument", "give the task with --prompt-file, --prompt or stdin")


# ---------------------------------------------------------------------------
# 命令实现
# ---------------------------------------------------------------------------
def cmd_submit(args, client: ServiceClient) -> int:
    validate_target_ids(vars(args))
    request_id = args.request_id or f"req-{uuid.uuid4().hex}"
    control = next((n for n in ("steer", "respond", "edit", "promote", "reconcile", "release") if getattr(args, n) is not None), None)
    if bool(args.question_key) != (control == "respond"):
        raise XBError("invalid_argument", "--respond 与 --question-key 必须一起使用。")
    if args.resume and (control or args.fork or args.handoff or args.native_session):
        raise XBError("invalid_argument", "--resume cannot be combined with another target")
    if args.expect_turn and control != "steer":
        raise XBError("invalid_argument", "--expect-turn requires --steer")
    if args.model is not None and (control or args.native_session or args.resume or args.fork or not args.model.strip()):
        raise XBError("invalid_argument", "--model requires a new session or --handoff")
    if control and (args.cwd or args.route != "auto" or args.accept_unverified_isolation):
        raise XBError("invalid_argument", "controls use the existing job's workspace and route")
    needs_prompt = not control or control in ("steer", "edit", "respond")
    if not needs_prompt and (args.prompt is not None or args.prompt_file):
        raise XBError("invalid_argument", f"--{control} takes no prompt")
    payload = {
        "request_id": request_id,
        "engine": args.engine,
        "profile": args.profile,
        "model": args.model,
        "cwd": os.path.abspath(args.cwd) if args.cwd else None,
        "prompt": _read_prompt(args) if needs_prompt else "",
        "access": args.access,
        "resume": args.resume,
        "native_session": args.native_session,
        "route": args.route, "fork": args.fork, "handoff": args.handoff,
        "control": control, "target": getattr(args, control) if control else None, "expect_turn": args.expect_turn,
        **({"question_key": args.question_key} if control == "respond" else {}),
        "take_control": args.take_control,
        "expect_epoch": args.expect_epoch,
        "accept_unverified_isolation": args.accept_unverified_isolation,
    }
    if not args.request_id and not args.json:
        sys.stderr.write(f"request id: {request_id}\n")
    # 同一版本号的旧服务也可能缺少派送检查。不能回退到旧操作或代替用户重启服务。
    try:
        data = client.call("control" if control else "submit_v3", payload, autostart=True)
    except XBError as exc:
        if not control and exc.code == "invalid_argument" and exc.message == "unknown operation 'submit_v3'":
            raise XBError(
                "service_unavailable", "the running service cannot verify submission settings",
                next_step="check existing jobs by request id, finish pending work, then restart with the current CLI",
                ids={"request_id": request_id},
            ) from exc
        raise
    if args.json:
        _print_json(data)
    else:
        _human(data, ("job_id", "request_id", "session_id", "state", "route", "effect", "delivery", "hold", "replayed", "controller", "session_frozen", "error", "next"))
    if data.get("effect") == "unknown":
        return EXIT_UNKNOWN
    return EXIT_OK


def _offline_store(client: ServiceClient, exc: XBError) -> Store:
    # 调用端没有 Socket 权限时，不能把在线服务误报为已停止。
    if exc.code != "service_unavailable" or not exc.retryable:
        raise exc
    return Store(client.paths.db, readonly=True)


def _local_job(store: Store, client: ServiceClient, job_id: str | None, request_id: str | None) -> dict[str, Any] | None:
    if job_id:
        job = store.get_job(job_id)
        if job is None:
            raise XBError("not_found", f"job {job_id} not found")
        return job
    if request_id:
        cmd = store.get_command(client.client_id, request_id)
        if cmd is None or not cmd.get("job_id"):
            raise XBError(
                "not_found",
                f"no request {request_id!r} for client {client.client_id!r}",
                next_step="the request was not accepted; it is safe to submit it again with the same id",
            )
        return store.get_job(cmd["job_id"])
    return None


def cmd_status(args, client: ServiceClient) -> int:
    query = {"job_id": args.job_id, "request_id": args.request_id, "all": args.all, "limit": args.limit}
    try:
        data = client.call("status", query)
    except XBError as exc:
        store = _offline_store(client, exc)
        try:
            job = _local_job(store, client, args.job_id, args.request_id)
            if job is None:
                jobs = store.list_jobs(None if args.all else client.client_id, args.limit)
                data = {"schema_version": SCHEMA_VERSION, "ok": True, "jobs": [job_view(store, j, live_default()) for j in jobs]}
            else:
                data = job_view(store, job, live_default())
        finally:
            store.close()
    if args.json:
        _print_json(data)
    elif "jobs" in data:
        for j in data["jobs"]:
            print(f"{j['job_id']}  {j['engine']:<6} {j['state']:<18} delivery={j['delivery']:<12} {j['created_at']}")
    else:
        _human(
            data,
            (
                "job_id", "request_id", "engine", "workspace", "session_id", "native_session_id", "state", "delivery",
                "cancel", "hold", "blocked_by", "attempt_id", "native_turn_id", "route", "client_message_id", "queued_submission_id",
                "branch", "parent_job", "queue_order", "business_inputs", "result", "controller",
                "session_frozen", "connection", "observers", "pending_requests", "last_seq", "last_native_at", "service", "error", "next",
            ),
        )
    return EXIT_OK


def cmd_wait(args, client: ServiceClient) -> int:
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout < 0):
        raise XBError("invalid_argument", "--timeout 必须是非负秒数。")
    ids = list(dict.fromkeys(args.job_ids))
    try:
        data = client.call("wait", {"job_ids": ids, "all": args.all, "timeout": args.timeout})
    except XBError as exc:
        store = _offline_store(client, exc)
        try:
            jobs = [job_view(store, _local_job(store, client, jid, None)) for jid in ids]
            data = wait_view(jobs, wait_all=args.all)
        finally:
            store.close()
    if args.json:
        _print_json(data)
    else:
        print(data["reason"])
        for job in data["jobs"]:
            print(f"{job['job_id']}  {job['engine']}  {job['state']}  {job['next'] or ''}".rstrip())
    return _watch_exit(data["reason"])


def _watch_exit(reason: str) -> int:
    return {
        "terminal": EXIT_OK,
        "unknown": EXIT_UNKNOWN,
        "slow_consumer": EXIT_STREAM,
    }.get(reason, EXIT_NOT_FINAL)


def _show_line(item: dict[str, Any], jsonl: bool) -> None:
    if jsonl:
        _print_json(item)
        return
    kind = item.get("type")
    if kind == "event":
        ev = item["event"]
        mark = "" if item.get("delivery") == "live" else "~"
        data = ev.get("data") or {}
        brief = data.get("text") if ev["kind"] == "message.delta" else json.dumps(data, ensure_ascii=False)
        print(f"[{ev['seq']}{mark}] {ev['kind']} {brief or ''}".rstrip())
    elif kind == "end":
        print(f"-- end: {item.get('reason')} (last_seq {item.get('last_seq')}, state {item.get('state')})")
        if item.get("next"):
            print(item["next"])
    elif kind == "notice":
        print(f"-- notice: {json.dumps(item, ensure_ascii=False)}")


def cmd_watch(args, client: ServiceClient) -> int:
    if args.timeout is not None and not 0 < args.timeout <= TIMEOUT_MAX:
        raise XBError("invalid_argument", "--timeout 需要有效的正秒数。只回放已有事件请用 --no-follow。")
    query = {"job_id": args.job_id, "after": args.after, "follow": not args.no_follow}
    last = args.after
    try:
        for item in client.stream("watch", query, timeout=args.timeout):
            if item.get("type") == "error":
                raise XBError.from_dict(item.get("error") or {})
            if item.get("type") == "event":
                last = item["event"]["seq"]
            _show_line(item, args.jsonl)
            if item.get("type") == "end":
                return _watch_exit(item.get("reason", ""))
        end = {"type": "end", "reason": "connection_closed", "last_seq": last}
        _show_line(end, args.jsonl)
        return EXIT_NOT_FINAL
    except socket.timeout:
        _show_line({"type": "end", "reason": "timeout", "last_seq": last}, args.jsonl)
        return EXIT_NOT_FINAL
    except XBError as exc:
        store = _offline_store(client, exc)
    # 服务未运行：回放已落盘的事件，不会再有实时事件。
    try:
        job = _local_job(store, client, args.job_id, None)
        assert job is not None
        if args.after > job["last_seq"]:
            raise XBError("cursor_ahead", f"cursor {args.after} is beyond the last event {job['last_seq']}")
        _show_line(
            {"type": "watch", "job_id": job["job_id"], "after": args.after, "last_seq": job["last_seq"], "state": job["state"], "follow": False},
            args.jsonl,
        )
        cursor = args.after
        while True:
            events = store.events_after(job["job_id"], cursor, 500)
            if not events:
                break
            for ev in events:
                _show_line({"type": "event", "delivery": "backlog", "event": ev}, args.jsonl)
                cursor = ev["seq"]
        if job["state"] in TERMINAL_STATES:
            reason = "terminal"
        elif job["state"] in UNKNOWN_STATES:
            reason = "unknown"
        else:
            reason = "service_not_running"
        end = {"type": "end", "reason": reason, "last_seq": cursor, "state": job["state"]}
        if reason == "service_not_running":
            end["next"] = NEXT_STEPS[reason]
        _show_line(end, args.jsonl)
        return _watch_exit(reason)
    finally:
        store.close()


def cmd_result(args, client: ServiceClient) -> int:
    try:
        data = client.call("result", {"job_id": args.job_id, "attempt_id": args.attempt})
    except XBError as exc:
        store = _offline_store(client, exc)
        try:
            job = _local_job(store, client, args.job_id, None)
            assert job is not None
            data = result_view(store, job, args.attempt)
        finally:
            store.close()
    if args.json:
        _print_json(data)
    else:
        _human(data, ("job_id", "attempt_id", "state", "final", "native_status", "stop_reason", "completeness", "gaps", "business_inputs", "error"))
        if data.get("text") is not None:
            print("--- text ---")
            print(data["text"])
    if data["state"] in UNKNOWN_STATES:
        return EXIT_UNKNOWN
    return EXIT_OK if data.get("final") else EXIT_NOT_FINAL


def cmd_cancel(args, client: ServiceClient) -> int:
    request_id = args.request_id or f"req-{uuid.uuid4().hex}"
    payload = {
        "request_id": request_id,
        "job_id": args.job_id,
        "attempt_id": args.attempt,
        "take_control": args.take_control,
        "expect_epoch": args.expect_epoch,
    }
    data = client.call("cancel", payload, autostart=True)
    if args.json:
        _print_json(data)
    else:
        _human(data, ("job_id", "request_id", "effect", "state", "cancel", "controller", "replayed", "next"))
    return EXIT_UNKNOWN if data.get("effect") == "unconfirmed" else EXIT_OK


def cmd_doctor(args, client: ServiceClient, cfg: dict[str, Any]) -> int:
    if args.plan and args.handshake:
        raise XBError("invalid_argument", "run --handshake separately from a read-only plan")
    data = run_doctor(client.paths, cfg, client, args.engine, args.profile, args.handshake, plan=args.plan)
    if args.plan:
        for entry in data["engines"].values():
            entry["plan"] = entry["operations"].get(args.plan)
            if entry["plan"] is None and args.engine:
                raise XBError("invalid_argument", f"{args.engine} does not support {args.plan}")
    if args.json:
        _print_json(data)
        return EXIT_OK
    x = data["xbridge"]
    print(f"xbridge {x['version']} (python {x['python']}) home={x['home']}")
    svc = data["service"]
    if svc.get("running") is None and svc.get("error"):
        err = svc["error"]
        print(f"service: unreachable ({err.get('message')})\n  next: {err.get('next')}")
    else:
        print(f"service: {'running pid ' + str(svc.get('pid')) if svc.get('running') else 'not running (' + svc.get('note', '') + ')'}")
    store = data.get("store") or {}
    if store.get("schema_version"):
        print(f"store: schema {store['schema_version']} jobs={store.get('jobs_by_state')} held={store.get('held_jobs')} frozen={len(store.get('frozen_sessions') or [])}")
    for name, e in data["engines"].items():
        status = "found" if e["discovered"] else "missing"
        print(f"engine {name}: {status} {e.get('path') or ''} version={e.get('version')} baseline={e.get('baseline_version')} handshake={e['handshake']['status']}")
        if "access_flags" in e:
            _human(e, ("access_flags",))
        if args.plan:
            _human(e, ("plan", "desktop", "last_session"))
        for gap in e["gaps"]:
            print(f"  - {gap}")
    return EXIT_OK


def cmd_service(args, client: ServiceClient, cfg: dict[str, Any]) -> int:
    if args.service_cmd == "run":
        from .service import run_service

        return run_service(client.paths)
    if args.service_cmd == "start":
        if client.running():
            print("already running")
            return EXIT_OK
        client.connect(autostart=True).close()
        print("started")
        return EXIT_OK
    data = client.call("stop", {"force": args.force})
    # 等服务真正退出（释放单实例锁），之后立即提交也不会撞上正在关闭的旧服务。
    data["stopped"] = client.wait_stopped()
    if getattr(args, "json", False):
        _print_json(data)
    else:
        print("stopped" if data["stopped"] else "stopping (still shutting down after 30s)")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    machine = bool(getattr(args, "json", False) or getattr(args, "jsonl", False))
    try:
        paths = resolve_paths(args.home)
        cfg = load_config(paths)
        client_id = args.client_id or os.environ.get("XBRIDGE_CLIENT_ID") or "local-user"
        client = ServiceClient(paths, client_id, cfg)
        if args.cmd == "submit":
            return cmd_submit(args, client)
        if args.cmd == "status":
            return cmd_status(args, client)
        if args.cmd == "wait":
            return cmd_wait(args, client)
        if args.cmd == "watch":
            return cmd_watch(args, client)
        if args.cmd == "result":
            return cmd_result(args, client)
        if args.cmd == "cancel":
            return cmd_cancel(args, client)
        if args.cmd == "doctor":
            return cmd_doctor(args, client, cfg)
        if args.cmd == "service":
            return cmd_service(args, client, cfg)
        parser.print_help()
        return EXIT_USAGE
    except XBError as exc:
        return _error(exc, machine)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return EXIT_OK
