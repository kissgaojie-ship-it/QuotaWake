#!/usr/bin/env python3
"""Read Codex quota through the local app-server JSON-RPC interface."""

from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping


PLUGIN_VERSION = "1.5.2"
# Process-only overrides. Never edit the user's configuration.
PRIVATE_FLAGS = ["-c", "analytics.enabled=false", "-c", 'otel.exporter="none"',
                 "-c", 'otel.trace_exporter="none"', "-c", 'otel.metrics_exporter="none"']
DEFAULT_TIMEOUT_SECONDS = 12.0


class UsageReadError(RuntimeError):
    """Raised when the local Codex usage snapshot cannot be read."""


def build_app_server_command(binary: str, approval_policy: str = "never") -> list[str]:
    """Build a read-only app-server command for a supported Codex CLI policy."""

    return [binary, "-s", "read-only", "-a", approval_policy, "app-server", *PRIVATE_FLAGS]


def pick(mapping: Mapping[str, Any] | None, *keys: str) -> Any:
    if not isinstance(mapping, Mapping):
        return None
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def as_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def as_int(value: Any) -> int | None:
    number = as_number(value)
    return int(number) if number is not None else None


def clamp_percent(value: Any) -> float | None:
    number = as_number(value)
    if number is None:
        return None
    return max(0.0, min(100.0, number))


def configure_stdio():
    # Windows PowerShell may redirect stdout to a pipe with a legacy code page.
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")


def windows_binary(explicit, search_path):
    """Use an absolute native executable; never pass a script to a shell."""
    if explicit:
        candidates = [Path(explicit).expanduser()]
    else:
        # Avoid implicit current-directory search and relative PATH entries.
        folders = [Path(s.strip('"')) for s in search_path.split(";") if s]
        candidates = [folder / "codex.exe" for folder in folders if folder.is_absolute()]
    for path in candidates:
        if path.is_absolute() and path.suffix.lower() == ".exe" and path.is_file():
            return str(path)
    raise UsageReadError("未找到原生 codex.exe，请设置 CODEX_USAGE_CODEX_BINARY 为可信 .exe 的绝对路径")


def process_options(*, worker=False):
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW
        if worker:
            flags |= subprocess.CREATE_NEW_PROCESS_GROUP
        return {"creationflags": flags}
    return {"start_new_session": True} if worker else {}


def discover_codex_binary(explicit: str | None = None) -> str:
    if sys.platform == "win32":
        return windows_binary(explicit or os.environ.get("CODEX_USAGE_CODEX_BINARY"),
                              os.environ.get("PATH", ""))
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    environment_override = os.environ.get("CODEX_USAGE_CODEX_BINARY")
    if environment_override:
        candidates.append(environment_override)
    on_path = shutil.which("codex")
    if on_path:
        candidates.append(on_path)
    candidates.extend(
        [
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
            "/Applications/Codex.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            "/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
            "/Applications/ChatGPT.app/Contents/Resources/codex",
            "/Applications/Codex.app/Contents/Resources/codex",
            str(Path.home() / ".local/bin/codex"),
            "/opt/homebrew/bin/codex",
            "/usr/local/bin/codex",
        ]
    )

    checked: list[str] = []
    for candidate in candidates:
        expanded = str(Path(candidate).expanduser())
        if expanded in checked:
            continue
        checked.append(expanded)
        if Path(expanded).is_file() and os.access(expanded, os.X_OK):
            return expanded

    checked_text = ", ".join(checked) if checked else "PATH and standard app locations"
    raise UsageReadError(f"未找到 Codex 可执行文件；已检查：{checked_text}")


