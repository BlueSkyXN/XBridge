"""路径、配置，以及交给服务和原生引擎的环境变量。"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import XBError

SOCKET_PATH_LIMIT = 103  # macOS 的 sun_path 为 104 字节（含结尾 NUL）

DEFAULT_CONFIG: dict[str, Any] = {
    "engines": {
        "agy": {
            "protocol": "acp",
            "command": ["agy", "acp"],
            "version_args": ["--version"],
            "baseline_version": "1.5.31",
            "process_mode": "per_session",
            "isolation_verified": False,
            # 显式固定为会发权限请求的 default 模式；AGY 若改了自身默认（如 Auto）或不再提供该模式，派送前失败。
            "session": {"mode": "default"},
            # 按访问级别追加的启动参数。实测 AGY 1.5.30 不带 --sandbox 时，写文件和终端命令不发权限请求，
            # read-only 就拦不住写入；所以 read-only 的进程必须带 --sandbox。
            "args_by_access": {"read-only": ["--sandbox"]},
            "env": {},
            "profiles": {},
        },
        "codex": {
            "protocol": "codex",
            "command": ["codex", "app-server"],
            "version_args": ["--version"],
            "baseline_version": "0.177.1",
            "process_mode": "per_session",
            "isolation_verified": False,
            # 线程参数；sandbox 由任务的访问级别决定（见 sandbox_by_access），不在这里写死。
            "thread": {"approvalPolicy": "never"},
            "sandbox_by_access": {"full": "danger-full-access", "read-only": "read-only"},
            "env": {},
            "profiles": {},
        },
    },
    "policy": {
        # hold：原生权限/问答请求保持挂起，直到取消或超时。
        # reject：工具权限请求选择拒绝项；业务问题只接受控制者的显式回答。
        "permission": "hold",
        "permission_timeout_s": 300,
    },
    "timeouts": {
        "initialize_s": 30,
        "open_session_s": 120,
        "cancel_confirm_s": 30,
        "close_s": 5,
        "settle_s": 30,
        "quiet_warn_s": 600,
        "acp_next_prompt_guard_s": 0.5,
        "queue_poll_s": 2.0,
        "queue_missing_s": 30.0,
        "control_s": 15.0,
    },
    "idle": {
        "session_release_s": 300,
        "codex_release_s": 30,
        "service_exit_s": 900,
    },
    "limits": {
        "observer_queue": 2000,
        "observer_stall_s": 30,
        "prompt_bytes": 1024 * 1024,
        "line_bytes": 64 * 1024 * 1024,
        "tool_content_chars": 4000,
        # 同时运行的原生进程上限（0 表示不限）。到达上限时先提前释放最久未用的空闲会话，仍无空位则排队等待。
        "max_engine_processes": 4,
    },
    "service_env_passthrough": [],
}

# 由 CLI 拉起服务时保留的环境变量。
BASE_ENV_KEYS = (
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "SHELL",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "__CF_USER_TEXT_ENCODING",
    "XBRIDGE_HOME",
    "XBRIDGE_FAULTS",
)

# full：引擎按完整权限运行（Codex 用 danger-full-access；AGY 的工具权限请求由 XBridge 自动批准一次）。
# read-only：Codex 用只读沙箱；AGY 的权限请求按 policy.permission 挂起或拒绝。
ACCESS_LEVELS = ("full", "read-only")
DEFAULT_ACCESS = "full"


@dataclass(frozen=True)
class Paths:
    home: Path

    @property
    def socket(self) -> Path:
        return self.home / "xbridge.sock"

    @property
    def db(self) -> Path:
        return self.home / "xbridge.db"

    @property
    def lock(self) -> Path:
        return self.home / "service.lock"

    @property
    def logs(self) -> Path:
        return self.home / "logs"

    @property
    def config_file(self) -> Path:
        return self.home / "config.json"

    def ensure(self) -> None:
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.home, 0o700)
        self.logs.mkdir(mode=0o700, exist_ok=True)


def resolve_paths(home: str | None = None) -> Paths:
    raw = home or os.environ.get("XBRIDGE_HOME") or str(Path.home() / ".xbridge")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    paths = Paths(p)
    if len(str(paths.socket).encode()) > SOCKET_PATH_LIMIT:
        raise XBError(
            "invalid_argument",
            f"socket path is too long for macOS ({len(str(paths.socket))} bytes)",
            next_step="set XBRIDGE_HOME to a shorter directory",
        )
    return paths


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load_config(paths: Paths) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if paths.config_file.exists():
        try:
            user = json.loads(paths.config_file.read_text("utf-8"))
        except ValueError as exc:
            raise XBError(
                "invalid_argument",
                f"config.json is not valid JSON: {exc}",
                next_step=f"fix {paths.config_file}",
            ) from exc
        if not isinstance(user, dict):
            raise XBError("invalid_argument", "config.json must contain a JSON object")
        cfg = _merge(cfg, user)
    return cfg


def engine_profile(cfg: dict[str, Any], engine: str, profile: str = "default") -> dict[str, Any]:
    engines = cfg.get("engines") or {}
    if engine not in engines:
        raise XBError(
            "invalid_argument",
            f"unknown engine {engine!r}",
            details={"known": sorted(engines)},
            next_step="use one of the configured engines",
        )
    base = {k: v for k, v in engines[engine].items() if k != "profiles"}
    if profile != "default":
        profiles = engines[engine].get("profiles") or {}
        questions_available = engine == "codex" and base.get("protocol") == "codex"
        if profile in profiles:
            base = _merge(base, profiles[profile])
        elif profile == "questions" and questions_available:
            # 只为显式选择的直接线程提供原生提问工具。保留档案已有的其他工具设置。
            key = "features.code_mode.excluded_tool_namespaces"
            config = (base.get("thread") or {}).get("config") or {}
            excluded = config.get(key, [])
            if not isinstance(excluded, list) or not all(isinstance(item, str) for item in excluded):
                raise XBError("invalid_argument", f"engines.codex.thread.config.{key} 需要字符串数组。")
            base = _merge(base, {"thread": {"config": {
                "features.default_mode_request_user_input": True,
                key: list(dict.fromkeys([*excluded, "message_user"])),
            }}})
        else:
            known = set(profiles)
            if questions_available:
                known.add("questions")
            raise XBError(
                "invalid_argument",
                f"unknown profile {profile!r} for engine {engine!r}",
                details={"known": ["default", *sorted(known)]},
            )
    if base.get("protocol") not in ("acp", "codex"):
        raise XBError("invalid_argument", f"engine {engine!r} has unsupported protocol {base.get('protocol')!r}")
    command = base.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(s, str) for s in command):
        raise XBError("invalid_argument", f"engine {engine!r} needs a command array of strings")
    arguments = base.get("args_by_access")
    if arguments is not None:
        if not isinstance(arguments, dict):
            raise XBError("invalid_argument", "args_by_access must be an object")
        for access in ACCESS_LEVELS:
            extra = arguments.get(access, [])
            if not isinstance(extra, list) or not all(isinstance(s, str) for s in extra):
                raise XBError("invalid_argument", f"args_by_access.{access} must be an array of strings")
    base["engine"] = engine
    base["profile"] = profile
    # 仅信任 JSON 布尔 true。非空字符串（包括 "false"）和数字不能作为已验证的依据。
    base["isolation_verified"] = base.get("isolation_verified") is True
    base["service_env_passthrough"] = cfg.get("service_env_passthrough") or []
    return base


def codex_pins(pcfg: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """保留两处模型设置，避免未显式选模型时静默忽略矛盾的档案。"""
    if pcfg["protocol"] != "codex":
        return None, None, None
    thread = pcfg.get("thread") or {}
    if not isinstance(thread, dict):
        raise XBError("invalid_argument", "thread must be an object")
    config = thread.get("config") or {}
    if not isinstance(config, dict):
        raise XBError("invalid_argument", "thread.config must be an object")
    pins = thread.get("model"), config.get("model"), config.get("model_reasoning_effort")
    if any(v is not None and (not isinstance(v, str) or not v.strip()) for v in pins):
        raise XBError("invalid_argument", "Codex model and reasoning effort must be non-empty strings or null")
    return pins


def profile_requires_direct(pcfg: dict[str, Any]) -> bool:
    """Codex 原生队列只能提交输入，无法传递线程档案的模型和思考强度。"""
    return any(codex_pins(pcfg))


def _access_command(pcfg: dict[str, Any], access: str) -> list[str]:
    command = pcfg["command"]
    extra = (pcfg.get("args_by_access") or {}).get(access) or []
    return [*command, *(arg for arg in extra if arg not in command)]


def _flag_enabled(command: list[str], flag: str) -> bool:
    # AGY 同时接受 -flag、--flag 和带布尔值的形式。只检查开关，不输出用户的命令行。
    enabled = False
    for arg in command[1:]:
        if arg == "--" and flag == "sandbox":
            break
        name, sep, value = arg.partition("=")
        if name in ("-" + flag, "--" + flag):
            if flag == "sandbox":
                enabled = not sep or value.lower() in ("true", "t", "1")
            elif not sep or value.lower() not in ("false", "f", "0"):
                return True
    return enabled


def agy_access_flags(pcfg: dict[str, Any]) -> dict[str, dict[str, bool]]:
    flags = {}
    for access in ACCESS_LEVELS:
        command = _access_command(pcfg, access)
        flags[access] = {
            "sandbox": _flag_enabled(command, "sandbox"),
            "skip_permissions": _flag_enabled(command, "dangerously-skip-permissions"),
        }
    return flags


def command_for_access(pcfg: dict[str, Any], access: str) -> list[str]:
    command = _access_command(pcfg, access)
    if (access == "read-only" and pcfg["protocol"] == "acp"
            and _flag_enabled(command, "dangerously-skip-permissions")):
        raise XBError(
            "permission_denied",
            "read-only cannot run with --dangerously-skip-permissions",
            next_step="move --dangerously-skip-permissions to args_by_access.full only",
        )
    if (access == "read-only" and pcfg["engine"] == "agy" and pcfg["protocol"] == "acp"
            and not _flag_enabled(command, "sandbox")):
        raise XBError(
            "permission_denied", "AGY read-only requires --sandbox",
            next_step="enable --sandbox in args_by_access.read-only",
        )
    return command


def dispatch_settings(pcfg: dict[str, Any], access: str) -> tuple:
    """只比较本次派送的约束，不把命令、环境变量或配置快照写入任务。"""
    verified = access == "read-only" and pcfg["isolation_verified"]
    if pcfg["protocol"] == "acp":
        return "acp", verified, agy_access_flags(pcfg)[access]
    return "codex", verified, codex_pins(pcfg), (pcfg.get("sandbox_by_access") or {}).get(access)


def _inherited_env(cfg: dict[str, Any]) -> dict[str, str]:
    keys = list(BASE_ENV_KEYS) + list(cfg.get("service_env_passthrough") or [])
    env = {k: os.environ[k] for k in keys if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return env


def service_env(cfg: dict[str, Any], package_root: str) -> dict[str, str]:
    """由 CLI 拉起的服务只继承明确允许的变量。"""
    return {**_inherited_env(cfg), "PYTHONPATH": package_root}


def native_env(pcfg: dict[str, Any]) -> dict[str, str]:
    """前台服务、自动拉起和 doctor 探测采用相同的继承范围。"""
    env = {k: v for k, v in _inherited_env(pcfg).items() if not k.startswith("XBRIDGE_") and k != "PYTHONPATH"}
    for key, value in (pcfg.get("env") or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env
