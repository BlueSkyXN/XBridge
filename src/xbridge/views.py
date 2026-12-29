"""服务与 CLI 只读回退共用的机器视图。"""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .errors import XBError
from .store import ACTIVE_STATES, CANCELLING, TERMINAL_STATES, UNKNOWN_STATES, Store
from .util import loads_or, now_iso

NEXT_STEPS = {
    "service_not_running": "服务已停止，当前为上次记录。运行 xbridge service start 后按原任务 ID 核对，请勿重新派单。",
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
    blocked_by = None
    if state not in TERMINAL_STATES + UNKNOWN_STATES and not live["service"]["running"]:
        next_step = NEXT_STEPS["service_not_running"]
    elif state in UNKNOWN_STATES:
        next_step = NEXT_STEPS[state]
        if res and "turn_history_unverified" in loads_or(res.get("gaps"), []):
            next_step = (
                f"已收到正文，同轮记录待核实，暂不可交接。请用 xbridge submit {job['engine']} --reconcile {job['job_id']} "
                "核对原任务，请勿重新派送。"
            )
        elif job.get("client_message_id"):
            next_step = f"run xbridge submit {job['engine']} --reconcile {job['job_id']} to check native history; do not resend"
    elif state in TERMINAL_STATES and sess and sess["frozen_job_id"] == job["job_id"]:
        next_step = f"核对结果和迟到的原生活动。确认后执行 xbridge cancel {job['job_id']} 解除会话冻结。"
    elif state == "native_queued":
        if job["cancel_state"] == "unconfirmed":
            next_step = "撤回未确认。先在原生客户端核对消息与队列，仍待发且内容未变时可用新请求 ID 再次撤回。"
        else:
            next_step = "waiting for the native client to consume the queue; open the original thread to check for a pause"
    elif state == "reconciling":
        next_step = "checking native history without resending"
    elif state == "running" and att and (job.get("route") == "desktop" or live.get("connection") == "observer"):
        next_step = native_turn_hint(att["native_session_id"], att["native_turn_id"])
    elif state in ACTIVE_STATES and job["cancel_state"] in CANCELLING:
        next_step = ("取消尚未获原生端确认。请用 status 或 watch 核对原任务，暂停回答和重复取消。"
                     if job["cancel_state"] == "unconfirmed" else "正在取消，请等待原任务终态。")
    elif state == "waiting_permission":
        if any(p["answerable"] for p in live.get("pending_requests", [])):
            next_step = "核对 pending_requests，取得答案后用 --respond 和 --question-key 回答原问题。"
        else:
            next_step = "此请求不能通过业务问答处理。请核对原生请求，必要时取消任务。"
    elif state == "failed" and job.get("delivery") == "not_sent":
        next_step = (loads_or(job.get("error"), {}) or {}).get("next")
    elif job.get("hold_reason"):
        next_step = NEXT_STEPS.get(f"held:{job['hold_reason']}")
    elif sess and sess.get("frozen_reason") and state == "queued":
        next_step = f"the session is frozen ({sess['frozen_reason']}); this job waits until it is resolved"
    elif state == "queued":
        blocker = store.blocking_job(job)
        if blocker:
            blocked_by = blocker["job_id"]
            next_step = f"前序任务需要处理。请先运行 xbridge status {blocked_by} --json。"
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
        "blocked_by": blocked_by,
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
        "pending_requests": live.get("pending_requests", []),
        "service": live.get("service"),
        "observed_at": now_iso(),
        "next": next_step,
    }
    out.update(_session_block(sess))
    out.update(_routing(job))
    out["queue_order"] = job["queue_order"]
    out["steer_writes"] = store.steer_writes(job["job_id"])
    return out


def wait_view(jobs: list[dict], *, wait_all: bool, timeout: bool = False) -> dict | None:
    """只要有任务需要人处理，即使等待全部任务也要返回，避免问答双方互等。"""
    ready = []
    attention = []
    reasons = set()
    for job in jobs:
        state = job["state"]
        if state in TERMINAL_STATES:
            ready.append(job["job_id"])
            if job["session_frozen"] and job["session_frozen"]["job_id"] == job["job_id"]:
                attention.append(job["job_id"])
                reasons.add("blocked")
            continue
        if state in UNKNOWN_STATES:
            reason = "unknown"
        elif not job["service"]["running"]:
            reason = "service_not_running"
        elif state == "waiting_permission" and job["cancel"] not in CANCELLING:
            reason = "input_required"
        elif job["hold"] or job["session_frozen"] or job["blocked_by"] or job["cancel"] == "unconfirmed":
            reason = "blocked"
        else:
            continue
        reasons.add(reason)
        attention.append(job["job_id"])
    reason = next((r for r in ("unknown", "service_not_running", "input_required", "blocked") if r in reasons), None)
    if not reason:
        if ready and (not wait_all or len(ready) == len(jobs)):
            reason = "terminal"
        elif timeout:
            reason = "timeout"
        else:
            return None
    return {
        "schema_version": SCHEMA_VERSION, "ok": True, "reason": reason,
        "ready": ready, "attention": attention, "jobs": jobs,
    }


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