class CodexRPCClient:
    """Minimal newline-delimited JSON-RPC client for `codex app-server`."""

    def __init__(self, binary: str, timeout_seconds: float, approval_policy: str = "never", *, command: list[str] | None = None) -> None:
        self.timeout_seconds = timeout_seconds
        self._next_id = 1
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=40)
        command = command or build_app_server_command(binary, approval_policy)
        try:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=tempfile.gettempdir(),
                **process_options(),
            )
        except OSError as exc:
            raise UsageReadError(f"启动 Codex app-server 失败：{exc}") from exc

        assert self.process.stdout is not None
        assert self.process.stderr is not None
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._stdout_queue.put(line)
        self._stdout_queue.put(None)

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            clean = line.strip()
            if clean:
                self._stderr_tail.append(clean)

    def _send(self, payload: Mapping[str, Any]) -> None:
        if self.process.poll() is not None:
            raise UsageReadError(self._closed_message())
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def _closed_message(self) -> str:
        if "invalid value 'never'" in " ".join(self._stderr_tail):
            return "invalid value 'never'"
        return "Codex app-server 已提前退出"

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        self._send({"method": method, "params": dict(params or {})})

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> Mapping[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        self._send({"id": request_id, "method": method, "params": dict(params or {})})
        deadline = time.monotonic() + (timeout_seconds or self.timeout_seconds)

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UsageReadError(f"调用 {method} 超时")
            try:
                line = self._stdout_queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise UsageReadError(f"调用 {method} 超时") from exc
            if line is None:
                raise UsageReadError(self._closed_message())

            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, Mapping):
                continue
            if "method" in message:
                self.handle_event(message)
                continue
            if str(message.get("id")) != str(request_id):
                continue

            error = message.get("error")
            if isinstance(error, Mapping):
                return self.handle_error(method, error)
            result = message.get("result")
            if not isinstance(result, Mapping):
                raise UsageReadError(f"{method} 返回结果格式异常")
            return result

    def handle_event(self, message: Mapping[str, Any]) -> None:
        pass

    def handle_error(self, method: str, error: Mapping[str, Any]) -> Mapping[str, Any]:
        # Only the display can use a snapshot embedded in an error. Never authorize work with it.
        if method == "account/rateLimits/read":
            recovered = recover_usage_from_error(str(error.get("message") or ""))
            if recovered is not None:
                return recovered
        raise UsageReadError(f"{method} 返回错误，请检查 Codex 登录及网络")

    def initialize(self) -> None:
        self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "quotawake",
                    "version": PLUGIN_VERSION,
                }
            },
            timeout_seconds=max(self.timeout_seconds, 15.0),
        )
        self.notify("initialized")

    def close(self) -> None:
        if self.process.poll() is not None:
            return
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
        except OSError:
            pass
        self.process.terminate()
        try:
            self.process.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=1.5)

    def __enter__(self) -> "CodexRPCClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


def iter_embedded_json(text: str) -> Iterable[Mapping[str, Any]]:
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, Mapping):
            yield value


