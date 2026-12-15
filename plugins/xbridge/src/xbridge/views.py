"""服务与 CLI 只读回退共用的机器视图。"""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .errors import XBError
from .store import TERMINAL_STATES, UNKNOWN_STATES, Store
from .util import loads_or, now_iso

NEXT_STEPS = {
    "delivery_unknown": (
        "XBridge cannot tell whether the engine received this job. It will not resend it. "
        "Inspect the native session, then run `xbridge cancel <job>` to abandon it and unfreeze the session"
    ),
    "outcome_unknown": (
        "The engine received this job but its final outcome was not observed. It will not be rerun. "
        "Run `xbridge cancel <job>` to abandon it and unfreeze the session"
    ),
    "held:service_restarted": (
        "The service restarted before this job was sent. Re-run the same submit (same request id and content) "
        "to release it, or cancel it"
    ),
    "held:session_open_unknown": (
        "The service restarted while opening the native session. Re-run the same submit to release it; "
        "a new native session will be opened"
    ),
}


def live_default(running: bool = False) -> dict[str, Any]:
    return {"service": {"running": running}, "observers": None, "connection": "unknown"}


def native_turn_hint(thread_id: str, turn_id: str) -> str:
    return f"请在持有线程 {thread_id} 的 Codex 客户端中核对轮次 {turn_id}，在该客户端插话或停止。"


def _session_block(sess: dict[str, Any] | None) -> dict[str, Any]:
    if not sess:
        return {}
    frozen = None
    if sess.get("frozen_reason"):
        frozen = {"reason": sess["frozen_reason"], "job_id": sess.get("frozen_job_id")}
    return {
        "session_id": sess["session_id"],
        "native_session_id": sess.get("native_session_id"),
        "controller": {"id": sess["controller_id"], "epoch": sess["controller_epoch"]},
        "session_frozen": frozen,
    }


def _routing(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "route": job.get("route", "direct"),
        "client_message_id": job.get("client_message_id"),
        "queued_submission_id": job.get("queued_submission_id"),
        "parent_job": job.get("parent_job"),
        "branch": job.get("branch"),
    }


def job_view(store: Store, job: dict[str, Any], live: dict[str, Any] | None = None) -> dict[str, Any]:
    live = live or live_default()
    sess = store.get_session(job["session_id"])
    att = store.get_attempt(job.get("current_attempt"))
    res = store.get_result(job["job_id"])
    state = job["state"]
    if res:
        result_state = res["completeness"]
    elif state in TERMINAL_STATES or state in UNKNOWN_STATES:
        result_state = "missing"
    else:
        result_state = "pending"
    next_step = None
    if state in UNKNOWN_STATES:
        next_step = NEXT_STEPS[state]
        if job.get("client_message_id"):
            next_step = f"run xbridge submit {job['engine']} --reconcile {job['job_id']} to check native history; do not resend"
    elif state == "native_queued":
        next_step = "waiting for the native client to consume the queue; open the original thread to check for a pause"
    elif state == "reconciling":
        next_step = "checking native history without resending"
    elif state == "running" and att and (job.get("route") == "desktop" or live.get("connection") == "observer"):
        next_step = native_turn_hint(att["native_session_id"], att["native_turn_id"])
    elif state == "failed" and job.get("delivery") == "not_sent":
        next_step = (loads_or(job.get("error"), {}) or {}).get("next")
    elif job.get("hold_reason"):
        next_step = NEXT_STEPS.get(f"held:{job['hold_reason']}")
    elif sess and sess.get("frozen_reason") and state == "queued":
        next_step = f"the session is frozen ({sess['frozen_reason']}); this job waits until it is resolved"
    attempts = store.attempts_for_job(job["job_id"])
    out = {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "job_id": job["job_id"],
        "request_id": job["request_id"],
        "client_id": job["client_id"],
        "engine": job["engine"],
        "profile": job["profile"],
        "workspace": job["workspace"],
        "access": job["access"],
        "resume_of": job.get("resume_of"),
        "state": state,
        "delivery": job["delivery"],
        "cancel": job["cancel_state"],
        "hold": job.get("hold_reason"),
        "attempt_id": job.get("current_attempt"),
        "native_turn_id": att.get("native_turn_id") if att else None,
        "business_inputs": sum(1 for a in attempts if a.get("intent_at")),
        "result": result_state,
        "last_seq": job["last_seq"],
        "last_native_at": job.get("last_native_at"),
        "error": loads_or(job.get("error"), None),
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "ended_at": job.get("ended_at"),
        "connection": live.get("connection", "unknown"),
        "observers": live.get("observers"),
        "service": live.get("service"),
        "observed_at": now_iso(),
        "next": next_step,
    }
    out.update(_session_block(sess))
    out.update(_routing(job))
    out["queue_order"] = job["queue_order"]
    out["steer_writes"] = store.steer_writes(job["job_id"])
    return out


def receipt_view(store: Store, job: dict[str, Any], *, replayed: bool, live: dict[str, Any] | None = None) -> dict[str, Any]:
    full = job_view(store, job, live)
    keys = (
        "schema_version",
        "ok",
        "request_id",
        "job_id",
        "session_id",
        "engine",
        "state",
        "delivery",
        "hold",
        "attempt_id",
        "native_session_id",
        "native_turn_id",
        "last_seq",
        "controller",
        "session_frozen",
        "next",
    )
    out = {k: full.get(k) for k in keys}
    out.update(_routing(job))
    out["replayed"] = replayed
    return out


def result_view(store: Store, job: dict[str, Any], attempt_id: str | None = None) -> dict[str, Any]:
    if attempt_id:
        att = store.get_attempt(attempt_id)
        if att is None or att["job_id"] != job["job_id"]:
            raise XBError("wrong_target", f"attempt {attempt_id} does not belong to job {job['job_id']}")
    res = store.get_result(job["job_id"])
    if res and attempt_id and res.get("attempt_id") != attempt_id:
        res = None
    final = job["state"] in TERMINAL_STATES
    attempts = store.attempts_for_job(job["job_id"])
    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "job_id": job["job_id"],
        "attempt_id": attempt_id or job.get("current_attempt"),
        "state": job["state"],
        "final": final,
        "delivery": job["delivery"],
        "cancel": job["cancel_state"],
        "business_inputs": sum(1 for a in attempts if a.get("intent_at")),
    }
    if res:
        out.update(
            {
                "native_status": res.get("native_status"),
                "stop_reason": res.get("stop_reason"),
                "text": res.get("text"),
                "tools": loads_or(res.get("tools"), []),
                "permissions": loads_or(res.get("permissions"), []),
                "completeness": res["completeness"],
                "evidence": loads_or(res.get("evidence"), {}),
                "gaps": loads_or(res.get("gaps"), []),
                "error": loads_or(res.get("error"), None),
            }
        )
    else:
        gaps = []
        if job["state"] in UNKNOWN_STATES:
            gaps.append(job["state"])
        elif not final:
            gaps.append("not_finished")
        else:
            gaps.append("no_result_recorded")
        out.update(
            {
                "native_status": None,
                "stop_reason": None,
                "text": None,
                "tools": [],
                "permissions": [],
                "completeness": "pending" if not final and job["state"] not in UNKNOWN_STATES else "missing",
                "evidence": {},
                "gaps": gaps,
                "error": loads_or(job.get("error"), None),
            }
        )
    out.update(_routing(job))
    out["steer_writes"] = store.steer_writes(job["job_id"])
    return out
