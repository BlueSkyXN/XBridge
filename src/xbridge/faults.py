"""离线崩溃窗口测试使用的故障注入点。

只通过服务进程的 XBRIDGE_FAULTS 环境变量启用，例如
``XBRIDGE_FAULTS=crash_after_intent`` 或
``XBRIDGE_FAULTS=delay_cancel_send=1.5,store_fail_event=message.delta``。
"""

from __future__ import annotations

import asyncio
import os
import sys

_SPEC: dict[str, str] = {}


def _load() -> None:
    raw = os.environ.get("XBRIDGE_FAULTS", "")
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        key, _, value = part.partition("=")
        _SPEC[key.strip()] = value.strip()


_load()


def active(point: str) -> bool:
    return point in _SPEC


def value(point: str) -> str | None:
    return _SPEC.get(point)


def crash(point: str) -> None:
    if f"crash_{point}" in _SPEC:
        sys.stderr.write(f"xbridge: injected crash at {point}\n")
        sys.stderr.flush()
        os._exit(86)


async def delay(point: str) -> None:
    raw = _SPEC.get(f"delay_{point}")
    if raw is not None:
        await asyncio.sleep(float(raw or 1.0))