def wham_window_to_rpc(window: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(window, Mapping):
        return None
    used = pick(window, "used_percent", "usedPercent")
    if used is None:
        return None
    seconds = as_int(pick(window, "limit_window_seconds", "limitWindowSeconds"))
    return {
        "usedPercent": used,
        "windowDurationMins": (seconds // 60) if seconds else None,
        "resetsAt": pick(window, "reset_at", "resetsAt"),
    }


def convert_wham_usage(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    rate_limit = pick(payload, "rate_limit", "rateLimit")
    if not isinstance(rate_limit, Mapping):
        return None
    snapshot = {
        "limitId": "codex",
        "limitName": "Codex",
        "planType": pick(payload, "plan_type", "planType"),
        "primary": wham_window_to_rpc(pick(rate_limit, "primary_window", "primaryWindow")),
        "secondary": wham_window_to_rpc(pick(rate_limit, "secondary_window", "secondaryWindow")),
        "credits": payload.get("credits"),
    }
    return {"rateLimits": snapshot}


def recover_usage_from_error(error_text: str) -> Mapping[str, Any] | None:
    for payload in iter_embedded_json(error_text):
        if isinstance(pick(payload, "rateLimits", "rate_limits"), Mapping):
            return payload
        converted = convert_wham_usage(payload)
        if converted is not None:
            return converted
    return None


def normalize_window(kind: str, raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    used = clamp_percent(pick(raw, "usedPercent", "used_percent"))
    if used is None:
        return None
    duration = as_int(pick(raw, "windowDurationMins", "window_duration_mins"))
    resets_at = as_int(pick(raw, "resetsAt", "resets_at"))
    return {
        "kind": kind,
        "label": window_label(kind, duration),
        "used_percent": round(used, 2),
        "remaining_percent": round(100.0 - used, 2),
        "window_duration_minutes": duration,
        "resets_at": resets_at,
        "resets_at_local": timestamp_to_local_iso(resets_at),
    }


def window_label(kind: str, duration_minutes: int | None) -> str:
    if duration_minutes is not None:
        if duration_minutes == 300:
            return "5 小时窗口"
        if duration_minutes == 10080:
            return "每周窗口"
        if duration_minutes % 1440 == 0:
            return f"{duration_minutes // 1440} 天窗口"
        if duration_minutes % 60 == 0:
            return f"{duration_minutes // 60} 小时窗口"
        return f"{duration_minutes} 分钟窗口"
    return "主窗口" if kind == "primary" else "次窗口（时长未知）"


def timestamp_to_local_iso(timestamp: int | None) -> str | None:
    if timestamp is None or timestamp <= 0:
        return None
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def friendly_bucket_name(raw_name: Any, fallback_id: str) -> str:
    name = str(raw_name or fallback_id or "Codex").strip()
    normalized = name.lower().replace("_", "-")
    known_names = {
        "codex": "Codex",
        "codex-spark": "Codex Spark",
        "codex-spark-weekly": "Codex Spark Weekly",
    }
    return known_names.get(normalized, name)


def normalize_bucket(fallback_id: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    windows = []
    for kind, keys in (
        ("primary", ("primary", "primary_window")),
        ("secondary", ("secondary", "secondary_window")),
    ):
        window = normalize_window(kind, pick(raw, *keys))
        if window is not None:
            windows.append(window)

    return {
        "id": str(pick(raw, "limitId", "limit_id") or fallback_id),
        "name": friendly_bucket_name(pick(raw, "limitName", "limit_name"), fallback_id),
        "plan_type": pick(raw, "planType", "plan_type"),
        "windows": windows,
        "credits": pick(raw, "credits"),
        "individual_limit": pick(raw, "individualLimit", "individual_limit"),
        "rate_limit_reached_type": pick(raw, "rateLimitReachedType", "rate_limit_reached_type"),
        "spend_control_reached": pick(raw, "spendControlReached", "spend_control_reached"),
    }


def collect_raw_buckets(result: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    base = pick(result, "rateLimits", "rate_limits")
    by_id = pick(result, "rateLimitsByLimitId", "rate_limits_by_limit_id")
    buckets: list[tuple[str, Mapping[str, Any]]] = []

    if isinstance(by_id, Mapping):
        for limit_id, snapshot in by_id.items():
            if isinstance(snapshot, Mapping):
                buckets.append((str(limit_id), snapshot))

    if isinstance(base, Mapping):
        duplicate = any(snapshot == base for _, snapshot in buckets)
        if not duplicate:
            base_id = str(pick(base, "limitId", "limit_id") or "codex")
            buckets.insert(0, (base_id, base))

    return buckets


def normalize_usage(result: Mapping[str, Any], now: datetime | None = None) -> dict[str, Any]:
    raw_buckets = collect_raw_buckets(result)
    if not raw_buckets:
        raise UsageReadError("后端没有返回可用的 Codex 额度窗口")

    buckets = [normalize_bucket(limit_id, snapshot) for limit_id, snapshot in raw_buckets]
    plan_type = next((bucket["plan_type"] for bucket in buckets if bucket["plan_type"]), None)
    credits = next((bucket["credits"] for bucket in buckets if bucket["credits"] is not None), None)
    reset_credits = pick(result, "rateLimitResetCredits", "rate_limit_reset_credits")
    fetched_at = (now or datetime.now().astimezone()).astimezone()
    return {
        "ok": True,
        "source": "codex-app-server",
        "fetched_at": fetched_at.isoformat(timespec="seconds"),
        "plan_type": plan_type,
        "buckets": buckets,
        "credits": credits,
        "rate_limit_reset_credits": reset_credits,
    }


def pretty_percent(value: Any) -> str:
    number = as_number(value)
    if number is None:
        return "未知"
    if number.is_integer():
        return f"{int(number)}%"
    return f"{number:.1f}%"


def status_icon(remaining: Any) -> str:
    number = as_number(remaining)
    if number is None:
        return "⚪"
    if number >= 50:
        return "🟢"
    if number >= 20:
        return "🟡"
    return "🔴"


def usage_bar(remaining: Any, width: int = 10) -> str:
    percent = clamp_percent(remaining)
    if percent is None:
        return "░" * width
    filled = max(0, min(width, round(percent / 100 * width)))
    return "█" * filled + "░" * (width - filled)


def reset_description(timestamp: int | None, now: datetime) -> str | None:
    if timestamp is None or timestamp <= 0:
        return None
    target = datetime.fromtimestamp(timestamp).astimezone()
    delta = target - now
    if delta.total_seconds() <= 0:
        relative = "已到重置时间"
    else:
        total_minutes = max(1, int(delta.total_seconds() // 60))
        days, remainder = divmod(total_minutes, 1440)
        hours, minutes = divmod(remainder, 60)
        parts = []
        if days:
            parts.append(f"{days}天")
        if hours:
            parts.append(f"{hours}小时")
        if minutes and len(parts) < 2:
            parts.append(f"{minutes}分钟")
        relative = "".join(parts[:2]) + "后"

    if target.date() == now.date():
        absolute = f"今天 {target:%H:%M}"
    elif target.date() == (now + timedelta(days=1)).date():
        absolute = f"明天 {target:%H:%M}"
    else:
        absolute = target.strftime("%Y-%m-%d %H:%M")
    return f"{absolute}（{relative}）"


def render_credits(credits: Any) -> str | None:
    if not isinstance(credits, Mapping):
        return None
    if credits.get("unlimited") is True:
        return "Credits：无限"
    balance = credits.get("balance")
    if balance is not None:
        return f"Credits 余额：{balance}"
    if credits.get("hasCredits") is True or credits.get("has_credits") is True:
        return "Credits：可用"
    if credits.get("hasCredits") is False or credits.get("has_credits") is False:
        return "Credits：未启用"
    return None


def render_individual_limit(raw: Any) -> str | None:
    if not isinstance(raw, Mapping):
        return None
    remaining = pick(raw, "remainingPercent", "remaining_percent")
    limit_value = raw.get("limit")
    used = raw.get("used")
    if remaining is None and limit_value is None:
        return None
    details = [f"剩余 {pretty_percent(remaining)}"] if remaining is not None else []
    if used is not None and limit_value is not None:
        details.append(f"已用 {used}/{limit_value}")
    return "个人消费上限：" + "，".join(details)


def render_text(snapshot: Mapping[str, Any], now: datetime | None = None) -> str:
    local_now = (now or datetime.now().astimezone()).astimezone()
    plan = snapshot.get("plan_type")
    title = "Codex 剩余用量" + (f" · {str(plan).title()}" if plan else "")
    lines = [title, f"更新时间：{local_now:%Y-%m-%d %H:%M:%S}", ""]

    buckets = snapshot.get("buckets")
    if isinstance(buckets, list):
        for index, bucket in enumerate(buckets):
            if not isinstance(bucket, Mapping):
                continue
            if index:
                lines.append("")
            lines.append(str(bucket.get("name") or bucket.get("id") or "Codex"))
            windows = bucket.get("windows")
            if isinstance(windows, list) and windows:
                for window in windows:
                    if not isinstance(window, Mapping):
                        continue
                    remaining = window.get("remaining_percent")
                    used = window.get("used_percent")
                    lines.append(
                        f"{status_icon(remaining)} {window.get('label', '额度窗口')} "
                        f"[{usage_bar(remaining)}] 剩余 {pretty_percent(remaining)}（已用 {pretty_percent(used)}）"
                    )
                    reset = reset_description(as_int(window.get("resets_at")), local_now)
                    if reset:
                        lines.append(f"   重置：{reset}")
            else:
                lines.append("⚪ 当前额度窗口不可用")

            reached = bucket.get("rate_limit_reached_type")
            if reached:
                lines.append(f"⚠️ 后端限制状态：{reached}")
            individual = render_individual_limit(bucket.get("individual_limit"))
            if individual:
                lines.append(individual)

    credit_line = render_credits(snapshot.get("credits"))
    if credit_line:
        lines.extend(["", credit_line])

    reset_credits = snapshot.get("rate_limit_reset_credits")
    if isinstance(reset_credits, Mapping):
        available = pick(reset_credits, "availableCount", "available_count")
        if available is not None:
            lines.append(f"额度重置次数：{available} 次可用")

    lines.extend(["", "来源：本机 Codex app-server（只读，不消耗模型额度）"])
    return "\n".join(lines)


def fetch_usage_with_policy(binary: str, timeout_seconds: float, approval_policy: str) -> dict[str, Any]:
    with CodexRPCClient(binary, timeout_seconds, approval_policy) as client:
        client.initialize()
        result = client.request("account/rateLimits/read")
    return normalize_usage(result)


def fetch_usage(binary: str, timeout_seconds: float) -> dict[str, Any]:
    """Read usage across the approval-policy rename in Codex CLI releases."""

    try:
        return fetch_usage_with_policy(binary, timeout_seconds, "never")
    except UsageReadError as exc:
        # Codex 0.152.0+ renamed the former `untrusted` policy to `never`.
        # Retry only when an older CLI explicitly rejects the new spelling.
        if "invalid value 'never'" not in str(exc):
            raise
        return fetch_usage_with_policy(binary, timeout_seconds, "untrusted")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="显示当前 Codex 剩余额度和重置时间")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    parser.add_argument("--codex-binary", help="显式指定 Codex 可执行文件")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"每个 RPC 调用的超时秒数（默认 {DEFAULT_TIMEOUT_SECONDS:g}）",
    )
    parser.add_argument("--version", action="version", version=PLUGIN_VERSION)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        binary = discover_codex_binary(args.codex_binary)
        snapshot = fetch_usage(binary, max(1.0, args.timeout))
    except (UsageReadError, OSError) as exc:
        error_payload = {
            "ok": False,
            "source": "codex-app-server",
            "error": str(exc),
        }
        if args.json:
            print(json.dumps(error_payload, ensure_ascii=False, indent=2))
        else:
            print(f"Codex 用量读取失败：{exc}", file=sys.stderr)
            print("请确认 Codex 已登录且网络可用，然后重试。", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    else:
        print(render_text(snapshot))
    return 0


if __name__ == "__main__":
    configure_stdio()
    raise SystemExit(main())
