"""按本机 Codex 导出的协议检查桌面排队能力，不创建线程或发送测试消息。"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from ..config import native_env
from ..errors import XBError

# XBridge 实际发送的参数。升级后新增的必填项也要在发送前识别。
_PARAMS = {
    "thread/read": {"threadId", "includeTurns"},
    "thread/queue/list": {"threadId", "cursor", "limit"},
    "thread/turns/list": {"threadId", "cursor", "limit", "sortDirection", "itemsView"},
    "thread/queue/add": {"threadId", "clientUserMessageId", "input"},
    "thread/queue/update": {"threadId", "queuedSubmissionId", "input"},
    "thread/queue/reorder": {"threadId", "queuedSubmissionIds"},
    "thread/queue/delete": {"threadId", "queuedSubmissionId"},
}
CONTROLS = {"edit": "thread/queue/update", "promote": "thread/queue/reorder", "withdraw": "thread/queue/delete"}
DESKTOP_PLAN = [name for name in _PARAMS if name not in CONTROLS.values()]


def _variant(schema: dict, tag: str) -> dict:
    for item in schema.get("oneOf", []):
        fields = item.get("properties", {})
        if tag in fields.get("type", {}).get("enum", []):
            return fields
    return {}


def inspect_schema(definitions: dict) -> dict:
    types = definitions["v2"]

    def resolve(field: dict) -> dict:
        # 不固定历史行、队列项等内部类型名，沿实际的响应结构读取。
        ref = field.get("$ref")
        return types.get(ref.rsplit("/", 1)[-1], {}) if ref else field

    def options(field: dict):
        for branch in field.get("anyOf", [field]):
            yield resolve(branch)

    def fields_of(name: str) -> dict:
        return types.get(name, {}).get("properties", {})

    methods = {}
    for request in definitions["ClientRequest"]["oneOf"]:
        fields = request["properties"]
        for method in fields["method"].get("enum", []):
            methods[method] = resolve(fields.get("params", {}))

    missing = []
    for method, params in _PARAMS.items():
        definition = methods.get(method, {})
        if not params.issubset(definition.get("properties", {})) or not (params - {"cursor"}).issuperset(
            definition.get("required", [])
        ):
            missing.append(method)

    # 仅有方法名还不够。丢失消息标识、完整历史或结束时间都会破坏结果核对。
    history = fields_of("ThreadTurnsListResponse")
    queue = fields_of("ThreadQueueListResponse")
    turn = resolve(history.get("data", {}).get("items", {})).get("properties", {})
    entry = resolve(queue.get("data", {}).get("items", {})).get("properties", {})
    receipt = resolve(fields_of("ThreadQueueAddResponse").get("queuedSubmission", {})).get("properties", {})
    thread = resolve(fields_of("ThreadReadResponse").get("thread", {})).get("properties", {})
    for key, actual, required in (
        ("thread", thread, {"id", "cwd", "ephemeral"}),
        ("thread/queue/list", queue, {"data", "nextCursor"}),
        ("queuedSubmission", entry, {"id", "clientUserMessageId", "input"}),
        ("thread/queue/add", receipt, {"id", "clientUserMessageId"}),
        ("thread/turns/list", history, {"data", "nextCursor"}),
        ("turn", turn, {"id", "status", "items", "completedAt"}),
    ):
        missing.extend(f"{key}.{k}" for k in sorted(required.difference(actual)))
    views = methods.get("thread/turns/list", {}).get("properties", {}).get("itemsView", {})
    if not any("full" in item.get("enum", []) for option in options(views) for item in option.get("oneOf", [option])):
        missing.append("TurnItemsView.full")
    thread_item = resolve(turn.get("items", {}).get("items", {}))
    for tag, fields in {"userMessage": {"clientId", "content"}, "agentMessage": {"text", "phase"}}.items():
        variants = [_variant(option, tag) for option in options(thread_item)]
        for actual in [v for v in variants if v] or [{}]:
            missing.extend(f"{tag}.{k}" for k in sorted(fields.difference(actual)))
    inputs = methods.get("thread/queue/add", {}).get("properties", {}).get("input", {})
    if "text" not in _variant(resolve(inputs.get("items", {})), "text"):
        missing.append("UserInput.text")
    if fields_of("ThreadQueueDeleteResponse").get("deleted", {}).get("type") != "boolean":
        missing.append(CONTROLS["withdraw"])
    update = resolve(fields_of("ThreadQueueUpdateResponse").get("queuedSubmission", {}))
    if not {"id", "clientUserMessageId", "input"}.issubset(update.get("properties", {})):
        missing.append(CONTROLS["edit"])
    blocked = any(key not in CONTROLS.values() for key in missing)
    return {
        "status": "incompatible" if blocked else "compatible",
        "missing": sorted(set(missing)),
        "controls": {name: not blocked and method not in missing for name, method in CONTROLS.items()},
    }


def desktop_check(pcfg: dict, executable: str | None) -> dict:
    report = {"active_turn": "native_client", "source": "cli_schema"}
    if not executable:
        return {**report, "status": "unavailable", "reason": "Codex executable not found"}
    if pcfg["command"][1:2] != ["app-server"]:
        # 自定义 stdio 启动器没有统一的导出命令，只能在连接后检查实际响应。
        return {**report, "source": "runtime_only", "status": "unverified"}
    try:
        with tempfile.TemporaryDirectory(prefix="xbridge-schema-") as directory:
            subprocess.run(
                [executable, "app-server", "generate-json-schema", "--experimental", "--out", directory],
                env=native_env(pcfg),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=10,
            )
            bundle = Path(directory) / "codex_app_server_protocol.schemas.json"
            definitions = json.loads(bundle.read_bytes())["definitions"]
            return {**report, **inspect_schema(definitions)}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {**report, "status": "unavailable", "reason": f"cannot read Codex protocol ({type(exc).__name__})"}


def require_queue(report: dict, method: str) -> None:
    if report["source"] == "runtime_only":
        return
    if report["status"] == "compatible" and method not in report["missing"]:
        return
    raise XBError(
        "engine_protocol_error",
        f"cannot verify {method} on this Codex installation",
        stage="open" if method == "thread/queue/add" else "control",
        next_step="run xbridge doctor codex --plan desktop or manage the original thread in Codex",
        details={"method": method, "desktop": report},
    )
